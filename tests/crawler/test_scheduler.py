import pytest
from unittest.mock import MagicMock, patch


def test_seed_data_inserts_when_empty(db):
    from app.crawler.scheduler import seed_data, SEED_FOODS
    from app.models import FoodTrend
    from sqlalchemy import select
    from unittest.mock import patch

    # Patch SessionLocal to use our test db
    with patch("app.crawler.scheduler.SessionLocal", return_value=db):
        seed_data()

    count = db.execute(select(FoodTrend)).scalars().all()
    assert len(count) == len(SEED_FOODS)


def test_seed_data_idempotent(db):
    from app.crawler.scheduler import seed_data, SEED_FOODS
    from app.models import FoodTrend
    from sqlalchemy import select

    with patch("app.crawler.scheduler.SessionLocal", return_value=db):
        seed_data()
        seed_data()  # Second call should skip

    items = db.execute(select(FoodTrend)).scalars().all()
    assert len(items) == len(SEED_FOODS)


def test_save_items_inserts_new(db):
    from app.crawler.base import FoodTrendItem
    from app.crawler.scheduler import _save_items
    from app.models import FoodTrend
    from sqlalchemy import select

    items = [
        FoodTrendItem("新食物1", heat_score=80, post_count=1000, category="小吃"),
        FoodTrendItem("新食物2", heat_score=70, post_count=500),
    ]
    count = _save_items(db, "test_source", items)
    assert count == 2

    saved = db.execute(select(FoodTrend)).scalars().all()
    assert len(saved) == 2


def test_save_items_updates_existing(db):
    from app.crawler.base import FoodTrendItem
    from app.crawler.scheduler import _save_items
    from app.models import FoodTrend
    from sqlalchemy import select

    # Insert first
    _save_items(db, "toutiao", [FoodTrendItem("火锅", heat_score=80)])
    # Update
    _save_items(db, "toutiao", [FoodTrendItem("火锅", heat_score=95)])

    item = db.execute(select(FoodTrend).where(FoodTrend.food_name == "火锅")).scalar_one()
    assert item.heat_score == 95


def test_save_items_preserves_null_fields(db):
    from app.crawler.base import FoodTrendItem
    from app.crawler.scheduler import _save_items
    from app.models import FoodTrend
    from sqlalchemy import select

    # Insert with category
    _save_items(db, "toutiao", [FoodTrendItem("火锅", heat_score=80, category="正餐")])
    # Update without category (None) - should keep existing
    _save_items(db, "toutiao", [FoodTrendItem("火锅", heat_score=95, category=None)])

    item = db.execute(select(FoodTrend).where(FoodTrend.food_name == "火锅")).scalar_one()
    assert item.category == "正餐"  # preserved from first insert


def test_run_all_crawlers_exception_isolation(db):
    from app.crawler.scheduler import run_all_crawlers
    from app.crawler.base import BaseCrawler, FoodTrendItem

    class FailingCrawler(BaseCrawler):
        def get_source_name(self): return "failing"
        def crawl(self): raise RuntimeError("Network error")

    class SucceedingCrawler(BaseCrawler):
        def get_source_name(self): return "succeeding"
        def crawl(self): return [FoodTrendItem("火锅", heat_score=90)]

    with patch("app.crawler.scheduler.ALL_CRAWLERS", [FailingCrawler(), SucceedingCrawler()]):
        results = run_all_crawlers(db)

    assert len(results) == 2
    failing = next(r for r in results if r.source == "failing")
    succeeding = next(r for r in results if r.source == "succeeding")
    assert failing.status == "failed"
    assert succeeding.status == "success"


def test_run_all_crawlers_saves_crawl_log(db):
    from app.crawler.scheduler import run_all_crawlers
    from app.crawler.base import BaseCrawler, FoodTrendItem
    from app.models import CrawlLog
    from sqlalchemy import select

    class MockCrawler(BaseCrawler):
        def get_source_name(self): return "mock"
        def crawl(self): return [FoodTrendItem("测试", heat_score=50)]

    with patch("app.crawler.scheduler.ALL_CRAWLERS", [MockCrawler()]):
        run_all_crawlers(db)

    logs = db.execute(select(CrawlLog)).scalars().all()
    assert len(logs) == 1
    assert logs[0].source == "mock"
    assert logs[0].status == "success"


def test_run_all_crawlers_returns_results(db):
    from app.crawler.scheduler import run_all_crawlers
    from app.crawler.base import BaseCrawler, FoodTrendItem

    class MockCrawler(BaseCrawler):
        def get_source_name(self): return "mock"
        def crawl(self): return [FoodTrendItem("炸鸡", heat_score=85)]

    with patch("app.crawler.scheduler.ALL_CRAWLERS", [MockCrawler()]):
        results = run_all_crawlers(db)

    assert len(results) == 1
    assert results[0].status == "success"
    assert results[0].items_count == 1


