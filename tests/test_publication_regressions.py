"""Regressions at the boundary between the journal, public API and background jobs."""

import base64
import io
import json
from datetime import timedelta
from unittest.mock import patch
import pytest
from PIL import Image
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from app import config
from app.database import Base
from app.crawler import scheduler as jobs
from app.crawler.steps_backfill import backfill_steps_via_scrape, backfill_steps_via_llm
from app.kitchen import library, metrics, assistant
from app.kitchen.quality import Document, document, for_dish, problems
from app.models import Recipe, RecipeAlias, RecipeDaily, AIDiscoveredFood, FoodTrend
from app.schemas import RecommendedDish, IngredientRecommendResponse, QuickRecommendedDish
from app.services import llm
from app.services.trending import get_trending_page, utc_now, as_utc
from app.services.recommend_fallback import get_fallback_recommendation
from app.services.recommend_cache import make_cache_key, store_recommendation

DOC = Document(
    name="山药蒸肉",
    ingredients=[{"name": "山药", "amount": "200克"}, {"name": "猪肉末", "amount": "120克"}],
    main=["山药", "猪肉末"],
    steps=["山药切片。", "猪肉末放在山药上蒸熟。"],
    servings=2,
    minutes=25,
    role="主菜",
    aliases=["蒸山药肉末"],
)
URL = "/api/recommend"


def publish(db):
    row = library.new_draft(db, DOC)
    return library.record(db, row, 1, "feature")


def old_row(name):
    return Recipe(
        name=name,
        source_url="https://www.xiachufang.com/" + name,
        ingredients_text="山药 猪肉末",
        ingredients_json=json.dumps([i.model_dump() for i in DOC.ingredients]),
        list_source="example",
    )


def test_scrape_does_not_overwrite_a_review_during_fetch(tmp_path):
    engine = create_engine("sqlite:///" + str(tmp_path / "test.db"))
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        row = old_row(DOC.name)
        db.add(row)
        db.commit()
        key = row.id

        def fetch(_):
            assert not db.in_transaction()
            with Session(engine) as writer:
                edited = library.record(writer, writer.get(Recipe, key), 0, "draft", DOC)
                library.record(writer, edited, 1, "feature")
            return '<div class="steps"><ol><li><p class="text">虾仁洗净</p></li></ol></div>'

        assert backfill_steps_via_scrape(db, fetch=fetch, sleep_seconds=0)["updated"] == 0
        live = library.resolve(db, DOC.name)["recipe"]
        assert live["tier"] == "premium" and live["steps"] == DOC.steps
        assert live["steps"] == library.edition(db, row, 2)["document"]["steps"]
    engine.dispose()


def test_queued_ai_skips_new_draft_and_scrape_can_resume_after_discard(tmp_path):
    engine = create_engine("sqlite:///" + str(tmp_path / "test.db"))
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        first = old_row("先做的菜")
        first.made_count = 2
        second = old_row(DOC.name)
        db.add_all([first, second])
        db.commit()
        key = second.id

        def generate(name, _):
            assert not db.in_transaction()
            assert name == first.name
            with Session(engine) as writer:
                library.record(writer, writer.get(Recipe, key), 0, "draft", DOC)
            return RecommendedDish(
                name=name, ingredients=["山药 200 克"], steps=["切片", "蒸熟"], summary="参考"
            )

        assert backfill_steps_via_llm(db, generate=generate, sleep_seconds=0)["updated"] == 1
        db.refresh(second)
        assert second.draft_revision == 1
        library.record(db, second, 1, "discard")
        html = '<div class="steps"><ol><li><p class="text">洗净山药</p></li></ol></div>'
        assert backfill_steps_via_scrape(db, fetch=lambda _: html, sleep_seconds=0)["updated"] == 1
        assert second.steps_source == "scraped"
    engine.dispose()


def test_refresh_promoted_baidu_never_relabels_ai(db):
    db.add(AIDiscoveredFood(food_name="面", promoted_to_trends=True))
    db.add(FoodTrend(food_name="面", source="baidu_suggest", heat_score=40))
    db.commit()
    prior = db.scalar(select(FoodTrend))
    prior.observed_at = None
    db.commit()
    inputs = [jobs.FoodTrendItem("面", heat_score=60)]
    now = utc_now()
    for hr in (0, 49):
        t = now + timedelta(hours=hr)
        with patch.object(jobs, "utc_now", return_value=t):
            jobs._save_candidates(db, inputs)
            jobs._save_items(db, "toutiao", inputs)
            jobs._promote_candidates(db)
            assert as_utc(prior.observed_at) == t
            assert get_trending_page(db, source="baidu_suggest", now=t).total == 1
    with patch.object(jobs, "utc_now", return_value=t + timedelta(minutes=15)):
        jobs._save_items(db, "toutiao", inputs)
        ai = [jobs.ExtractedFoodItem(name="炒面")]
        jobs._save_extracted_items(db, ai)
        jobs._save_ai_discoveries_from_extracted(db, ai)
        jobs._promote_candidates(db)
        assert as_utc(prior.observed_at) == t
        assert db.query(FoodTrend).filter_by(food_name="炒面", source="baidu_suggest").count() == 0


