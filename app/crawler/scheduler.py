import json
import logging
from datetime import datetime, timezone

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app.crawler.ai_extractor import ExtractedFoodItem, extract_foods_from_titles
from app.crawler.base import BaseCrawler, FoodTrendItem
from app.crawler.baidu_suggest import BaiduSuggestCrawler
from app.crawler.dailyhot import DailyHotCrawler
from app.crawler.pregen import run_pregeneration
from app.crawler.recipe_base import RecipeItem
from app.crawler.toutiao import ToutiaoCrawler
from app.crawler.xiachufang import XiachufangScraper
from app.database import SessionLocal
from app.models import AIDiscoveredFood, CrawlLog, FoodAlias, FoodTrend, FoodTrendSnapshot, Recipe
from app.schemas import CrawlResult
from app.services.trending import TREND_MAX_AGE, as_utc, business_day_bounds, business_day_start, fresh_trend_filters, utc_now

logger = logging.getLogger(__name__)

ALL_CRAWLERS: list[BaseCrawler] = [
    ToutiaoCrawler(),
    BaiduSuggestCrawler(),
    DailyHotCrawler(),
]

# 内置种子数据：热门食物列表（首次启动时导入）
SEED_FOODS: list[FoodTrendItem] = [
    FoodTrendItem("麻辣烫", heat_score=95, post_count=50000, category="小吃"),
    FoodTrendItem("螺蛳粉", heat_score=92, post_count=45000, category="小吃"),
    FoodTrendItem("火锅", heat_score=90, post_count=80000, category="正餐"),
    FoodTrendItem("烤肉", heat_score=88, post_count=60000, category="正餐"),
    FoodTrendItem("奶茶", heat_score=87, post_count=70000, category="饮品"),
    FoodTrendItem("炸鸡", heat_score=85, post_count=40000, category="小吃"),
    FoodTrendItem("寿司", heat_score=83, post_count=35000, category="日料"),
    FoodTrendItem("披萨", heat_score=80, post_count=30000, category="西餐"),
    FoodTrendItem("酸菜鱼", heat_score=82, post_count=38000, category="正餐"),
    FoodTrendItem("烧烤", heat_score=86, post_count=55000, category="小吃"),
    FoodTrendItem("煲仔饭", heat_score=78, post_count=25000, category="正餐"),
    FoodTrendItem("冒菜", heat_score=76, post_count=22000, category="小吃"),
    FoodTrendItem("拉面", heat_score=79, post_count=28000, category="正餐"),
    FoodTrendItem("咖啡", heat_score=84, post_count=65000, category="饮品"),
    FoodTrendItem("蛋糕", heat_score=81, post_count=42000, category="甜品"),
    FoodTrendItem("冰淇淋", heat_score=77, post_count=33000, category="甜品"),
    FoodTrendItem("饺子", heat_score=75, post_count=20000, category="正餐"),
    FoodTrendItem("汉堡", heat_score=74, post_count=18000, category="西餐"),
    FoodTrendItem("麻辣香锅", heat_score=89, post_count=48000, category="正餐"),
    FoodTrendItem("小龙虾", heat_score=91, post_count=52000, category="小吃"),
]


def _save_items(db: Session, source: str, items: list[FoodTrendItem]) -> int:
    """保存爬取结果到数据库，返回保存条数。"""
    count = 0
    observed_at = utc_now()
    for item in items:
        existing = db.execute(
            select(FoodTrend).where(
                FoodTrend.food_name == item.food_name,
                FoodTrend.source == source,
            )
        ).scalar_one_or_none()

        if existing:
            existing.heat_score = item.heat_score
            existing.post_count = item.post_count
            existing.category = item.category or existing.category
            existing.image_url = item.image_url or existing.image_url
            existing.updated_at = datetime.now(timezone.utc)
            existing.observed_at = observed_at
            existing.trend_type = None
            existing.trend_context = None
        else:
            db.add(
                FoodTrend(
                    food_name=item.food_name,
                    source=source,
                    heat_score=item.heat_score,
                    post_count=item.post_count,
                    category=item.category,
                    image_url=item.image_url,
                    observed_at=observed_at,
                )
            )
        count += 1
    db.commit()
    return count


def _unique_foods(items: list[FoodTrendItem]) -> list[FoodTrendItem]:
    """同一来源在一批中重复报菜名时，保留热度最高的完整记录。"""
    by_name: dict[str, FoodTrendItem] = {}
    for item in items:
        saved = by_name.get(item.food_name)
        if saved is None or (item.heat_score, item.post_count) > (saved.heat_score, saved.post_count):
            by_name[item.food_name] = item
    return list(by_name.values())


