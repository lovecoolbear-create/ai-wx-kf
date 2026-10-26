"""回归：餐后追问误触发（2026-10-11 用户实测 case）。

用户上传午餐照片→AI 分析→用户"记下"→用户问"那我晚饭怎么调整，怎么吃"
（纯文字、无新图）→ AI 没答晚饭，反而把午餐重评了一遍。
根因：`_MEAL_DEIXIS` 把"晚饭"（未来的一餐）当成了"刚才那顿"。
"""
from shared.utils.clarify_followup import (
    already_critiqued_this_meal,
    is_future_meal_advice,
    is_past_meal_reference,
    should_recritique_recent_meal,
)
from shared.utils.meal_critique import build_critique_user_payload


def test_future_dinner_advice_not_recitique():
    # 原案发句：问的是还没吃的晚饭，不能触发"重评刚才那餐"
    assert should_recritique_recent_meal("那我晚饭怎么调整，怎么吃") is False


def test_future_meal_variants_not_recitique():
    assert should_recritique_recent_meal("我晚饭吃什么好") is False
    assert should_recritique_recent_meal("明天早餐怎么吃") is False
    assert is_future_meal_advice("晚饭推荐吃什么") is True
    assert is_future_meal_advice("明天早餐如何搭配") is True
    # 「那顿」是餐次，不是已记下的一餐。「怎么样」仍是点评。
    assert is_future_meal_advice("中午那顿怎么吃合适") is True
    assert should_recritique_recent_meal("中午那顿怎么吃合适") is False
    assert should_recritique_recent_meal("中午那顿怎么样") is True


def test_past_meal_reference_still_recitique():
    # 过去指代保持原有行为：正常追问仍走重评
    assert should_recritique_recent_meal("我午饭吃得怎么样") is True
    assert should_recritique_recent_meal("刚才那顿营养怎么样") is True
    assert should_recritique_recent_meal("总结一下这顿的营养素") is True
    assert is_past_meal_reference("总结一下营养素") is True


def _m(direction, content):
    return (direction, content)


def test_already_critiqued_same_meal():
    hint = "深褐色清汤、白米饭、带壳熟虾、豆角炒肉片"
    critique = (
        "这顿我看清楚了：深褐色清汤、白米饭、带壳熟虾、豆角炒肉片。"
        "整体评价：家常可以。热量估算：约 600 大卡。"
    )
    history = [
        _m("in", "[图片]深褐色清汤、白米饭、带壳熟虾、豆角炒肉片"),
        _m("out", critique),
    ]
    assert already_critiqued_this_meal(history, hint) is True


def test_not_critiqued_different_meal():
    history = [
        _m(
            "out",
            "这顿我看清楚了：番茄炒蛋、米饭。"
            "整体评价：可以。热量估算：约 500 大卡。",
        ),
    ]
    assert already_critiqued_this_meal(history, "深褐色清汤、白米饭") is False


def test_no_critique_yet():
    assert already_critiqued_this_meal([], "深褐色清汤") is False
    assert (
        already_critiqued_this_meal([_m("out", "好的，已记进健康本～")], "深褐色清汤")
        is False
    )


def test_followup_payload_flag():
    p = build_critique_user_payload("深褐色清汤", followup=True)
    assert p["followup"] is True
    p2 = build_critique_user_payload("深褐色清汤")
    assert p2["followup"] is False
