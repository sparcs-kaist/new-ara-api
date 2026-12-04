from __future__ import annotations

from typing import TYPE_CHECKING

from django.db import models
from django.db.models import Max
from django.utils.functional import cached_property

from apps.core.models import Article, Block, Comment
from apps.core.models.board import NameType
from apps.core.buddy_push import ARA_COMMENT, ARA_REPLY, enqueue_buddy_push
from apps.core.push import (
    URGENT_QUEUE,
    enqueue_push_for_notification,
    enqueue_push_for_notification_to_users,
)
from ara.db.models import MetaDataModel

from apps.chatting.models.room import ChatRoom
from apps.chatting.models.message import ChatMessage
from apps.chatting.models.membership_room import ChatRoomMemberShip, ChatUserRole

from django.db import transaction
from django.contrib.auth import get_user_model
User = get_user_model()

if TYPE_CHECKING:
    from apps.user.models import UserProfile

TYPE_CHOICES = (
    ("default", "default"),
    ("article_commented", "article_commented"),
    ("comment_commented", "comment_commented"),
)


class Notification(MetaDataModel):
    type = models.CharField(
        verbose_name="알림 종류",
        choices=TYPE_CHOICES,
        default="default",
        max_length=32,
    )
    title = models.CharField(
        verbose_name="제목",
        max_length=256,
    )
    content = models.TextField(
        verbose_name="내용",
    )

    related_article = models.ForeignKey(
        verbose_name="알림 관련 제보",
        to="core.Article",
        on_delete=models.CASCADE,
        related_name="notification_set",
        null=True,
        db_index=True,
    )
    related_comment = models.ForeignKey(
        verbose_name="알림 관련 댓글",
        to="core.Comment",
        on_delete=models.CASCADE,
        related_name="notification_set",
        null=True,
        db_index=True,
    )
    related_chat_room = models.ForeignKey(
        verbose_name = "알림 관련 채팅방",
        to = "chatting.ChatRoom",
        on_delete = models.CASCADE,
        related_name = "notification_set",
        null = True,
        db_index = True,
        default = None,
    )

    class Meta(MetaDataModel.Meta):
        verbose_name = "알림"
        verbose_name_plural = "알림 목록"

    @cached_property
    def data(self) -> dict:
        return {
            "title": self.title,
            "body": self.content,
            "icon": "",
            "click_action": "",
        }

    @staticmethod
    def get_display_name(article: Article, profile: UserProfile):
        if article.name_type == NameType.REALNAME:
            return profile.realname
        elif article.name_type == NameType.REGULAR:
            return profile.nickname
        else:
            return "익명"

    @staticmethod
    def get_buddy_display_name(article: Article, profile: UserProfile):
        """Buddy 푸시에 담을 이름. 익명이면 None 이라 앱이 그 언어로 "익명" 을 쓴다."""
        if article.name_type in (NameType.REALNAME, NameType.REGULAR):
            return Notification.get_display_name(article, profile)
        return None

    @classmethod
    def notify_commented(cls, comment):
        from apps.core.models import NotificationReadLog
        from apps.user.models import UserNotificationPreference

        pushed_user_ids: set[int] = set()
        # Buddy 앱은 기기별 설정을 Buddy 가 따르므로 Ara 의 푸시 설정과 따로 센다.
        buddy_pushed_user_ids: set[int] = set()

        def notify_article_commented(_parent_article: Article, _comment: Comment):
            name = cls.get_display_name(_parent_article, _comment.created_by.profile)
            title = f"{name} 님이 새로운 댓글을 작성했습니다."

            notification = cls.objects.create(
                type="article_commented",
                title=title,
                content=_comment.content[:32],
                related_article=_parent_article,
                related_comment=None,
            )
            NotificationReadLog.objects.create(
                read_by=_parent_article.created_by,
                notification=notification,
            )
            is_blocked = Block.is_blocked(
                blocked_by=_parent_article.created_by, user=_comment.created_by
            )
            # 내 글의 내 댓글에 달린 답글은 아래에서 답글로 한 번만 보낸다 (피드와 같이).
            # 그래야 답글 알림 설정을 따른다.
            reply_notifies_author = (
                _comment.parent_comment is not None
                and _comment.parent_comment.created_by_id == _parent_article.created_by_id
            )
            if not is_blocked and not reply_notifies_author:
                enqueue_buddy_push(
                    category=ARA_COMMENT,
                    recipient=_parent_article.created_by,
                    notification=notification,
                    article=_parent_article,
                    comment=_comment,
                    display_name=cls.get_buddy_display_name(
                        _parent_article, _comment.created_by.profile
                    ),
                )
                buddy_pushed_user_ids.add(_parent_article.created_by_id)
            if not is_blocked and UserNotificationPreference.filter_push_targets(
                [_parent_article.created_by_id], "article_commented"
            ):
                enqueue_push_for_notification(
                    notification, _parent_article.created_by_id
                )
                pushed_user_ids.add(_parent_article.created_by_id)

        def notify_comment_commented(_parent_article: Article, _comment: Comment):
            name = cls.get_display_name(_parent_article, _comment.created_by.profile)
            title = f"{name} 님이 새로운 대댓글을 작성했습니다."

            notification = cls.objects.create(
                type="comment_commented",
                title=title,
                content=_comment.content[:32],
                related_article=_parent_article,
                related_comment=_comment.parent_comment,
            )
            NotificationReadLog.objects.create(
                read_by=_comment.parent_comment.created_by,
                notification=notification,
            )
            is_blocked = Block.is_blocked(
                blocked_by=_comment.parent_comment.created_by,
                user=_comment.created_by,
            )
            if (
                not is_blocked
                and _comment.parent_comment.created_by_id not in buddy_pushed_user_ids
            ):
                enqueue_buddy_push(
                    category=ARA_REPLY,
                    recipient=_comment.parent_comment.created_by,
                    notification=notification,
                    article=_parent_article,
                    comment=_comment,
                    display_name=cls.get_buddy_display_name(
                        _parent_article, _comment.created_by.profile
                    ),
                )
            if _comment.parent_comment.created_by_id not in pushed_user_ids and (
                not is_blocked
            ) and UserNotificationPreference.filter_push_targets(
                [_comment.parent_comment.created_by_id], "comment_commented"
            ):
                enqueue_push_for_notification(
                    notification, _comment.parent_comment.created_by_id
                )

        article = (
            comment.parent_article
            if comment.parent_article
            else comment.parent_comment.parent_article
        )

        if comment.created_by != article.created_by:
            notify_article_commented(article, comment)

        if (
            comment.parent_comment
            and comment.created_by != comment.parent_comment.created_by
        ):
            notify_comment_commented(article, comment)

    @classmethod
    @transaction.atomic
    def notify_message(cls, message : ChatMessage):
        from apps.core.models import NotificationReadLog
        from apps.chatting.models.message import ChatMessageType
        from apps.user.models import UserNotificationPreference

        # 안내 메시지는 알리지 않는다. 꼭 알릴 안내는 보내는 쪽에서 notify_chat_room_event 로
        if message.message_type == ChatMessageType.SYSTEM.value:
            return

        # 배달 도착은 "읽지 않은 알림이 있으면 건너뛰기" 없이 모두에게 보낸다
        if message.message_type == ChatMessageType.DELIVERY_ARRIVAL.value:
            room = message.chat_room
            cls.notify_chat_room_event(
                chat_room=room,
                push_kind="delivery",
                title="🛵 배달이 도착했어요",
                content=f"{room.room_title} 배달이 도착했어요. 받으러 가주세요!",
                user_ids=room.membership_info_set.exclude(
                    user_id=message.created_by_id,
                ).exclude(
                    role__in=[ChatUserRole.BLOCKED.value, ChatUserRole.BLOCKER.value],
                ).values_list("user_id", flat=True),
            )
            return

        # 채팅방 알림을 만드는 logic flow :
        # 1. message가 보내진 채팅방 찾기
        _messaged_room : ChatRoom = message.chat_room

        # 2. 채팅방에 있는 User들 의 Membership 찾기
        _memberships : list[ChatRoomMemberShip] = list(ChatRoomMemberShip.objects.filter(chat_room=_messaged_room).exclude(
            role__in=[ChatUserRole.BLOCKED.value, ChatUserRole.BLOCKER.value],
        ).select_related("chat_room", "user__profile"))

        # 3. 메시지 작성자가 아니고, 메시지 이후로 방을 안 본 멤버
        _unread_memberships = [
            membership for membership in _memberships
            if membership.user_id != message.created_by_id and (
                membership.last_seen_at is None or membership.last_seen_at < message.created_at
            )
        ]

        # 4. 이미 읽지 않은 알림이 있는지 확인
        # 알림 읽음은 알림 목록에서만 해제되므로, 방을 다시 연 뒤(last_seen_at)
        # 생긴 알림만 본다. 아니면 첫 알림 이후 영영 막힌다.
        latest_unread = dict(NotificationReadLog.objects.filter(
            read_by_id__in=[membership.user_id for membership in _unread_memberships],
            notification__related_chat_room=_messaged_room,
            is_read=False,
        ).values("read_by_id").annotate(
            latest=Max("notification__created_at"),
        ).values_list("read_by_id", "latest"))

        recipient_ids: list[int] = [
            membership.user_id for membership in _unread_memberships
            if not (
                membership.last_seen_at is not None
                and latest_unread.get(membership.user_id) is not None
                and latest_unread[membership.user_id] >= membership.last_seen_at
            )
        ]
        # 받을 사람이 없으면 알림 자체를 만들지 않는다
        if not recipient_ids:
            return

        # 5. 대상 User에게 알림 보내기
        sender = next((m for m in _memberships if m.user_id == message.created_by_id), None)
        title, content = cls.chat_message_push_text(message, sender)
        notification = cls.objects.create(
            type="chat_message",
            title=title,
            content=content,
            related_chat_room=_messaged_room,
        )
        NotificationReadLog.objects.bulk_create([
            NotificationReadLog(read_by_id=user_id, notification=notification)
            for user_id in recipient_ids
        ])

        # FCM push: 한 번에 모든 수신자 토큰을 multicast (채팅 알림을 끈 사람 제외)
        recipient_ids = UserNotificationPreference.filter_push_targets(recipient_ids, "chat_message")
        if recipient_ids:
            enqueue_push_for_notification_to_users(
                notification, recipient_ids, collapse_key=f"room-{_messaged_room.id}",
            )

    # 제목: DM 은 보낸 사람(= 받는 사람의 상대), 그 외는 방 이름. 익명 방은 익명 표시명만 쓴다
    @staticmethod
    def chat_message_push_text(message : ChatMessage, sender) -> tuple[str, str]:
        from apps.chatting.models.message import ChatMessageType
        from apps.chatting.models.room import ChatRoomType

        room = message.chat_room
        name = sender.get_display_name() if sender else "알 수 없음"
        is_dm = room.room_type == ChatRoomType.DM.value
        title = name if is_dm else room.room_title

        summaries = {
            ChatMessageType.DELIVERY_ORDER.value: f"{name}님이 주문을 등록했어요",
            ChatMessageType.PAYMENT_REQUEST.value: f"{name}님이 정산을 요청했어요",
            ChatMessageType.VOTE.value: f"{name}님이 투표를 올렸어요",
        }
        if message.message_type in summaries:
            return title, summaries[message.message_type]

        previews = {
            ChatMessageType.IMAGE.value: "사진",
            ChatMessageType.FILE.value: "파일",
            ChatMessageType.EMOTICON.value: "이모티콘",
        }
        preview = previews.get(message.message_type, message.message_content[:100])
        return title, preview if is_dm else f"{name}: {preview}"

    # 배달 마감 / 취소 / 도착처럼 꼭 알릴 일. 중복 알림을 건너뛰지 않는다
    @classmethod
    @transaction.atomic
    def notify_chat_room_event(cls, chat_room : ChatRoom, push_kind : str, title : str, content : str, user_ids):
        from apps.core.models import NotificationReadLog
        from apps.user.models import UserNotificationPreference

        user_ids = list(user_ids)
        if not user_ids:
            return

        notification = cls.objects.create(
            type="chat_message",
            title=title,
            content=content,
            related_chat_room=chat_room,
        )
        NotificationReadLog.objects.bulk_create([
            NotificationReadLog(read_by_id=user_id, notification=notification)
            for user_id in user_ids
        ])
        push_ids = UserNotificationPreference.filter_push_targets(user_ids, push_kind)
        if push_ids:
            enqueue_push_for_notification_to_users(
                notification, push_ids, collapse_key=f"delivery-{chat_room.id}", queue=URGENT_QUEUE,
            )
