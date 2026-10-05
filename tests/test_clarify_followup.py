"""澄清下一句应接回刚才那餐，而不是再问一遍"""
from shared.utils.clarify_followup import (
    dialog_excerpt, followup_kind, is_clarify_prompt, is_fact_correction,
    last_logged_kind, is_meal_portion_note, latest_meal_desc, meal_already_acked,
)


def test_followup_diet_phrases():
    assert followup_kind("记录") == "diet"
    assert followup_kind("前一个") == "diet"
    assert followup_kind("帮我把餐饮记录下来就好") == "diet"
    assert followup_kind("今天天气怎么样") is None


def test_clarify_and_recent_meal():
    history = [
        ("in", "[图片] 桌上有花菜炒肉、豆芽和白米饭"),
        ("out", "从照片看（211）\n· 蔬菜：花菜"),
        ("out", "想跟您确认一下：您是要记饮食、运动或身体指标，还是有营养/生活方式方面的问题？"),
    ]
    assert is_clarify_prompt(history[-1][1])
    assert "花菜" in latest_meal_desc(history)
    assert meal_already_acked(history) is False


def test_already_logged_skips_image_before_ack():
    history = [
        ("in", "[图片] 花菜炒肉配米饭"),
        ("out", "已记下这餐。"),
        ("in", "一家三口的量"),
        ("out", "想跟您确认一下：您是要记饮食、运动或身体指标"),
    ]
    assert meal_already_acked(history)
    assert is_meal_portion_note("一家三口的量")


def test_dialog_excerpt_keeps_the_later_judgment():
    long = "已记下。\n这顿我看清楚了：菠萝炒饭。" + ("菜" * 80) + "如果橙色粉是调味料"
    assert "调味料" in dialog_excerpt(long)
    assert "调味料" not in long[:100]
    assert len(dialog_excerpt("字" * 900)) == 800


def test_meal_fact_followup_is_not_a_question():
    assert is_fact_correction("表面橙色的是肉松")
    assert is_fact_correction("那盘其实是鸡胸")
    assert is_fact_correction("跑的是五公里不是三公里")
    assert not is_fact_correction("这样吃对稳血糖有帮助吗")
    assert not is_fact_correction("谢谢")
    history = [
        ("out", "已记下这餐。\n这顿我看清楚了：菠萝炒饭。\n整体评价：蛋白少。\n热量估算：约 400"),
        ("out", "想跟您确认一下：您是要记饮食、运动或身体指标"),
    ]
    assert last_logged_kind(history) == "diet"
    assert last_logged_kind([("out", "已记下这次运动。\n从照片看\n· 深蹲\n\n建议\n· 补水")]) == "exercise"
