import json
import logging
from datetime import date, datetime, time, timedelta, timezone

from fastapi import APIRouter, Depends, Query
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import ANTHROPIC_API_KEY
from app.database import get_db
from app.owner import authorize
from app.models import CategoryNote, FoodDigest, FoodTrend, FoodTrendSnapshot
from app.schemas import (
    AnnotatedCategoriesResponse,
    AnnotatedCategory,
    CrawlResult,
    FoodDigestOut,
    FoodTrendImport,
    FoodTrendOut,
    TrendHistoryResponse,
    TrendingResponse,
)
from app.services import llm
from app.services.trending import as_utc, business_day_start, get_trending_page, utc_now

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/trending", tags=["trending"])


@router.get("", response_model=TrendingResponse)
def get_trending(
    limit: int = Query(20, ge=1, le=200),
    offset: int = Query(0, ge=0),
    source: str | None = Query(None),
    category: str | None = Query(None),
    aggregate: bool = Query(True, description="按 canonical_name 聚合去重"),
    db: Session = Depends(get_db),
):
    return get_trending_page(db, limit, offset, source, category, aggregate)


@router.get("/categories", response_model=list[str])
def get_categories(db: Session = Depends(get_db)):
    rows = (
        db.execute(
            select(FoodTrend.category)
            .where(FoodTrend.category.is_not(None))
            .distinct()
        )
        .scalars()
        .all()
    )
    return sorted(rows)


CATEGORY_NOTES_PROMPT = """你是一位中文文案高手。为每个美食分类写一句 4-6 个字的俏皮小注，用在菜单格子的分类名下方。
风格参考（已定稿，勿改动这些示例本身）：随便→大厨看着办、家常下饭→妈妈味道、嗦粉吃面→一碗入魂、火锅烫涮→咕嘟咕嘟、烧烤撸串→滋滋冒油、奶茶续命→快乐水源、深夜食堂→灯火可亲。
要求：每条 4-6 个中文字，贴合分类气质，不含 emoji、标点、英文。
返回格式（纯JSON，无markdown）：{"分类名1": "小注1", "分类名2": "小注2"}"""


def generate_category_notes_via_llm(categories: list[str]) -> dict[str, str]:
    """Synchronously generate menu-cell notes for the given categories."""
    categories_text = "、".join(f"「{category}」" for category in categories)
    user_prompt = f"请为这些分类各写一条小注：{categories_text}。"
    data = llm.parse_json_object(
        llm.complete_text(CATEGORY_NOTES_PROMPT, user_prompt)
    )
    return {k: v for k, v in data.items() if isinstance(v, str) and v.strip()}


@router.get("/categories/annotated", response_model=AnnotatedCategoriesResponse)
async def get_categories_annotated(db: Session = Depends(get_db)):
    """分类列表 + 菜单格小注；缺失的小注用 LLM 一次性补齐入库，失败时 note 为 null。"""
    names = sorted(
        db.execute(
            select(FoodTrend.category)
            .where(FoodTrend.category.is_not(None))
            .distinct()
        )
        .scalars()
        .all()
    )
    notes: dict[str, str] = {
        row.category: row.note
        for row in db.query(CategoryNote).filter(CategoryNote.category.in_(names))
    }
    missing = [name for name in names if name not in notes]
    if missing and ANTHROPIC_API_KEY:
        try:
            generated = await llm.run_realtime(
                generate_category_notes_via_llm, missing
            )
            for category in missing:
                note = (generated.get(category) or "").strip()[:20]
                if note:
                    db.add(CategoryNote(category=category, note=note))
                    notes[category] = note
            db.commit()
        except (llm.LLMError, json.JSONDecodeError) as e:
            db.rollback()
            logger.warning("分类小注生成失败，本次返回 null: %s", e)
    return AnnotatedCategoriesResponse(
        categories=[
            AnnotatedCategory(name=name, note=notes.get(name)) for name in names
        ]
    )


@router.get("/sources", response_model=list[str])
def get_sources(db: Session = Depends(get_db)):
    rows = db.execute(select(FoodTrend.source).distinct()).scalars().all()
    return sorted(rows)


@router.post("/crawl", dependencies=[Depends(authorize)], response_model=list[CrawlResult])
def trigger_crawl(db: Session = Depends(get_db)):
    from app.crawler.scheduler import run_all_crawlers

    results = run_all_crawlers(db)
    return results


@router.post("/import", dependencies=[Depends(authorize)], response_model=list[FoodTrendOut])
def import_data(
    items: list[FoodTrendImport],
    db: Session = Depends(get_db),
):
    created = []
    for item in items:
        existing = db.execute(
            select(FoodTrend).where(
                FoodTrend.food_name == item.food_name,
                FoodTrend.source == item.source,
            )
        ).scalar_one_or_none()

        if existing:
            existing.heat_score = item.heat_score
            existing.post_count = item.post_count
            existing.category = item.category
            existing.image_url = item.image_url
            existing.updated_at = datetime.now(timezone.utc)
            existing.observed_at = existing.updated_at
            existing.trend_type = None
            existing.trend_context = None
            created.append(existing)
        else:
            record = FoodTrend(**item.model_dump())
            db.add(record)
            db.flush()
            created.append(record)

    db.commit()
    for r in created:
        db.refresh(r)
    return created


@router.get("/digest", response_model=FoodDigestOut | None)
def get_digest(
    target_date: date | None = Query(None, alias="date"),
    db: Session = Depends(get_db),
):
    """默认只返回仍有效的北京时间当日快报；显式 date 可查询历史归档。"""
    if target_date is None:
        now = utc_now()
        digest = db.execute(
            select(FoodDigest).where(
                FoodDigest.digest_date == business_day_start(now),
                FoodDigest.valid_until > now,
            )
        ).scalar_one_or_none()
    else:
        target_dt = datetime.combine(target_date, time.min)
        digest = db.execute(
            select(FoodDigest).where(FoodDigest.digest_date == target_dt)
        ).scalar_one_or_none()

    if not digest:
        return None

    return FoodDigestOut(
        id=digest.id,
        digest_date=digest.digest_date,
        summary=digest.summary,
        top_foods=json.loads(digest.top_foods),
        recommendation=digest.recommendation,
        updated_at=digest.updated_at,
        valid_until=as_utc(digest.valid_until) if digest.valid_until else None,
    )


@router.get("/history/{food_name}", response_model=TrendHistoryResponse)
def get_food_history(
    food_name: str,
    days: int = Query(7, ge=1, le=90),
    include_legacy: bool = Query(False, description="包含没有采集时间的旧快照"),
    db: Session = Depends(get_db),
):
    """按北京时间查询最近 N 个自然日，同一天的多个来源全部保留。"""
    today = business_day_start(utc_now())
    query = select(FoodTrendSnapshot).where(
        FoodTrendSnapshot.food_name == food_name,
        FoodTrendSnapshot.snapshot_date >= today - timedelta(days=days - 1),
        FoodTrendSnapshot.snapshot_date < today + timedelta(days=1),
        FoodTrendSnapshot.source != "manual",
    )
    if not include_legacy:
        query = query.where(FoodTrendSnapshot.observed_at.is_not(None))
    snapshots = db.scalars(query.order_by(
        FoodTrendSnapshot.snapshot_date.desc(),
        FoodTrendSnapshot.heat_score.desc(),
        FoodTrendSnapshot.id,
    )).all()
    return TrendHistoryResponse(food_name=food_name, history=snapshots)
