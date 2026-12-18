import logging

from fastapi import APIRouter, Depends, Header, HTTPException, Query
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from app.config import RECIPE_SCRAPE_ENABLED
from app.crawler.scheduler import run_recipe_scrapers
from app.database import get_db
from app.owner import authorize
from app.kitchen.catalog import Catalog
from app.kitchen.quality import PUBLIC, REVIEWED, problems, document
from app.models import Recipe
from app.schemas import CrawlResult, RecipeOut, RecipeSearchResponse

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/recipes", tags=["recipes"])


def _view(row: Recipe) -> RecipeOut:
    card = RecipeOut.model_validate(row)
    if row.steps_source == "llm":
        return card.model_copy(update={"rating": None, "made_count": 0, "author": None})
    return card


@router.get("/search", response_model=RecipeSearchResponse)
def search_recipes(
    ingredients: str | None = Query(None, description="逗号分隔的食材列表"),
    name: str | None = Query(None, description="菜名关键词（模糊匹配）"),
    limit: int = Query(10, ge=1, le=50),
    db: Session = Depends(get_db),
):
    """按菜名或食材搜索菜谱。给了 name 走名称模糊匹配，否则按食材匹配。"""
    if name:
        return _search_by_name(db, name, limit)
    if ingredients is not None:
        return _search_by_ingredients(db, ingredients, limit)
    raise HTTPException(
        status_code=422,
        detail="搜索菜谱必须提供 name 或 ingredients 参数之一",
    )


def _search_by_name(db: Session, name: str, limit: int) -> RecipeSearchResponse:
    """优先准确且完整的做法。保留旧客户端的模糊搜索能力。"""
    stmt = select(Recipe).where(
        Recipe.catalog_state.in_(PUBLIC), Catalog(db).legacy_filter(db),
        Recipe.name.contains(name.strip(), autoescape=True),
    ).order_by(
        (Recipe.name == name.strip()).desc(),
        Recipe.catalog_state.in_(REVIEWED).desc(),
        (Recipe.list_source == "builtin").desc(),
        func.coalesce(Recipe.rating, 0).desc(), Recipe.made_count.desc(), Recipe.id,
    )
    ready, incomplete = [], []
    for row in db.scalars(stmt):
        (incomplete if problems(document(row)) else ready).append(row)
        if len(ready) == limit:
            break
    results = [_view(r) for r in (ready + incomplete)[:limit]]
    return RecipeSearchResponse(total=len(results), items=results)


def _search_by_ingredients(
    db: Session, ingredients: str, limit: int
) -> RecipeSearchResponse:
    """按食材搜索菜谱，按匹配数+评分+做过数排序。"""
    ingredient_list = [
        ing.strip() for ing in ingredients.split(",") if ing.strip()
    ]
    if not ingredient_list:
        return RecipeSearchResponse(total=0, items=[])

    # Build match count expression: count how many ingredients match
    match_cases = [
        func.iif(
            Recipe.ingredients_text.contains(ing, autoescape=True), 1, 0
        )
        for ing in ingredient_list
    ]
    match_count = sum(match_cases)

    # Filter: at least one ingredient matches
    conditions = [
        Recipe.ingredients_text.contains(ing, autoescape=True)
        for ing in ingredient_list
    ]
    stmt = (
        select(Recipe, match_count.label("match_count"))
        .where(Recipe.catalog_state.in_(PUBLIC), Catalog(db).legacy_filter(db), or_(*conditions))
        .order_by(
            match_count.desc(),
            func.coalesce(Recipe.rating, 0).desc(),
            Recipe.made_count.desc(),
        )
        .limit(limit)
    )

    rows = db.execute(stmt).all()
    total = len(rows)
    items = [_view(row[0]) for row in rows]

    return RecipeSearchResponse(total=total, items=items)


@router.get("", response_model=RecipeSearchResponse)
def list_recipes(
    limit: int = Query(20, ge=1, le=100),
    offset: int = Query(0, ge=0),
    category: str | None = Query(None),
    min_rating: float | None = Query(None, ge=0, le=10),
    db: Session = Depends(get_db),
):
    """浏览/筛选菜谱列表。"""
    stmt = select(Recipe).where(Recipe.catalog_state.in_(PUBLIC), Catalog(db).legacy_filter(db))

    if category:
        stmt = stmt.where(Recipe.category == category)
    if min_rating is not None:
        stmt = stmt.where(Recipe.rating >= min_rating)

    count_stmt = select(func.count()).select_from(stmt.subquery())
    total = db.execute(count_stmt).scalar() or 0

    stmt = stmt.order_by(
        func.coalesce(Recipe.rating, 0).desc(),
        Recipe.made_count.desc(),
    ).offset(offset).limit(limit)

    recipes = db.execute(stmt).scalars().all()
    items = [_view(r) for r in recipes]

    return RecipeSearchResponse(total=total, items=items)


@router.post("/scrape", response_model=list[CrawlResult])
def trigger_recipe_scrape(db: Session = Depends(get_db), authorization: str = Header("")):
    """手动触发菜谱爬取；默认禁用，需显式授权后开启。"""
    if not RECIPE_SCRAPE_ENABLED:
        raise HTTPException(status_code=403, detail="Recipe scraping is disabled")
    authorize(authorization)
    return run_recipe_scrapers(db)
