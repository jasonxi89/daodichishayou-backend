"""Shared checks for ingestion, temporary suggestions, review and serving."""

import json
import re
import unicodedata
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, ValidationError

from app.models import Recipe
from app.schemas import RecommendedDish

PUBLIC = ("standard", "reviewed", "premium")
REVIEWED = ("reviewed", "premium")
SOURCES = Literal["original", "scraped", "llm", "unknown", "editor", "builtin"]


def normalize(name: str) -> str:
    return "".join(unicodedata.normalize("NFKC", name or "").casefold().split())


def clean(value: str) -> str:
    return " ".join((value or "").split())


def parse(raw, default):
    try:
        return json.loads(raw) if raw else default
    except (TypeError, ValueError):
        return default


class Ingredient(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    name: str = Field(min_length=1, max_length=150)
    amount: str = Field(default="", max_length=80)


class Document(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    name: str = Field(min_length=1, max_length=200)
    ingredients: list[Ingredient] = Field(default_factory=list, max_length=80)
    steps: list[str] = Field(default_factory=list, max_length=60)
    main: list[str] = Field(default_factory=list, max_length=30)
    aliases: list[str] = Field(default_factory=list, max_length=15)
    servings: int | None = Field(None, ge=1, le=20)
    minutes: int | None = Field(None, ge=1, le=1440)
    role: Literal["主菜", "配菜", "汤", "主食", "单品"] = "单品"
    source: SOURCES = "unknown"

    @field_validator("steps", "main", "aliases")
    @classmethod
    def check_lengths(cls, values, info):
        cap = 800 if info.field_name == "steps" else 100
        if any(not v or len(v) > cap for v in values):
            raise ValueError("内容为空或过长")
        return list(dict.fromkeys(clean(v) for v in values))


def document(row: Recipe) -> Document:
    raw = parse(row.ingredients_json, [])
    ingredients = []
    for entry in raw if isinstance(raw, list) else []:
        name = entry.get("name") if isinstance(entry, dict) else entry
        amount = entry.get("amount") if isinstance(entry, dict) else ""
        if isinstance(name, str) and name.strip():
            ingredients.append(Ingredient(name=clean(name)[:150], amount=str(amount or "")[:80]))
    if not ingredients:
        ingredients = [Ingredient(name=w[:150]) for w in (row.ingredients_text or "").split()]
    raw = parse(row.steps_json, [])
    steps = [s.get("text") if isinstance(s, dict) else s for s in raw] if isinstance(raw, list) else []
    meta = parse(row.details_json, {})
    common = dict(
        name=clean(row.name)[:200] or "未命名",
        ingredients=ingredients[:80],
        steps=[clean(s)[:800] for s in steps if isinstance(s, str) and s.strip()][:60],
        source=row.steps_source
        if row.steps_source in ("llm", "scraped", "builtin", "editor", "original")
        else "unknown",
    )
    extras = {
        k: meta[k]
        for k in ("main", "aliases", "minutes", "servings", "role")
        if isinstance(meta, dict) and k in meta
    }
    try:
        return Document(**common, **extras)
    except ValidationError as err:
        # Older imports can contain malformed optional metadata. Keep valid fields editable.
        for issue in err.errors():
            extras.pop(issue["loc"][0], None)
        return Document(**common, **extras)


INVALID = re.compile(
    r"^(?:适量|随意|随便|暂无.*|看图|见图|见视频|详见视频|同上|待补充|略|无|参考图片|unknown|null)$",
    re.I,
)
DANGER = re.compile(
    r"(生吃|生食|半生|三分熟|五分熟).{0,6}(猪肉|鸡肉|鸡胸|鸡腿|豆角|四季豆|肉馅)|"
    r"(鸡肉|鸡胸|鸡腿|猪肉|肉馅|四季豆|豆角).{0,10}(生吃|半生|三分熟|五分熟|生拌)|"
    r"油烧至冒烟|生拌(四季豆|豆角)|野生蘑菇|河豚|发芽土豆|生鸡肉刺身|新鲜黄花菜直接|生腌(虾|蟹)"
)
MAIN_GROUPS = {
    "鸡肉": ("鸡肉", "鸡腿", "鸡胸", "鸡块", "鸡翅", "鸡丁", "整鸡", "鸡柳", "鸡排", "鸡全翅"),
    "牛肉": ("牛肉", "牛腩", "牛排", "牛腱", "肥牛", "牛里脊", "牛肋条", "牛尾", "牛腱子"),
    "鸡蛋": ("鸡蛋", "全蛋", "蛋液", "蛋清", "蛋黄", "蛋白", "土鸡蛋"),
    "花生": ("花生",),
    "虾仁": ("虾",),
    "牛奶": ("牛奶", "鲜奶", "纯奶", "奶或水"),
    "土豆": ("土豆", "马铃薯"),
    "豆腐": ("豆腐",),
    "杏仁": ("杏仁", "巴旦木"),
    "番茄": ("番茄", "西红柿"),
    "黄瓜": ("黄瓜", "青瓜"),
    "猪肉": (
        "猪肉",
        "里脊",
        "五花",
        "猪里脊",
        "肉馅",
        "肉末",
        "猪绞肉",
        "瘦肉",
        "肉丝",
        "梅花肉",
        "前腿肉",
        "排骨",
        "后腿肉",
        "猪肩",
    ),
}


def missing_mains(doc: Document) -> list[str]:
    body = " ".join([doc.name, *(_CAUTION.sub("", step) for step in doc.steps)])
    compounds = r"花生油|花生酱|番茄酱|豆腐乳|鸡肉粉|牛肉粉调味料|杏仁油"
    body = re.sub(compounds, "", body)
    names = re.sub(compounds, "", " ".join(i.name for i in doc.ingredients))
    return [
        label
        for label, words in MAIN_GROUPS.items()
        if label in body and not any(w in names for w in words)
    ]


# Remove only the specifically negated phrase. A warning must not mask a later instruction.
_CAUTION = re.compile(
    r"(?:不要|不可|切忌|避免|禁止|严禁|勿用|勿食|不能|勿|不得|不宜|切勿)"
    r"(?:将|把|让|食用|使用)?(?:油烧至冒烟|发芽土豆|野生蘑菇|生吃|半生|生食|生拌|三分熟|五分熟|生腌)"
)
_RAW = re.compile(r"鸡胸|鸡腿|鸡肉|鸡翅|整鸡|猪肉|肉馅|肉末|五花肉|猪里脊|排骨|肉丝|梅花肉|前腿肉")
_COOKED = re.compile(
    r"熟透|全熟|熟制|彻底煮熟|完全熟|[烧烤炒煎煮蒸炸焖炖卤煨烫]熟|中心温度[^。，]{0,15}(?:7[1-9]|[89]\d)"
)


def raw_meat(name):
    return _RAW.search(name) and not re.search(r"熟制|熟[鸡猪牛]|肉松|鸡肉肠|午餐肉|熟卤", name)


def problems(doc: Document, *, strict: bool = False) -> list[str]:
    issues = []
    if doc.name == "未命名":
        issues.append("缺菜名")
    if not doc.ingredients:
        issues.append("缺用料")
    if not doc.steps:
        issues.append("缺步骤")
    values = [i.name for i in doc.ingredients] + doc.steps
    if any(not re.search(r"[一-鿿A-Za-z]", v) or INVALID.match(v) for v in values):
        issues.append("含占位符")
    if any(DANGER.search(v) for v in [doc.name, *(i.name for i in doc.ingredients)]) or any(
        DANGER.search(_CAUTION.sub("", step)) for step in doc.steps
    ):
        issues.append("有高风险食材或未熟做法，需修改")
    if any(re.match(r"^(?:[-−负]|0+(?:\.0+)?(?:\s*[^.\d]|$))", i.amount) for i in doc.ingredients):
        issues.append("用量应为正数")
    if any(not any(n in i.name for i in doc.ingredients) for n in doc.main):
        issues.append("主料不在用料表")
    if strict:
        if len(doc.steps) < 2:
            issues.append("需要分步说明")
        absent = missing_mains(doc)
        if absent:
            issues.append("菜名或步骤提到未列的主料：" + "、".join(absent))
        for ingredient in doc.ingredients:
            match = re.match(r"(\d+(?:\.\d+)?)\s*(克|g|勺)", ingredient.amount, re.I)
            if match and float(match[1]) / (doc.servings or 1) >= (100 if match[2] == "勺" else 1000):
                issues.append("用量过大，请按家用份量核对")
                break
        text = " ".join(doc.steps)
        if any(raw_meat(i.name) for i in doc.ingredients) and not _COOKED.search(text):
            issues.append("需写明熟透要求")
    return issues


def for_dish(dish: RecommendedDish, expected: str) -> Document:
    if normalize(dish.name) != normalize(expected):
        raise ValueError("生成菜名与目标不符")
    lines = []
    for value in dish.ingredients:
        parts = value.strip().split(None, 1)
        if not parts:
            raise ValueError("缺用料")
        lines.append(Ingredient(name=parts[0], amount=parts[1] if len(parts) == 2 else ""))
    doc = Document(name=expected, steps=dish.steps, ingredients=lines, source="llm")
    errors = problems(doc)
    if errors:
        raise ValueError("、".join(errors))
    return doc


def check_generated(dish: RecommendedDish, expected: str) -> RecommendedDish:
    for_dish(dish, expected)
    return dish
