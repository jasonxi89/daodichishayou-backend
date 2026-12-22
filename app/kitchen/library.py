"""Review journal, safe publication and dish resolution."""

import json
import uuid
from pathlib import Path

from fastapi import HTTPException
from sqlalchemy import select, update, delete
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.kitchen.catalog import Catalog
from app.kitchen.quality import PUBLIC, REVIEWED, Document, document, normalize, problems
from app.models import Recipe, RecipeAlias, RecipeRevision

SEED_FILE = Path(__file__).parent / "data" / "starter.json"


def pack(value) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def apply_document(row: Recipe, doc: Document) -> None:
    row.name = doc.name
    row.ingredients_json = pack([i.model_dump() for i in doc.ingredients])
    row.ingredients_text = " ".join(i.name for i in doc.ingredients)
    row.steps_json = pack([{"text": t} for t in doc.steps])
    row.steps_source = doc.source
    row.details_json = pack(doc.model_dump(exclude={"name", "ingredients", "steps", "source"}))


def install_starters(db: Session) -> int:
    """Insert only missing stable keys. Never refresh over the owner's edits."""
    known = set(db.scalars(select(Recipe.source_url).where(Recipe.list_source == "builtin")))
    count = 0
    for data in json.loads(SEED_FILE.read_text(encoding="utf-8")):
        doc = Document.model_validate(data)
        key = "builtin:" + doc.name
        if key in known:
            continue
        if problems(doc):
            raise ValueError("内置配方字段不完整")
        row = Recipe(source_url=key, list_source="builtin", category="家常")
        apply_document(row, doc)
        db.add(row)
        count += 1
    db.commit()
    return count


def get_row(db: Session, item_id: int) -> Recipe:
    row = db.get(Recipe, item_id)
    if not row:
        raise HTTPException(404, "未找到菜谱")
    return row


def snapshot(row: Recipe, doc: Document, state: str):
    return RecipeRevision(
        recipe_id=row.id,
        revision=row.revision,
        action="baseline",
        payload=pack({"document": doc.model_dump(), "state": state}),
    )


def edition(db: Session, row: Recipe, num: int) -> dict:
    found = db.get(RecipeRevision, (row.id, num))
    if not found:
        raise HTTPException(404, "版本不存在")
    return json.loads(found.payload)


def record(
    db: Session,
    row: Recipe,
    expected: int,
    action: str,
    doc: Document | None = None,
    target: int | None = None,
) -> Recipe:
    """Optimistic, single-transaction journal and projection update."""
    if row.revision != expected:
        raise HTTPException(409, "菜谱已变化，请刷新再操作")
    current = document(row)
    state = row.catalog_state
    if action in ("draft", "generate", "suggest", "backfill"):
        if not doc:
            raise HTTPException(422, "缺少草稿")
        if action == "draft":
            previous = edition(db, row, row.draft_revision)["document"] if row.draft_revision else {}
            source = previous.get("source", current.source)
            doc = doc.model_copy(update={"source": "llm" if source == "llm" else "editor"})
        state = "draft"
    elif action in ("approve", "feature"):
        doc = (
            Document.model_validate(edition(db, row, row.draft_revision)["document"])
            if row.draft_revision
            else current
        )
        errors = problems(doc, strict=True)
        if not doc.main:
            errors.append("请指定至少一种主料")
        if action == "feature" and (
            not doc.main
            or not doc.servings
            or not doc.minutes
            or any(not i.amount for i in doc.ingredients)
        ):
            errors.append("精品需要主料、基准人数、用时和每项用量")
        if errors:
            raise HTTPException(422, "；".join(errors))
        state = "premium" if action == "feature" else "reviewed"
    elif action == "disable":
        if row.catalog_state == "draft":
            raise HTTPException(422, "未发布的菜谱可直接放弃草稿")
        doc, state = current, "hidden"
    elif action == "restore":
        if target is None:
            raise HTTPException(422, "请选择要恢复的版本")
        old = edition(db, row, target)
        doc = Document.model_validate(old["document"])
        state = old["state"]
        if state not in PUBLIC or problems(doc, strict=state in REVIEWED):
            raise HTTPException(422, "只能恢复合格的历史发布版")
    elif action == "discard":
        doc = current
    else:
        raise HTTPException(422, "操作无效")

    original = snapshot(row, current, row.catalog_state)
    conditions = [Recipe.id == row.id, Recipe.revision == expected]
    if action == "backfill":
        conditions.extend(
            (
                Recipe.catalog_state == "standard",
                Recipe.draft_revision.is_(None),
                Recipe.steps_json.is_(None),
            )
        )
    if (
        db.execute(
            update(Recipe)
            .where(*conditions)
            .values(revision=expected + 1)
            .execution_options(synchronize_session=False)
        ).rowcount
        != 1
    ):
        db.rollback()
        raise HTTPException(409, "菜谱已变化，请刷新")
    if expected == 0 and row.catalog_state != "draft":
        db.add(original)
    row.revision = expected + 1
    if action in ("draft", "generate", "suggest", "backfill"):
        row.draft_revision = row.revision
    elif action == "discard":
        row.draft_revision = None
    else:
        row.draft_revision = None
        if action != "disable":
            apply_document(row, doc)
            # Ratings belong to the original source, not to a replacement version.
            row.rating, row.made_count, row.author = None, 0, None
        row.catalog_state = state
        db.query(RecipeAlias).filter_by(recipe_id=row.id).delete()
        if state in REVIEWED:
            db.flush()
            for alias in {normalize(v) for v in [doc.name, *doc.aliases]}:
                db.add(RecipeAlias(name=alias, recipe_id=row.id))
    event = snapshot(row, doc, state)
    event.action = action
    db.add(event)
    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(409, "菜名或别名已被其他已审核菜谱使用") from exc
    db.refresh(row)
    return row


