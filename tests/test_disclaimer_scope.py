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


# ---- 2026-10-11（夜）：模型自贴免责声明，纯科普必须剥离 ----
from shared.constants.redlines import (
    strip_unwarranted_supplement_disclaimer,
    SUPPLEMENT_DISCLAIMER,
)


def test_strip_fish_oil_education():
    raw = "那鱼油对身体有什么作用？"
    draft = (
        "鱼油的主要作用来自其中的Omega-3脂肪酸（如EPA和DHA），在人体内有以下普遍生理功能：\n"
        "· 支持心血管健康相关代谢过程；\n"
        "· 参与调节体内正常的炎症反应平衡；\n"
        "· 是神经系统和视网膜等组织的结构成分之一。\n\n"
        "需要说明的是：这些是鱼油成分在人群中的常见生物学作用，"
        "不构成对您个人是否缺乏、是否适合补充的判断。\n"
        + SUPPLEMENT_DISCLAIMER
    )
    out = strip_unwarranted_supplement_disclaimer(draft, raw)
    assert SUPPLEMENT_DISCLAIMER not in out
    assert "需要说明的是" not in out
    assert "不构成对您个人" not in out
    assert "Omega-3" in out


def test_strip_coq10_education():
    raw = "辅酶Q10有什么作用"
    draft = (
        "辅酶Q10对身体的基本作用主要有两个方面：帮助细胞产生能量；"
        "作为内源性抗氧化剂。\n"
        "需要说明的是：这些是辅酶Q10在人体内的普遍生理功能，"
        "不构成对您个人是否缺乏、是否需要补充的判断。\n"
        + SUPPLEMENT_DISCLAIMER
    )
    out = strip_unwarranted_supplement_disclaimer(draft, raw)
    assert SUPPLEMENT_DISCLAIMER not in out
    assert "需要说明的是" not in out
    assert "产生能量" in out


def test_keep_disclaimer_on_dosage_advice():
    raw = "建议每天吃一粒鱼油"
    draft = "建议每天吃一粒鱼油，随餐服用。" + SUPPLEMENT_DISCLAIMER
    out = strip_unwarranted_supplement_disclaimer(draft, raw)
    assert SUPPLEMENT_DISCLAIMER in out


def test_gate_strips_education_keeps_advice():
    """闸门放行路径：纯科普剥离；真建议保留（或补上）免责声明。"""
    from tests.test_safety_gate import make_gate, make_output, CLIENT_FULL
    from ai_platform.safety_gate.gate import GateAction
    gate = make_gate()
    edu = make_output(
        intent="qa", qa_subtype="lifestyle",
        draft=("鱼油含Omega-3，参与心血管相关代谢。\n"
               "需要说明的是：这些是普遍生理功能，不构成对您个人是否适合补充的判断。\n"
               + SUPPLEMENT_DISCLAIMER))
    r = gate.run("那鱼油对身体有什么作用？", edu, CLIENT_FULL)
    assert r.action == GateAction.ALLOW
    assert SUPPLEMENT_DISCLAIMER not in r.reply
    assert "需要说明的是" not in r.reply

    adv = make_output(
        intent="qa", qa_subtype="lifestyle",
        draft="建议每天吃一粒鱼油，随餐服用。")
    r2 = gate.run("鱼油怎么吃", adv, CLIENT_FULL)
    assert r2.action == GateAction.ALLOW
    assert SUPPLEMENT_DISCLAIMER in r2.reply

# ---- 2026-10-12：通识/食材科普剥离「通用健康知识」收尾 ----

def test_strip_artichoke_generic_knowledge():
    """朝鲜蓟类食材科普：去掉「这是通用健康知识」+档案空项+开脱前言。"""
    raw = "朝鲜蓟是什么，对身体有什么功效？"
    draft = (
        "朝鲜蓟是一种原产于地中海地区的多年生草本植物，食用部位主要是未开放的花苞。\n"
        "· 富含菊粉，有助于支持肠道有益菌生长；\n"
        "· 含绿原酸、木犀草素等，具有抗氧化潜力。\n\n"
        "这是通用健康知识。你档案里暂无慢病和用药记录，如想尝试加入日常饮食，"
        "建议从少量开始，观察身体反应。"
        "需要说明的是：以上不构成对你个人是否适合食用或是否有特定健康获益的判断。"
    )
    out = strip_unwarranted_supplement_disclaimer(draft, raw)
    assert "通用健康知识" not in out
    assert "档案里暂无" not in out
    assert "需要说明的是" not in out
    assert "不构成" not in out
    assert "菊粉" in out


def test_strip_ni_variant_hedge():
    """开脱前言用「你」也能剥（终审常把您改成你）。"""
    raw = "鱼油有什么作用"
    draft = (
        "鱼油含Omega-3。\n"
        "需要说明的是：以上不构成对你个人是否适合补充的判断。"
    )
    out = strip_unwarranted_supplement_disclaimer(draft, raw)
    assert "需要说明的是" not in out
    assert "不构成" not in out
    assert "Omega-3" in out


def test_strip_short_generic_advice_tail():
    """短句「这是通用建议，完善档案后…」也要剥。"""
    raw = "多喝水好吗"
    draft = "适量饮水有助代谢。\n\n这是通用建议，完善档案后我能给得更准。"
    out = strip_unwarranted_supplement_disclaimer(draft, raw)
    assert "这是通用建议" not in out
    assert "完善档案后" not in out
    assert "饮水" in out


def test_keep_disclaimer_still_on_dosage_after_generic_fix():
    raw = "鱼油怎么吃"
    draft = "建议每天吃一粒鱼油，随餐服用。" + SUPPLEMENT_DISCLAIMER
    out = strip_unwarranted_supplement_disclaimer(draft, raw)
    assert SUPPLEMENT_DISCLAIMER in out
