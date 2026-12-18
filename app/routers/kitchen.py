"""Owner-only cookbook, public quality-aware lookup and opt-in recipe assistance."""

import os
from pathlib import Path
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import FileResponse
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from app import config
from app.owner import authorize
from app.database import get_db
from app.kitchen import library, metrics, assistant
from app.kitchen.quality import (
    PUBLIC,
    REVIEWED,
    Document,
    document,
    problems,
    missing_mains,
    normalize,
    parse,
)
from app.models import Recipe, RecipeRevision

router = APIRouter()
STATIC = Path(__file__).resolve().parents[1] / "kitchen" / "static"


owner = APIRouter(prefix="/api/kitchen", tags=["owner"], dependencies=[Depends(authorize)])


@router.get("/kitchen", include_in_schema=False)
@router.get("/kitchen/{asset}", include_in_schema=False)
def assets(asset: str = "index.html"):
    if asset not in {"index.html", "desk.js", "desk.css"}:
        raise HTTPException(404)
    return FileResponse(
        STATIC / asset,
        headers={
            "Cache-Control": "no-store",
            "Content-Security-Policy": "default-src 'self'; frame-ancestors 'none'; object-src 'none'; base-uri 'none'",
            "X-Content-Type-Options": "nosniff",
            "Referrer-Policy": "no-referrer",
        },
    )


def check_name(name: str):
    if not normalize(name) or len(name) > 100 or any(ord(c) < 32 for c in name):
        raise HTTPException(422, "请提供有效的菜名")
    return name.strip()


@router.get("/api/library/resolve")
def lookup(name: str, db: Session = Depends(get_db)):
    name = check_name(name)
    result = library.resolve(db, name)
    metrics.count(db, name, result["match"], (result["recipe"] or {}).get("id", 0))
    return result


@router.get("/api/library/menu")
def menu(db: Session = Depends(get_db)):
    # Compact catalog intended for local matching; it contains no author or private data.
    records, muted = [], []
    for row in db.scalars(select(Recipe).order_by(Recipe.id)):
        if row.catalog_state == "hidden":
            if row.list_source == "builtin":
                muted.append(row.source_url[8:])
            continue
        if row.catalog_state in PUBLIC:
            card = library.public_card(row)
            if card:
                records.append(
                    {
                        "id": row.id,
                        "name": row.name,
                        "tier": row.catalog_state,
                        "revision": row.revision,
                        "main": card["main"],
                        "minutes": card["minutes"],
                        "role": card["role"],
                        "aliases": document(row).aliases if row.catalog_state in REVIEWED else [],
                        "builtin_key": card["builtin_key"],
                        # Only owner-published versions replace the local recipe pack.
                        **({"card": card} if row.catalog_state in REVIEWED else {}),
                    }
                )
    ai = bool(config.ANTHROPIC_API_KEY) and metrics.limit("KITCHEN_AI_DAILY_LIMIT") > 0
    return {
        "items": records,
        "muted": muted,
        "photos": ai and os.getenv("KITCHEN_PHOTOS") == "1",
        "ai": ai,
    }


@router.get("/api/library/item/{item_id}")
def detail(item_id: int, db: Session = Depends(get_db)):
    result = library.public_card(library.get_row(db, item_id))
    if not result:
        raise HTTPException(404, "该版本暂不可用")
    return result


