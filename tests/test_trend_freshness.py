from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest
from sqlalchemy import null, select, update

from app.crawler.ai_extractor import ExtractedFoodItem
from app.crawler.base import FoodTrendItem
from app.crawler.scheduler import _promote_candidates, _save_daily_snapshot, _save_extracted_items, _save_items
from app.models import AIDiscoveredFood, FoodDigest, FoodTrend, FoodTrendSnapshot
from app.services.trending import as_utc, business_day_start, get_trending_page

NOW = datetime(2026, 10, 26, 23, 0, tzinfo=timezone.utc)


def trend(db, name, hours=0, **kwargs):
    row = FoodTrend(food_name=name, source=kwargs.pop("source", "toutiao"),
                    observed_at=NOW - timedelta(hours=hours), **kwargs)
    db.add(row)
    db.commit()
    return row


@pytest.mark.parametrize("aggregate", [False, True])
def test_freshness_is_applied_before_pagination_and_count(db, aggregate):
    trend(db, "旧炸鸡", 60 * 24, heat_score=100)
    trend(db, "截止边界", 48, heat_score=100)
    trend(db, "未来时间", -1, heat_score=100)
    trend(db, "演示种子", source="manual", heat_score=100)
    unknown = trend(db, "无观测时间", heat_score=100)
    db.execute(update(FoodTrend).where(FoodTrend.id == unknown.id).values(observed_at=null()))
    db.commit()
    trend(db, "新火锅", 1, heat_score=90)
    trend(db, "新奶茶", 47.999, heat_score=80)
    page = get_trending_page(db, limit=1, offset=1, aggregate=aggregate, now=NOW)
    assert page.total == 2
    assert [item.food_name for item in page.items] == ["新奶茶"]
    assert get_trending_page(db, offset=2, aggregate=aggregate, now=NOW).items == []
    # Nothing is deleted to implement expiry.
    assert len(db.scalars(select(FoodTrend)).all()) == 7


def test_stale_alias_metadata_and_scores_cannot_leak_into_fresh_group(db):
    trend(db, "陈年火锅", 72, heat_score=100, post_count=99999, canonical_name="火锅",
          trend_type="seasonal", trend_context="夏天", image_url="https://old.invalid/image")
    trend(db, "川式火锅", 1, source="dailyhot", heat_score=60, post_count=7, canonical_name="火锅")
    item = get_trending_page(db, now=NOW).items[0]
    assert item.heat_score == 60
    assert item.post_count == 7
    assert item.aliases == ["川式火锅"]
    assert item.sources == ["dailyhot"]
    assert item.trend_type is None and item.trend_context is None and item.image_url is None


def test_equal_scores_use_latest_observation_for_display(db):
    trend(db, "较早火锅", 2, heat_score=90, canonical_name="火锅")
    trend(db, "刚采集火锅", 1, source="dailyhot", heat_score=90, canonical_name="火锅")
    item = get_trending_page(db, now=NOW).items[0]
    assert item.food_name == "刚采集火锅"
    assert as_utc(item.updated_at) == NOW - timedelta(hours=1)


def test_metadata_changes_do_not_renew_expired_observation(db):
    old = trend(db, "旧别名", 80, heat_score=100)
    db.execute(FoodTrend.__table__.update().where(FoodTrend.id == old.id).values(
        canonical_name="新规范名", updated_at=NOW,
    ))
    db.commit()
    assert get_trending_page(db, now=NOW).items == []
    db.refresh(old)
    assert as_utc(old.observed_at) == NOW - timedelta(hours=80)


def test_alias_endpoint_preserves_unknown_and_expired_observations(owner_client, db):
    """Exercise the real write path, not a test-side assignment of canonical_name."""
    old_time = NOW - timedelta(days=60)
    unknown = trend(db, "未知川式火锅", 60 * 24, heat_score=100, post_count=90000)
    expired = trend(db, "陈年重庆火锅", 60 * 24, heat_score=100, post_count=80000)
    fresh = trend(db, "新鲜火锅", 1, source="dailyhot", heat_score=60, post_count=7, canonical_name="火锅")
    db.execute(update(FoodTrend).where(FoodTrend.id == unknown.id).values(observed_at=null(), updated_at=old_time))
    db.execute(update(FoodTrend).where(FoodTrend.id == expired.id).values(updated_at=old_time))
    db.commit()

    reply = '{"groups":[{"canonical":"火锅","aliases":["未知川式火锅","陈年重庆火锅"]}]}'
    with (
        patch("app.routers.admin.ANTHROPIC_API_KEY", "test-key"),
        patch("app.services.llm.complete_text", return_value=reply),
        patch("app.services.trending.utc_now", return_value=NOW),
    ):
        before = owner_client.get("/api/trending?limit=1").json()
        response = owner_client.post("/api/admin/merge-aliases")
        assert response.status_code == 200
        assert response.json()["aliases_created"] == 2
        assert owner_client.get("/api/trending?limit=1").json() == before
        assert owner_client.get("/api/trending?offset=1").json() == {"total": 1, "items": []}
        raw = owner_client.get("/api/trending?aggregate=false").json()

    assert before["total"] == raw["total"] == 1
    assert raw["items"][0]["id"] == fresh.id
    item = before["items"][0]
    assert item["heat_score"] == 60 and item["post_count"] == 7
    assert item["aliases"] == ["新鲜火锅"] and item["sources"] == ["dailyhot"]
    db.refresh(unknown)
    db.refresh(expired)
    assert unknown.canonical_name == expired.canonical_name == "火锅"
    assert unknown.observed_at is None
    assert as_utc(expired.observed_at) == old_time
    assert as_utc(unknown.updated_at) > old_time
    assert as_utc(expired.updated_at) > old_time