def discard_new(db: Session, row: Recipe, expected: int):
    """Only an explicitly discarded, never-published draft is removable."""
    item_id = row.id
    removed = db.execute(
        delete(Recipe).where(
            Recipe.id == item_id,
            Recipe.catalog_state == "draft",
            Recipe.revision == expected,
            Recipe.source_url.startswith("draft:"),
        )
    )
    if not removed.rowcount:
        db.rollback()
        raise HTTPException(409, "草稿已变化，请刷新")
    db.execute(delete(RecipeRevision).where(RecipeRevision.recipe_id == item_id))
    db.commit()
    return {"id": item_id, "deleted": True}


def new_draft(db: Session, doc: Document, *, action: str = "draft") -> Recipe:
    row = Recipe(name=doc.name, source_url=f"draft:{uuid.uuid4().hex}", catalog_state="draft")
    db.add(row)
    db.flush()
    return record(db, row, 0, action, doc)


def public_card(row: Recipe):
    doc = document(row)
    if row.catalog_state not in PUBLIC or problems(doc):
        return None
    return {
        **doc.model_dump(exclude={"aliases"}),
        "id": row.id,
        "revision": row.revision,
        "tier": row.catalog_state,
        "builtin_key": row.source_url[8:] if row.list_source == "builtin" else None,
    }


def resolve(db: Session, name: str) -> dict:
    """Rank normalized exact matches before limiting related titles."""
    key = normalize(name)
    policy = Catalog(db)
    if key in policy.muted:
        return {"match": "missing", "recipe": None, "related": [], "disabled": True}
    selected = policy.active.get(key)
    if selected:
        row = db.get(Recipe, selected)
        item = public_card(row) if row else None
        if item:
            return {
                "match": "verified" if row.catalog_state in REVIEWED else "exact",
                "recipe": item,
                "related": [],
            }
    # SQLite LIKE is not Unicode-normalized. Scan only IDs and titles before fetching details.
    titles = db.execute(
        select(Recipe.id, Recipe.name)
        .where(Recipe.catalog_state.in_(PUBLIC))
        .order_by(Recipe.rating.desc(), Recipe.made_count.desc(), Recipe.id)
    )
    exact, others = [], []
    for item_id, title in titles:
        norm = normalize(title)
        if norm in policy.muted or policy.active.get(norm, item_id) != item_id:
            continue
        if norm == key:
            exact.append(item_id)
        elif key in norm:
            others.append(item_id)
    for item_id in exact:
        row = db.get(Recipe, item_id)
        if row and (card := public_card(row)):
            return {"match": "exact", "recipe": card, "related": []}
    related = []
    for item_id in others:
        row = db.get(Recipe, item_id)
        if row and public_card(row):
            related.append({"id": row.id, "name": row.name})
            if len(related) == 3:
                break
    return {"match": "related" if related else "missing", "recipe": None, "related": related}