def run_all_crawlers(db: Session) -> list[CrawlResult]:
    """执行所有爬虫并保存结果，最后用 AI 提取未匹配标题中的食物。"""
    results: list[CrawlResult] = []
    all_unmatched: list[str] = []

    for crawler in ALL_CRAWLERS:
        source = crawler.get_source_name()
        try:
            items = _unique_foods(crawler.crawl())
            if source == "baidu_suggest":
                _save_candidates(db, items)
                saved = len(items)
                message = f"百度候选写入 ai_discovered_foods: {saved} 条"
            else:
                saved = _save_items(db, source, items)
                message = f"抓取完成，保存{saved}条"
            all_unmatched.extend(crawler.unmatched_titles)
            db.add(
                CrawlLog(source=source, status="success", items_count=saved)
            )
            db.commit()
            results.append(
                CrawlResult(
                    source=source,
                    status="success",
                    items_count=saved,
                    message=message,
                )
            )
            logger.info("爬虫 %s 完成: %d 条", source, saved)
        except Exception as e:
            db.rollback()
            db.add(
                CrawlLog(
                    source=source,
                    status="failed",
                    items_count=0,
                    error_message=str(e)[:500],
                )
            )
            db.commit()
            results.append(
                CrawlResult(
                    source=source,
                    status="failed",
                    items_count=0,
                    message=f"抓取失败: {e}",
                )
            )
            logger.error("爬虫 %s 失败: %s", source, e, exc_info=True)

    # AI 智能提取：从未匹配标题中发现新食物
    try:
        if all_unmatched:
            ai_items = extract_foods_from_titles(all_unmatched)
            if ai_items:
                saved = _save_extracted_items(db, ai_items)
                _save_ai_discoveries_from_extracted(db, ai_items)
                db.add(
                    CrawlLog(source="ai_extract", status="success", items_count=saved)
                )
                db.commit()
                results.append(
                    CrawlResult(
                        source="ai_extract",
                        status="success",
                        items_count=saved,
                        message=f"AI提取完成，发现{saved}种新食物",
                    )
                )
                logger.info("AI 提取完成: %d 种新食物", saved)
            else:
                results.append(
                    CrawlResult(
                        source="ai_extract",
                        status="success",
                        items_count=0,
                        message="AI提取完成，未发现新食物",
                    )
                )
    except Exception as e:
        db.rollback()
        db.add(
            CrawlLog(
                source="ai_extract",
                status="failed",
                items_count=0,
                error_message=str(e)[:500],
            )
        )
        db.commit()
        results.append(
            CrawlResult(
                source="ai_extract",
                status="failed",
                items_count=0,
                message=f"AI提取失败: {e}",
            )
        )
        logger.error("AI 提取失败: %s", e, exc_info=True)

    # 候选词晋级：baidu_suggest 候选 + 其他源佐证 → 进主表
    try:
        _promote_candidates(db)
    except Exception:
        db.rollback()
        logger.error("候选词晋级失败", exc_info=True)

    # A failed snapshot must not poison the session used by the digest.
    try:
        _save_daily_snapshot(db)
    except Exception:
        db.rollback()
        logger.exception("保存快照失败，继续生成快报")

    # 生成 AI 趋势快报
    try:
        from app.crawler.ai_digest import generate_daily_digest
        generate_daily_digest(db)
    except Exception:
        db.rollback()
        logger.error("AI 趋势快报生成失败", exc_info=True)

    return results


def _save_daily_snapshot(db: Session) -> None:
    """仅记录北京时间当天实际观测到的数据，不把旧热度复制成新快照。"""
    # snapshot_date 是 DateTime 列：必须用 datetime 而非裸 date 做比较，
    # 否则 SQLite 绑定成 '2026-07-17' 与存储值 '...00:00:00.000000' 永不相等，
    # 存在性检查落空导致同日重复插入撞 UNIQUE（与 ai_digest.py 同一模式）
    now = utc_now()
    today = business_day_start(now)
    day_start, _ = business_day_bounds(now)
    all_trends = db.scalars(select(FoodTrend).where(
        *fresh_trend_filters(now), FoodTrend.observed_at >= day_start,
    )).all()

    for trend in all_trends:
        existing = db.execute(
            select(FoodTrendSnapshot).where(
                FoodTrendSnapshot.snapshot_date == today,
                FoodTrendSnapshot.food_name == trend.food_name,
                FoodTrendSnapshot.source == trend.source,
            )
        ).scalar_one_or_none()

        if existing:
            existing.heat_score = trend.heat_score
            existing.category = trend.category
            existing.observed_at = trend.observed_at
        else:
            db.add(FoodTrendSnapshot(
                snapshot_date=today,
                food_name=trend.food_name,
                heat_score=trend.heat_score,
                source=trend.source,
                category=trend.category,
                observed_at=trend.observed_at,
            ))

    db.commit()
    logger.info("今日热度快照已保存: %s, %d 条", today, len(all_trends))


