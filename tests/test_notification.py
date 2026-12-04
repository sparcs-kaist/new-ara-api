from types import SimpleNamespace
from unittest import mock

import pytest
from django.test import override_settings
from rest_framework.test import APIClient

from apps.core.buddy_push import ARA_COMMENT, BODY_MAX_LENGTH, build_payload
from apps.core.models import (
    Article,
    Block,
    Board,
    Comment,
    Notification,
    NotificationReadLog,
)
from apps.core.models.board import NameType
from apps.user.models import UserNotificationPreference, UserProfile
from tests.conftest import RequestSetting, TestCase, Utils


def test_notification_endpoints_require_authentication():
    client = APIClient()

    assert client.get("/api/notifications/").status_code == 401
    assert client.post("/api/notifications/read_all/").status_code == 401
    assert client.post("/api/notifications/1/read/").status_code == 401


@pytest.fixture(scope="class")
def set_board(request):
    request.cls.board = Board.objects.create(
        slug="free",
        ko_name="자유 게시판",
        en_name="Free Board",
    )


@pytest.fixture(scope="class")
def set_articles(request):
    """set_board 먼저 적용"""
    request.cls.article = Article.objects.create(
        title="테스트 글입니다.",
        content="테스트 내용입니다.",
        content_text="테스트 텍스트",
        parent_board=request.cls.board,
        created_by=request.cls.user,
    )


@pytest.fixture(scope="function")
def set_comment(request):
    """set_articles 먼저 적용"""
    request.cls.comment = Comment.objects.create(
        content="댓글입니다.",
        created_by=request.cls.user2,
        parent_article=request.cls.article,
    )


@pytest.mark.usefixtures(
    "set_user_client", "set_user_client2", "set_board", "set_articles", "set_comment"
)
class TestNotification(TestCase, RequestSetting):
    def test_notification_article_commented(self):
        notifications = self.http_request(self.user, "get", "notifications")

        # user에게 알림: user의 글에 user2가 댓글을 달아서
        assert notifications.status_code == 200
        assert (
            notifications.data.get("results")[0].get("related_article")["id"]
            == self.article.id
        )
        assert Notification.objects.all().count() == 1

        assert notifications.data.get("num_items") == 1

    def test_notification_comment_commented(self):
        cc = Comment.objects.create(
            content="대댓글입니다.", created_by=self.user, parent_comment=self.comment
        )

        notifications = self.http_request(self.user2, "get", "notifications")

        # user2에게 알림: user2의 댓글에 user가 대댓글을 달아서
        assert notifications.status_code == 200
        assert (
            notifications.data.get("results")[0].get("related_comment")["id"]
            == self.comment.id
        )
        assert Notification.objects.filter(related_comment=self.comment).count() == 1

        assert notifications.data.get("num_items") == 1

    @override_settings(FCM_ENABLED=True)
    def test_push_enqueued_once_per_user(self):
        user3 = Utils.create_user(
            username="User3", email="user3@sparcs.org", nickname="User3"
        )

        with self.captureOnCommitCallbacks(execute=False) as callbacks:
            Comment.objects.create(
                content="대댓글입니다.", created_by=user3, parent_comment=self.comment
            )

        # 글쓴이(user)와 부모 댓글 작성자(user2)가 서로 다르므로 push 2개
        assert len(callbacks) == 2

        self_comment = Comment.objects.create(
            content="자답입니다.", created_by=self.user, parent_article=self.article
        )

        with self.captureOnCommitCallbacks(execute=False) as callbacks:
            Comment.objects.create(
                content="대댓글입니다.", created_by=user3, parent_comment=self_comment
            )

        # 글쓴이와 부모 댓글 작성자가 같은 user 이므로 push 1개
        assert len(callbacks) == 1


@pytest.mark.usefixtures(
    "set_user_client", "set_user_client2", "set_board", "set_articles"
)
class TestNotificationReadLog(TestCase, RequestSetting):
    @pytest.mark.usefixtures("set_comment")
    def test_read(self):
        notification = Notification.objects.get(related_article=self.article)
        notification_read = self.http_request(
            self.user, "post", f"notifications/{notification.id}/read"
        )

        assert notification_read.status_code == 200

        # check is_read is True
        notification_read_log = NotificationReadLog.objects.filter(
            read_by=self.user, notification=notification
        ).get()
        assert notification_read_log.is_read

    def test_read_all(self):
        Comment.objects.create(
            content="댓글입니다.", created_by=self.user2, parent_article=self.article
        )

        notification_read = self.http_request(
            self.user, "post", "notifications/read_all"
        )
        assert notification_read.status_code == 200

        notification_read_log = NotificationReadLog.objects.filter(read_by=self.user)

        # check is_read is True
        assert (
            notification_read_log.count()
            == notification_read_log.filter(is_read=True).count()
        )


