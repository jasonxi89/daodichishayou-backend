"""Daily food digest: the model selects foods; observed data supplies the facts."""

import json
import logging
from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import ANTHROPIC_API_KEY, LLM_TIMEOUT_SECONDS
from app.models import FoodDigest
from app.schemas import FoodTrendOut
from app.services import llm
from app.services.trending import (
    BUSINESS_TIMEZONE,
    TREND_MAX_AGE,
    as_utc,
    business_day_bounds,
    business_day_start,
    get_trending_page,
    utc_now,
)

logger = logging.getLogger(__name__)

_SYSTEM_PROMPT = """从近 48 小时的美食热榜里选出 1 到 3 个不同的菜名，兼顾不同口味。
仅使用输入中的 name，原样返回。只输出 JSON，例如 {"food_names":["火锅"]}。
输入只有一段时间的观测。不要推测涨跌、天气或流行原因，不要生成摘要。"""


class _DigestSelection(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    food_names: list[str] = Field(min_length=1, max_length=3)


def _select_foods(items: list[FoodTrendOut], now: datetime, valid_until: datetime) -> list[str]:
    names = [item.canonical_name or item.food_name for item in items]
    fallback = names[:1]
    if not ANTHROPIC_API_KEY:
        return fallback
    remaining = (valid_until - utc_now()).total_seconds() - 1
    if remaining <= 0:
        return fallback

    evidence = {
        "as_of": as_utc(now).astimezone(BUSINESS_TIMEZONE).isoformat(),
        "timezone": "Asia/Shanghai",
        "window_hours": 48,
        "historical_comparison": None,
        "foods": [
            {"name": name, "heat_score": item.heat_score, "category": item.category,
             "observed_at": as_utc(item.updated_at).isoformat(), "sources": item.sources}
            for name, item in zip(names, items)
        ],
    }
    try:
        raw = llm.complete_text(
            _SYSTEM_PROMPT,
            json.dumps(evidence, ensure_ascii=False),
            single_attempt_timeout=min(LLM_TIMEOUT_SECONDS, remaining),
        )
        selected = _DigestSelection.model_validate(llm.parse_json_object(raw)).food_names
        if len(set(selected)) != len(selected) or not set(selected).issubset(names):
            raise ValueError("选菜含重复项或热榜以外的菜名")
        return selected
    # An SDK transport or close failure must not suppress verified ranking data.
    except (llm.LLMError, ValueError, OSError, RuntimeError) as exc:
        logger.warning("快报选菜不可用，使用热榜首项 (%s)", type(exc).__name__)
        return fallback


def generate_daily_digest(db: Session) -> FoodDigest | None:
    """Build a bounded, factual digest without reusing unverified snapshots/text."""
    now = utc_now()
    today = business_day_start(now)
    items = get_trending_page(db, limit=30, now=now).items
    if not items:
        logger.info("没有有效观测，跳过当日快报")
        return None

    top_items = items[:5]
    _, midnight = business_day_bounds(now)
    fallback_expiry = min(midnight, min(as_utc(item.updated_at) + TREND_MAX_AGE for item in top_items))
    picks = _select_foods(items, now, fallback_expiry)
    shown = top_items + [item for item in items[5:] if (item.canonical_name or item.food_name) in picks]
    valid_until = min(midnight, min(as_utc(item.updated_at) + TREND_MAX_AGE for item in shown))
    # A slow model may cross midnight or the observation cutoff.
    checked_at = utc_now()
    if valid_until <= checked_at:
        # An optional recommendation may have expired while the actual top five
        # are still usable. Keep the factual digest with its first-item fallback.
        picks = [top_items[0].canonical_name or top_items[0].food_name]
        valid_until = fallback_expiry
        if valid_until <= checked_at:
            return None

    top_foods = [item.canonical_name or item.food_name for item in top_items]
    scores = "、".join(f"{name}（{item.heat_score}）" for name, item in zip(top_foods, top_items))
    recommendation = f"这顿可以试试{'、'.join(picks)}。"
    stamp = as_utc(now).astimezone(BUSINESS_TIMEZONE).strftime("%m月%d日%H:%M")
    summary = f"近 48 小时热度靠前的有{scores}。{recommendation}（截至北京时间{stamp}）"

    digest = db.scalar(select(FoodDigest).where(FoodDigest.digest_date == today))
    if digest is None:
        digest = FoodDigest(digest_date=today)
        db.add(digest)
    digest.summary = summary
    digest.top_foods = json.dumps(top_foods, ensure_ascii=False)
    digest.recommendation = recommendation
    digest.valid_until = valid_until
    digest.updated_at = utc_now()
    db.commit()
    db.refresh(digest)
    return digest