def test_scheduled_crawl_uses_session():
    from app.crawler.scheduler import scheduled_crawl

    with patch("app.crawler.scheduler.SessionLocal") as mock_session_cls:
        mock_db = MagicMock()
        mock_session_cls.return_value = mock_db
        with patch("app.crawler.scheduler.run_all_crawlers") as mock_run:
            mock_run.return_value = []
            scheduled_crawl()
            mock_run.assert_called_once_with(mock_db)
            mock_db.close.assert_called_once()


def test_seed_data_skips_if_data_exists(db):
    from app.crawler.scheduler import seed_data, _save_items
    from app.crawler.base import FoodTrendItem
    from app.models import FoodTrend
    from sqlalchemy import select

    # Pre-populate
    _save_items(db, "manual", [FoodTrendItem("已有数据", heat_score=50)])

    with patch("app.crawler.scheduler.SessionLocal", return_value=db):
        seed_data()

    # Should only have 1 item, not 1 + SEED_FOODS
    items = db.execute(select(FoodTrend)).scalars().all()
    assert len(items) == 1


def test_save_items_empty_list(db):
    from app.crawler.scheduler import _save_items
    count = _save_items(db, "test", [])
    assert count == 0


def test_run_all_crawlers_failed_log(db):
    from app.crawler.scheduler import run_all_crawlers
    from app.crawler.base import BaseCrawler
    from app.models import CrawlLog
    from sqlalchemy import select

    class BrokenCrawler(BaseCrawler):
        def get_source_name(self): return "broken"
        def crawl(self): raise ValueError("something broke")

    with patch("app.crawler.scheduler.ALL_CRAWLERS", [BrokenCrawler()]):
        results = run_all_crawlers(db)

    logs = db.execute(select(CrawlLog)).scalars().all()
    assert logs[0].status == "failed"
    assert "something broke" in logs[0].error_message


def test_run_all_crawlers_collects_unmatched(db):
    """Crawlers with unmatched titles trigger AI extraction."""
    from app.crawler.scheduler import run_all_crawlers
    from app.crawler.base import BaseCrawler, FoodTrendItem

    class UnmatchedCrawler(BaseCrawler):
        def get_source_name(self): return "unmatched_test"
        def crawl(self):
            self.unmatched_titles = ["酱香拿铁火了", "天气预报"]
            return [FoodTrendItem("火锅", heat_score=90)]

    from app.crawler.ai_extractor import ExtractedFoodItem
    ai_items = [ExtractedFoodItem(name="酱香拿铁", category="饮品")]
    with patch("app.crawler.scheduler.ALL_CRAWLERS", [UnmatchedCrawler()]), \
         patch("app.crawler.scheduler.extract_foods_from_titles", return_value=ai_items):
        results = run_all_crawlers(db)

    sources = {r.source for r in results}
    assert "unmatched_test" in sources
    assert "ai_extract" in sources
    ai_result = next(r for r in results if r.source == "ai_extract")
    assert ai_result.status == "success"
    assert ai_result.items_count == 1


def test_run_all_crawlers_ai_extract_failure_isolated(db):
    """AI extraction failure should not affect crawler results."""
    from app.crawler.scheduler import run_all_crawlers
    from app.crawler.base import BaseCrawler, FoodTrendItem

    class UnmatchedCrawler(BaseCrawler):
        def get_source_name(self): return "ok_crawler"
        def crawl(self):
            self.unmatched_titles = ["something"]
            return [FoodTrendItem("火锅", heat_score=90)]

    with patch("app.crawler.scheduler.ALL_CRAWLERS", [UnmatchedCrawler()]), \
         patch("app.crawler.scheduler.extract_foods_from_titles", side_effect=RuntimeError("AI broken")):
        results = run_all_crawlers(db)

    ok = next(r for r in results if r.source == "ok_crawler")
    assert ok.status == "success"
    ai = next(r for r in results if r.source == "ai_extract")
    assert ai.status == "failed"


def test_run_all_crawlers_no_ai_when_no_unmatched(db):
    """No AI extraction when all titles matched."""
    from app.crawler.scheduler import run_all_crawlers
    from app.crawler.base import BaseCrawler, FoodTrendItem

    class MatchedCrawler(BaseCrawler):
        def get_source_name(self): return "matched"
        def crawl(self): return [FoodTrendItem("火锅", heat_score=90)]

    with patch("app.crawler.scheduler.ALL_CRAWLERS", [MatchedCrawler()]), \
         patch("app.crawler.scheduler.extract_foods_from_titles") as mock_ai:
        results = run_all_crawlers(db)

    mock_ai.assert_not_called()
    assert all(r.source != "ai_extract" for r in results)


