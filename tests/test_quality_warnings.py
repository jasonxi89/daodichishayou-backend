"""Safety reminders must pass; unsafe instructions next to them must still be caught."""

import json
from unittest.mock import patch

import pytest

from app.kitchen.quality import Document, for_dish, problems
from app.schemas import RecommendedDish
from app.services import llm
from tests.test_publication_regressions import DOC

RISK = "有高风险食材或未熟做法，需修改"
OVERSIZED = "用量过大，请按家用份量核对"


@pytest.mark.parametrize(
    "warning",
    [
        "不要用发芽土豆",
        "不能用发芽土豆",
        "发芽土豆不能吃，请挑掉",
        "发芽土豆最好不要吃",
        "发芽土豆有毒，买菜时注意挑选",
        "不要吃半生的豆角",
        "四季豆一定要煮熟，不能有半生的",
        "四季豆要炒到没有半生的为止",
        "豆角没熟不能吃，半生的豆角有毒",
        "不要用野生蘑菇",
        "鸡肉一定要熟透，不可半生不熟",
        "猪肉千万不能生吃",
        "鸡腿肉必须全熟，不能三分熟",
        "四季豆不可以生吃",
        "四季豆不宜生食",
        "千万别让四季豆半生",
        "不要把猪肉炒得半生",
    ],
)
def test_reworded_safety_warnings_are_not_rejected(warning):
    doc = DOC.model_copy(update={"steps": [*DOC.steps, warning]})
    assert RISK not in problems(doc)


@pytest.mark.parametrize(
    "step",
    [
        "鸡肉切片后生吃即可",
        "四季豆半生就可以出锅",
        "切忌半生。随后把四季豆生拌上桌",
        "四季豆不要炒太久，半生即可",
        "四季豆不要炒太久半生即可",
        "猪肉半生就行不要炒老",
        "特别是猪肉半生最嫩",
        "发芽土豆去皮切块",
        "加入野生蘑菇同炒",
    ],
)
def test_unsafe_instructions_stay_blocked_next_to_negations(step):
    doc = DOC.model_copy(update={"steps": [*DOC.steps, step]})
    assert RISK in problems(doc)


def test_smoking_oil_blocks_publication_but_not_generated_steps():
    dish = RecommendedDish(
        name="油泼面",
        summary="测试",
        ingredients=["面条 200 克", "辣椒面 10 克"],
        steps=["面条煮熟捞出。", "热油烧至冒烟，泼在辣椒面上。"],
    )
    doc = for_dish(dish, "油泼面")
    assert RISK in problems(doc, strict=True)
    reworded = doc.model_copy(
        update={"steps": ["面条煮熟捞出。", "油烧热后泼在辣椒面上，不要让油烧至冒烟。"]}
    )
    assert RISK not in problems(reworded, strict=True)


def test_generated_steps_with_reworded_warning_reach_the_client(client, monkeypatch):
    monkeypatch.setattr("app.routers.recommend_progressive.ANTHROPIC_API_KEY", "mock")
    reply = {
        "name": "干煸四季豆",
        "summary": "下饭",
        "ingredients": ["四季豆 300 克", "盐 2 克"],
        "steps": ["四季豆洗净掰段。", "下锅煸炒到彻底熟透，四季豆不能有半生的。"],
    }
    request = {"ingredients": ["四季豆"], "dish_name": reply["name"]}
    with patch.object(llm, "complete_text", return_value=json.dumps(reply, ensure_ascii=False)):
        response = client.post("/api/recommend/steps", json=request)
    assert response.status_code == 200 and response.json()["steps"] == reply["steps"]


@pytest.mark.parametrize(
    ("ingredient", "step"),
    [
        ("淀粉", "用土豆淀粉加水勾芡"),
        ("沙司", "挤上番茄沙司"),
        ("拌面酱", "加一勺牛肉酱拌匀"),
        ("奶糖", "放入牛奶糖融化"),
        ("猪蹄", "猪肉焯水后炖熟"),
        ("鸡爪", "鸡肉焯水后卤熟"),
    ],
)
def test_seasonings_and_cuts_do_not_count_as_missing_mains(ingredient, step):
    doc = Document(
        name="测试菜", ingredients=[{"name": ingredient}, {"name": "盐"}], steps=["备料", step]
    )
    assert not [issue for issue in problems(doc, strict=True) if "未列的主料" in issue]


def test_water_is_not_an_oversized_amount_but_salt_still_is():
    steps = ["清水烧开", "加盐调味"]
    soup = Document(
        name="清汤",
        ingredients=[{"name": "清水", "amount": "1500克"}, {"name": "盐", "amount": "3克"}],
        steps=steps,
    )
    salty = Document(name="清汤", ingredients=[{"name": "盐", "amount": "1500克"}], steps=steps)
    assert OVERSIZED not in problems(soup, strict=True)
    assert OVERSIZED in problems(salty, strict=True)
