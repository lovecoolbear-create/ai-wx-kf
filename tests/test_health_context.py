"""档案 + 打卡快照：数字只来自记录，不过 LLM"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from shared.utils.health_context import build_health_context, diet_line_body

UTC = timezone.utc


def rec(days_ago: float, metrics=None, diet=None, adherence=None):
    return SimpleNamespace(
        created_at=datetime.now(UTC) - timedelta(days=days_ago),
        metrics=metrics or [],
        diet=diet or [],
        adherence=adherence,
    )


def test_metrics_and_timeline():
    profile = SimpleNamespace(age=45, gender="女", tags=["血脂异常"],
                              meds=[], profile_completeness=1.0)
    records = [
        rec(5, [{"type": "blood_glucose", "value": 6.0, "context": "fasting"}]),
        rec(1, [{"type": "blood_glucose", "value": 7.2, "context": "fasting"}],
            diet=[{"item": "燕麦"}], adherence="yes"),
    ]
    plan = SimpleNamespace(
        title="降血脂", starts_on="2026-09-01", ends_on=None,
        items=[{"name": "鱼油", "dose": "2", "timing": "晚"}])
    h = build_health_context(profile, records, plan=plan, today_adh="yes")
    g = h["metrics"]["blood_glucose"]
    assert g["count"] == 2
    assert g["latest"] == "7.2"
    assert g["avg"] == "6.6"
    assert h["record_count"] == 2
    assert any("燕麦" in x for x in h["recent_diet"])
    assert any("客户更正：表面橙色的是肉松" in x for x in build_health_context(
        profile,
        [rec(0, diet=[{"item": "菠萝炒饭", "note": "客户更正：表面橙色的是肉松"}])],
    )["recent_diet"])
    assert h["plan"]["items"][0]["name"] == "鱼油"
    assert h["plan"]["title"] == "降血脂"
    assert h["today_adherence"] == "yes"
    assert "plan.title 是正在执行的补充方案名，不是已经完成的目标" in h["note"]
    assert "today_adherence 只表示今天方案吃没吃" in h["note"]
    assert "不等于目标完成" in h["note"]
    assert any("血糖" in line for line in h["recent_timeline"])
    assert "禁止编造" in h["note"]


def test_blood_pressure_pairs():
    profile = SimpleNamespace()
    records = [
        rec(2, [{"type": "blood_pressure_sys", "value": 130},
                {"type": "blood_pressure_dia", "value": 80}]),
        rec(1, [{"type": "blood_pressure_sys", "value": 150},
                {"type": "blood_pressure_dia", "value": 90}]),
    ]
    h = build_health_context(profile, records)
    bp = h["metrics"]["blood_pressure"]
    assert bp["count"] == 2
    assert bp["latest"] == "150/90"
    assert "140" in bp["avg"]


def test_empty_records_no_invented_metrics():
    h = build_health_context(SimpleNamespace(), [])
    assert h["record_count"] == 0
    assert h["metrics"] == {}
    assert h["recent_timeline"] == []
    assert h["diet_by_day"] == []
    assert h["plan"] is None
    assert h["open_meal"] is None


def test_open_meal_fact_only_inside_short_window():
    """刚记下的一餐带 record_id 和菜名；超过窗口就是 null，不拿更早的一餐顶上。"""
    now = datetime(2026, 10, 19, 19, 37, tzinfo=UTC)
    foods = ["紫米饭", "鸡胸肉", "卤牛肉"]
    fresh = SimpleNamespace(
        id=38,
        created_at=now - timedelta(minutes=3),
        metrics=[], diet=[{"item": "、".join(foods), "foods": foods, "meal": "dinner"}],
        adherence=None,
    )
    stale = SimpleNamespace(
        id=7,
        created_at=now - timedelta(minutes=180),
        metrics=[], diet=[{"item": "燕麦", "foods": ["燕麦"], "meal": "breakfast"}],
        adherence=None,
    )
    opened = build_health_context(SimpleNamespace(), [stale, fresh], now=now)
    assert opened["open_meal"]["record_id"] == 38
    assert opened["open_meal"]["foods"] == foods
    assert opened["open_meal"]["meal"] == "dinner"
    assert opened["open_meal"]["age_minutes"] <= 3
    closed = build_health_context(SimpleNamespace(), [stale], now=now)
    assert closed["open_meal"] is None


def test_recent_diet_newest_first():
    """90 天窗口里的饮食按新到旧；[0] 是刚记下的那餐，不是最早一餐。"""
    records = [
        rec(60, diet=[{"item": "虾仁蛋饼+红薯"}]),
        rec(0, diet=[{"item": "白米饭、凉拌猪耳、炒菜花"}]),
        rec(30, diet=[{"item": "燕麦"}]),
    ]
    h = build_health_context(SimpleNamespace(), records)
    assert diet_line_body(h["recent_diet"][0]) == "白米饭、凉拌猪耳、炒菜花"
    assert diet_line_body(h["recent_diet"][-1]) == "虾仁蛋饼+红薯"
    assert [diet_line_body(x) for x in h["recent_diet"]].index("燕麦") > 0
    assert "最近一餐" in h["note"]


def test_recent_diet_dedupes_keeping_newest_slot():
    records = [
        rec(10, diet=[{"item": "燕麦"}]),
        rec(1, diet=[{"item": "白米饭"}]),
        rec(0, diet=[{"item": "燕麦"}]),
    ]
    h = build_health_context(SimpleNamespace(), records)
    assert [diet_line_body(x) for x in h["recent_diet"]] == ["燕麦", "白米饭"]


def test_does_not_invent_missing_metric():
    records = [rec(1, [{"type": "weight", "value": 70}])]
    h = build_health_context(SimpleNamespace(), records)
    assert "blood_glucose" not in h["metrics"]
    assert "weight" in h["metrics"]


def _at(iso_day: str, hour_utc: int) -> datetime:
    y, m, d = (int(x) for x in iso_day.split("-"))
    return datetime(y, m, d, hour_utc, tzinfo=UTC)


def test_foods_injected_and_days_grouped_without_vl_wall():
    """食材清单进上下文；识图长描述不整段塞入；按天可扫「这两天」。"""
    wall = (
        "盘中菌盖深褐色油亮，汤汁挂边，旁边一碗白饭和几片青菜叶子，"
        "看不清是哪种菌，酱汁偏深。" + "观" * 40 + "TAILTOKEN_VL_ONLY"
    )
    now = _at("2026-10-14", 8)
    records = [
        SimpleNamespace(
            created_at=_at("2026-10-12", 1), metrics=[], adherence=None,
            diet=[{"item": "未吃早餐", "meal": "breakfast", "amount_text": "未吃"}],
        ),
        SimpleNamespace(
            created_at=_at("2026-10-12", 4), metrics=[], adherence=None,
            diet=[{"item": wall, "meal": "lunch", "foods": ["虾仁", "西芹", "米饭"]}],
        ),
        SimpleNamespace(
            created_at=_at("2026-10-12", 11), metrics=[], adherence=None,
            diet=[{"item": "沙拉", "meal": "dinner"}],
        ),
        SimpleNamespace(
            created_at=_at("2026-10-13", 1), metrics=[], adherence=None,
            diet=[{"item": wall, "meal": "breakfast", "foods": ["牛奶", "燕麦"]}],
        ),
        # 朋友的餐留在时间线里，本改动不删记录。
        SimpleNamespace(
            created_at=_at("2026-10-13", 11), metrics=[], adherence=None,
            diet=[{"item": "朋友的炸鸡"}],
        ),
        SimpleNamespace(
            created_at=_at("2026-10-14", 1), metrics=[], adherence=None,
            diet=[{
                "item": wall, "meal": "breakfast",
                "foods": ["蓝莓", "鸡蛋"],
                "note": "客户更正：是蓝莓不是葡萄",
            }],
        ),
        SimpleNamespace(
            created_at=_at("2026-10-14", 4), metrics=[], adherence=None,
            diet=[{"item": wall, "meal": "lunch", "foods": ["口蘑", "熟虾", "煎蛋"]}],
        ),
    ]
    h = build_health_context(SimpleNamespace(), records, now=now)
    blob = "\n".join(h["diet_by_day"] + h["recent_diet"] + h["recent_timeline"])
    assert "TAILTOKEN_VL_ONLY" not in blob
    assert "菌盖深褐色油亮" not in blob
    assert h["diet_by_day"][0].startswith("2026-10-14：2餐")
    assert "早餐：蓝莓、鸡蛋（客户更正：是蓝莓不是葡萄）" in h["diet_by_day"][0]
    assert "午餐：口蘑、熟虾、煎蛋" in h["diet_by_day"][0]
    assert h["diet_by_day"][1].startswith("2026-10-13：2餐")
    assert "早餐：牛奶、燕麦" in h["diet_by_day"][1]
    assert "朋友的炸鸡" in h["diet_by_day"][1]
    assert h["diet_by_day"][2].startswith("2026-10-12：2餐，未吃早餐")
    assert "午餐：虾仁、西芹、米饭" in h["diet_by_day"][2]
    assert "晚餐：沙拉" in h["diet_by_day"][2]
    assert diet_line_body(h["recent_diet"][0]) == "午餐：口蘑、熟虾、煎蛋"
    assert any(diet_line_body(x).startswith("早餐：蓝莓、鸡蛋") for x in h["recent_diet"])
    assert all("TAILTOKEN_VL_ONLY" not in line for line in h["recent_timeline"])
    assert "这是事实，不是建议" in h["note"]


def test_vl_item_without_foods_is_short_label():
    wall = "这是一段很长的识图描述" + "甲" * 80 + "尾巴标记XYZ"
    records = [SimpleNamespace(
        created_at=_at("2026-10-14", 2), metrics=[], adherence=None,
        diet=[{"item": wall, "foods": []}],
    )]
    h = build_health_context(
        SimpleNamespace(), records, now=_at("2026-10-14", 8))
    body = diet_line_body(h["recent_diet"][0])
    assert body.endswith("…")
    assert len(body) <= 36
    assert h["recent_diet"][0].startswith("2026-10-14 ")
    assert "尾巴标记XYZ" not in h["recent_diet"][0]
    assert "尾巴标记XYZ" not in " ".join(h["diet_by_day"])
    assert h["diet_by_day"][0].startswith("2026-10-14：1餐")


def test_revoked_meal_absent_from_diet_by_day():
    records = [
        SimpleNamespace(
            created_at=_at("2026-10-14", 1), metrics=[], adherence=None,
            diet=[{"item": "燕麦", "meal": "breakfast"}], raw_text="燕麦",
        ),
        SimpleNamespace(
            created_at=_at("2026-10-14", 4), metrics=[], adherence=None,
            diet=[{"item": "火锅", "foods": ["肥牛", "毛肚"], "meal": "lunch"}],
            raw_text="[已撤销] 火锅",
        ),
    ]
    h = build_health_context(
        SimpleNamespace(), records, now=_at("2026-10-14", 8))
    blob = " ".join(h["diet_by_day"] + h["recent_diet"])
    assert "燕麦" in blob
    assert "火锅" not in blob
    assert "肥牛" not in blob


def test_diet_by_day_keeps_newest_fourteen_days():
    now = _at("2026-10-14", 8)
    records = []
    for i in range(16):
        records.append(SimpleNamespace(
            created_at=_at("2026-10-14", 2) - timedelta(days=i),
            metrics=[], adherence=None,
            diet=[{"item": f"餐{i:02d}", "meal": "lunch"}],
        ))
    h = build_health_context(SimpleNamespace(), records, now=now)
    joined = " ".join(h["diet_by_day"])
    assert len(h["diet_by_day"]) == 14
    assert h["diet_by_day"][0].startswith("2026-10-14")
    assert "餐00" in h["diet_by_day"][0]
    assert "餐13" in joined
    assert "餐14" not in joined
    assert "餐15" not in joined



def test_multi_item_text_dinner_is_one_meal_not_last_dish():
    """文字晚饭拆成多行 diet 时，recent_diet[0] 应是整餐，不是最后一道汤。"""
    dinner = [
        {"item": "米饭", "amount_text": "一碗", "meal": "dinner"},
        {"item": "桃子", "amount_text": "一个", "meal": "dinner"},
        {"item": "酸奶", "amount_text": "一杯", "meal": "dinner"},
        {"item": "牛肉", "amount_text": "一点", "meal": "dinner"},
        {"item": "鸡肉", "amount_text": "一点", "meal": "dinner"},
        {"item": "牛肉汤", "amount_text": "一碗", "meal": "dinner"},
    ]
    records = [SimpleNamespace(
        created_at=_at("2026-10-16", 13), metrics=[], adherence=None, diet=dinner,
    )]
    h = build_health_context(
        SimpleNamespace(), records, now=_at("2026-10-16", 14))
    assert diet_line_body(h["recent_diet"][0]) == "晚餐：米饭、桃子、酸奶、牛肉、鸡肉、牛肉汤"
    assert h["recent_diet"].count("晚餐：牛肉汤") == 0
    assert len([x for x in h["recent_diet"] if diet_line_body(x).startswith("晚餐：")]) == 1
    assert h["diet_by_day"][0].startswith("2026-10-16：1餐")
    assert "晚餐：米饭、桃子、酸奶、牛肉、鸡肉、牛肉汤" in h["diet_by_day"][0]


def test_prompt_cites_diet_days_and_drops_empty_archive_padding():
    from pathlib import Path

    prompt = Path("ai_platform/understand/prompt_v1.1.md").read_text(encoding="utf-8")
    assert "v1.1.25" in prompt.splitlines()[0]
    assert "结合慢病、用药、方案、已有指标作答" not in prompt
    assert "diet_by_day" in prompt
    assert "每一天" in prompt
    assert "最新一两餐" in prompt
    assert "不要用年龄、性别" in prompt
    assert "目前档案中无慢病和用药记录" not in prompt
    from ai_platform.generate.composer import COMPOSER_SYSTEM
    assert "diet_by_day" in COMPOSER_SYSTEM
    assert "最近一两餐" in COMPOSER_SYSTEM
    assert "不要用年龄、性别" in COMPOSER_SYSTEM
    assert "目前档案中无慢病和用药记录" not in COMPOSER_SYSTEM
    assert "耗神" in prompt
    assert "不要拉到方案、补剂、打卡或目标" in prompt
    assert "堵车" in COMPOSER_SYSTEM


def test_health_context_hides_internal_plan_title():
    plan = SimpleNamespace(
        title="E2E补剂测试", starts_on=None, ends_on=None,
        items=[{"name": "鱼油", "dose": "1", "timing": "早"}])
    h = build_health_context(SimpleNamespace(), [], plan=plan)
    assert h["plan"]["title"] == "鱼油"
    assert "E2E" not in str(h["plan"])
    human = SimpleNamespace(
        title="控糖营", starts_on=None, ends_on=None,
        items=[{"name": "鱼油", "dose": "1", "timing": "早"}])
    kept = build_health_context(SimpleNamespace(), [], plan=human)
    assert kept["plan"]["title"] == "控糖营"
