"""Regression coverage for canonical, dated evidence supplied to the selector."""
import json
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from app.crawler.ai_digest import generate_daily_digest
from app.models import FoodTrend


def test_digest_evidence_is_canonical_fresh_and_explicitly_dated(db):
    now = datetime(2026, 10, 26, 23, tzinfo=timezone.utc)
    db.add_all([
        FoodTrend(food_name="重庆火锅", canonical_name="火锅", source="toutiao",
                  heat_score=90, observed_at=now),
        FoodTrend(food_name="川式火锅", canonical_name="火锅", source="dailyhot",
                  heat_score=80, observed_at=now),
        FoodTrend(food_name="旧炸鸡", source="toutiao", heat_score=100,
                  observed_at=now - timedelta(days=60), trend_context="夏天"),
        FoodTrend(food_name="样例", source="manual", heat_score=100, observed_at=now),
    ])
    db.commit()
    with (
        patch("app.crawler.ai_digest.ANTHROPIC_API_KEY", "test-key"),
        patch("app.crawler.ai_digest.utc_now", return_value=now),
        patch("app.services.llm.complete_text", return_value='{"food_names":["火锅"]}') as model,
    ):
        result = generate_daily_digest(db)
    evidence = json.loads(model.call_args.args[1])
    assert evidence["as_of"] == "2026-10-27T07:00:00+08:00"
    assert evidence["timezone"] == "Asia/Shanghai"
    assert evidence["historical_comparison"] is None
    assert evidence["window_hours"] == 48
    assert [food["name"] for food in evidence["foods"]] == ["火锅"]
    assert evidence["foods"][0]["observed_at"] == "2026-10-26T23:00:00+00:00"
    assert "旧炸鸡" not in result.summary and "样例" not in result.summary
    assert json.loads(result.top_foods) == ["火锅"]
