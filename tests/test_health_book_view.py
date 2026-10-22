"""健康本只读视图：按天分组、今日该吃、本人/亲属切换。不写打卡。"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace

from shared.utils.health_book import (
    group_meals_by_day, merge_relative_slots, plan_display_name,
    resolve_book_person, shadow_meals_as_entries, today_eat_status,
)

CST = timezone(timedelta(hours=8))
TODAY = date(2026, 10, 16)


def _utc(day: date, hour: int, minute: int = 0) -> datetime:
    local = datetime(day.year, day.month, day.day, hour, minute, tzinfo=CST)
    return local.astimezone(timezone.utc).replace(tzinfo=None)


def _plan(**kw):
    base = dict(
        status="active", title="控糖营", starts_on=TODAY, ends_on=None,
        items=[{"name": "鱼油", "dose": "1粒", "timing": "早餐后", "note": "内部备注"}],
    )
    base.update(kw)
    return SimpleNamespace(**base)


def test_group_meals_newest_day_first_and_morning_before_evening():
    meals = [
        {"at": _utc(TODAY, 19), "time": "10-16 19:00", "meal": "晚餐", "text": "鱼"},
        {"at": _utc(TODAY, 8), "time": "10-16 08:00", "meal": "早餐", "text": "燕麦"},
        {"at": _utc(TODAY - timedelta(days=1), 12), "time": "10-15 12:00",
         "meal": "午餐", "text": "沙拉"},
    ]
    groups = group_meals_by_day(meals, today=TODAY)
    assert [g["day"] for g in groups] == ["2026-10-16", "2026-10-15"]
    assert groups[0]["label"] == "今天"
    assert [m["text"] for m in groups[0]["items"]] == ["燕麦", "鱼"]
    assert groups[1]["label"] == "昨天"
    assert groups[1]["items"][0]["text"] == "沙拉"


def test_shadow_meals_skip_duplicates_and_keep_chat_only():
    extra = shadow_meals_as_entries(
        [
            {"text": "燕麦", "recorded_at": _utc(TODAY, 8).isoformat()},
            {"text": "聊天里的包子", "recorded_at": _utc(TODAY, 9).isoformat(), "time": "早饭"},
        ],
        ["燕麦"],
    )
    assert [m["text"] for m in extra] == ["聊天里的包子"]
    groups = group_meals_by_day(
        [{"at": _utc(TODAY, 8), "meal": "早餐", "text": "燕麦", "time": "10-16 08:00"}] + extra,
        today=TODAY,
    )
    assert [m["text"] for m in groups[0]["items"]] == ["燕麦", "聊天里的包子"]


def test_today_status_yes_no_not_yet_and_not_due():
    pending = today_eat_status(_plan(), None, today=TODAY)
    assert pending["code"] == "not_yet"
    assert pending["label"] == ""
    assert "还没说" not in pending["label"]
    assert pending["display_name"] == "控糖营"
    assert today_eat_status(_plan(), "yes", today=TODAY)["label"] == "已吃"
    no = today_eat_status(_plan(), "no", today=TODAY)
    assert no["code"] == "no" and no["show_items"] is True
    assert no["items"][0]["name"] == "鱼油"
    assert "note" not in no["items"][0]
    unknown = today_eat_status(_plan(), "unknown", today=TODAY)
    assert unknown["code"] == "unknown" and unknown["label"] == "说不清"
    later = today_eat_status(
        _plan(starts_on=TODAY + timedelta(days=1)), None, today=TODAY)
    assert later["code"] == "not_started" and later["show_items"] is False
    paused = today_eat_status(_plan(status="paused"), "yes", today=TODAY)
    assert paused["code"] == "paused" and paused["show_items"] is False
    assert today_eat_status(None, None, today=TODAY)["code"] == "no_plan"
    ended = today_eat_status(
        _plan(ends_on=TODAY - timedelta(days=1)), None, today=TODAY)
    assert ended["code"] == "ended"


def test_plan_display_name_title_then_items_then_fallback():
    # 内部代号不给客户看，改用品名。人话标题仍优先于品名。
    assert plan_display_name(_plan(title="E2E补剂测试")) == "鱼油"
    assert plan_display_name(_plan(title="test_plan")) == "鱼油"
    assert plan_display_name(_plan(title="内部码-01")) == "鱼油"
    assert plan_display_name(_plan(
        title="E2E补剂测试",
        items=[{"name": "鱼油"}, {"name": "钙片"}],
    )) == "鱼油、钙片"
    assert plan_display_name(_plan(title="E2E补剂测试", items=[])) == "今日补剂"
    assert plan_display_name(_plan(title="  控糖营  ")) == "控糖营"

    one = _plan(title="", items=[{"name": "鱼油", "dose": "1粒", "note": "内部"}])
    assert plan_display_name(one) == "鱼油"

    short = _plan(title="未命名", items=[
        {"name": "鱼油"}, {"name": "钙片"}, {"name": "维D"},
    ])
    assert plan_display_name(short) == "鱼油、钙片、维D"

    long = _plan(title="暂无", items=[
        {"name": "鱼油"}, {"name": "复合维生素D"}, {"name": "钙镁片"},
    ])
    joined = "、".join(it["name"] for it in long.items)
    assert len(joined) > 12
    assert plan_display_name(long) == "鱼油等"

    for banned in ("还没说", "未命名", "暂无", "待填写", "   "):
        empty = _plan(title=banned, items=[], notes="顾问内部备注不要出现DEF")
        assert plan_display_name(empty) == "今日补剂"
        assert "DEF" not in plan_display_name(empty)

    noted = _plan(
        title="",
        notes="顾问内部备注不要出现DEF",
        items=[{"name": "鱼油", "note": "不要出现的条目备注XYZ"}],
    )
    shown = plan_display_name(noted)
    assert shown == "鱼油"
    assert "DEF" not in shown and "XYZ" not in shown
    assert plan_display_name(None) == "今日补剂"

    status = today_eat_status(
        _plan(title="还没说", notes="顾问内部备注不要出现DEF",
              items=[{"name": "鱼油", "note": "不要出现的条目备注XYZ"}]),
        None, today=TODAY)
    assert status["display_name"] == "鱼油"
    assert status["label"] == ""
    assert "notes" not in status
    assert "note" not in status["items"][0]
    assert "DEF" not in str(status) and "XYZ" not in str(status)


def test_person_switch_defaults_self_and_rejects_foreign_ids():
    rels = [
        {"slot": 1, "name": "张华斌", "relation": "父亲", "metrics": [{"name": "CA19-9"}]},
        {"slot": 2, "name": "李梅", "relation": "母亲"},
    ]
    self_view = resolve_book_person("", rels)
    assert self_view["selected"]["kind"] == "self"
    assert self_view["has_relatives"] is True
    assert [o["key"] for o in self_view["options"]] == ["self", "r1", "r2"]

    father = resolve_book_person("r1", rels)
    assert father["selected"]["slot"] == 1
    assert father["selected"]["label"] == "父亲·张华斌"
    assert resolve_book_person("rel:2", rels)["selected"]["label"] == "母亲·李梅"

    for who in ("r9", "wmOTHER_USER", "dep:owner:1", "self"):
        chosen = resolve_book_person(who, rels)["selected"]
        assert chosen["kind"] == "self", who

    assert resolve_book_person("r1", [])["selected"]["kind"] == "self"
    assert resolve_book_person("r1", [])["has_relatives"] is False


def test_merge_relative_slots_keeps_profile_id_for_reports():
    class Prof:
        id = 7
        slot = 1
        name = "张华斌"
        relation = None
        age = 70
        gender = "男"

    merged = merge_relative_slots(
        [{"slot": 1, "name": "张华斌", "relation": "父亲",
          "metrics": [{"name": "CA19-9", "value": 40}]}],
        [Prof()],
    )
    assert merged[0]["profile_id"] == 7
    assert merged[0]["relation"] == "父亲"
    assert merged[0]["metrics"][0]["name"] == "CA19-9"
    again = resolve_book_person("r1", merged)
    assert again["selected"]["relative"]["profile_id"] == 7
