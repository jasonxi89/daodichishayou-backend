import logging
from contextlib import asynccontextmanager

from apscheduler.schedulers.background import BackgroundScheduler
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from sqlalchemy.exc import OperationalError
from fastapi.middleware.cors import CORSMiddleware

from app.config import (
    CRAWL_INTERVAL_HOURS,
    CRAWL_SCHEDULE_HOURS,
    CRAWL_USE_SMART_SCHEDULE,
    PREGEN_ENABLED,
    RECIPE_SCRAPE_ENABLED,
    RECIPE_SCRAPE_INTERVAL_DAYS,
)
from app.crawler.scheduler import (
    scheduled_crawl,
    scheduled_pregeneration,
    scheduled_recipe_scrape,
    seed_data,
)
from app.database import Base, engine, SessionLocal
from app.kitchen.assistant import daily_review
from app.kitchen.library import install_starters
from app.migrations.recipe_library import migrate_recipe_library
from app.routers import kitchen, rooms
from app.routers import admin, recipe, recommend, recommend_progressive, trending
from app.schemas import HealthResponse

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)

scheduler = BackgroundScheduler()


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Startup
    Base.metadata.create_all(bind=engine)
    from app.migrations.add_trend_freshness import migrate_trend_freshness
    # Required for current queries; a failed migration must fail startup.
    migrate_trend_freshness(engine)
    migrate_recipe_library(engine)
    try:
        from app.migrations.backfill_v1_9_0 import migrate_v1_9_0
        migrate_v1_9_0(engine)
    except Exception:
        logging.getLogger(__name__).warning(
            "v1.9.0 迁移失败，跳过继续启动", exc_info=True
        )
    try:
        from app.migrations.add_steps_source import migrate_steps_source
        migrate_steps_source(engine)
    except Exception:
        logging.getLogger(__name__).warning(
            "steps_source 迁移失败，跳过继续启动", exc_info=True
        )
    seed_data()
    with SessionLocal() as db:
        install_starters(db)
    scheduler.add_job(daily_review, "cron", hour=4, minute=15, timezone="Asia/Shanghai",
                      id="kitchen_review", replace_existing=True, max_instances=1)

    if CRAWL_USE_SMART_SCHEDULE:
        # 智能调度：在指定时间点执行（默认饭点前 + 早晚）
        for time_str in CRAWL_SCHEDULE_HOURS.split(","):
            time_str = time_str.strip()
            hour, minute = time_str.split(":")
            scheduler.add_job(
                scheduled_crawl,
                "cron",
                hour=int(hour),
                minute=int(minute),
                timezone="Asia/Shanghai",
                id=f"food_crawl_{time_str}",
                replace_existing=True,
            )
        logging.getLogger(__name__).info(
            "智能调度已启用: %s (CST)", CRAWL_SCHEDULE_HOURS
        )
    else:
        # 传统固定间隔模式
        scheduler.add_job(
            scheduled_crawl,
            "interval",
            hours=CRAWL_INTERVAL_HOURS,
            id="food_crawl",
            replace_existing=True,
        )

    if RECIPE_SCRAPE_ENABLED:
        scheduler.add_job(
            scheduled_recipe_scrape,
            "interval",
            days=RECIPE_SCRAPE_INTERVAL_DAYS,
            id="recipe_scrape",
            replace_existing=True,
        )
    if PREGEN_ENABLED:
        scheduler.add_job(
            scheduled_pregeneration,
            "cron",
            hour=3,
            minute=30,
            timezone="Asia/Shanghai",
            id="recommend_pregen",
            replace_existing=True,
            max_instances=1,
            coalesce=True,
            misfire_grace_time=3600,
        )
    scheduler.start()
    yield
    # Shutdown
    scheduler.shutdown(wait=False)


from app.config import APP_VERSION

app = FastAPI(
    title="到底吃啥哟 - 美食热度API",
    version=APP_VERSION,
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(trending.router)
app.include_router(recommend.router)
app.include_router(recommend_progressive.router)
app.include_router(recipe.router)
app.include_router(admin.router)
app.include_router(kitchen.router)
app.include_router(rooms.router)


@app.exception_handler(OperationalError)
async def database_busy(request, exc):
    # A SQLite read transaction upgraded during another writer can fail immediately.
    if "locked" not in str(exc.orig).lower() and "busy" not in str(exc.orig).lower():
        raise exc
    return JSONResponse(status_code=409 if request.method != "GET" else 503,
                        content={"detail":"数据正在更新，请刷新后重试"})


@app.middleware("http")
async def no_shared_cache(request, call_next):
    result = await call_next(request)
    if request.url.path.startswith(("/api/kitchen", "/api/meals", "/api/library")):
        result.headers["Cache-Control"] = "no-store"
    return result


@app.get("/api/health", response_model=HealthResponse)
def health_check():
    return HealthResponse(status="ok", version=APP_VERSION)
