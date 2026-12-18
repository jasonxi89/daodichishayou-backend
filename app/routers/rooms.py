"""Small, expiring meal invitations. Guests never receive another participant's ballot."""

import hashlib
import json
import secrets
from datetime import timedelta
from typing import Literal
from fastapi import APIRouter, Depends, Header, HTTPException
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import update, delete
from sqlalchemy.orm import Session

from app.database import get_db
from app.models import MealRoom
from app.services.trending import utc_now, as_utc
from app.kitchen.library import pack

router = APIRouter(prefix="/api/meals", tags=["meal invitations"])


class Invite(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    kind: Literal["duo", "family"]
    foods: list[str] = Field(min_length=1, max_length=30)
    votes: list[Literal[-1, 0, 1]] = Field(default_factory=list, max_length=30)


class Reply(BaseModel):
    model_config = ConfigDict(extra="forbid")
    votes: list[Literal[-1, 0, 1]] = Field(default_factory=list, max_length=30)
    order: list[int] = Field(default_factory=list, max_length=30)
    people: int = Field(1, ge=1, le=12)
    revision: int | None = Field(None, ge=0)
    order_token: str | None = Field(None, min_length=32, max_length=64, pattern="^[A-Za-z0-9_-]+$")


def hashed(code):
    return hashlib.sha256(code.encode()).hexdigest()


def load_room(db, code):
    room = db.get(MealRoom, code)
    if not room or as_utc(room.expires_at) <= utc_now():
        raise HTTPException(410, "邀请已失效")
    return room, json.loads(room.payload)


def is_owner(room, key):
    return secrets.compare_digest(room.owner_hash, hashed(key))


def view(room, data, owner=False):
    info = dict(
        kind=room.kind,
        foods=data["foods"],
        expires_at=as_utc(room.expires_at),
        result=data.get("result"),
        closed="result" in data,
    )
    if owner and room.kind == "family":
        info["orders"] = list(data["orders"].values())
        info["revision"] = room.revision
    if room.kind == "family" and info["closed"]:
        info["people"] = sum(order["people"] for order in data["orders"].values())
    return info


@router.post("")
def invite(body: Invite, db: Session = Depends(get_db)):
    foods = body.foods
    if len(set(foods)) != len(foods) or any(not n or len(n) > 40 for n in foods):
        raise HTTPException(422, "菜名过长或重复")
    if (body.kind == "duo" and len(body.votes) != len(foods)) or (body.kind == "family" and body.votes):
        raise HTTPException(422, "选项数量不一致")
    owner = secrets.token_urlsafe(32)
    room = MealRoom(
        id=secrets.token_urlsafe(24),
        owner_hash=hashed(owner),
        kind=body.kind,
        expires_at=utc_now() + timedelta(hours=2 if body.kind == "duo" else 24),
        payload=pack({"foods": foods, "votes": body.votes, "orders": {}}),
    )
    db.add(room)
    db.commit()
    return {"code": room.id, "owner": owner, **view(room, json.loads(room.payload), True)}


@router.get("/{code}")
def room_state(code: str, db: Session = Depends(get_db), x_meal_key: str = Header("")):
    room, data = load_room(db, code)
    owner = is_owner(room, x_meal_key)
    result = view(room, data, owner)
    if not owner and room.kind == "family" and not result["closed"]:
        # A guest can persist this random token *before* the first write. An HTTP
        # retry with the same token cannot inflate the head count.
        result["order_token"] = secrets.token_urlsafe(24)
    return result


def commit(db, room, data):
    updated = db.execute(
        update(MealRoom)
        .where(
            MealRoom.id == room.id, MealRoom.revision == room.revision, MealRoom.expires_at > utc_now()
        )
        .values(payload=pack(data), revision=room.revision + 1)
        .execution_options(synchronize_session=False)
    )
    if updated.rowcount != 1:
        db.rollback()
        raise HTTPException(409, "菜单刚被更新，请重试")
    db.commit()


@router.post("/{code}/reply")
def reply(code: str, body: Reply, db: Session = Depends(get_db), x_meal_key: str = Header("")):
    room, data = load_room(db, code)
    if "result" in data:
        raise HTTPException(409, "这一餐已经定了")
    if x_meal_key and is_owner(room, x_meal_key):
        raise HTTPException(403, "发起人不能代替受邀人提交")
    foods = data["foods"]
    if room.kind == "duo":
        if len(body.votes) != len(foods):
            raise HTTPException(422, "请确认每一项")
        ranks = [(a + b, i) for i, (a, b) in enumerate(zip(data["votes"], body.votes)) if min(a, b) >= 0]
        best = max((n for n, _ in ranks), default=None)
        choices = [foods[i] for n, i in ranks if n == best]
        data["result"] = [secrets.choice(choices)] if choices else []
        data.pop("votes")
        commit(db, room, data)
        return view(room, data)
    if not body.order or any(i < 0 or i >= len(foods) for i in body.order):
        raise HTTPException(422, "请选择菜单上的菜")
    if x_meal_key and hashed(x_meal_key) not in data["orders"]:
        raise HTTPException(403, "点菜凭证无效")
    key = x_meal_key or body.order_token or secrets.token_urlsafe(24)
    participant = hashed(key)
    if participant not in data["orders"] and len(data["orders"]) >= 20:
        raise HTTPException(409, "点菜人数已满")
    if not x_meal_key and participant in data["orders"]:
        return {**view(room, data), "guest": key}
    data["orders"][participant] = {
        "people": body.people,
        "foods": list(dict.fromkeys(foods[i] for i in body.order)),
    }
    commit(db, room, data)
    return {**view(room, data), "guest": key}


@router.post("/{code}/close")
def close(code: str, body: Reply, db: Session = Depends(get_db), x_meal_key: str = Header("")):
    room, data = load_room(db, code)
    if not is_owner(room, x_meal_key):
        raise HTTPException(403, "只允许发起人操作")
    if body.revision != room.revision:
        raise HTTPException(409, "点单有更新，请重新核对后确认")
    if (
        room.kind != "family"
        or "result" in data
        or not body.order
        or any(i < 0 or i >= len(data["foods"]) for i in body.order)
    ):
        raise HTTPException(409, "无法确认这份菜单")
    data["result"] = list(dict.fromkeys(data["foods"][i] for i in body.order))
    commit(db, room, data)
    return view(room, data, True)


@router.delete("/{code}")
def revoke(code: str, db: Session = Depends(get_db), x_meal_key: str = Header("")):
    room, _ = load_room(db, code)
    if not is_owner(room, x_meal_key):
        raise HTTPException(403, "只允许发起人撤销")
    db.execute(delete(MealRoom).where(MealRoom.id == code))
    db.commit()
    return {"revoked": True}
