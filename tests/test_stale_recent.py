"""停记多日仍被说成「最近记录挺丰富」，以及闲聊收尾到未问的鱼油。

回放夹具按 2026-11-27 生产调查固定，不读产库：
最新饮食 11 月 4 日，空窗 23 天；10-14～11-04 共 8 餐；
recent_diet 封顶 12 条，实际跨度 10-12～11-04；10 月运动 6 次。
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

from ai_platform.generate import composer as composer_mod
from ai_platform.generate.composer import (
    COMPOSER_SYSTEM,
    build_composer_payload,
    build_profile_card,
    strip_daily_life_plan_pivot,
    strip_unasked_plan_name,
    truncate_payload,
    user_asked_plan,
)
from ai_platform.generate.generator import ReplyGenerator
from ai_platform.safety_gate.gate import GateAction, GateResult
from shared.constants import service_messages as sm
from shared.schemas.understanding import Intent, UnderstandingOutput
from shared.utils.health_context import (
    build_health_context,
    diet_line_body,
    exercise_count_in_month,
    listed_meal_count,
)
from shared.utils.portrait import build_portrait_facts

UTC = timezone.utc
CN = timezone(timedelta(hours=8))
AS_OF = datetime(2026, 11, 27, 12, 52, tzinfo=CN)
STALE_CHAT = "好像很久没有给你更新信息了"


def _at(day: str, hour_utc: int = 4) -> datetime:
    year, month, day_n = (int(part) for part in day.split("-"))
    return datetime(year, month, day_n, hour_utc, tzinfo=UTC)


def _client():
    return SimpleNamespace(
        age=45, gender="男", tags=[], meds=[],
        profile_completeness=1.0, service_mode="advisor_bound",
        consented_at="2026-09-01",
    )


def _plan():
    return SimpleNamespace(
        title="鱼油", starts_on="2026-10-15", ends_on=None,
        items=[{"name": "鱼油", "dose": "1", "timing": "晚"}],
    )


def _row(day: str, *, hour: int = 4, diet=None, exercise=None, metrics=None,
         adherence=None, raw_text=""):
    return SimpleNamespace(
        created_at=_at(day, hour),
        metrics=metrics or [],
        diet=diet or [],
        exercise=exercise or [],
        adherence=adherence,
        raw_text=raw_text,
    )


def _meal(day: str, item: str, meal: str = "dinner", hour: int = 4):
    return _row(day, hour=hour, diet=[{"item": item, "meal": meal}], raw_text=item)


def _ride(day: str, activity: str, hour: int = 4, distance: str = ""):
    exercise = {"activity": activity}
    if distance:
        exercise["distance_text"] = distance
    return _row(day, hour=hour, exercise=[exercise], raw_text=activity)


def replay_records():
    """调查报告里的餐次和运动。多出来的 10-11 / 10-10 用来把饮食列表顶到上限。"""
    meals = [
        _meal("2026-11-04", "面、牛骨头、煎饼"),
        _meal("2026-10-19", "紫米饭、鸡胸肉、卤牛肉、水煮蛋、西兰花"),
        _meal("2026-10-17", "紫米饭、青菜、鸡蛋"),
        _meal("2026-10-16", "晚餐炒面", hour=11),
        _meal("2026-10-16", "午餐米饭", meal="lunch", hour=4),
        _meal("2026-10-15", "紫米饭、牛肉"),
        _meal("2026-10-14", "午餐口蘑", meal="lunch", hour=6),
        _meal("2026-10-14", "早餐牛奶泡麦片", meal="breakfast", hour=1),
        _meal("2026-10-13", "10月13日晚餐", hour=11),
        _meal("2026-10-13", "10月13日午餐", meal="lunch", hour=4),
        _meal("2026-10-12", "10月12日晚餐", hour=11),
        _meal("2026-10-12", "10月12日早餐", meal="breakfast", hour=1),
        _meal("2026-10-11", "10月11日晚餐"),
        _meal("2026-10-10", "10月10日晚餐"),
    ]
    moves = [
        _ride("2026-10-01", "骑车", hour=2),
        _ride("2026-10-01", "球类", hour=8),
        _ride("2026-10-11", "骑车", hour=2, distance="89.15km"),
        _ride("2026-10-11", "骑车", hour=8, distance="90.72km"),
        _ride("2026-10-17", "骑车", hour=3, distance="34.07公里"),
        _ride("2026-10-31", "骑车", hour=4, distance="79.44km"),
        _ride("2026-09-30", "跑步", hour=2, distance="5公里"),
        _ride("2026-09-30", "运动", hour=8),
        _row(
            "2026-11-20", hour=4,
            exercise=[{"activity": "骑车", "distance_text": "10km"}],
            raw_text="[已撤销] 骑行",
        ),
    ]
    others = [
        _row("2026-11-01", metrics=[{"type": "weight", "value": 70}], raw_text="体重70"),
        _row("2026-11-02", adherence="yes", raw_text="鱼油吃了"),
    ]
    return meals + moves + others


def replay_health():
    return build_health_context(
        _client(), replay_records(), plan=_plan(), now=AS_OF)


def test_t1_long_gap_chat_states_gap_and_omits_unasked_plan(monkeypatch):
    """「好像很久没有更新」且最后一餐距今 23 天：先有空窗事实，卡片不带鱼油。"""
    health = replay_health()
    assert health["as_of"] == "2026-11-27"
    assert health["last_diet_on"] == "2026-11-04"
    assert health["days_since_last_diet"] == 23
    assert health["last_exercise_on"] == "2026-10-31"
    assert health["days_since_last_exercise"] == 27
    assert health["checkin_days_7"] == 0
    assert health["diet_stale"] is True
    assert health["diet_gap_note"] == "2026-11-04之后无饮食记录，截至2026-11-27已空窗23天。"
    assert health["diet_list_label"] == "空窗前的饮食列表（不是近期）"
    assert health["recent_diet"][0].startswith("2026-11-04 ")
    assert "面、牛骨头、煎饼" in health["recent_diet"][0]
    assert user_asked_plan(STALE_CHAT) is False

    card = build_profile_card(_client(), health, user_text=STALE_CHAT)
    blob = json.dumps(card, ensure_ascii=False)
    for key in (
        "as_of", "checkin_days_7", "checkin_days_30", "recent_diet_at",
        "last_diet_on", "days_since_last_diet",
        "last_exercise_on", "days_since_last_exercise", "gap_note",
    ):
        assert key in card, key
    assert card["days_since_last_diet"] == 23
    assert card["checkin_days_7"] == 0
    assert card["plan_asked"] is False
    assert "plan_title" not in card
    assert "鱼油" not in blob
    assert "方案 鱼油" not in (card.get("summary_line") or "")
    assert "last_adherence_on" not in card
    assert "不要主动讲方案名" in card["plan_note"]
    assert "持续执行中" not in blob

    prompt = Path("ai_platform/understand/prompt_v1.1.md").read_text(encoding="utf-8")
    for text in (prompt, COMPOSER_SYSTEM):
        assert "先说空窗" in text
        assert "最近很丰富" in text
        assert "不要把「最近」做成禁词" in text
        assert "禁止说「最近」" not in text
        assert "禁止说最近" not in text
        assert "有餐的最近若干天" in text
        assert "checkin_days_7" in text

    # 日常闲聊剥离不覆盖这句；主修是卡片里没有方案名。
    leaked = "是有一阵子没聊了。鱼油方案也在持续执行中。有新的记录随时告诉我。"
    assert strip_daily_life_plan_pivot(STALE_CHAT, leaked) == leaked
    residual = strip_unasked_plan_name(STALE_CHAT, leaked, "鱼油")
    assert "鱼油" not in residual
    assert "一阵子" in residual

    monkeypatch.setenv("COMPOSER_ENABLED", "true")
    seen = {}

    def _capture(payload):
        seen["card"] = payload["profile_card"]
        return "是有一阵子没更新了。11月4日之后没有新的饮食记录。"

    monkeypatch.setattr(composer_mod, "compose", _capture)
    reply = ReplyGenerator().generate(
        user_text=STALE_CHAT,
        gate_result=GateResult(action=GateAction.ALLOW, reply="草稿"),
        understanding_output=UnderstandingOutput(intent=Intent.CHAT),
        client=_client(),
        health=health,
        history=[],
    )
    assert "鱼油" not in json.dumps(seen["card"], ensure_ascii=False)
    assert seen["card"]["days_since_last_diet"] == 23
    assert seen["card"]["plan_asked"] is False
    assert "空窗" in reply or "没有新的饮食" in reply
    assert "鱼油" not in reply


def test_t2_window_counts_use_span_and_month_facts_not_bare_diet_n():
    health = replay_health()
    span = health["diet_span"]
    assert span["from"] == "2026-10-12"
    assert span["to"] == "2026-11-04"
    assert span["meals"] == 12
    assert span["capped"] is True
    assert "不是别的日历窗口" in span["note"]
    assert listed_meal_count(health, "2026-10-14", "2026-11-04") == 8
    assert exercise_count_in_month(health, "2026-10") == 6
    assert exercise_count_in_month(health, "2026-09") == 2
    assert exercise_count_in_month(health, "2026-11") is None
    assert "diet_n" not in health

    portrait = build_portrait_facts(_client(), health)
    assert "diet_n" not in portrait["recent_records"]
    assert portrait["recent_records"]["diet_span"]["meals"] == 12
    assert portrait["recent_records"]["diet_span"]["capped"] is True

    card = build_profile_card(
        _client(), health,
        user_text="10月14日到11月4日到底有几餐，10月运动几次",
    )
    assert card["diet_span"]["meals"] == 12
    assert card["diet_span"]["from"] == "2026-10-12"
    assert card["diet_span"]["capped"] is True
    october = next(
        row for row in card["exercise_month_counts"] if row["month"] == "2026-10")
    assert october["count"] == 6
    assert "diet_n" not in json.dumps(card, ensure_ascii=False)


def test_t3_recent_meal_is_not_a_gap_and_newest_stays_first():
    now = datetime(2026, 11, 27, 8, 0, tzinfo=CN)
    records = [
        _meal("2026-09-30", "月饼"),
        _meal("2026-11-26", "昨天的面条"),
        _meal("2026-11-27", "今天的米饭", hour=1),
    ]
    health = build_health_context(SimpleNamespace(), records, now=now)
    assert health["last_diet_on"] == "2026-11-27"
    assert health["days_since_last_diet"] == 0
    assert health["diet_stale"] is False
    assert health["diet_gap_note"] is None
    assert health["gap_note"] is None
    assert health["diet_list_label"] == "近期饮食"
    assert diet_line_body(health["recent_diet"][0]) == "晚餐：今天的米饭"
    assert health["recent_diet"][0].startswith("2026-11-27 ")
    assert "2026-09-30" not in health["recent_diet"][0]

    yesterday = build_health_context(
        SimpleNamespace(),
        [_meal("2026-09-30", "月饼"), _meal("2026-11-26", "昨天的面条")],
        now=now,
    )
    assert yesterday["days_since_last_diet"] == 1
    assert yesterday["diet_stale"] is False
    assert yesterday["diet_gap_note"] is None
    assert diet_line_body(yesterday["recent_diet"][0]) == "晚餐：昨天的面条"

    week_ago = build_health_context(
        SimpleNamespace(), [_meal("2026-11-21", "还在七天内")], now=now)
    assert week_ago["days_since_last_diet"] == 6
    assert week_ago["diet_stale"] is False
    stale = build_health_context(
        SimpleNamespace(), [_meal("2026-11-20", "刚好七天")], now=now)
    assert stale["days_since_last_diet"] == 7
    assert stale["diet_stale"] is True
    assert "空窗" in stale["diet_gap_note"]


def test_t4_never_recorded_dates_stay_null():
    health = build_health_context(SimpleNamespace(), [], now=AS_OF)
    assert health["last_diet_on"] is None
    assert health["days_since_last_diet"] is None
    assert health["last_exercise_on"] is None
    assert health["days_since_last_exercise"] is None
    assert health["diet_gap_note"] is None
    assert health["exercise_gap_note"] is None
    assert health["gap_note"] is None
    assert health["diet_span"] is None
    assert health["last_adherence_on"] is None
    assert health["days_since_last_adherence"] is None
    blob = json.dumps(health, ensure_ascii=False)
    assert "1970" not in blob
    assert "0001-01-01" not in blob

    revoked = _row(
        "2026-11-04",
        diet=[{"item": "火锅", "meal": "dinner"}],
        exercise=[{"activity": "跑步"}],
        raw_text="[已撤销] 火锅",
    )
    hidden = build_health_context(SimpleNamespace(), [revoked], now=AS_OF)
    assert hidden["last_diet_on"] is None
    assert hidden["days_since_last_diet"] is None
    assert hidden["last_exercise_on"] is None
    assert hidden["days_since_last_exercise"] is None

    card = build_profile_card(None, health, user_text=STALE_CHAT)
    assert card["last_diet_on"] is None
    assert card["days_since_last_diet"] is None
    assert card["last_exercise_on"] is None
    assert card["days_since_last_exercise"] is None


def test_t5_asked_plan_includes_last_adherence_not_continuous_claim():
    health = replay_health()
    assert health["last_adherence_on"] == "2026-11-02"
    assert health["days_since_last_adherence"] == 25
    assert "不要说持续执行中" in health["adherence_note"]

    for text in ("鱼油吃了没", "我的方案怎么样", "补剂吃了吗", "今天打卡了没"):
        assert user_asked_plan(text) is True, text
        card = build_profile_card(_client(), health, user_text=text)
        assert card["plan_asked"] is True
        assert card["plan_title"] == "鱼油"
        assert card["last_adherence_on"] == "2026-11-02"
        assert card["days_since_last_adherence"] == 25
        assert "不要说持续执行中" in card["adherence_note"]
        assert "已隔25天" in card["adherence_note"]
        kept = strip_unasked_plan_name(text, "鱼油方案也在持续执行中。", "鱼油")
        assert "鱼油" in kept

    fresh = build_health_context(
        SimpleNamespace(),
        [_row("2026-11-27", adherence="yes", raw_text="吃了")],
        plan=_plan(),
        now=AS_OF,
    )
    assert fresh["days_since_last_adherence"] == 0
    assert "已隔" not in fresh["adherence_note"]
    assert "不要说持续执行中" in fresh["adherence_note"]


def test_t6_composer_off_keeps_previous_chat_path(monkeypatch):
    """关终审时不调用终审。只点了未问方案名的草稿不会发出去。
    空窗天数在健康上下文里，不靠开关来修。
    """
    monkeypatch.delenv("COMPOSER_ENABLED", raising=False)

    def _boom(payload):
        raise AssertionError("composer 不该被调用")

    monkeypatch.setattr(composer_mod, "compose", _boom)
    health = replay_health()
    reply = ReplyGenerator().generate(
        user_text=STALE_CHAT,
        gate_result=GateResult(action=GateAction.ALLOW, reply="草稿里写了鱼油"),
        understanding_output=UnderstandingOutput(intent=Intent.CHAT),
        client=_client(),
        health=health,
        history=[],
    )
    assert reply == sm.CHAT_OFFTOPIC_REPLY
    assert health["days_since_last_diet"] == 23


def test_gap_fields_survive_card_compression():
    health = replay_health()
    card = build_profile_card(_client(), health, user_text=STALE_CHAT)
    card["portrait"] = "档" * 2000
    card["recent_diet"] = ["餐" * 400] * 6
    payload = build_composer_payload(
        user_text=STALE_CHAT,
        history=[SimpleNamespace(direction="in", content="x" * 1500) for _ in range(6)],
        profile_card=card,
        reference_draft="r" * 4000,
        gate_verdict={"action": "allow"},
    )
    cut = truncate_payload(payload, budget=6000)
    kept = cut["profile_card"]
    assert kept["as_of"] == "2026-11-27"
    assert kept["checkin_days_7"] == 0
    assert kept["checkin_days_30"] == 4
    assert str(kept["recent_diet_at"]).startswith("2026-11-04")
    assert kept["last_diet_on"] == "2026-11-04"
    assert kept["days_since_last_diet"] == 23
    assert kept["last_exercise_on"] == "2026-10-31"
    assert kept["days_since_last_exercise"] == 27
    assert "空窗23天" in kept["gap_note"]
    assert kept["exercise_window"].startswith("截至2026-11-27")
    assert kept.get("plan_asked") is False
    assert "鱼油" not in json.dumps(kept, ensure_ascii=False)


def test_service_channel_does_not_reuse_h5_summary_stale():
    """客服空窗用 7 个北京日历日。不调用健康本 H5 那套 14 天滚动摘要判断。"""
    for path in (
        "shared/utils/health_context.py",
        "ai_platform/generate/composer.py",
    ):
        text = Path(path).read_text(encoding="utf-8")
        assert "summary_is_stale(" not in text
        assert "import summary_is_stale" not in text
