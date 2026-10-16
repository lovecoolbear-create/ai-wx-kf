"""澄清下一句应接回刚才那餐，而不是再问一遍"""
from shared.utils.clarify_followup import (
    dialog_excerpt, followup_fallback_text, followup_kind, followup_meal_hint,
    is_clarify_prompt,
    is_fact_correction, last_logged_kind, is_meal_portion_note,
    latest_assistant_meal_critique, latest_meal_desc, latest_meal_image_desc,
    meal_already_acked,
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
    assert not is_fact_correction("我今天好累")
    assert not is_fact_correction("有点困")
    assert not is_fact_correction("血糖 6.5")
    assert not is_fact_correction("空腹血糖6.2")
    history = [
        ("out", "已记下这餐。\n这顿我看清楚了：菠萝炒饭。\n整体评价：蛋白少。\n热量估算：约 400"),
        ("out", "想跟您确认一下：您是要记饮食、运动或身体指标"),
    ]
    assert last_logged_kind(history) == "diet"
    assert last_logged_kind([("out", "已记下这次运动。\n从照片看\n· 深蹲\n\n建议\n· 补水")]) == "exercise"


def test_nutrient_summary_and_meal_label_are_not_corrections():
    assert not is_fact_correction("总结下这顿饭有哪些营养素")
    assert not is_fact_correction("总结营养素")
    assert not is_fact_correction("我的晚餐")
    assert not is_fact_correction("这是我的午餐")
    assert is_fact_correction("表面橙色的是肉松")
    assert is_fact_correction("那盘其实是鸡胸")


def test_followup_hint_uses_full_session_image_not_oldest_diet():
    dinner = "白米饭、凉拌猪耳、炒菜花。" + ("盘沿深色酱汁，叶子垫底。" * 8)
    assert len(dinner) > 80
    history = [
        ("in", "[图片] 虾仁蛋饼配红薯"),
        ("out", "这顿我看清楚了：虾仁蛋饼。\n\n整体评价：可以。\n\n热量估算：约 400"),
        ("in", f"[图片] {dinner}"),
        ("out", "这顿我看清楚了：白米饭、凉拌猪耳、炒菜花。\n\n整体评价：家常。\n\n热量估算：约 600"),
    ]
    health = {"recent_diet": ["虾仁蛋饼+红薯", "白米饭、凉拌猪耳、炒菜花"]}
    hint = followup_meal_hint(history, health)
    assert hint == dinner
    assert "虾仁" not in hint
    assert latest_meal_desc(history).endswith("…")
    assert len(latest_meal_desc(history)) <= 81
    assert "猪耳" in latest_assistant_meal_critique(history)


def test_followup_hint_falls_back_to_newest_diet_then_critique():
    critique = "这顿我看清楚了：白米饭和炒菜花。\n\n整体评价：家常。\n\n热量估算：约 500"
    history = [("out", critique)]
    assert followup_meal_hint(history, {"recent_diet": ["虾仁蛋饼+红薯"]}) == critique
    assert followup_meal_hint(
        [], {"recent_diet": ["白米饭、凉拌猪耳、炒菜花", "虾仁蛋饼+红薯"]},
    ) == "白米饭、凉拌猪耳、炒菜花"
    assert "虾仁" not in followup_meal_hint(
        [], {"recent_diet": ["白米饭、凉拌猪耳", "虾仁蛋饼+红薯"]},
    )
    # recent_timeline 最新在前，取第一条饮食，不取窗口末尾的旧餐
    # 相对日期：timeline 只取 36 小时内的新鲜条目，固定日期会过期
    from datetime import datetime, timedelta
    today = datetime.now().strftime("%Y-%m-%d")
    old = (datetime.now() - timedelta(days=6)).strftime("%Y-%m-%d")
    line = followup_meal_hint([], {"recent_timeline": [
        f"{today} 饮食:白米饭、炒菜花",
        f"{old} 饮食:虾仁蛋饼+红薯",
    ]})
    assert "白米饭" in line
    assert "虾仁" not in line


def test_followup_fallback_strips_timeline_date_and_caps():
    short = followup_fallback_text("2026-10-13 饮食:白米饭、炒菜花")
    assert short == "刚才那顿是饮食:白米饭、炒菜花。"
    assert "2026-10-13" not in short
    long_body = "饮食:" + ("青菜" * 40)
    capped = followup_fallback_text(f"2026-09-30 {long_body}")
    inner = capped.removeprefix("刚才那顿是").removesuffix("。")
    assert "2026-09-30" not in capped
    assert len(inner) == 80
    assert inner.endswith("…")
    plain = followup_fallback_text("糊状混合物 UNIQUE_OPAQUE")
    assert plain == "刚才那顿是糊状混合物 UNIQUE_OPAQUE。"
    assert followup_fallback_text("2026-10-13饮食:白米饭") == "刚才那顿是饮食:白米饭。"
    assert followup_fallback_text("2026-10-13") == ""
    assert followup_fallback_text("2026-10-13 ") == ""
    long_plain = "糊" * 100
    capped_plain = followup_fallback_text(long_plain)
    inner_plain = capped_plain.removeprefix("刚才那顿是").removesuffix("。")
    assert len(inner_plain) == 80
    assert inner_plain.endswith("…")
    assert "刚才那顿是。" not in capped_plain


def test_text_dinner_ack_beats_older_photo_critique():
    """文字晚饭回执优先于更早的餐图点评，追问拿到整顿饭。"""
    from datetime import datetime, timezone, timedelta
    from types import SimpleNamespace
    UTC = timezone.utc
    lunch = datetime(2026, 10, 16, 3, 47, tzinfo=UTC)
    dinner = datetime(2026, 10, 16, 13, 55, tzinfo=UTC)
    history = [
        SimpleNamespace(
            direction="out",
            content="已记下这餐，有炒花菜、青椒炒肉、糖醋里脊和苦瓜炒蛋。约400–600千卡。",
            created_at=lunch,
        ),
        SimpleNamespace(
            direction="out",
            content="已记下今天的晚餐：一碗米饭，一个桃子，一杯酸奶，一点牛肉，一点鸡肉和一碗牛肉汤。",
            created_at=dinner,
        ),
    ]
    hint = followup_meal_hint(history, {"recent_diet": []})
    assert "米饭" in hint and "桃子" in hint and "牛肉汤" in hint
    assert hint.startswith("一碗米饭") or "米饭" in hint