BUDDY_SETTINGS = dict(
    BUDDY_NOTIFICATION_API_BASE_URL="https://buddy.example/",
    BUDDY_NOTIFICATION_API_KEY="ara-key",
)


@override_settings(**BUDDY_SETTINGS)
@pytest.mark.usefixtures(
    "set_user_client", "set_user_client2", "set_board", "set_articles"
)
class TestBuddyPush(TestCase, RequestSetting):
    def setUp(self):
        for user, uid in ((self.user, "uid-1"), (self.user2, "uid-2")):
            user.profile.uid = uid
            user.profile.save()
        self.user3 = Utils.create_user(
            username="User3", email="user3@sparcs.org", nickname="User3"
        )

    def _payloads(self, create):
        with mock.patch(
            "apps.core.management.tasks.send_buddy_push.apply_async"
        ) as apply_async:
            with self.captureOnCommitCallbacks(execute=True):
                create()
        return [call.kwargs["kwargs"]["payload"] for call in apply_async.call_args_list]

    def test_comment_on_my_article(self):
        payloads = self._payloads(
            lambda: Comment.objects.create(
                content="댓글입니다.",
                created_by=self.user2,
                parent_article=self.article,
            )
        )

        assert len(payloads) == 1
        payload = payloads[0]
        comment = Comment.objects.get(created_by=self.user2)
        notification = Notification.objects.get(type="article_commented")
        assert payload == {
            "user_uid": "uid-1",
            "category": "ara_comment",
            "title": self.article.title,
            "subtitle_loc_key": "ARA_COMMENT",
            "subtitle_loc_args": [self.user2.profile.nickname],
            "body": "댓글입니다.",
            "data": {
                "category": "ara_comment",
                "article_id": str(self.article.id),
                "article_title": self.article.title,
                "comment_id": str(comment.id),
                "ara_notification_id": str(notification.id),
            },
            "options": {"thread_id": f"ara-post-{self.article.id}", "sound": "default"},
        }

    def test_reply_notifies_the_article_author_and_the_comment_author(self):
        parent = Comment.objects.create(
            content="댓글입니다.", created_by=self.user2, parent_article=self.article
        )

        payloads = self._payloads(
            lambda: Comment.objects.create(
                content="대댓글입니다.", created_by=self.user3, parent_comment=parent
            )
        )

        by_category = {payload["category"]: payload for payload in payloads}
        assert set(by_category) == {"ara_comment", "ara_reply"}
        assert by_category["ara_comment"]["user_uid"] == "uid-1"
        reply = by_category["ara_reply"]
        assert reply["user_uid"] == "uid-2"
        assert reply["subtitle_loc_key"] == "ARA_REPLY"
        assert reply["data"]["parent_comment_id"] == str(parent.id)

    def test_reply_to_my_own_comment_on_my_article_is_pushed_once_as_a_reply(self):
        parent = Comment.objects.create(
            content="자답입니다.", created_by=self.user, parent_article=self.article
        )

        payloads = self._payloads(
            lambda: Comment.objects.create(
                content="대댓글입니다.", created_by=self.user3, parent_comment=parent
            )
        )

        assert [payload["category"] for payload in payloads] == ["ara_reply"]
        assert payloads[0]["user_uid"] == "uid-1"

    def test_anonymous_article_sends_no_name(self):
        # The class's article is shared by every test, so this one gets its own.
        article = Article.objects.create(
            title="익명 글입니다.",
            content="익명 내용입니다.",
            content_text="익명 텍스트",
            parent_board=self.board,
            created_by=self.user,
            name_type=NameType.ANONYMOUS,
        )

        payloads = self._payloads(
            lambda: Comment.objects.create(
                content="댓글입니다.",
                created_by=self.user2,
                parent_article=article,
                name_type=NameType.ANONYMOUS,
            )
        )

        assert payloads[0]["subtitle_loc_key"] == "ARA_COMMENT_ANONYMOUS"
        assert payloads[0]["subtitle_loc_args"] == []

    def test_admin_comment_on_realname_article_uses_nickname(self):
        UserProfile.objects.filter(user=self.user2).update(
            group=UserProfile.UserGroup.COMMUNICATION_BOARD_ADMIN
        )
        for is_reply in (False, True):
            with self.subTest(is_reply=is_reply):
                article = Article.objects.create(
                    title="실명 글입니다.",
                    content="본문입니다.",
                    parent_board=self.board,
                    created_by=self.user,
                    name_type=NameType.REALNAME,
                )
                data = {"content": "관리자 답변입니다."}
                if is_reply:
                    parent = Comment.objects.create(
                        content="부모 댓글입니다.",
                        created_by=self.user,
                        parent_article=article,
                        name_type=NameType.REALNAME,
                    )
                    data["parent_comment"] = parent.id
                else:
                    data["parent_article"] = article.id

                def create_comment():
                    result = self.http_request(
                        self.user2, "post", "comments", data=data
                    )
                    assert result.status_code == 201, result.data

                payloads = self._payloads(create_comment)

                assert len(payloads) == 1
                payload = payloads[0]
                comment = Comment.objects.get(pk=payload["data"]["comment_id"])
                assert comment.name_type == NameType.REGULAR
                assert self.user2.profile.nickname != self.user2.profile.realname
                assert payload["subtitle_loc_args"] == [self.user2.profile.nickname]
                assert payload["category"] == ("ara_reply" if is_reply else ARA_COMMENT)

    def test_realname_comment_uses_realname(self):
        article = Article.objects.create(
            title="실명 글입니다.",
            content="본문입니다.",
            parent_board=self.board,
            created_by=self.user,
            name_type=NameType.REALNAME,
        )
        payloads = self._payloads(
            lambda: Comment.objects.create(
                content="실명 댓글입니다.",
                created_by=self.user2,
                parent_article=article,
                name_type=NameType.REALNAME,
            )
        )

        assert payloads[0]["subtitle_loc_args"] == [self.user2.profile.realname]

    def test_ara_push_preference_does_not_mute_buddy(self):
        UserNotificationPreference.objects.create(
            user=self.user, article_commented=False
        )

        payloads = self._payloads(
            lambda: Comment.objects.create(
                content="댓글입니다.",
                created_by=self.user2,
                parent_article=self.article,
            )
        )

        assert len(payloads) == 1

    def test_blocked_commenter_is_not_pushed(self):
        Block.objects.create(blocked_by=self.user, user=self.user2)

        payloads = self._payloads(
            lambda: Comment.objects.create(
                content="댓글입니다.",
                created_by=self.user2,
                parent_article=self.article,
            )
        )

        assert payloads == []

    def test_users_without_an_sso_uid_are_skipped(self):
        self.user.profile.uid = None
        self.user.profile.save()

        payloads = self._payloads(
            lambda: Comment.objects.create(
                content="댓글입니다.",
                created_by=self.user2,
                parent_article=self.article,
            )
        )

        assert payloads == []

    @override_settings(BUDDY_NOTIFICATION_API_KEY="")
    def test_nothing_is_sent_without_settings(self):
        payloads = self._payloads(
            lambda: Comment.objects.create(
                content="댓글입니다.",
                created_by=self.user2,
                parent_article=self.article,
            )
        )

        assert payloads == []


