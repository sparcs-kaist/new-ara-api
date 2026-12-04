import logging
import time
from collections import defaultdict

from apps.core.management.scripts.reminder_email_for_reply import send_email
from apps.core.models import BestArticle
from apps.kaist.portal.worker import Worker as PortalCrawlWorker
from apps.core.management.scripts.meal_crawler import crawl_daily_meal
from apps.core.management.scripts.meal_instagram import crawl_instagram_menu_photos

from ara import celery_app, redis
from datetime import datetime, timedelta

log = logging.getLogger(__name__)



@celery_app.task
def crawl_portal():
    PortalCrawlWorker.fetch_and_save_from_the_latest(batch_size=32)

def _get_redis_key(type_):
    return f"articles:{type_}"


def _get_best(days, period):
    BestArticle.objects.filter(latest=True, period=period).update(latest=False)

    type_ = "vote"
    to_ts = time.time()
    from_ts = to_ts - 24 * 60 * 60 * days

    vote_objs = redis.get_objs_by_values(_get_redis_key(type_), f"({from_ts}", to_ts)

    article_votes = defaultdict(int)
    for obj in vote_objs:
        article_id, vote, _, _ = obj.split(":")
        article_votes[article_id] += int(vote)

    type_ = "hit"
    hit_objs = redis.get_objs_by_values(_get_redis_key(type_), f"({from_ts}", to_ts)

    article_hits = defaultdict(int)
    for obj in hit_objs:
        article_id, hit, _, _ = obj.split(":")
        article_hits[article_id] += int(hit)

    hit_sorted = sorted(
        article_votes.items(), key=lambda x: article_hits[x[0]], reverse=True
    )
    articles = []
    keys = []

    length = len(article_votes)
    for key, _ in sorted(hit_sorted, key=lambda x: x[1], reverse=True)[:5]:
        articles.append(BestArticle(period=period, article_id=key, latest=True))
        keys.append(key)

    if length < 5:
        for key, _ in sorted(article_hits.items(), key=lambda x: x[1], reverse=True):
            if key not in keys:
                articles.append(BestArticle(period=period, article_id=key, latest=True))
                keys.append(key)

            if len(articles) >= 5:
                break

    return BestArticle.objects.bulk_create(articles)

# Deprecated: beat schedule 제거됨. portal 부담 때문에 비활성화 (재설계 전까지 사용 금지).
@celery_app.task
def sync_portal_view_counts():
    PortalCrawlWorker.sync_portal_view_count()

@celery_app.task
def save_daily_best():
    return _get_best(1, BestArticle.PERIOD_CHOICES_DAILY)


@celery_app.task
def save_weekly_best():
    return _get_best(7, BestArticle.PERIOD_CHOICES_WEEKLY)


@celery_app.task
def send_email_for_reply_reminder():
    send_email()

@celery_app.task
def send_push_to_user(user_id: int, title: str, body: str, data: dict | None = None):
    # push 실패는 비치명적 — 예외를 swallow 해서 retry 폭탄을 막는다.
    try:
        from apps.core.push import send_to_user_sync
        send_to_user_sync(user_id=user_id, title=title, body=body, data=data)
    except Exception:
        log.exception("send_push_to_user failed (user_id=%s)", user_id)


@celery_app.task
def send_push_to_users(user_ids: list, title: str, body: str, data: dict | None = None):
    try:
        from apps.core.push import send_to_users_sync
        send_to_users_sync(user_ids=user_ids, title=title, body=body, data=data)
    except Exception:
        log.exception("send_push_to_users failed (n=%d)", len(user_ids or []))


@celery_app.task
def send_buddy_push(payload: dict):
    # send_push_to_user 와 같이 실패를 swallow 해서 retry 폭탄을 막는다.
    try:
        from apps.core.buddy_push import send_sync
        send_sync(payload)
    except Exception:
        log.exception("send_buddy_push failed (category=%s)", (payload or {}).get("category"))


@celery_app.task
def sweep_delivery_deadlines():
    from apps.delivery.models import DeliveryParty
    DeliveryParty.sweep_deadlines()


MEAL_CRAWL_DAYS = 3


@celery_app.task
def crawl_meal():
    # 현재 날짜를 가져오기
    current_date = datetime.now()

    # 이전 날짜는 학식이 변경된 경우를 아직 처리하지 못 해서 보류
    dates = [(current_date + timedelta(days=i)).strftime("%Y-%m-%d") for i in range(0, MEAL_CRAWL_DAYS)]
    for date in dates:
        #식단 크롤링
        crawl_daily_meal(date)
        time.sleep(2)


@celery_app.task
def crawl_meal_photos():
    crawl_instagram_menu_photos()


@celery_app.task
def backfill_user_courses(user_id: int):
    from django.contrib.auth import get_user_model
    from apps.otl.sync import backfill_past_terms

    user = get_user_model().objects.filter(pk=user_id).select_related("profile").first()
    if user is not None:
        backfill_past_terms(user)
