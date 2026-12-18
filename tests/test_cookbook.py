import base64
import json
from unittest.mock import patch

import pytest
from sqlalchemy import inspect, select, text

from app import config
from app.kitchen import library, assistant, metrics
from app.kitchen.quality import Document, document, for_dish, problems
from app.migrations.recipe_library import migrate_recipe_library
from app.models import Recipe, RecipeDaily, RecipeRevision
from app.schemas import RecommendedDish
from app.services import llm
from app.services.trending import utc_now

KEY = "test-only-" * 5
ADMIN = {"Authorization": "Bearer " + KEY}
ROOT = "/api/kitchen/items"
LIB = "/api/library"
VALID = {
    "name": "青椒炒蛋",
    "ingredients": [{"name": "青椒", "amount": "150克"}, {"name": "鸡蛋", "amount": "2个"}],
    "steps": ["青椒洗净切条，鸡蛋打散。", "鸡蛋炒熟，下青椒同炒至熟透。"],
    "role": "主菜",
    "servings": 2,
    "minutes": 12,
    "main": ["青椒", "鸡蛋"],
    "aliases": ["青椒鸡蛋"],
}


@pytest.fixture
def admin(monkeypatch, client):
    monkeypatch.setenv("KITCHEN_ADMIN_TOKEN", KEY)
    client.headers.update(ADMIN)
    return client


def post(client, item, action, **kw):
    return client.post(ROOT + "/" + str(item["id"]), json={"rev": item["rev"], "action": action, **kw})


def lookup(client, name):
    return client.get(LIB + "/resolve", params={"name": name}).json()


def test_migration_keeps_real_recipes(migration_engine):
    with migration_engine.begin() as c:
        c.execute(text("CREATE TABLE recipes(id INTEGER PRIMARY KEY, name TEXT)"))
        c.execute(text("INSERT INTO recipes VALUES(1,'现有菜')"))
    migrate_recipe_library(migration_engine)
    migrate_recipe_library(migration_engine)
    with migration_engine.connect() as c:
        assert c.execute(text("SELECT * FROM recipes")).one() == (1, "现有菜", "standard", 0, None, None)


def test_no_table_is_ok(migration_engine):
    migrate_recipe_library(migration_engine)
    assert not inspect(migration_engine).get_table_names()


def test_starter_pack_is_repeatable(db, client):
    assert library.install_starters(db) == 150
    assert library.install_starters(db) == 0
    for row in db.scalars(select(Recipe)):
        doc = document(row)
        assert not problems(doc, strict=True), doc.name
        assert row.catalog_state == "standard"
    assert len(client.get(LIB + "/menu").json()["items"]) == 150
    rec = lookup(client, "烤肉")["recipe"]
    assert rec["source"] == "builtin"
    assert rec["name"] == "烤肉"
    assert rec["main"] == ["猪肉", "生菜"]


def test_admin_denies_missing_invalid_and_guessable_credentials(client, monkeypatch):
    monkeypatch.setenv("KITCHEN_ADMIN_TOKEN", "short")
    assert client.get("/api/kitchen/dashboard").status_code == 503
    monkeypatch.setenv("KITCHEN_ADMIN_TOKEN", KEY)
    assert client.get("/api/kitchen/dashboard").status_code == 401
    assert client.post(ROOT, json=VALID, headers={"Authorization": "Bearer wrong"}).status_code == 401
    for name in ("", "/desk.css", "/desk.js"):
        response = client.get("/kitchen" + name)
        assert response.status_code == 200
        assert KEY not in response.text
        assert response.headers["Cache-Control"] == "no-store"
    assert client.get("/kitchen/absent").status_code == 404


