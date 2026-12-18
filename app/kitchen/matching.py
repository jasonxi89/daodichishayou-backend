"""Match structured recipes before consulting the legacy recommendation cache."""

from sqlalchemy import select
from app.kitchen.catalog import Catalog
from sqlalchemy.orm import Session

from app.kitchen.quality import PUBLIC, REVIEWED, document, normalize
from app.models import Recipe
from app.schemas import IngredientRecommendResponse
from app.services.recipe_search import recipe_to_dish

# Deliberately narrow. A substring match like 虾 in 小龙虾 is not an ingredient match.
_ALTERNATIVES = {
    "番茄": {"西红柿"},
    "西红柿": {"番茄"},
    "蛋清": {"鸡蛋"},
    "豆腐": {"嫩豆腐", "老豆腐"},
    "嫩豆腐": {"豆腐"},
    "老豆腐": {"豆腐"},
    "猪肉末": {"猪肉馅", "肉末"},
    "肉末": {"猪肉末", "猪肉馅"},
    "猪肉馅": {"肉末", "猪肉末"},
    "小排": {"排骨", "猪排骨"},
    "排骨": {"小排", "猪排骨"},
    "猪排骨": {"小排", "排骨"},
    "隔夜米饭": {"米饭", "剩饭"},
    "米饭": {"隔夜米饭", "剩饭"},
    "土豆片": {"土豆"},
    "黄瓜条": {"黄瓜"},
    "鸡腿肉": {"鸡腿"},
    "鸡腿": {"鸡腿肉"},
    "鲈鱼": {"鱼"},
    "草鱼": {"鱼"},
    "鸡腿/鸡翅": {"鸡腿", "鸡翅"},
    "培根/火腿": {"培根", "火腿"},
}


def managed_names(db: Session) -> set[str]:
    return Catalog(db).managed


def safe_suggestions(db, items, req):
    """Generic recommendations must have an expandable detail under the same policy."""
    catalog = Catalog(db)
    denied = set(catalog.muted if req.preferences else catalog.managed)
    return [dish for dish in items if normalize(dish.name) not in denied]


def match_pantry(
    db: Session,
    ingredients: list[str],
    count: int,
    exclude=(),
    *,
    name: str | None = None,
    allow_extra: bool = False,
) -> IngredientRecommendResponse | None:
    if not ingredients:
        return None
    policy = Catalog(db)
    have = {normalize(n) for n in ingredients}
    avoid = {normalize(n) for n in exclude or []}
    avoid_ids = {policy.active[n] for n in avoid if n in policy.active}
    stmt = select(Recipe).where(Recipe.catalog_state.in_(PUBLIC), Recipe.details_json.is_not(None))
    if name is not None:
        key = normalize(name)
        if key not in policy.active:
            return None
        stmt = stmt.where(Recipe.id == policy.active[key])
    stmt = stmt.order_by(Recipe.catalog_state.in_(REVIEWED).desc(), Recipe.id)
    matches = []
    for row in db.scalars(stmt):
        if not policy.visible(row) or row.id in avoid_ids or normalize(row.name) in avoid:
            continue
        doc = document(row)
        missing = [
            n
            for n in doc.main
            if normalize(n) not in have and not have.intersection(_ALTERNATIVES.get(normalize(n), ()))
        ]
        if len(missing) == len(doc.main) or len(missing) > (2 if allow_extra else 0):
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
        dish.extra_ingredients = missing or None
        matches.append(((len(missing), -len(doc.main)), dish))
    if not matches:
        return None
    matches.sort(key=lambda entry: entry[0])
    return IngredientRecommendResponse(
        dishes=[dish for _, dish in matches[:count]],
        input_ingredients=ingredients,
    )