@override_settings(**BUDDY_SETTINGS)
def test_send_sync_posts_to_buddy_with_the_api_key():
    from apps.core.buddy_push import send_sync

    with mock.patch("requests.post") as post:
        post.return_value.status_code = 404
        send_sync({"user_uid": "uid-1", "category": "ara_comment"})

    post.assert_called_once()
    assert (
        post.call_args.args[0] == "https://buddy.example/v1/notification/external/send"
    )
    assert post.call_args.kwargs["headers"] == {"X-NOTIFICATION-API-KEY": "ara-key"}
    assert post.call_args.kwargs["json"]["category"] == "ara_comment"


def test_long_article_titles_are_shortened_for_the_push():
    from apps.core.buddy_push import _push_title

    assert _push_title("  Shuttle\n times? ") == "Shuttle times?"
    assert _push_title("가" * 60) == "가" * 49 + "…"


@pytest.mark.parametrize(
    ("content", "expected"),
    [
        ("<p>안녕 <strong>친구</strong>!</p><p>다음<br>줄</p>", "안녕 친구! 다음 줄"),
        ("A &amp; B &lt; 3 &#128512;", "A & B < 3 😀"),
        ("코<strong>드</strong>", "코드"),
        ("&lt;b&gt;글자&lt;/b&gt;", "<b>글자</b>"),
        ("<p>" + "&amp;" * (BODY_MAX_LENGTH + 1) + "</p>", "&" * BODY_MAX_LENGTH),
        ("", ""),
    ],
)
def test_buddy_payload_body_is_plain_text(content, expected):
    payload = build_payload(
        category=ARA_COMMENT,
        recipient_uid="uid-1",
        notification=SimpleNamespace(id=1),
        article=SimpleNamespace(id=2, title="글 제목"),
        comment=SimpleNamespace(id=3, content=content, parent_comment_id=None),
        display_name="작성자",
    )

    assert payload["body"] == expected
