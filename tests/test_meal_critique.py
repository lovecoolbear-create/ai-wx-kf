"""餐图 211 点评：偏好识别、档案侧重点、规则兜底语气"""
from __future__ import annotations

from shared.utils.meal_critique import (
    PHOTO_CRITIQUE_SYSTEM,
    diet_photo_auto_enabled, photo_auto_enabled, profile_focus_lines,
    rule_fallback_critique, wants_diet_photo_auto, wants_meal_analysis,
    with_diet_photo_auto, with_photo_auto,
)


def test_wants_meal_analysis_211():
    assert wants_meal_analysis("分析它，按211原则")
    assert wants_meal_analysis("帮我点评一下这餐")
    assert not wants_meal_analysis("今天天气不错")


def test_wants_diet_photo_auto():
    assert wants_diet_photo_auto(
        "不用再问了，下次看到这样的图直接帮我分析并记下")
    assert wants_diet_photo_auto("以后直接分析记录就好")
    assert not wants_diet_photo_auto("记下")


def test_diet_photo_auto_pref_roundtrip():
    data = with_diet_photo_auto({}, True)
    assert diet_photo_auto_enabled(data)
    assert not diet_photo_auto_enabled({})


def test_profile_focus_diabetes():
    lines = profile_focus_lines(
        tags=["糖尿病前期"],
        meds=[],
        health={"metrics": {"blood_glucose": {
            "latest": "6.8", "unit": "mmol/L"}}},
    )
    assert any("血糖" in x or "餐后" in x for x in lines)


def test_rule_fallback_has_structure_and_tips():
    desc = ("桌上有菜花炒肉、豆芽炖肉、凉拌猪耳朵、清淡白菜汤，配白米饭")
    text = rule_fallback_critique(
        desc,
        focus=["关注餐后血糖：主食分量、进餐顺序"],
        logged=True,
    )
    assert "已记下" in text
    # 10 月改为口语分段：看清了什么 → 整体评价 → 改进点（原「从照片看/建议」标题已撤）
    assert "看清楚了" in text and "菜花" in text
    assert "整体评价" in text
    assert "改进" in text
    assert "热量估算" in text
    assert "蛋白质" in text
    assert "大卡" in text
    assert "\n" in text
    assert "· " in text
    assert "米饭" in text or "主食" in text
    assert "猪耳" in text
    assert "对照211餐盘" not in text
    assert "很棒" not in text and "👍" not in text
    assert "确诊" not in text
    assert "一定" not in text


def test_rule_fallback_without_log_prefix():
    text = rule_fallback_critique("一份沙拉和鸡胸肉", logged=False)
    assert not text.startswith("已记下")
    assert "看清楚了" in text
    assert "热量估算" in text
    assert "猪耳" not in text


def test_meal_prompt_is_structure_not_one_meal():
    text = PHOTO_CRITIQUE_SYSTEM
    for heading in ("这顿我看清楚了", "整体评价", "热量估算", "蛋白质", "几个实在的点"):
        assert heading in text
    assert "禁止套用" in text or "不要套用" in text
    assert "不是菜单" in text


def test_exercise_fallback_factual():
    text = rule_fallback_critique(
        "健身房深蹲架前自拍，杠铃在肩上",
        focus=["关注血压：少盐少酱料"],
        logged=True,
        scene="exercise",
    )
    assert "已记下" in text
    assert "建议" in text
    assert "很棒" not in text
    assert photo_auto_enabled(with_diet_photo_auto({}, True))


def test_photo_auto_unified_pref():
    data = with_photo_auto({}, True)
    assert photo_auto_enabled(data)
    assert diet_photo_auto_enabled(data)
