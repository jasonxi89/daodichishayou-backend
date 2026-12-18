"""Anonymous daily counters and bounded jobs. Never store photos, IPs or household history."""

import os
import re
from datetime import timedelta

from fastapi import HTTPException
from sqlalchemy import select, func, delete, literal, or_, exists
from sqlalchemy.exc import OperationalError
from app.kitchen.quality import normalize
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.orm import Session

from app.models import RecipeDaily
from app.services.trending import business_day_start, utc_now

FEEDBACK = ("success", "wrong_steps", "wrong_material", "wrong_amount", "unsafe")


def day(ago: int = 0) -> str:
    return (business_day_start(utc_now()).date() - timedelta(days=ago)).isoformat()


def count(db: Session, name: str, kind: str, item_id: int = 0, limit: int | None = None):
    data = insert(RecipeDaily).values(day=day(), name=name, recipe_id=item_id, kind=kind, count=1)
    result = db.execute(
        data.on_conflict_do_update(
            index_elements=["day", "name", "recipe_id", "kind"],
            set_={"count": RecipeDaily.count + 1},
            where=RecipeDaily.count < limit if limit is not None else None,
        )
    )
    db.commit()
    if not result.rowcount:
        raise HTTPException(429, "今日额度已用完")


def limit(key: str) -> int:
    try:
        return max(0, int(os.getenv(key, "0")))
    except ValueError:
        return 0


MAX_UNBOUND_NAMES = 500


def observe(db: Session, name: str, kind: str, item_id: int = 0):
    """Bound public cardinality, even for parallel writes. Never block lookup on analytics."""
    key = normalize(name)
    if not key or (not item_id and (len(key) > 40 or not re.fullmatch(r"[一-鿿a-z0-9()·/+-]+", key))):
        return
    stamp = day()
    unbound = (RecipeDaily.day == stamp, RecipeDaily.recipe_id == 0)
    known = exists(select(1).where(*unbound, RecipeDaily.name == key))
    cardinality = select(func.count(func.distinct(RecipeDaily.name))).where(*unbound).scalar_subquery()
    values = select(literal(stamp), literal(key), literal(item_id), literal(kind), literal(1)).where(
        or_(literal(item_id > 0), known, cardinality < MAX_UNBOUND_NAMES)
    )
    statement = insert(RecipeDaily).from_select(["day", "name", "recipe_id", "kind", "count"], values)
    try:
        db.execute(
            statement.on_conflict_do_update(
                index_elements=["day", "name", "recipe_id", "kind"],
                set_={"count": RecipeDaily.count + 1},
            )
        )
        db.commit()
    except OperationalError as exc:
        db.rollback()
        if not any(w in str(exc.orig).lower() for w in ("busy", "locked")):
            raise


def reserve(db: Session, kind: str):
    cap = limit("KITCHEN_AI_DAILY_LIMIT")
    if cap < 1:
        raise HTTPException(503, "尚未开启按需生成")
    # Take the write lock before checking the optional photo sublimit. Commit both counters together.
    stamp = day()
    for bucket, maximum in (
        ("quota", cap),
        (kind, limit("KITCHEN_PHOTO_DAILY_LIMIT") if kind == "photos" else 0),
    ):
        data = insert(RecipeDaily).values(day=stamp, name="ai", recipe_id=0, kind=bucket, count=1)
        result = db.execute(
            data.on_conflict_do_update(
                index_elements=["day", "name", "recipe_id", "kind"],
                set_={"count": RecipeDaily.count + 1},
                where=RecipeDaily.count < maximum if maximum else None,
            )
        )
        if not result.rowcount:
            db.rollback()
            raise HTTPException(429, "今日额度已用完")
    db.commit()


def ranks(db: Session, kinds, days=7, limit=30) -> list[dict]:
    total = func.sum(RecipeDaily.count).label("total")
    stmt = (
        select(RecipeDaily.name, total)
        .where(RecipeDaily.day >= day(days - 1), RecipeDaily.kind.in_(kinds))
        .group_by(RecipeDaily.name)
        .order_by(total.desc(), RecipeDaily.name)
        .limit(limit)
    )
    return [{"name": name, "count": n} for name, n in db.execute(stmt)]


def feedback(db: Session, days=7):
    stmt = (
        select(RecipeDaily.recipe_id, RecipeDaily.name, RecipeDaily.kind, func.sum(RecipeDaily.count))
        .where(RecipeDaily.day >= day(days - 1), RecipeDaily.kind.in_(FEEDBACK))
        .group_by(RecipeDaily.recipe_id, RecipeDaily.name, RecipeDaily.kind)
        .order_by(func.sum(RecipeDaily.count).desc())
    )
    return [
        {"id": k, "name": name, "kind": kind, "count": total}
        for k, name, kind, total in db.execute(stmt)
    ]


def clean_days(db):
    db.execute(delete(RecipeDaily).where(RecipeDaily.day < day(89)))
    db.commit()