def test_disabled_alias_and_legacy_do_not_override_review_or_resurface(db, client):
    other = old_row(DOC.name)
    other.steps_json = json.dumps(["同名旧做法"])
    db.add(other)
    db.commit()
    row = publish(db)
    alias = DOC.aliases[0]
    stale = RecommendedDish(
        name=" 蒸山药 肉末", ingredients=["山药"], steps=["旧做法"], summary="旧缓存"
    )
    store_recommendation(
        db,
        make_cache_key(DOC.main, 3),
        IngredientRecommendResponse(dishes=[stale], input_ingredients=DOC.main),
        "stub",
        utc_now(),
    )
    payload = {"ingredients": DOC.main}
    step = {**payload, "dish_name": alias}
    detail = client.post(URL + "/steps", json=step).json()
    assert detail["steps"] == DOC.steps and detail["recipe_id"] == row.id
    quick = client.post(URL + "/quick", json=payload).json()["dishes"][0]
    assert (
        quick["tier"] == "premium"
        and quick["recipe_id"] == row.id
        and quick["known_ingredients"] == DOC.main
    )
    assert get_fallback_recommendation(db, DOC.main, 3).dishes[0].recipe_id == row.id
    assert not get_fallback_recommendation(db, DOC.main, 3, [alias])
    library.record(db, row, row.revision, "draft", DOC)
    library.record(db, row, row.revision, "disable")
    assert not row.draft_revision
    assert alias in client.get("/api/library/menu").json()["muted"]
    assert client.get("/api/library/resolve", params={"name": alias}).json()["disabled"]
    assert client.post(URL + "/steps", json=step).status_code == 404
    for suffix in ("", "/quick"):
        assert client.post(URL + suffix, json=payload).status_code != 200
    assert not get_fallback_recommendation(db, DOC.main, 3)
    assert client.get("/api/library/item/" + str(other.id)).status_code == 404
    for params in ({"name": DOC.name}, {"ingredients": "山药"}):
        assert client.get("/api/recipes/search", params=params).json()["total"] == 0
    assert client.get("/api/recipes").json()["total"] == 0


def test_provider_cannot_reintroduce_managed_names_or_fake_credit(client, db, monkeypatch):
    publish(db)
    monkeypatch.setattr("app.routers.recommend_progressive.ANTHROPIC_API_KEY", "mock")
    with patch.object(
        llm,
        "run_realtime",
        return_value=[
            QuickRecommendedDish(name=DOC.name, summary="错误菜名"),
            QuickRecommendedDish(name="蒸山药", summary="适用"),
        ],
    ):
        quick = client.post(URL + "/quick", json={"ingredients": ["山药"]}).json()
        assert [d["name"] for d in quick["dishes"]] == ["蒸山药"]
    assert (
        QuickRecommendedDish.from_model_output(
            {"name": "other", "summary": "x", "recipe_id": 55, "tier": "premium"}
        ).recipe_id
        is None
    )


def test_exact_normalization_orphan_alias_and_invalid_metadata(db, client):
    db.add(RecipeAlias(name="chicken(辣)", recipe_id=1000))
    for i, n in enumerate(["chicken(辣)面", "chicken(辣)米饭", "chicken(辣)酱", "Chicken（辣）"]):
        row = old_row(n)
        row.rating = 10 - i
        row.steps_json = json.dumps(["蒸熟"])
        row.details_json = json.dumps({"main": ["山药"], "role": "坏分类", "minutes": 0})
        db.add(row)
    db.commit()
    result = library.resolve(db, "ch icken(辣)")
    assert result["match"] == "exact" and result["recipe"]["name"] == "Chicken（辣）"
    assert result["recipe"]["main"] == ["山药"] and result["recipe"]["minutes"] is None
    assert client.get("/api/library/menu").status_code == 200
    assert problems(document(Recipe(name=None, source_url="test")))


def test_missing_main_is_rejected_and_new_draft_has_no_empty_baseline(owner_client):
    url = "/api/kitchen/items"
    created = owner_client.post(url, json={**DOC.model_dump(), "main": []}).json()
    assert len(created["versions"]) == 1
    assert (
        owner_client.post(
            url + "/" + str(created["id"]), json={"action": "approve", "rev": 1}
        ).status_code
        == 422
    )