def test_edit_review_hide_restore_and_analytics(admin, db):
    client = admin
    new = client.post(ROOT, json=VALID).json()
    assert new["draft"] == 1 and new["rev"] == 1
    assert client.get("/api/recipes").json()["total"] == 0
    assert lookup(client, "青椒炒蛋")["match"] == "missing"
    assert client.get(LIB + "/item/" + str(new["id"])).status_code == 404
    assert post(client, new, "draft").status_code == 422
    first = post(client, new, "feature").json()
    assert first["state"] == "premium" and first["draft"] is None
    assert lookup(client, "青椒鸡蛋")["recipe"]["name"] == "青椒炒蛋"
    assert post(client, new, "approve").status_code == 409
    assert post(client, first, "restore", target=1).status_code == 422
    assert post(client, first, "restore", target=999).status_code == 404
    assert post(client, first, "restore").status_code == 422
    edited = post(client, first, "draft", document={**VALID, "minutes": 16}).json()
    assert edited["document"]["minutes"] == 12
    published = post(client, edited, "approve").json()
    assert published["state"] == "reviewed"
    assert published["document"]["minutes"] == 16
    assert client.get(LIB + "/item/" + str(new["id"])).json()["minutes"] == 16
    assert client.get(ROOT + "/" + str(new["id"])).json()["versions"][0]["action"] == "approve"
    for kind in ("wrong_amount", "success"):
        assert (
            client.post(
                LIB + "/feedback", json={"recipe_id": new["id"], "name": "青椒炒蛋", "kind": kind}
            ).status_code
            == 200
        )
    assert (
        client.post(
            LIB + "/feedback", json={"recipe_id": new["id"], "name": "别的菜", "kind": "success"}
        ).status_code
        == 422
    )
    hidden = post(client, published, "disable").json()
    assert client.get("/api/recipes/search?name=青椒炒蛋").json()["total"] == 0
    assert lookup(client, "青椒鸡蛋")["recipe"] is None
    assert client.post(LIB + "/suggest", json={"name": "青椒炒蛋"}).status_code == 409
    restored = post(client, hidden, "restore", target=first["rev"]).json()
    assert restored["document"]["minutes"] == 12
    assert lookup(client, "青椒鸡蛋")["match"] == "verified"
    dashboard = client.get("/api/kitchen/dashboard").json()
    assert dashboard["usable"] == 1
    assert len(dashboard["feedback"]) == 2
    assert dashboard["misses"] and dashboard["popular"]
    assert client.get("/api/kitchen/dashboard?days=0").status_code == 422
    assert client.get(ROOT + "/9999").status_code == 404
    assert client.get(LIB + "/resolve?name=%20").status_code == 422


def test_draft_cannot_pass_unsafe_or_incomplete_content(admin):
    original = admin.post(
        ROOT, json={**VALID, "ingredients": [{"name": "👆"}], "steps": ["鸡肉半生即可"]}
    ).json()
    assert post(admin, original, "approve").status_code == 422
    candidate = post(admin, original, "draft", document={**VALID, "servings": None}).json()
    assert post(admin, candidate, "feature").status_code == 422
    rejected = post(admin, candidate, "discard").json()
    assert rejected["deleted"]
    assert admin.get(ROOT + "/" + str(rejected["id"])).status_code == 404
    d = Document(**{**VALID, "steps": ["加入花生。", "出锅。"]})
    assert problems(d, strict=True)
    assert problems(
        Document(**{**VALID, "ingredients": [{"name": "牛肉末", "amount": "1000克"}]}), strict=True
    )
    with pytest.raises(ValueError):
        Document(**{**VALID, "steps": [""]})
    with pytest.raises(ValueError):
        for_dish(
            RecommendedDish(name="青椒炒蛋", summary="菜", ingredients=["👆"], steps=["无"]), "青椒炒蛋"
        )


def test_alias_conflict_is_atomic(admin):
    first = admin.post(ROOT, json=VALID).json()
    second = admin.post(ROOT, json={**VALID, "name": "另一道菜"}).json()
    assert post(admin, first, "approve").status_code == 200
    assert post(admin, second, "approve").status_code == 409
    assert lookup(admin, "青椒鸡蛋")["recipe"]["id"] == first["id"]