class Signal(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str
    recipe_id: int = Field(0, ge=0)
    kind: Literal["success", "wrong_steps", "wrong_material", "wrong_amount", "unsafe"]


@router.post("/api/library/feedback")
def feedback(body: Signal, db: Session = Depends(get_db)):
    name = check_name(body.name)
    if body.recipe_id:
        row = library.get_row(db, body.recipe_id)
        if row.catalog_state not in PUBLIC or normalize(row.name) != normalize(name):
            raise HTTPException(422, "请重新打开菜谱")
    metrics.count(db, name, body.kind, body.recipe_id)
    return {"ok": True}


class QueryName(BaseModel):
    name: str


@router.post("/api/library/suggest")
def suggest(body: QueryName, db: Session = Depends(get_db)):
    name = check_name(body.name)
    found = library.resolve(db, name)
    if found["recipe"]:
        return found["recipe"]
    if db.scalar(select(Recipe.id).where(Recipe.name == name, Recipe.catalog_state == "hidden")):
        raise HTTPException(409, "这道菜暂时停用")
    row = db.scalar(select(Recipe).where(Recipe.name == name, Recipe.draft_revision.is_not(None)))
    if row:
        # Owner edits and rejected drafts are private. Do not expose or overwrite them.
        draft = db.get(RecipeRevision, (row.id, row.draft_revision))
        if not draft or draft.action != "suggest" or row.catalog_state != "draft":
            raise HTTPException(409, "菜谱正在审核，请先选其他菜")
    else:
        row = assistant.generate_for_review(db, name, temporary=True)
    payload = library.edition(db, row, row.draft_revision)["document"]
    return {**payload, "tier": "temporary", "id": 0, "revision": 0}


@router.post("/api/library/photo")
def recognize(body: assistant.Picture, db: Session = Depends(get_db)):
    return assistant.photo_to_names(db, body)


def summary(row):
    doc = document(row)
    checks = problems(doc)
    return {
        "id": row.id,
        "name": row.name,
        "state": row.catalog_state,
        "rev": row.revision,
        "draft": row.draft_revision,
        "source": doc.source,
        "errors": checks,
        "warnings": missing_mains(doc),
        "missing_amounts": sum(not i.amount for i in doc.ingredients),
        "count": len(doc.steps),
    }


def editor(db, row):
    events = db.scalars(
        select(RecipeRevision)
        .where(RecipeRevision.recipe_id == row.id)
        .order_by(RecipeRevision.revision.desc())
    ).all()
    return {
        **summary(row),
        "document": document(row),
        "versions": [
            {"rev": v.revision, "action": v.action, "at": v.created_at, **parse(v.payload, {})}
            for v in events
        ],
    }


@owner.get("/dashboard")
def dashboard(days: int = Query(7, ge=1, le=90), db: Session = Depends(get_db)):
    items = [summary(row) for row in db.scalars(select(Recipe).order_by(Recipe.id.desc()))]
    return {
        "items": items,
        "total": len(items),
        "usable": sum(not x["errors"] and x["state"] in PUBLIC for x in items),
        "misses": metrics.ranks(db, ["missing", "related", "rejected"], days),
        "popular": metrics.ranks(db, ["exact", "verified", "missing", "related"], days),
        "feedback": metrics.feedback(db, days),
        "ai_limit": metrics.limit("KITCHEN_AI_DAILY_LIMIT") if config.ANTHROPIC_API_KEY else 0,
        "auto": metrics.limit("KITCHEN_DAILY_DRAFTS") if config.ANTHROPIC_API_KEY else 0,
        "dates": [metrics.day(days - 1), metrics.day()],
    }


@owner.get("/items/{item_id}")
def item(item_id: int, db: Session = Depends(get_db)):
    return editor(db, library.get_row(db, item_id))


@owner.post("/items")
def create(doc: Document, db: Session = Depends(get_db)):
    return editor(db, library.new_draft(db, doc))


class Change(BaseModel):
    model_config = ConfigDict(extra="forbid")
    rev: int = Field(ge=0)
    action: Literal["draft", "generate", "approve", "feature", "disable", "restore", "discard"]
    document: Document | None = None
    target: int | None = None


@owner.post("/items/{item_id}")
def change(item_id: int, body: Change, db: Session = Depends(get_db)):
    row = library.get_row(db, item_id)
    if body.action == "generate":
        if row.revision != body.rev:
            raise HTTPException(409, "请刷新菜谱")
        return editor(db, assistant.generate_for_review(db, row.name, row))
    return editor(db, library.record(db, row, body.rev, body.action, body.document, body.target))


router.include_router(owner)
