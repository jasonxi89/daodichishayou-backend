import json
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest
from sqlalchemy import create_engine
from sqlalchemy.exc import IntegrityError


CACHED_RESPONSE = {
    "dishes": [
        {
            "name": "番茄炒蛋",
            "summary": "家常快手菜",
            "ingredients": ["番茄 2个", "鸡蛋 3个"],
            "steps": ["番茄切块", "鸡蛋炒熟"],
            "difficulty": "简单",
            "cook_time": "约10分钟",
            "extra_ingredients": None,
        }
    ],
    "input_ingredients": ["番茄", "鸡蛋"],
}


def _insert_cache(db, *, expires_at: datetime, count: int = 1):
    from app.models import RecommendCache
    from app.routers.recommend import make_cache_key

    row = RecommendCache(
        cache_key=make_cache_key(["番茄", "鸡蛋"], count),
        payload=json.dumps(CACHED_RESPONSE, ensure_ascii=False),
        model="cached-model",
        expires_at=expires_at,
    )
    db.add(row)
    db.commit()
    return row


LLM_REPLY = json.dumps(CACHED_RESPONSE, ensure_ascii=False)


def test_atomic_cache_upsert_survives_concurrent_writers(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from app.database import Base
    from app.models import RecommendCache
    from app.schemas import IngredientRecommendResponse
    from app.services.recommend_cache import (
        make_cache_key,
        store_recommendation_on_bind,
    )

    engine = create_engine(f"sqlite:///{tmp_path / 'cache.db'}")
    Base.metadata.create_all(engine)
    barrier = Barrier(2)

    def write(name: str):
        response = IngredientRecommendResponse(
            dishes=[
                {
                    "name": name,
                    "summary": "并发写",
                    "ingredients": ["番茄"],
                    "steps": ["完成"],
                }
            ],
            input_ingredients=["番茄"],
        )
        barrier.wait()
        store_recommendation_on_bind(
            engine,
            make_cache_key(["番茄"], 1),
            response,
            "test-model",
            datetime.now(timezone.utc),
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(write, ["方案A", "方案B"]))

    from sqlalchemy.orm import Session
    with Session(engine) as session:
        rows = session.query(RecommendCache).all()
        assert len(rows) == 1
        assert json.loads(rows[0].payload)["dishes"][0]["name"] in {
            "方案A",
            "方案B",
        }
    engine.dispose()


def test_recommend_cache_model_enforces_unique_key(db):
    from app.models import RecommendCache

    expires_at = datetime.now(timezone.utc) + timedelta(days=7)
    db.add(
        RecommendCache(
            cache_key="番茄#c1",
            payload="{}",
            model="model-a",
            expires_at=expires_at,
        )
    )
    db.commit()

    db.add(
        RecommendCache(
            cache_key="番茄#c1",
            payload="{}",
            model="model-b",
            expires_at=expires_at,
        )
    )
    with pytest.raises(IntegrityError):
        db.commit()
    db.rollback()


def test_make_cache_key_normalizes_ingredients_and_includes_count():
    from app.routers.recommend import make_cache_key

    assert make_cache_key(["番茄", "鸡蛋"], 3) == make_cache_key(
        ["鸡蛋", " 番茄 "], 3
    )
    assert make_cache_key(["番 茄"], 3) != make_cache_key(["番茄"], 3)
    assert make_cache_key(["番茄", "鸡蛋"], 3) != make_cache_key(
        ["番茄", "鸡蛋"], 5
    )
    assert make_cache_key([" TOMATO ", "Egg"], 3).startswith("recommend:v2:")


def test_recommend_cache_hit_skips_local_and_llm(client, db, monkeypatch):
    monkeypatch.setattr("app.routers.recommend.ANTHROPIC_API_KEY", "test-key")
    _insert_cache(
        db,
        count=1,
        expires_at=datetime.now(timezone.utc) + timedelta(days=1),
    )

    with (
        patch("app.routers.recommend._search_local_recipes") as local_search,
        patch("app.services.llm.complete_text") as mock_complete,
    ):
        response = client.post(
            "/api/recommend",
            json={"ingredients": ["鸡蛋", " 番茄 "], "count": 1},
        )

    assert response.status_code == 200
    assert response.json()["dishes"] == CACHED_RESPONSE["dishes"]
    assert response.json()["input_ingredients"] == ["鸡蛋", "番茄"]
    local_search.assert_not_called()
    mock_complete.assert_not_called()


def test_recommend_expired_cache_is_refreshed(client, db, monkeypatch):
    from app.models import RecommendCache
    from app.routers.recommend import make_cache_key

    monkeypatch.setattr("app.routers.recommend.ANTHROPIC_API_KEY", "test-key")
    expired = _insert_cache(
        db,
        count=1,
        expires_at=datetime.now(timezone.utc) - timedelta(seconds=1),
    )
    old_expiry = expired.expires_at

    with patch("app.services.llm.complete_text") as mock_complete:
        mock_complete.return_value = LLM_REPLY
        response = client.post(
            "/api/recommend",
            json={"ingredients": ["番茄", "鸡蛋"], "count": 1},
        )

    assert response.status_code == 200
    mock_complete.assert_called_once()
    refreshed = (
        db.query(RecommendCache)
        .filter(
            RecommendCache.cache_key
            == make_cache_key(["番茄", "鸡蛋"], 1)
        )
        .one()
    )
    assert refreshed.id == expired.id
    assert refreshed.expires_at > old_expiry
    assert json.loads(refreshed.payload) == CACHED_RESPONSE


def test_recommend_cache_miss_stores_full_response(client, db, monkeypatch):
    from app.models import RecommendCache
    from app.routers.recommend import make_cache_key

    monkeypatch.setattr("app.routers.recommend.ANTHROPIC_API_KEY", "test-key")
    with patch("app.services.llm.complete_text") as mock_complete:
        mock_complete.return_value = LLM_REPLY
        response = client.post(
            "/api/recommend",
            json={"ingredients": ["番茄", "鸡蛋"], "count": 1},
        )

    assert response.status_code == 200
    cached = (
        db.query(RecommendCache)
        .filter(
            RecommendCache.cache_key
            == make_cache_key(["番茄", "鸡蛋"], 1)
        )
        .one()
    )
    assert cached.model
    assert cached.expires_at > datetime.now(timezone.utc).replace(tzinfo=None)
    assert json.loads(cached.payload) == response.json()


@pytest.mark.parametrize(
    "request_overrides",
    [
        {"preferences": "清淡"},
        {"exclude_dishes": ["番茄炒蛋"]},
        {"allow_extra": True},
    ],
)
def test_recommend_cache_is_bypassed_for_custom_requests(
    client, db, monkeypatch, request_overrides
):
    monkeypatch.setattr("app.routers.recommend.ANTHROPIC_API_KEY", "test-key")
    _insert_cache(
        db,
        count=1,
        expires_at=datetime.now(timezone.utc) + timedelta(days=1),
    )

    with patch("app.services.llm.complete_text") as mock_complete:
        mock_complete.return_value = LLM_REPLY
        response = client.post(
            "/api/recommend",
            json={
                "ingredients": ["番茄", "鸡蛋"],
                "count": 1,
                **request_overrides,
            },
        )

    assert response.status_code == 200
    mock_complete.assert_called_once()


def test_trimmed_ai_answer_is_not_cached(client, db, monkeypatch):
    from app.models import RecommendCache
    from app.schemas import RecommendedDish
    from app.services import llm
    from tests.test_publication_regressions import DOC, publish

    publish(db)
    monkeypatch.setattr("app.routers.recommend.ANTHROPIC_API_KEY", "mock")
    answer = [
        RecommendedDish(name=DOC.name, summary="同名", ingredients=["山药"], steps=["蒸熟"]),
        RecommendedDish(name="蒸山药", summary="适用", ingredients=["山药"], steps=["蒸熟"]),
    ]
    with patch.object(llm, "run_realtime", return_value=answer):
        body = client.post("/api/recommend", json={"ingredients": ["山药"]}).json()

    assert [dish["name"] for dish in body["dishes"]] == ["蒸山药"]
    assert db.query(RecommendCache).count() == 0


def test_untrimmed_ai_answer_is_still_cached(client, db, monkeypatch):
    from app.models import RecommendCache
    from app.schemas import RecommendedDish
    from app.services import llm

    monkeypatch.setattr("app.routers.recommend.ANTHROPIC_API_KEY", "mock")
    answer = [RecommendedDish(name="蒸山药", summary="适用", ingredients=["山药"], steps=["蒸熟"])]
    with patch.object(llm, "run_realtime", return_value=answer):
        body = client.post("/api/recommend", json={"ingredients": ["山药"]}).json()

    assert [dish["name"] for dish in body["dishes"]] == ["蒸山药"]
    assert db.query(RecommendCache).count() == 1