def test_related_results_and_quality_rules(db, client):
    for i, n in enumerate(["烤肉蘸酱", "烤肉饼", "烤肉腌料", "烤肉卷"]):
        db.add(
            Recipe(
                name=n, source_url=str(i), ingredients_json='[{"name":"酱油"}]', steps_json='["拌匀"]'
            )
        )
    db.add(Recipe(name="烤肉", source_url="bad", rating=9))
    db.add(Recipe(name="绿豆糕", source_url="empty", rating=10))
    db.add(
        Recipe(
            name="绿豆糕",
            source_url="valid",
            ingredients_text="绿豆",
            rating=8.0,
            made_count=300,
            author="某某",
            steps_json='["蒸熟"]',
            steps_source="llm",
        )
    )
    db.commit()
    result = lookup(client, "烤肉")
    assert result["match"] == "related" and result["recipe"] is None and len(result["related"]) == 3
    best = client.get("/api/recipes/search?name=绿豆糕&limit=1").json()["items"][0]
    assert (
        best["steps_json"] and best["rating"] is None and not best["made_count"] and not best["author"]
    )
    assert lookup(client, "绿豆糕")["recipe"]["id"] == best["id"]
    assert client.post(LIB + "/suggest", json={"name": "绿豆糕"}).json()["id"] == best["id"]


@pytest.fixture
def provider(monkeypatch):
    monkeypatch.setattr(config, "ANTHROPIC_API_KEY", "test-key")
    monkeypatch.setenv("KITCHEN_AI_DAILY_LIMIT", "4")
    with patch(
        "app.services.llm.complete_text", side_effect=[json.dumps(VALID), '{"pass":true}']
    ) as completion:
        yield completion


def test_temporary_dual_review_and_private_draft(admin, provider):
    client = admin
    x = client.post(LIB + "/suggest", json={"name": "青椒炒蛋"})
    assert x.status_code == 200 and x.json()["tier"] == "temporary"
    assert client.post(LIB + "/suggest", json={"name": "青椒炒蛋"}).json() == x.json()
    assert provider.call_count == 2
    assert lookup(client, "青椒炒蛋")["recipe"] is None
    item = client.get("/api/kitchen/dashboard").json()["items"][0]
    assert post(client, item, "generate").status_code == 409
    assert post(client, item, "draft", document=VALID).status_code == 200
    assert client.post(LIB + "/suggest", json={"name": "青椒炒蛋"}).status_code == 409
    assert post(client, item, "generate").status_code == 409


def test_owner_generation_preserves_approved_version(admin, provider):
    row = admin.post(ROOT, json=VALID).json()
    live = post(admin, row, "approve").json()
    ai = post(admin, live, "generate").json()
    assert ai["versions"][0]["document"]["source"] == "llm"
    assert ai["document"]["source"] == "editor"
    assert lookup(admin, "青椒炒蛋")["recipe"]["source"] == "editor"


@pytest.mark.parametrize(
    "reply",
    [
        {**VALID, "name": "炒土豆丝"},
        {**VALID, "main": []},
        {**VALID, "steps": ["先放花生", "炒熟"]},
        VALID,
    ],
)
def test_rejected_output_is_not_saved(client, provider, reply):
    provider.side_effect = [json.dumps(reply), '{"pass":false}']
    assert client.post(LIB + "/suggest", json={"name": "青椒炒蛋"}).status_code == 422
    assert lookup(client, "青椒炒蛋")["recipe"] is None