def _save_extracted_items(db: Session, items: list[ExtractedFoodItem]) -> int:
    """把 AI 提取的 ExtractedFoodItem 写入 food_trends (source='ai_extract')。

    同时处理：
    - 若 canonical_of != name → 插入 food_aliases (created_by='ai')
    - food_trends.canonical_name 写入 canonical_of
    - trend_type/trend_context 写入对应列
    """
    count = 0
    observed_at = utc_now()
    for item in items:
        if item.canonical_of and item.canonical_of != item.name:
            existing_alias = db.execute(
                select(FoodAlias).where(FoodAlias.alias_name == item.name)
            ).scalar_one_or_none()
            if not existing_alias:
                db.add(FoodAlias(
                    alias_name=item.name,
                    canonical_name=item.canonical_of,
                    created_by="ai",
                ))

        existing = db.execute(
            select(FoodTrend).where(
                FoodTrend.food_name == item.name,
                FoodTrend.source == "ai_extract",
            )
        ).scalar_one_or_none()

        canonical = item.canonical_of or item.name

        if existing:
            existing.category = item.category or existing.category
            existing.canonical_name = canonical
            existing.trend_type = item.trend_type
            existing.trend_context = item.trend_context
            existing.updated_at = datetime.now(timezone.utc)
            existing.observed_at = observed_at
        else:
            db.add(FoodTrend(
                food_name=item.name,
                source="ai_extract",
                heat_score=50,
                post_count=0,
                category=item.category,
                canonical_name=canonical,
                trend_type=item.trend_type,
                trend_context=item.trend_context,
                observed_at=observed_at,
            ))
        count += 1

    db.commit()
    return count


def _save_ai_discoveries_from_extracted(
    db: Session, items: list[ExtractedFoodItem]
) -> None:
    """记录 AI 发现的新食物到 ai_discovered_foods 表。"""
    for item in items:
        existing = db.execute(
            select(AIDiscoveredFood).where(
                AIDiscoveredFood.food_name == item.name
            )
        ).scalar_one_or_none()
        if existing:
            existing.discovery_count += 1
        else:
            db.add(AIDiscoveredFood(
                food_name=item.name,
                category=item.category,
            ))
    db.commit()


def _save_candidates(db: Session, items: list[FoodTrendItem]) -> None:
    """把候选源（如 baidu_suggest）的 items 写入 ai_discovered_foods，不入主表。"""
    observed_at = utc_now()
    for item in items:
        existing = db.execute(
            select(AIDiscoveredFood).where(AIDiscoveredFood.food_name == item.food_name)
        ).scalar_one_or_none()
        if existing:
            existing.discovery_count += 1
            existing.baidu_observed_at = observed_at
        else:
            db.add(AIDiscoveredFood(
                food_name=item.food_name,
                baidu_observed_at=observed_at,
                category=item.category,
            ))
    db.commit()


def _promote_candidates(db: Session) -> None:
    """把有其他源佐证的候选词晋级到 food_trends（source='baidu_suggest'）。"""
    now = utc_now()
    pending = db.scalars(select(AIDiscoveredFood).where(
        AIDiscoveredFood.baidu_observed_at > now - TREND_MAX_AGE,
        AIDiscoveredFood.baidu_observed_at <= now,
    )).all()
    for candidate in pending:
        corroboration = db.execute(
            select(FoodTrend).where(
                *fresh_trend_filters(now),
                FoodTrend.food_name == candidate.food_name,
                FoodTrend.source != "baidu_suggest",
            ).order_by(FoodTrend.heat_score.desc(), FoodTrend.observed_at.desc()).limit(1)
        ).scalar_one_or_none()

        if corroboration is None:
            continue

        existing_bs = db.execute(
            select(FoodTrend).where(
                FoodTrend.food_name == candidate.food_name,
                FoodTrend.source == "baidu_suggest",
            )
        ).scalar_one_or_none()
        new_score = int(corroboration.heat_score * 0.8)
        observed = candidate.baidu_observed_at
        if existing_bs:
            if existing_bs.observed_at and as_utc(existing_bs.observed_at) >= as_utc(observed):
                continue
            existing_bs.heat_score = new_score
            existing_bs.canonical_name = corroboration.canonical_name or candidate.food_name
            existing_bs.updated_at = datetime.now(timezone.utc)
            existing_bs.observed_at = observed
        else:
            db.add(FoodTrend(
                food_name=candidate.food_name,
                source="baidu_suggest",
                heat_score=new_score,
                post_count=candidate.discovery_count,
                category=candidate.category,
                canonical_name=corroboration.canonical_name or candidate.food_name,
                observed_at=observed,
            ))
        candidate.promoted_to_trends = True

    db.commit()


