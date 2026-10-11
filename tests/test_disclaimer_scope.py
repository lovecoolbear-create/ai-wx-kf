"""2026-10-11：免责声明尾注只贴给保健品"产品"建议，不贴给普通食物建议。

案发：客户问"运动完我怎么吃"，回复里"加点蔬菜和水果来补充维生素"
被 SUPPLEMENT_PATTERNS 命中，gate 贴上了"如需长期服用，请与您的医生确认。"
——可那说的是蔬菜水果，不是维生素片。
"""
from shared.constants import redlines


def test_food_context_no_disclaimer():
    # 食物语境：蔬菜水果补充维生素 → 不是保健品建议
    assert not redlines.supplement_product_mentioned(
        "还可以加点蔬菜和水果来补充维生素和矿物质")
    assert not redlines.supplement_product_mentioned(
        "运动完我怎么吃？建议吃一些高蛋白低脂肪的食物，比如鸡胸肉、鱼、豆腐")
    assert not redlines.supplement_product_mentioned("多吃深色蔬菜补铁")


def test_product_context_has_disclaimer():
    # 明确产品：维生素片 / 鱼油 / 补充剂 → 是保健品建议
    assert redlines.supplement_product_mentioned("要不要吃维生素片")
    assert redlines.supplement_product_mentioned("要不要买鱼油")
    assert redlines.supplement_product_mentioned("膳食补充剂怎么选")
    assert redlines.supplement_product_mentioned("每天吃蛋白粉好不好")


def test_ambiguous_stays_conservative():
    # 存疑（无明确语境）时保守起见仍算命中：宁可多贴一句，不漏贴
    assert redlines.supplement_product_mentioned("要不要补钙")
    assert not redlines.supplement_product_mentioned("")
    assert not redlines.supplement_product_mentioned("今天天气不错")


# ---- 2026-10-11：鼓励句去重（上一轮已鼓励过，本轮删掉重复句）----
from ai_platform.generate.generator import _dedup_encouragement


def _hist(*outs):
    return [("out", t) for t in outs]


def test_dedup_removes_repeated_encouragement():
    history = _hist("您最近的运动状态很不错，继续保持！")
    reply = "建议每周150分钟有氧。您最近的运动状态很不错，继续保持！"
    out = _dedup_encouragement(reply, history)
    assert "继续保持" not in out
    assert "150分钟" in out


def test_dedup_keeps_when_last_not_encouraged():
    history = _hist("好的，已记进健康本～")
    reply = "建议每周150分钟有氧。继续保持！"
    assert _dedup_encouragement(reply, history) == reply


def test_dedup_keeps_when_no_encouragement_in_reply():
    history = _hist("继续保持！")
    reply = "建议每周150分钟有氧运动。"
    assert _dedup_encouragement(reply, history) == reply


def test_dedup_never_empties():
    history = _hist("继续保持！")
    assert _dedup_encouragement("继续保持！", history) == "继续保持！"
    assert _dedup_encouragement("", history) == ""


# ---- 2026-10-11（晚）：免责声明只在真正给服用/推荐/剂量建议时贴，纯科普不贴 ----
from shared.constants.redlines import supplement_usage_recommended


def test_education_no_disclaimer():
    # 纯科普：问作用、问分类 → 不贴
    assert not supplement_usage_recommended(
        "辅酶Q10对身体的基本作用主要有两个方面：帮助细胞产生能量；作为内源性抗氧化剂。",
        "那它有什么基本作用呢")
    assert not supplement_usage_recommended(
        "辅酶Q10通常被归类为营养补剂，不是药品，无需处方即可购买。",
        "它是药品，还是算营养补剂")


def test_advice_has_disclaimer():
    # 真给建议：推荐服用、剂量 → 贴
    assert supplement_usage_recommended("建议每天服用100mg辅酶Q10，随餐吃。", "辅酶Q10怎么吃")
    assert supplement_usage_recommended("推荐你试试这款辅酶Q10。", "买哪种好")
    assert supplement_usage_recommended("建议每天100mg。", "辅酶Q10每天吃多少")
    assert supplement_usage_recommended("可以吃辅酶Q10试试。", "")


def test_food_still_no_disclaimer():
    # 食物语境：即使带建议口吻，也不贴
    assert not supplement_usage_recommended("建议多吃蔬菜水果补充维生素。", "")