def test_feature_flags_and_limits(client, monkeypatch):
    monkeypatch.setattr(config, "ANTHROPIC_API_KEY", "")
    assert client.post(LIB + "/suggest", json={"name": "馒头"}).status_code == 503
    monkeypatch.setattr(config, "ANTHROPIC_API_KEY", "test")
    monkeypatch.setenv("KITCHEN_AI_DAILY_LIMIT", "0")
    assert client.post(LIB + "/suggest", json={"name": "馒头"}).status_code == 503
    import io
    from PIL import Image

    encoded = io.BytesIO()
    Image.new("RGB", (12, 12)).save(encoded, "JPEG")
    image = {"jpeg": base64.b64encode(encoded.getvalue()).decode()}
    monkeypatch.setenv("KITCHEN_PHOTOS", "0")
    assert client.post(LIB + "/photo", json=image).status_code == 503
    monkeypatch.setenv("KITCHEN_PHOTOS", "1")
    monkeypatch.setenv("KITCHEN_AI_DAILY_LIMIT", "2")
    assert client.post(LIB + "/photo", json={"jpeg": "notajpeg"}).status_code == 422
    with patch("app.services.llm.identify_ingredients", return_value=["番茄", "番茄", None, " "]):
        assert client.post(LIB + "/photo", json=image).json() == {"ingredients": ["番茄"]}
    with patch("app.services.llm.identify_ingredients", side_effect=ValueError("oops")):
        assert client.post(LIB + "/photo", json=image).status_code == 502
    assert client.post(LIB + "/photo", json=image).status_code == 429


def test_recognition_one_image_and_validation():
    with patch.object(llm, "_complete", return_value='{"ingredients":["鸡蛋"]}') as fn:
        assert llm.identify_ingredients("test") == ["鸡蛋"]
        content = fn.await_args.args[0]["messages"][0]["content"]
        assert [v["type"] for v in content] == ["image", "text"]
    with patch.object(llm, "_complete", return_value='{"ingredients":"no"}'):
        with pytest.raises(ValueError):
            llm.identify_ingredients("test")


def test_daily_job_limit_and_cleanup(db, monkeypatch, provider):
    monkeypatch.setattr(assistant, "SessionLocal", lambda: db)
    monkeypatch.setenv("KITCHEN_DAILY_DRAFTS", "2")
    db.add(RecipeDaily(day=metrics.day(100), recipe_id=0, name="很早", kind="missing", count=1))
    metrics.count(db, "青椒炒蛋", "missing")
    assistant.daily_review()
    assert not db.scalar(select(RecipeDaily).where(RecipeDaily.name == "很早"))
    assert db.scalar(select(Recipe)).draft_revision == 1
    assistant.daily_review()
    assert provider.call_count == 2
    metrics.count(db, "下一个", "missing")
    monkeypatch.setenv("KITCHEN_AI_DAILY_LIMIT", "1")
    assistant.daily_review()
    assert db.query(Recipe).count() == 1


def test_only_published_revisions_reach_plan_and_legacy_search(admin, db):
    library.install_starters(db)
    row = next(v for v in admin.get("/api/kitchen/dashboard").json()["items"] if v["name"] == "青椒炒蛋")

    def packed():
        menu = admin.get(LIB + "/menu").json()
        return next((v for v in menu["items"] if v["id"] == row["id"]), None)

    assert "card" not in packed()
    live = post(admin, row, "approve").json()
    draft = post(admin, live, "draft", document={**VALID, "minutes": 59}).json()
    assert packed()["card"]["minutes"] != 59
    saved = post(admin, draft, "approve").json()
    assert packed()["aliases"] == ["青椒鸡蛋"]
    assert packed()["card"]["minutes"] == 59
    post(admin, saved, "disable").raise_for_status()
    assert packed() is None
    assert "青椒炒蛋" in admin.get(LIB + "/menu").json()["muted"]
    assert all(
        v["id"] != row["id"]
        for v in admin.get("/api/recipes/search", params={"ingredients": "青椒"}).json()["items"]
    )


def test_generated_review_draft_is_private(admin, provider, db):
    row = assistant.generate_for_review(db, "青椒炒蛋")
    assert db.get(RecipeRevision, (row.id, row.draft_revision)).action == "generate"
    assert admin.post(LIB + "/suggest", json={"name": "青椒炒蛋"}).status_code == 409
    assert admin.get(LIB + "/menu").json()["items"] == []
    assert provider.call_count == 2