def test_save_recipes_inserts_new(db):
    from app.crawler.scheduler import _save_recipes
    from app.crawler.recipe_base import RecipeItem
    from app.models import Recipe
    from sqlalchemy import select

    items = [
        RecipeItem(
            name="番茄炒蛋",
            source_url="https://example.com/r/1",
            rating=8.9,
            made_count=1000,
            ingredients=[{"name": "番茄"}, {"name": "鸡蛋"}],
            ingredients_text="番茄 鸡蛋",
            steps=[{"text": "切番茄"}, {"text": "炒蛋"}],
            category="honor",
            list_source="xiachufang",
        ),
    ]
    count = _save_recipes(db, items)
    assert count == 1

    saved = db.execute(select(Recipe)).scalars().all()
    assert len(saved) == 1
    assert saved[0].name == "番茄炒蛋"
    assert saved[0].ingredients_text == "番茄 鸡蛋"


def test_save_recipes_updates_existing(db):
    from app.crawler.scheduler import _save_recipes
    from app.crawler.recipe_base import RecipeItem
    from app.models import Recipe
    from sqlalchemy import select

    item1 = RecipeItem(
        name="番茄炒蛋",
        source_url="https://example.com/r/1",
        rating=8.0,
        made_count=500,
    )
    _save_recipes(db, [item1])

    item2 = RecipeItem(
        name="番茄炒蛋(升级版)",
        source_url="https://example.com/r/1",
        rating=9.0,
        made_count=2000,
        author="新厨师",
    )
    _save_recipes(db, [item2])

    recipe = db.execute(select(Recipe)).scalar_one()
    assert recipe.name == "番茄炒蛋(升级版)"
    assert recipe.rating == 9.0
    assert recipe.author == "新厨师"


def test_save_recipes_preserves_null_fields(db):
    from app.crawler.scheduler import _save_recipes
    from app.crawler.recipe_base import RecipeItem
    from app.models import Recipe
    from sqlalchemy import select

    _save_recipes(db, [RecipeItem(
        name="菜",
        source_url="https://example.com/r/1",
        author="老厨师",
        category="honor",
    )])
    # Update without author/category
    _save_recipes(db, [RecipeItem(
        name="菜更新",
        source_url="https://example.com/r/1",
    )])

    recipe = db.execute(select(Recipe)).scalar_one()
    assert recipe.author == "老厨师"  # preserved
    assert recipe.category == "honor"  # preserved


def test_save_recipes_empty_list(db):
    from app.crawler.scheduler import _save_recipes
    count = _save_recipes(db, [])
    assert count == 0


def test_run_recipe_scrapers_success(db):
    from app.crawler.scheduler import run_recipe_scrapers
    from app.crawler.recipe_base import RecipeItem

    mock_items = [RecipeItem(name="测试菜", source_url="https://example.com/r/1", rating=9.0)]

    with patch("app.crawler.scheduler.XiachufangScraper") as MockScraper:
        instance = MockScraper.return_value
        instance.get_source_name.return_value = "xiachufang"
        instance.scrape.return_value = mock_items
        results = run_recipe_scrapers(db)

    assert len(results) == 1
    assert results[0].status == "success"
    assert results[0].items_count == 1


def test_run_recipe_scrapers_failure(db):
    from app.crawler.scheduler import run_recipe_scrapers

    with patch("app.crawler.scheduler.XiachufangScraper") as MockScraper:
        instance = MockScraper.return_value
        instance.get_source_name.return_value = "xiachufang"
        instance.scrape.side_effect = RuntimeError("Network down")
        results = run_recipe_scrapers(db)

    assert len(results) == 1
    assert results[0].status == "failed"
    assert "Network down" in results[0].message


def test_run_recipe_scrapers_passes_existing_urls(db):
    from app.crawler.scheduler import run_recipe_scrapers
    from app.models import Recipe

    # Pre-populate a recipe
    db.add(Recipe(name="已有菜", source_url="https://example.com/existing"))
    db.commit()

    with patch("app.crawler.scheduler.XiachufangScraper") as MockScraper:
        instance = MockScraper.return_value
        instance.get_source_name.return_value = "xiachufang"
        instance.scrape.return_value = []
        run_recipe_scrapers(db)
        call_kwargs = instance.scrape.call_args
        existing_urls = call_kwargs.kwargs.get("existing_urls") or call_kwargs[1].get("existing_urls")
        assert "https://example.com/existing" in existing_urls


def test_scheduled_recipe_scrape_uses_session():
    from app.crawler.scheduler import scheduled_recipe_scrape

    with patch("app.crawler.scheduler.SessionLocal") as mock_cls:
        mock_db = MagicMock()
        mock_cls.return_value = mock_db
        with patch("app.crawler.scheduler.run_recipe_scrapers") as mock_run:
            mock_run.return_value = []
            scheduled_recipe_scrape()
            mock_run.assert_called_once_with(mock_db)
            mock_db.close.assert_called_once()


