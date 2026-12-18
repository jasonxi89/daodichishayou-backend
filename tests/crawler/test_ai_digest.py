import json
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest
from sqlalchemy import select

from app.crawler.ai_digest import generate_daily_digest
from app.models import FoodDigest, FoodTrend
from app.services.llm import LLMError
from app.services.trending import as_utc

NOW = datetime(2026, 12, 17, 23, 0, tzinfo=timezone.utc)
MIDNIGHT = datetime(2026, 12, 18, 16, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def clock(monkeypatch):
    monkeypatch.setattr("app.crawler.ai_digest.utc_now", lambda: NOW)


@pytest.fixture
def select_foods(monkeypatch):
    monkeypatch.setattr("app.crawler.ai_digest.ANTHROPIC_API_KEY", "test-key")
    with patch("app.services.llm.complete_text", return_value='{"food_names":["奶茶"]}') as model:
        yield model


@pytest.fixture
def ranked(db):
    for score, name in enumerate(["火锅", "奶茶", "米线", "小面", "炸鸡", "馄饨"], start=0):
        age = timedelta(hours=47, minutes=55) if name == "馄饨" else timedelta(hours=2)
        db.add(FoodTrend(
            food_name=name, heat_score=95 - score, source="toutiao", observed_at=NOW - age
        ))
    db.commit()
    return db


def test_digest_skips_empty_data(db, select_foods):
    assert generate_daily_digest(db) is None
    select_foods.assert_not_called()


def test_without_credentials_uses_real_data(ranked):
    with patch("app.services.llm.complete_text") as model:
        digest = generate_daily_digest(ranked)
    model.assert_not_called()
    assert "火锅（95）" in digest.summary
    assert "12月18日07:00" in digest.summary
    assert "近 48 小时" in digest.summary
    assert "火锅" in digest.recommendation


def test_selection_is_separate_from_ranking_and_upserts_same_day(ranked, select_foods):
    old = FoodDigest(
        digest_date=datetime(2026, 12, 18), summary="旧快报", top_foods='["旧榜"]',
    )
    ranked.add(old)
    ranked.commit()
    select_foods.return_value = '```json\n{"food_names":["奶茶","小面"]}\n```'
    result = generate_daily_digest(ranked)
    assert result.id == old.id
    assert len(ranked.scalars(select(FoodDigest)).all()) == 1
    assert "旧快报" not in result.summary
    assert json.loads(result.top_foods) == ["火锅", "奶茶", "米线", "小面", "炸鸡"]
    assert result.recommendation == "这顿可以试试奶茶、小面。"
    assert as_utc(result.valid_until) == MIDNIGHT
    assert select_foods.call_args.kwargs["single_attempt_timeout"] == 60


@pytest.mark.parametrize("reply", [
    None,
    "not json",
    '{"food_names":[]}',
    '{"food_names":["虚构饭"]}',
    '{"food_names":["奶茶","奶茶"]}',
    '{"food_names":[1]}',
    '{"food_names":["奶茶"],"summary":"正在上升"}',
    '{"food_names":["火锅","米线","小面","炸鸡"]}',
])
def test_rejects_invalid_selections_and_handles_unavailable_model(ranked, select_foods, reply):
    if reply is None:
        select_foods.side_effect = LLMError("offline")
    else:
        select_foods.return_value = reply
    digest = generate_daily_digest(ranked)
    assert "正在上升" not in digest.summary
    assert "虚构饭" not in digest.summary
    assert digest.recommendation == "这顿可以试试火锅。"


@pytest.mark.parametrize("delay", [0, 360])
@pytest.mark.parametrize("pick", ["奶茶", "馄饨"])
def test_only_shown_foods_limit_expiry(ranked, select_foods, monkeypatch, delay, pick):
    current = [NOW]
    monkeypatch.setattr("app.crawler.ai_digest.utc_now", lambda: current[0])

    def choose(*args, **kwargs):
        current[0] += timedelta(seconds=delay)
        return json.dumps({"food_names": [pick]})

    select_foods.side_effect = choose
    result = generate_daily_digest(ranked)
    if pick == "馄饨" and not delay:
        assert as_utc(result.valid_until) == NOW + timedelta(minutes=5)
        assert "馄饨" in result.recommendation
    else:
        assert as_utc(result.valid_until) == MIDNIGHT
        assert "馄饨" not in result.summary
        assert ("火锅" if pick == "馄饨" else "奶茶") in result.recommendation


@pytest.mark.parametrize("edge", ["observation", "midnight"])
def test_cannot_publish_after_expiry(db, edge):
    now = NOW if edge == "observation" else datetime(2026, 12, 18, 15, 59, 59, tzinfo=timezone.utc)
    observed = now - timedelta(hours=47, minutes=59) if edge == "observation" else now
    db.add(FoodTrend(food_name="火锅", source="toutiao", heat_score=95, observed_at=observed))
    db.commit()
    with patch("app.crawler.ai_digest.utc_now", side_effect=[now, now + timedelta(minutes=1)]):
        assert generate_daily_digest(db) is None
    assert db.scalars(select(FoodDigest)).all() == []


def test_no_model_call_when_less_than_one_second_is_left(db, select_foods):
    cutoff = NOW - timedelta(hours=48) + timedelta(milliseconds=500)
    db.add(FoodTrend(food_name="米线", source="toutiao", observed_at=cutoff))
    db.commit()
    result = generate_daily_digest(db)
    select_foods.assert_not_called()
    assert as_utc(result.valid_until) == NOW + timedelta(milliseconds=500)