def test_bad_limits_fail_closed_and_nonpositive_quantities_blocked(client, monkeypatch, provider):
    monkeypatch.setenv("KITCHEN_PHOTOS", "1")
    monkeypatch.setenv("KITCHEN_AI_DAILY_LIMIT", "bad")
    menu = client.get(LIB + "/menu").json()
    assert not menu["photos"] and not menu["ai"]
    assert client.post(LIB + "/suggest", json={"name": "青椒炒蛋"}).status_code == 503
    assert provider.call_count == 0
    for amount in ("0克", "0.0克", "-5克", "−8个"):
        doc = Document(
            **{
                **VALID,
                "ingredients": [{"name": "青椒", "amount": amount}, {"name": "鸡蛋", "amount": "0.5个"}],
            }
        )
        assert "用量应为正数" in problems(doc)


@pytest.mark.parametrize(
    "path", ["/api/trending/crawl", "/api/trending/import", "/api/admin/merge-aliases"]
)
def test_manual_maintenance_requires_owner(client, monkeypatch, path):
    assert client.post(path, json=[]).status_code == 503
    monkeypatch.setenv("KITCHEN_ADMIN_TOKEN", KEY)
    assert client.post(path, json=[]).status_code == 401


def test_manual_crawl_with_owner(admin):
    with patch("app.crawler.scheduler.run_all_crawlers", return_value=[]) as run:
        assert admin.post("/api/trending/crawl").json() == []
        run.assert_called_once()


def test_pantry_never_uses_stale_steps_after_owner_review_or_withdrawal(admin, db):
    from app.schemas import IngredientRecommendResponse
    from app.services.recommend_cache import store_recommendation, make_cache_key
    from app.services.recommend_fallback import get_fallback_recommendation

    draft = admin.post(ROOT, json=VALID).json()
    live = post(admin, draft, "approve").json()
    names = ["青椒", "鸡蛋"]
    payload = {"ingredients": names}
    steps = {"dish_name": "青椒炒蛋", **payload}
    old = IngredientRecommendResponse(
        input_ingredients=names,
        dishes=[
            RecommendedDish(name="青椒炒蛋", summary="旧做法", ingredients=["青椒"], steps=["过期步骤"])
        ],
    )
    store_recommendation(db, make_cache_key(names, 3), old, "test", utc_now())
    assert admin.post("/api/recommend/quick", json=payload).json()["dishes"][0]["summary"] == "已审核"
    assert admin.post("/api/recommend", json=payload).json()["dishes"][0]["steps"] == VALID["steps"]
    assert admin.post("/api/recommend/steps", json=steps).json()["steps"] == VALID["steps"]
    assert admin.post("/api/recommend/steps", json={**steps, "ingredients": ["青椒"]}).status_code == 404
    assert post(admin, live, "disable").status_code == 200
    assert admin.post("/api/recommend/steps", json=steps).status_code == 404
    assert admin.post("/api/recommend/quick", json=payload).status_code != 200
    assert get_fallback_recommendation(db, names, 3) is None


def test_reference_pantry_matches_known_aliases_and_exclusions(db, client):
    library.install_starters(db)
    result = client.post("/api/recommend/quick", json={"ingredients": ["西红柿", "鸡蛋"]}).json()
    first = result["dishes"][0]
    assert first["name"] == "番茄炒蛋" and first["cook_time"] and "未试做" in first["summary"]
    result = client.post(
        "/api/recommend", json={"ingredients": ["番茄", "鸡蛋"], "exclude_dishes": ["番茄炒蛋"]}
    ).json()
    assert "番茄炒蛋" not in [d["name"] for d in result["dishes"]]


def test_mismatched_title_cannot_be_published(admin):
    draft = admin.post(ROOT, json={**VALID, "name": "土豆炒蛋"}).json()
    assert post(admin, draft, "approve").status_code == 422