def test_save_daily_snapshot_second_run_same_day_updates(db, sample_trends):
    """同一天第二次运行必须更新已有快照，而不是重复插入撞 UNIQUE 崩溃。

    回归测试：snapshot_date 为 DateTime 列，用裸 date 对象做 == 比较时
    SQLite 绑定成 '2026-07-17'，与存储值 '2026-07-17 00:00:00.000000'
    永远不相等 → 存在性检查全部落空 → 全量重插 → IntegrityError。
    """
    from sqlalchemy import select
    from app.crawler.scheduler import _save_daily_snapshot
    from app.models import FoodTrend, FoodTrendSnapshot

    _save_daily_snapshot(db)
    first_count = len(db.execute(select(FoodTrendSnapshot)).scalars().all())
    assert first_count == len([row for row in sample_trends if row.source != "manual"])

    # 模拟第二次爬虫后热度变化
    trend = db.execute(
        select(FoodTrend).where(
            FoodTrend.food_name == "火锅", FoodTrend.source == "toutiao"
        )
    ).scalar_one()
    trend.heat_score = 99
    db.commit()

    _save_daily_snapshot(db)  # 修复前此处抛 IntegrityError

    snapshots = db.execute(select(FoodTrendSnapshot)).scalars().all()
    assert len(snapshots) == first_count  # 不重复插入
    updated = db.execute(
        select(FoodTrendSnapshot).where(
            FoodTrendSnapshot.food_name == "火锅",
            FoodTrendSnapshot.source == "toutiao",
        )
    ).scalar_one()
    assert updated.heat_score == 99  # 同日保留最新热度


def test_duplicate_titles_do_not_stop_later_sources(db):
    from sqlalchemy import select
    from app.crawler.base import FoodTrendItem
    from app.crawler.scheduler import run_all_crawlers
    from app.models import FoodTrend

    first = MagicMock(unmatched_titles=[])
    first.get_source_name.return_value = "toutiao"
    first.crawl.return_value = [
        FoodTrendItem("火锅", heat_score=90, post_count=20),
        FoodTrendItem("火锅", heat_score=40, post_count=800),
    ]
    second = MagicMock(unmatched_titles=[])
    second.get_source_name.return_value = "dailyhot"
    second.crawl.return_value = [FoodTrendItem("奶茶", heat_score=70)]

    with patch("app.crawler.scheduler.ALL_CRAWLERS", [first, second]):
        results = run_all_crawlers(db)

    assert [(r.status, r.items_count) for r in results] == [("success", 1), ("success", 1)]
    rows = db.scalars(select(FoodTrend).order_by(FoodTrend.id)).all()
    assert [(row.food_name, row.heat_score, row.post_count) for row in rows] == [
        ("火锅", 90, 20), ("奶茶", 70, 0),
    ]


def test_flush_failure_rolls_back_before_logging_and_continuing(db):
    from sqlalchemy import select
    from app.crawler import scheduler
    from app.crawler.base import FoodTrendItem
    from app.models import CrawlLog, FoodTrend, FoodDigest

    bad = MagicMock(unmatched_titles=[])
    bad.get_source_name.return_value = "bad-source"
    good = MagicMock(unmatched_titles=[])
    good.get_source_name.return_value = "dailyhot"
    good.crawl.return_value = [FoodTrendItem("鸡蛋羹", heat_score=80)]
    save = scheduler._save_items

    def fail_first(session, name, items):
        if name == "bad-source":
            session.add_all([FoodTrend(source=name, food_name="重复") for _ in range(2)])
            session.flush()
        return save(session, name, items)

    with patch.object(scheduler, "ALL_CRAWLERS", [bad, good]), \
         patch.object(scheduler, "_save_items", side_effect=fail_first):
        results = scheduler.run_all_crawlers(db)

    assert [result.status for result in results] == ["failed", "success"]
    assert db.scalars(select(CrawlLog.status).order_by(CrawlLog.id)).all() == ["failed", "success"]
    assert db.scalars(select(FoodTrend.food_name)).all() == ["鸡蛋羹"]
    assert "鸡蛋羹" in db.scalar(select(FoodDigest.summary))


def test_failure_in_snapshot_does_not_prevent_digest(db, sample_trends):
    from sqlalchemy import select
    from app.crawler import scheduler
    from app.models import FoodDigest

    with patch.object(scheduler, "ALL_CRAWLERS", []), \
         patch.object(scheduler, "_save_daily_snapshot", side_effect=RuntimeError("failure")):
        scheduler.run_all_crawlers(db)
    assert db.scalar(select(FoodDigest.valid_until)) is not None