def test_real_observation_renews_row_and_clears_old_annotation(db):
    row = trend(db, "火锅", 80, heat_score=100, trend_context="夏天", trend_type="seasonal")
    with patch("app.crawler.scheduler.utc_now", return_value=NOW):
        _save_items(db, "toutiao", [FoodTrendItem("火锅", heat_score=70)])
    db.refresh(row)
    assert as_utc(row.observed_at) == NOW
    assert row.trend_context is None and row.trend_type is None
    assert get_trending_page(db, now=NOW).items[0].heat_score == 70


def test_fresh_ai_extraction_does_not_reuse_old_event_context(db):
    row = trend(db, "火锅", 80, source="ai_extract", trend_context="旧新闻", trend_type="event")
    with patch("app.crawler.scheduler.utc_now", return_value=NOW):
        _save_extracted_items(db, [ExtractedFoodItem(name="火锅")])
    db.refresh(row)
    assert row.trend_context is None and row.trend_type is None
    assert as_utc(row.observed_at) == NOW


def test_snapshots_require_real_observation_in_china_business_day(db):
    # At 23:00 UTC, China is already on Oct 27; day began at 16:00 UTC.
    trend(db, "昨天采集", 8, heat_score=99)
    trend(db, "今天采集", 6, heat_score=70)
    trend(db, "今日种子", 1, source="manual", heat_score=100)
    with patch("app.crawler.scheduler.utc_now", return_value=NOW):
        _save_daily_snapshot(db)
        _save_daily_snapshot(db)
    rows = db.scalars(select(FoodTrendSnapshot)).all()
    assert len(rows) == 1
    assert rows[0].food_name == "今天采集"
    assert rows[0].snapshot_date == datetime(2026, 10, 27)
    assert as_utc(rows[0].observed_at) == NOW - timedelta(hours=6)


def test_candidate_promotion_cannot_refresh_old_or_manual_evidence(db):
    trend(db, "陈旧证据", 80, heat_score=100)
    trend(db, "人工种子", source="manual", heat_score=100)
    trend(db, "有效证据", 47, heat_score=80)
    db.add_all([AIDiscoveredFood(food_name=name, baidu_observed_at=NOW - timedelta(hours=47)) for name in ["陈旧证据", "人工种子", "有效证据"]])
    db.commit()
    with patch("app.crawler.scheduler.utc_now", return_value=NOW):
        _promote_candidates(db)
    rows = db.scalars(select(FoodTrend).where(FoodTrend.source == "baidu_suggest")).all()
    assert len(rows) == 1
    assert rows[0].food_name == "有效证据"
    assert rows[0].heat_score == 64
    assert as_utc(rows[0].observed_at) == NOW - timedelta(hours=47)
    assert get_trending_page(db, source="baidu_suggest", now=NOW + timedelta(hours=1)).items == []


@pytest.mark.parametrize("kind", ["expired", "legacy", "yesterday"])
def test_default_digest_never_presents_stale_or_legacy_report_as_today(client, db, kind):
    day = business_day_start(NOW)
    digest = FoodDigest(digest_date=day if kind != "yesterday" else day - timedelta(days=1),
                        summary="不应展示", top_foods='["火锅"]',
                        valid_until=None if kind == "legacy" else NOW + timedelta(hours=-1 if kind == "expired" else 1))
    db.add(digest)
    db.commit()
    with patch("app.routers.trending.utc_now", return_value=NOW):
        assert client.get("/api/trending/digest").json() is None
    # Explicit historical lookup remains available, without a claim of freshness.
    assert client.get(f"/api/trending/digest?date={digest.digest_date.date()}").json()["summary"] == "不应展示"


def test_digest_date_follows_china_midnight_not_server_timezone(client, db):
    db.add(FoodDigest(digest_date=datetime(2026, 10, 27), summary="新一天", top_foods='["火锅"]',
                      valid_until=NOW + timedelta(hours=2)))
    db.commit()
    with patch("app.routers.trending.utc_now", return_value=NOW):
        assert client.get("/api/trending/digest").json()["summary"] == "新一天"