def seed_data() -> None:
    """首次启动时导入种子数据（如果数据库为空）。"""
    db = SessionLocal()
    try:
        count = db.execute(select(FoodTrend.id).limit(1)).scalar()
        if count is not None:
            logger.info("数据库已有数据，跳过种子导入")
            return
        _save_items(db, "manual", SEED_FOODS)
        logger.info("种子数据导入完成: %d 条", len(SEED_FOODS))
    finally:
        db.close()


def _save_recipes(db: Session, items: list[RecipeItem]) -> int:
    """保存菜谱到数据库，按 source_url 去重，返回保存条数。"""
    count = 0
    for item in items:
        existing = db.execute(
            select(Recipe).where(Recipe.source_url == item.source_url)
        ).scalar_one_or_none()

        ingredients_json = (
            json.dumps(item.ingredients, ensure_ascii=False)
            if item.ingredients
            else None
        )
        steps_json = (
            json.dumps(item.steps, ensure_ascii=False)
            if item.steps
            else None
        )

        if existing:
            values = dict(
                name=item.name, rating=item.rating, made_count=item.made_count,
                image_url=item.image_url or existing.image_url, author=item.author or existing.author,
                ingredients_json=ingredients_json or existing.ingredients_json,
                ingredients_text=item.ingredients_text or existing.ingredients_text,
                category=item.category or existing.category,
                list_source=item.list_source or existing.list_source,
                updated_at=datetime.now(timezone.utc),
            )
            if steps_json:
                values.update(steps_source="scraped", steps_json=steps_json)
            saved=db.execute(update(Recipe).where(
                Recipe.id==existing.id,Recipe.catalog_state=="standard",Recipe.revision==0,
                Recipe.draft_revision.is_(None),
            ).values(**values).execution_options(synchronize_session=False))
            if not saved.rowcount:
                continue
        else:
            db.add(
                Recipe(
                    name=item.name,
                    source_url=item.source_url,
                    rating=item.rating,
                    made_count=item.made_count,
                    image_url=item.image_url,
                    author=item.author,
                    ingredients_json=ingredients_json,
                    ingredients_text=item.ingredients_text,
                    steps_json=steps_json,
                    steps_source="scraped" if steps_json else None,
                    category=item.category,
                    list_source=item.list_source,
                )
            )
        count += 1
    db.commit()
    return count


def run_recipe_scrapers(db: Session) -> list[CrawlResult]:
    """执行菜谱爬虫并保存结果。"""
    results: list[CrawlResult] = []

    # Collect existing URLs to skip
    existing_urls = {
        row[0]
        for row in db.execute(select(Recipe.source_url)).all()
    }

    scraper = XiachufangScraper()
    source = scraper.get_source_name()
    try:
        items = scraper.scrape(existing_urls=existing_urls)
        saved = _save_recipes(db, items)
        db.add(CrawlLog(source=source, status="success", items_count=saved))
        db.commit()
        results.append(
            CrawlResult(
                source=source,
                status="success",
                items_count=saved,
                message=f"菜谱爬取完成，保存{saved}条",
            )
        )
        logger.info("菜谱爬虫 %s 完成: %d 条", source, saved)
    except Exception as e:
        db.add(
            CrawlLog(
                source=source,
                status="failed",
                items_count=0,
                error_message=str(e)[:500],
            )
        )
        db.commit()
        results.append(
            CrawlResult(
                source=source,
                status="failed",
                items_count=0,
                message=f"菜谱爬取失败: {e}",
            )
        )
        logger.error("菜谱爬虫 %s 失败: %s", source, e, exc_info=True)

    return results


def scheduled_recipe_scrape() -> None:
    """菜谱定时爬取入口。"""
    db = SessionLocal()
    try:
        run_recipe_scrapers(db)
    finally:
        db.close()


def scheduled_crawl() -> None:
    """定时任务入口：创建独立 session 并执行爬虫。"""
    db = SessionLocal()
    try:
        run_all_crawlers(db)
    finally:
        db.close()


def scheduled_pregeneration() -> int:
    """Run recommendation pre-generation without leaking errors to APScheduler."""
    db = SessionLocal()
    try:
        return run_pregeneration(db)
    except Exception:
        db.rollback()
        logger.exception("推荐预生成定时任务失败")
        return 0
    finally:
        db.close()
