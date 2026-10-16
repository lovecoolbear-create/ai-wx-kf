"""健康本只读视图：按天分组、今日该吃、本人/亲属切换。不写打卡。"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace

from shared.utils.health_book import (
    group_meals_by_day, merge_relative_slots, resolve_book_person,
    shadow_meals_as_entries, today_eat_status,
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
    assert today_eat_status(_plan(), None, today=TODAY)["code"] == "not_yet"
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
