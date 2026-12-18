"""Shared, observation-based ranking for the API and daily digest.

Metadata edits must never renew a food's place on the current leaderboard.
Legacy rows without an observation time stay archived until observed again.
"""

from datetime import datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models import FoodTrend
from app.schemas import FoodTrendOut, TrendingResponse

TREND_MAX_AGE = timedelta(hours=48)
BUSINESS_TIMEZONE = ZoneInfo("Asia/Shanghai")


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def as_utc(value: datetime) -> datetime:
    # SQLite returns naive datetimes even for DateTime(timezone=True).
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def business_day_start(now: datetime) -> datetime:
    """Naive midnight business-date key, matching the existing SQLite columns."""
    return datetime.combine(as_utc(now).astimezone(BUSINESS_TIMEZONE).date(), time.min)


def business_day_bounds(now: datetime) -> tuple[datetime, datetime]:
    start = business_day_start(now).replace(tzinfo=BUSINESS_TIMEZONE).astimezone(timezone.utc)
    return start, start + timedelta(days=1)


def fresh_trend_filters(now: datetime):
    now = as_utc(now)
    return (
        FoodTrend.observed_at > now - TREND_MAX_AGE,
        FoodTrend.observed_at <= now,
        FoodTrend.source != "manual",
    )


def _group_key():
    return func.coalesce(func.nullif(FoodTrend.canonical_name, ""), FoodTrend.food_name)


def _raw_item(row: FoodTrend) -> FoodTrendOut:
    return FoodTrendOut.model_validate(row).model_copy(update={"updated_at": as_utc(row.observed_at)})


def _aggregated_item(canonical: str, rows: list[FoodTrend]) -> FoodTrendOut:
    top = max(rows, key=lambda row: (row.heat_score, as_utc(row.observed_at), -row.id))
    return FoodTrendOut(
        id=top.id,
        food_name=top.food_name,
        source=top.source,
        heat_score=top.heat_score,
        post_count=sum(row.post_count for row in rows),
        category=top.category,
        image_url=top.image_url,
        updated_at=as_utc(top.observed_at),
        canonical_name=canonical,
        aliases=sorted({row.food_name for row in rows}),
        sources=sorted({row.source for row in rows}),
        trend_type=top.trend_type,
        trend_context=top.trend_context,
    )


def get_trending_page(
    db: Session,
    limit: int = 20,
    offset: int = 0,
    source: str | None = None,
    category: str | None = None,
    aggregate: bool = True,
    *,
    now: datetime | None = None,
) -> TrendingResponse:
    """Filter before counting, grouping and pagination; never fill with old rows."""
    now = as_utc(now or utc_now())
    filters = list(fresh_trend_filters(now))
    if source:
        filters.append(FoodTrend.source == source)
    if category:
        filters.append(FoodTrend.category == category)

    if not aggregate:
        total = db.scalar(select(func.count(FoodTrend.id)).where(*filters)) or 0
        rows = db.scalars(
            select(FoodTrend).where(*filters)
            .order_by(FoodTrend.heat_score.desc(), FoodTrend.observed_at.desc(), FoodTrend.id)
            .offset(offset).limit(limit)
        ).all()
        return TrendingResponse(total=total, items=[_raw_item(row) for row in rows])

    group_key = _group_key()
    max_heat = func.max(FoodTrend.heat_score).label("max_heat")
    first_id = func.min(FoodTrend.id).label("first_id")
    grouped = select(group_key.label("canonical"), max_heat, first_id).where(*filters).group_by(group_key)
    total = db.scalar(select(func.count()).select_from(grouped.subquery())) or 0
    page = grouped.order_by(max_heat.desc(), first_id).offset(offset).limit(limit).subquery()

    # Select page keys and their eligible details in one SQL statement. A
    # concurrent crawl/alias edit must not leave a previously selected group
    # without rows, or replace its evidence between those two reads.
    details = db.execute(
        select(FoodTrend, page.c.canonical)
        .join(page, group_key == page.c.canonical)
        .where(*filters)
        .order_by(page.c.max_heat.desc(), page.c.first_id, FoodTrend.id)
    )
    groups: dict[str, list[FoodTrend]] = {}
    for row, canonical in details:
        groups.setdefault(canonical, []).append(row)
    return TrendingResponse(total=total, items=[_aggregated_item(key, rows) for key, rows in groups.items()])
