"""Match structured recipes before consulting the legacy recommendation cache."""

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from app.kitchen.quality import PUBLIC, REVIEWED, document, normalize
from app.models import Recipe
from app.schemas import IngredientRecommendResponse
from app.services.recipe_search import recipe_to_dish

# Deliberately narrow. A substring match like 虾 in 小龙虾 is not an ingredient match.
_ALTERNATIVES = {
    "番茄": {"西红柿"},
    "蛋清": {"鸡蛋"},
    "嫩豆腐": {"豆腐"},
    "老豆腐": {"豆腐"},
    "猪肉末": {"猪肉馅", "肉末"},
    "小排": {"排骨", "猪排骨"},
    "隔夜米饭": {"米饭", "剩饭"},
    "土豆片": {"土豆"},
    "黄瓜条": {"黄瓜"},
    "鸡腿肉": {"鸡腿"},
    "鸡腿/鸡翅": {"鸡腿", "鸡翅"},
    "培根/火腿": {"培根", "火腿"},
}


def managed_names(db: Session) -> set[str]:
    """A historic cached dish must never replace an edited or disabled publication."""
    rows = db.execute(
        select(Recipe.name, Recipe.source_url).where(
            or_(Recipe.list_source == "builtin", Recipe.catalog_state.in_((*REVIEWED, "hidden")))
        )
    )
    result = set()
    for name, url in rows:
        result.add(name)
        if url.startswith("builtin:"):
            result.add(url[8:])
    return result


def match_pantry(
    db: Session, ingredients: list[str], count: int, exclude=(), *, name: str | None = None
) -> IngredientRecommendResponse | None:
    if not ingredients:
        return None
    have = {normalize(n) for n in ingredients}
    stmt = select(Recipe).where(Recipe.catalog_state.in_(PUBLIC), Recipe.details_json.is_not(None))
    if name is not None:
        stmt = stmt.where(Recipe.name == name)
    if exclude:
        stmt = stmt.where(Recipe.name.notin_(exclude))
    # Consider each name once, including when an approved replacement no longer fits the pantry.
    stmt = stmt.order_by(Recipe.catalog_state.in_(REVIEWED).desc(), Recipe.id)
    seen = set()
    matches = []
    for row in db.scalars(stmt):
        if row.name in seen:
            continue
        seen.add(row.name)
        doc = document(row)
        if not doc.main or not all(
            normalize(n) in have or have.intersection(_ALTERNATIVES.get(n, ())) for n in doc.main
        ):
            continue
        try:
            dish = recipe_to_dish(row)
        except ValueError:
            continue
        if row.catalog_state == "premium":
            dish.summary = "精品 · 管理员已试做"
        elif row.catalog_state == "reviewed":
            dish.summary = "已审核"
        else:
            dish.summary = "内置参考 · 未试做"
        if doc.source == "llm":
            dish.summary += " · AI 辅助"
        if doc.minutes:
            dish.cook_time = f"约 {doc.minutes} 分钟"
        matches.append((len(doc.main), dish))
    if not matches:
        return None
    matches.sort(key=lambda entry: -entry[0])
    return IngredientRecommendResponse(
        dishes=[dish for _, dish in matches[:count]],
        input_ingredients=ingredients,
    )