@pytest.mark.parametrize(
    "warning",
    [
        "猪肉不要生吃",
        "四季豆必须彻底煮熟，切忌半生",
        "避免油烧至冒烟",
        "勿用发芽土豆",
        "将花生油烧热，加入番茄酱。",
    ],
)
def test_safety_warnings_do_not_get_rejected(warning):
    doc = DOC.model_copy(update={"steps": [warning, *DOC.steps]})
    assert not problems(doc, strict=True)
    assert problems(
        doc.model_copy(update={"steps": [warning + "。猪肉半生即可。", *DOC.steps]}), strict=True
    )


def test_amount_units_and_prepared_meat():
    row = for_dish(
        RecommendedDish(
            name="鸡翅", summary="测试", ingredients=["鸡翅 500 克", "  盐"], steps=["腌制", "烤熟"]
        ),
        "鸡翅",
    )
    assert row.ingredients[0].amount == "500 克" and not problems(row, strict=True)
    assert problems(row.model_copy(update={"steps": ["加入盐", "加热片刻"]}), strict=True)
    water = Document(
        name="鸡汤",
        ingredients=[{"name": "清水", "amount": "1500克"}, {"name": "整鸡", "amount": "1200克"}],
        steps=["切块", "炖熟"],
        servings=3,
    )
    assert not problems(water, strict=True)


def test_bound_unknown_metrics_and_allow_existing_names(client, db, monkeypatch):
    monkeypatch.setattr(metrics, "MAX_UNBOUND_NAMES", 2)
    for n in ["一", "二", "三", "一"]:
        client.get("/api/library/resolve", params={"name": n}).raise_for_status()
    rows = db.query(RecipeDaily).filter_by(recipe_id=0).all()
    assert {r.name: r.count for r in rows} == {"一": 2, "二": 1}


def test_provider_unavailable_breaks_daily_without_rejection(db, monkeypatch):
    monkeypatch.setattr(config, "ANTHROPIC_API_KEY", "mock")
    monkeypatch.setenv("KITCHEN_AI_DAILY_LIMIT", "10")
    monkeypatch.setenv("KITCHEN_DAILY_DRAFTS", "5")
    monkeypatch.setattr(assistant, "SessionLocal", lambda: db)
    for name in ["新菜", "更新菜"]:
        metrics.count(db, name, "missing")

    def unavailable(*args, **kwargs):
        assert not db.in_transaction()
        raise llm.LLMError("unavailable")

    with patch.object(llm, "complete_text", side_effect=unavailable) as call:
        assistant.daily_review()
        assert call.call_count == 1
    assert not metrics.ranks(db, ["rejected"])


def test_generate_from_missing_and_budget(owner_client, monkeypatch):
    monkeypatch.setattr(config, "ANTHROPIC_API_KEY", "mock")
    monkeypatch.setenv("KITCHEN_AI_DAILY_LIMIT", "2")
    with patch.object(
        llm, "complete_text", side_effect=[json.dumps(DOC.model_dump()), '{"pass":true}']
    ) as call:
        res = owner_client.post("/api/kitchen/generate", json={"name": DOC.name})
        assert res.status_code == 200 and res.json()["state"] == "draft"
        assert (
            0
            < call.call_args_list[1].kwargs["single_attempt_timeout"]
            <= call.call_args_list[0].kwargs["single_attempt_timeout"]
        )
        assert owner_client.post("/api/kitchen/generate", json={"name": DOC.name}).status_code == 409


def test_photo_decode_before_budget_strips_exif_and_trailer(db, client, monkeypatch):
    monkeypatch.setattr(config, "ANTHROPIC_API_KEY", "mock")
    monkeypatch.setenv("KITCHEN_AI_DAILY_LIMIT", "2")
    monkeypatch.setenv("KITCHEN_PHOTO_DAILY_LIMIT", "1")
    monkeypatch.setenv("KITCHEN_PHOTOS", "1")

    def send(raw):
        return client.post("/api/library/photo", json={"jpeg": base64.b64encode(raw).decode()})

    assert send(b"\xff\xd8\xff\xff\xd9").status_code == 422
    assert db.query(RecipeDaily).count() == 0
    buf = io.BytesIO()
    meta = Image.Exif()
    meta[0x010F] = "private-device"
    Image.new("RGB", (13, 17)).save(buf, "JPEG", exif=meta)
    with patch.object(llm, "identify_ingredients", return_value=["鸡蛋"]) as infer:
        assert send(buf.getvalue() + b"extra-video").json()["ingredients"] == ["鸡蛋"]
        clean = base64.b64decode(infer.call_args.args[0])
        assert b"private-device" not in clean and b"extra-video" not in clean
        assert send(buf.getvalue()).status_code == 429
    assert db.query(RecipeDaily).filter_by(kind="quota").one().count == 1
