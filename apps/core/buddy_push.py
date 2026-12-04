"""Buddy 앱 푸시.

Buddy 앱은 Ara 에 FCM 토큰을 등록하지 않는다. 대신 Ara 가 Buddy backend 의
`/v1/notification/external/send` 를 부르면, Buddy 가 그 사용자의 기기로 보내고
Buddy 앱의 알림 목록에도 남긴다. 사용자는 SSO uid (`UserProfile.uid`) 로 맞춘다.

- 알림을 켜고 끄는 것은 Buddy 앱의 기기별 설정만 따른다. Ara 의
  `UserNotificationPreference` 는 Ara 앱/웹 푸시에만 쓰인다.
- 알림 목록에 남겨야 하므로 Buddy 의 `/external/recipients` 로 거르지 않는다.
  Buddy 를 쓰지 않는 사용자는 Buddy 가 404 로 답하고, 그것은 정상이다.
- 제목은 글 제목, 부제목은 누가 댓글을 달았는지 (앱이 사용자 언어로 만들도록
  loc key 로 보낸다), 본문은 댓글이다. Android 알림에는 부제목이 없어, Buddy 가
  본문을 "이름: 댓글" 로 보낸다 (익명이면 댓글만).

Buddy payload data 컨벤션 (Buddy 앱과 약속):
- `category`: "ara_comment" | "ara_reply"
- `article_id`: 글 id
- `article_title`: 글 제목 (앱의 알림 목록에서 알림의 제목으로 쓴다)
- `comment_id`: 새로 달린 댓글 id
- `parent_comment_id`: ara_reply 일 때 내 댓글 id
- `ara_notification_id`: Ara Notification.id
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Optional

from bs4 import BeautifulSoup
from django.conf import settings
from django.db import transaction

if TYPE_CHECKING:
    from apps.core.models import Article, Comment
    from apps.core.models.notification import Notification

log = logging.getLogger(__name__)

ARA_COMMENT = "ara_comment"
ARA_REPLY = "ara_reply"

# 부제목 loc key ("%@ 님의 댓글"). 익명 댓글은 이름 대신 앱이 "익명" 을 그 언어로 쓴다.
_SUBTITLE_LOC_KEYS = {
    (ARA_COMMENT, False): "ARA_COMMENT",
    (ARA_COMMENT, True): "ARA_COMMENT_ANONYMOUS",
    (ARA_REPLY, False): "ARA_REPLY",
    (ARA_REPLY, True): "ARA_REPLY_ANONYMOUS",
}

BODY_MAX_LENGTH = 200
TITLE_MAX_LENGTH = 100
# 알림 제목은 잠금 화면에서 한 줄에 들어가도록 짧게 자른다.
PUSH_TITLE_MAX_LENGTH = 50
REQUEST_TIMEOUT_SECONDS = 5


def is_enabled() -> bool:
    return bool(
        getattr(settings, "BUDDY_NOTIFICATION_API_BASE_URL", "")
        and getattr(settings, "BUDDY_NOTIFICATION_API_KEY", "")
    )


def build_payload(
    category: str,
    recipient_uid: str,
    notification: "Notification",
    article: "Article",
    comment: "Comment",
    display_name: Optional[str],
) -> dict:
    """display_name 이 None 이면 익명."""
    is_anonymous = display_name is None
    data = {
        "category": category,
        "article_id": str(article.id),
        "article_title": (article.title or "")[:TITLE_MAX_LENGTH],
        "comment_id": str(comment.id),
        "ara_notification_id": str(notification.id),
    }
    if category == ARA_REPLY and comment.parent_comment_id:
        data["parent_comment_id"] = str(comment.parent_comment_id)
    return {
        "user_uid": recipient_uid,
        "category": category,
        "title": _push_title(article.title),
        "subtitle_loc_key": _SUBTITLE_LOC_KEYS[(category, is_anonymous)],
        "subtitle_loc_args": [] if is_anonymous else [display_name],
        "body": _push_body(comment.content),
        "data": data,
        "options": {
            # 같은 글의 알림은 기기에서 한 묶음으로
            "thread_id": f"ara-post-{article.id}",
            "sound": "default",
        },
    }


def _push_title(title: Optional[str]) -> str:
    title = " ".join((title or "").split())
    if len(title) <= PUSH_TITLE_MAX_LENGTH:
        return title
    return title[: PUSH_TITLE_MAX_LENGTH - 1] + "…"


def _push_body(content: Optional[str]) -> str:
    document = BeautifulSoup(content or "", "html5lib")
    # 문단/줄바꿈 경계만 띄워 인라인 서식 사이의 글자는 그대로 이어 붙인다.
    for boundary in document.find_all(
        "br p div li blockquote pre h1 h2 h3 h4 h5 h6 tr td th".split()
    ):
        boundary.insert_after("\n")
    # 파서가 HTML 엔티티도 해석하므로 평문으로 변환한 다음 길이를 제한한다.
    return " ".join(document.get_text().split())[:BODY_MAX_LENGTH]


def enqueue_buddy_push(
    category: str,
    recipient,
    notification: "Notification",
    article: "Article",
    comment: "Comment",
    display_name: Optional[str],
) -> None:
    """댓글이 커밋된 뒤에 Buddy 로 보낸다. SSO uid 가 없는 사용자는 Buddy 를 쓸 수 없으니 건너뛴다."""
    if not is_enabled():
        return
    profile = getattr(recipient, "profile", None)
    uid = getattr(profile, "uid", None)
    if not uid:
        return

    payload = build_payload(
        category=category,
        recipient_uid=uid,
        notification=notification,
        article=article,
        comment=comment,
        display_name=display_name,
    )

    from apps.core.management.tasks import send_buddy_push

    transaction.on_commit(
        lambda: send_buddy_push.apply_async(kwargs=dict(payload=payload)),
        # broker 오류가 이미 커밋된 요청을 500 으로 만들지 않게
        robust=True,
    )


def send_sync(payload: dict) -> None:
    """celery task 가 부르는 실제 전송. 실패는 기록만 하고 넘긴다."""
    import requests

    url = (
        settings.BUDDY_NOTIFICATION_API_BASE_URL.rstrip("/")
        + "/v1/notification/external/send"
    )
    response = requests.post(
        url,
        json=payload,
        headers={"X-NOTIFICATION-API-KEY": settings.BUDDY_NOTIFICATION_API_KEY},
        timeout=REQUEST_TIMEOUT_SECONDS,
    )
    # 404: Buddy 에 없는 사용자이거나 등록된 기기가 없다. 알림 목록에는 남는다.
    if response.status_code not in (200, 404):
        log.warning(
            "Buddy push failed (status=%s, category=%s)",
            response.status_code,
            payload.get("category"),
        )
