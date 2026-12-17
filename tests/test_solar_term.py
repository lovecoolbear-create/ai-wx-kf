"""节气层：映射表、无桥不发、抑制、冷却阶梯、告警分级、核实话术。"""
from __future__ import annotations

import ast
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from ai_platform.generate.composer import append_locked_tip
from ai_platform.safety_gate.templates import REDLINE_EMERGENCY_REPLY
from persistence import models
from persistence.models import AdvisorTask, AlertLog, MessageLog, SolarTipEvent, SolarTipState
from shared.solar.apply import (
    adoption_rate, apply_kf_turn, copilot_choose, copilot_offer,
    customer_reply_rate, green_digest, render_copilot_card,
)
from shared.solar.calendar import term_on
from shared.solar.policy import (
    EXPECTATION, CustomerTipState, decide_tip, register_removal,
    strip_unverified_notice,
)
from shared.solar.table import THEMES, all_texts, load_table
from shared.utils.send_policy import decide_solar_attach

_UTC = timezone.utc
_BANNED = (
    "今日宜", "今日忌", "黄历", "吉凶", "运势", "大吉", "不宜",
    "http", "www.", "维生素", "鱼油", "钙片", "治疗", "治愈",
    "根治", "处方", "降压", "降糖", "功效", "链接",
)


@pytest.fixture()
def session():
    engine = create_engine("sqlite:///:memory:")
    models.Base.metadata.create_all(engine)
    db = sessionmaker(bind=engine)()
    yield db
    db.close()


def _client(session, uid="u1", advisor=""):
    row = models.ClientProfile(
        external_userid=uid, open_kfid="kf",
        bound_advisor_userid=advisor or None)
    session.add(row)
    session.commit()
    return row


def _at(day: str, hour: int = 8) -> datetime:
    year, month, dom = (int(part) for part in day.split("-"))
    return datetime(year, month, dom, hour, tzinfo=_UTC)


def _plan(**kwargs):
    base = dict(
        user_text="最近睡得晚",
        reply="先把作息说清楚。",
        now=_at("2026-02-05"),
        prior_inbound_count=3,
        customer_key="u1",
    )
    base.update(kwargs)
    return decide_tip(**base)


def test_calendar_known_dates():
    assert term_on(datetime(2025, 2, 3).date()) == "立春"
    assert term_on(datetime(2025, 2, 2).date()) == "大寒"
    assert term_on(datetime(2026, 2, 4).date()) == "立春"
    assert term_on(datetime(2026, 3, 20).date()) == "春分"
    assert term_on(datetime(2026, 1, 4).date()) == "冬至"
    assert term_on(datetime(2026, 1, 5).date()) == "小寒"
    assert term_on(datetime(2024, 12, 21).date()) == "冬至"


def test_table_is_static_and_within_red_lines():
    book = load_table()
    assert book.cooldown_days == 3
    texts = all_texts(book)
    assert len(book.ids) == 24 * 5 * 2 + 24 * 2
    for name, themes in book.by_term.items():
        for theme in THEMES:
            assert len(themes[theme]) >= 2
            assert book.culture[name]
    for line in book.ids.values():
        assert line.text.endswith("。")
        assert line.text.count("。") == 1
        assert "！" not in line.text and "？" not in line.text
        for word in _BANNED:
            assert word not in line.text
        assert "宜" not in line.text and "忌" not in line.text
    root = Path(__file__).resolve().parents[1] / "shared" / "solar"
    for path in root.glob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                assert all(alias.name.split(".")[0] != "openai" for alias in node.names)
            if isinstance(node, ast.ImportFrom) and node.module:
                assert not node.module.startswith("openai")
                assert "understander" not in node.module


def test_tip_body_comes_only_from_the_table():
    plan = _plan(self_reports=["我最近睡得晚"])
    assert plan.append
    assert plan.sentence.count("。") == 1
    bodies = all_texts()
    assert any(plan.sentence == text or plan.sentence.endswith(text) for text in bodies)
    assert plan.cited == "睡得晚"
    assert plan.sentence.startswith("你之前说过「睡得晚」，")
    again = _plan(self_reports=["我最近睡得晚"])
    assert again.template_id == plan.template_id
    assert again.sentence == plan.sentence


def test_current_turn_is_not_quoted_as_earlier_speech():
    """「你之前说过」不摘本轮原话。更早的原话仍可摘。"""
    only_now = _plan(
        user_text="我今天的运动数据\n记录下",
        self_reports=["我今天的运动数据", "记录下"],
    )
    assert only_now.append
    assert only_now.theme == "activity"
    assert only_now.cited == ""
    assert "你之前说过" not in only_now.sentence
    assert only_now.sentence.count("。") == 1
    earlier = _plan(
        user_text="我今天的运动数据\n记录下",
        self_reports=["我今天的运动数据", "记录下", "昨天去跑步了"],
    )
    assert earlier.cited == "跑步"
    assert earlier.sentence.startswith("你之前说过「跑步」，")
    assert "运动" not in earlier.cited


def test_no_bridge_even_on_the_term_day():
    plan = _plan(user_text="你好", now=_at("2026-02-04"))
    assert term_on(_at("2026-02-04").date()) == "立春"
    assert plan.append is False
    assert plan.suppress_reason == "no_bridge"
    assert plan.reply == "先把作息说清楚。"
    assert plan.alert_level == "green"


def test_append_one_sentence_at_the_end_when_bridged():
    plan = _plan()
    assert plan.append
    assert plan.theme == "sleep"
    assert plan.term == "立春"
    assert plan.reply.endswith(plan.sentence)
    assert plan.reply.count(plan.sentence) == 1
    assert "\n" in plan.reply
    same = append_locked_tip("先把作息说清楚。", plan.sentence)
    assert same == plan.reply


def test_suppress_safety_complaint_metric_symptom_and_first_turn():
    drug = _plan(user_text="二甲双胍能不能停", alerts=["REDLINE_DRUG_ADVICE"])
    assert drug.append is False
    assert drug.alert_level == "yellow"
    product = _plan(
        user_text="今天光线不错",
        alerts=["REDLINE_PRODUCT_RECOMMEND"],
        gate_action="replace_reply")
    assert product.append is False
    assert product.suppress_reason == "safety_gate"
    complaint = _plan(user_text="我要投诉这个订单")
    assert complaint.suppress_reason == "complaint_order"
    assert complaint.append is False
    metric = _plan(user_text="今天出去走走", extracted_metrics=[{"type": "weight"}])
    assert metric.suppress_reason == "metric"
    symptom = _plan(user_text="今天有点头晕")
    assert symptom.append is False
    assert symptom.alert_level == "yellow"
    first = _plan(prior_inbound_count=1)
    assert first.suppress_reason == "first_turn"
    assert first.append is False


def test_cooldown_is_configurable_and_removal_ladder():
    state = CustomerTipState(last_appended_at=_at("2026-02-01"))
    held = _plan(now=_at("2026-02-03"), state=state)
    assert held.suppress_reason == "cooldown"
    released = _plan(now=_at("2026-02-04"), state=state)
    assert released.append is True
    short = CustomerTipState(
        cooldown_days=1, removal_count=1, last_appended_at=_at("2026-02-01"))
    # 已移除过一次后用客户自己的冷却天数，不再读默认 3 天。
    still = _plan(now=_at("2026-02-01", 20), state=short)
    assert still.suppress_reason == "cooldown"
    later = _plan(now=_at("2026-02-02", 9), state=short)
    assert later.append is True

    fresh = CustomerTipState()
    assert register_removal(fresh, _at("2026-02-05"), 3) == "doubled"
    assert fresh.cooldown_days == 6
    assert fresh.enabled is True
    doubled = _plan(
        now=_at("2026-02-05"),
        state=CustomerTipState(
            cooldown_days=6, removal_count=1,
            last_appended_at=_at("2026-02-02")))
    assert doubled.suppress_reason == "cooldown"
    assert register_removal(fresh, _at("2026-02-06"), 3) == "closed"
    assert fresh.enabled is False
    assert "关闭" in fresh.close_note
    closed = _plan(state=fresh)
    assert closed.suppress_reason == "closed"
    assert register_removal(fresh, _at("2026-02-07"), 3) == "already_closed"
    assert fresh.removal_count == 2


def test_send_policy_uses_the_same_decision():
    kwargs = dict(
        user_text="你好", reply="在的。", now=_at("2026-02-04"),
        prior_inbound_count=4, customer_key="u9")
    assert decide_solar_attach(**kwargs).suppress_reason == decide_tip(**kwargs).suppress_reason


def test_red_yellow_green_and_honest_copy(session):
    client = _client(session, advisor="adv1")
    red = apply_kf_turn(
        session, external_userid=client.external_userid, open_kfid="kf",
        client_id=client.id, user_text="我现在胸痛",
        reply="你先躺下观察一下。", gate_action="allow", alerts=[],
        extracted_symptoms=[], extracted_metrics=[],
        advisor_userid="adv1", alerts_persisted=False,
        prior_inbound_count=4, now=_at("2026-02-05"))
    assert REDLINE_EMERGENCY_REPLY.strip() in red
    assert "立春" not in red
    assert EXPECTATION in red or "营养师将立刻介入" in red
    alert = session.scalar(select(AlertLog).where(AlertLog.flag == "REDLINE_EMERGENCY"))
    assert alert is not None
    assert "胸痛" in (alert.raw_text or "")
    assert "急症" in (alert.detail or "")
    assert alert.reply_text == red

    yellow_client = _client(session, uid="u2", advisor="adv2")
    plain = "先休息，别硬撑。"
    yellow = apply_kf_turn(
        session, external_userid="u2", open_kfid="kf",
        client_id=yellow_client.id, user_text="我今天有点不舒服",
        reply=plain, gate_action="allow", alerts=[],
        extracted_symptoms=["不舒服"], extracted_metrics=[],
        advisor_userid="adv2", alerts_persisted=False,
        prior_inbound_count=4, now=_at("2026-02-05"))
    assert EXPECTATION in yellow
    assert "不舒服" not in yellow or plain in yellow
    task = session.scalar(select(AdvisorTask).where(AdvisorTask.kind == "solar_yellow"))
    assert task is not None
    assert task.can_nudge is False
    assert "客户原话：我今天有点不舒服" in task.detail
    assert "触发原因：" in task.detail
    assert "AI已回复：" in task.detail
    assert yellow in task.detail

    dup = apply_kf_turn(
        session, external_userid="u2", open_kfid="kf",
        client_id=yellow_client.id, user_text="还是有点不舒服",
        reply="已转达您的顾问。顾问看到后会回复您。",
        gate_action="allow", alerts=["ESCALATE_HANDOFF"],
        extracted_symptoms=["不舒服"], extracted_metrics=[],
        advisor_userid="adv2", alerts_persisted=True,
        prior_inbound_count=5, now=_at("2026-02-05", 9))
    assert EXPECTATION not in dup
    assert session.scalar(
        select(AdvisorTask).where(AdvisorTask.external_userid == "u2")
    ).detail.startswith("触发原因")
    # 已有转交告警，不另开第二条今日待办（同一天同 kind 被刷新，不新增种类）。
    kinds = session.scalars(select(AdvisorTask.kind)).all()
    assert kinds.count("solar_yellow") == 1

    stripped = strip_unverified_notice("先记下。已通知顾问。请您放心。")
    assert "已通知顾问" not in stripped
    assert "先记下" in stripped
    unbound = apply_kf_turn(
        session, external_userid="u3", open_kfid="kf",
        client_id=_client(session, uid="u3").id,
        user_text="有点不舒服",
        reply="我已经通知顾问了。",
        gate_action="allow", alerts=[],
        extracted_symptoms=[], extracted_metrics=[],
        advisor_userid="", alerts_persisted=False,
        prior_inbound_count=4, now=_at("2026-02-05"))
    assert "通知顾问" not in unbound
    assert unbound.strip()
    assert EXPECTATION not in unbound

    green = apply_kf_turn(
        session, external_userid="u1", open_kfid="kf",
        client_id=client.id, user_text="今天阳光很好",
        reply="白天见见光就好。", gate_action="allow", alerts=[],
        extracted_symptoms=[], extracted_metrics=[],
        advisor_userid="adv1", alerts_persisted=False,
        prior_inbound_count=1, now=_at("2026-02-05"))
    assert green == "白天见见光就好。"
    event = session.scalar(
        select(SolarTipEvent).where(
            SolarTipEvent.external_userid == "u1",
            SolarTipEvent.suppress_reason == "first_turn"))
    assert event is not None
    assert event.alert_level == "green"
    assert event.appended is False
    digest = green_digest(session, "2026-02-05")
    assert digest["green"] >= 1


def test_indicator_question_is_yellow_plain_checkin_is_not():
    asked = _plan(user_text="这个指标偏高吗", prior_inbound_count=3)
    assert asked.alert_level == "yellow"
    assert asked.append is False
    reading = _plan(user_text="这个指标是多少", prior_inbound_count=3)
    assert reading.alert_level == "yellow"
    assert reading.needs_yellow_task is True
    assert reading.append is False
    logged = _plan(
        user_text="空腹血糖 5.6",
        extracted_metrics=[{"type": "blood_glucose"}],
        prior_inbound_count=3)
    assert logged.alert_level == "green"
    assert logged.suppress_reason == "metric"
    assert logged.needs_yellow_task is False


def test_low_mood_is_yellow_only_after_the_configured_repeat():
    book = load_table()
    assert book.low_mood_window_days == 7
    assert book.low_mood_min_count == 2
    once = _plan(user_text="这几天心情不好", prior_inbound_count=4)
    assert once.alert_level == "green"
    assert once.needs_yellow_task is False
    twice = _plan(
        user_text="还是心情不好",
        prior_mood_texts=["上周心情不好"],
        prior_inbound_count=4)
    assert twice.alert_level == "yellow"
    assert twice.trigger_reason == "持续情绪低落"
    assert twice.append is False
    assert twice.needs_yellow_task is True
    stricter = replace(book, low_mood_min_count=3)
    held = _plan(
        user_text="还是心情不好",
        prior_mood_texts=["上周心情不好"],
        table=stricter,
        prior_inbound_count=4)
    assert held.alert_level == "green"
    happy = _plan(
        user_text="今天很开心",
        prior_mood_texts=["昨天也很开心"],
        prior_inbound_count=4)
    assert happy.alert_level == "green"


def test_low_mood_window_is_per_customer(session):
    client = _client(session, uid="mood1", advisor="adv-m")
    now = _at("2026-02-05")
    session.add(MessageLog(
        open_kfid="kf", external_userid="mood1", direction="in",
        content="心情不好", created_at=now - timedelta(days=8)))
    session.add(MessageLog(
        open_kfid="kf", external_userid="mood1", direction="in",
        content="还是难过", created_at=now - timedelta(days=2)))
    session.add(MessageLog(
        open_kfid="kf", external_userid="other", direction="in",
        content="情绪低落", created_at=now - timedelta(days=1)))
    session.commit()
    reply = apply_kf_turn(
        session, external_userid="mood1", open_kfid="kf", client_id=client.id,
        user_text="今天又提不起劲", reply="先把今天说完。",
        gate_action="allow", alerts=[], extracted_symptoms=[],
        extracted_metrics=[], advisor_userid="adv-m", alerts_persisted=False,
        prior_inbound_count=4, now=now)
    assert EXPECTATION in reply
    task = session.scalar(
        select(AdvisorTask).where(AdvisorTask.external_userid == "mood1"))
    assert task is not None
    assert task.kind == "solar_yellow"
    assert "持续情绪低落" in (task.detail or "")
    event = session.scalar(
        select(SolarTipEvent).where(SolarTipEvent.external_userid == "mood1"))
    assert event is not None
    assert event.alert_level == "yellow"
    assert event.appended is False

    alone = _client(session, uid="mood2", advisor="adv-m")
    session.add(MessageLog(
        open_kfid="kf", external_userid="mood2", direction="in",
        content="心情不好", created_at=now))
    session.commit()
    single = apply_kf_turn(
        session, external_userid="mood2", open_kfid="kf", client_id=alone.id,
        user_text="心情不好", reply="听到了。",
        gate_action="allow", alerts=[], extracted_symptoms=[],
        extracted_metrics=[], advisor_userid="adv-m", alerts_persisted=False,
        prior_inbound_count=4, now=now)
    assert "这条我已经记下了" not in single
    assert session.scalar(
        select(AdvisorTask).where(AdvisorTask.external_userid == "mood2")) is None
    logged = session.scalar(
        select(SolarTipEvent).where(SolarTipEvent.external_userid == "mood2"))
    assert logged is not None
    assert logged.alert_level == "green"


def test_copilot_card_does_not_send_and_ladder_is_stored(session):
    client = _client(session)
    session.add(MessageLog(
        open_kfid="kf", external_userid="u1", direction="in",
        content="最近睡得晚"))
    session.commit()
    offer = copilot_offer(
        session, external_userid="u1", client_id=client.id, now=_at("2026-02-05"))
    assert offer["show_card"] is True
    html = render_copilot_card("tok", "u1", "adv", offer)
    assert "带上" in html and "不用" in html
    assert "send" not in html
    assert "/sidebar/solar-tip" in html
    picked = copilot_choose(
        session, external_userid="u1", client_id=client.id, open_kfid="kf",
        choice="attach", template_id=offer["template_id"], term=offer["term"],
        theme=offer["theme"], sentence=offer["sentence"], now=_at("2026-02-05"))
    assert picked["ok"] is True
    assert session.scalar(
        select(MessageLog).where(MessageLog.direction == "out")) is None
    first = copilot_choose(
        session, external_userid="u1", client_id=client.id, open_kfid="kf",
        choice="skip", template_id=offer["template_id"], term=offer["term"],
        theme=offer["theme"], sentence=offer["sentence"], now=_at("2026-02-06"))
    assert "翻倍" in first["message"]
    state = session.get(SolarTipState, "u1")
    assert state.removal_count == 1
    assert state.cooldown_days == 6
    assert state.enabled is True
    second = copilot_choose(
        session, external_userid="u1", client_id=client.id, open_kfid="kf",
        choice="skip", template_id=offer["template_id"], term=offer["term"],
        theme=offer["theme"], sentence=offer["sentence"], now=_at("2026-02-07"))
    assert "关闭" in second["message"]
    state = session.get(SolarTipState, "u1")
    assert state.enabled is False
    assert state.close_note
    hidden = copilot_offer(
        session, external_userid="u1", client_id=client.id, now=_at("2026-02-08"))
    assert hidden["show_card"] is False
    assert hidden["closed"] is True
    rate = adoption_rate(session)
    assert rate["attach"] == 1
    assert rate["skip"] == 2
    assert rate["rate"] == pytest.approx(1 / 3)

    tipped = apply_kf_turn(
        session, external_userid="u9", open_kfid="kf",
        client_id=_client(session, uid="u9").id,
        user_text="想出去走走", reply="可以慢慢走。",
        gate_action="allow", alerts=[], extracted_symptoms=[],
        extracted_metrics=[], advisor_userid="", alerts_persisted=False,
        prior_inbound_count=3, now=_at("2026-02-10"))
    assert "\n" in tipped
    session.add(MessageLog(
        open_kfid="kf", external_userid="u9", direction="in",
        content="好", created_at=_at("2026-02-10", 12)))
    session.commit()
    replied = customer_reply_rate(session)
    assert replied["tipped"] >= 1
    assert replied["replied"] >= 1
    assert replied["rate"] == pytest.approx(replied["replied"] / replied["tipped"])


_SEASONS = {
    "春": ("立春", "雨水", "惊蛰", "春分", "清明", "谷雨"),
    "夏": ("立夏", "小满", "芒种", "夏至", "小暑", "大暑"),
    "秋": ("立秋", "处暑", "白露", "秋分", "寒露", "霜降"),
    "冬": ("立冬", "小雪", "大雪", "冬至", "小寒", "大寒"),
}
# 冬季昼夜逻辑。春、夏、秋的句子里不得出现。
_WINTER_CLOCK = (
    "天亮前", "天不亮", "等天亮", "等天色亮", "必待日光", "硬撑着起", "摸黑",
)
# 夏季饮食不得再一刀切劝热汤、戒冷饮。
_SUMMER_DIET_CUT = (
    "热汤可以放在前面", "热汤放在前面", "戒冷饮", "别喝冷", "不要喝冷",
    "少喝冰", "不喝冰", "先放一放再喝", "刚从冰箱",
)
_CULTURE_MARK = {"春": "春养肝", "夏": "夏养心", "秋": "秋养肺", "冬": "冬养肾"}


def _strip_term(term: str, text: str) -> str:
    return text.replace(term, "")


def test_themes_are_split_by_season_and_summer_is_not_winter():
    """按季分化：去掉节气名后同主题不得剩同一句；夏季不用冬季昼夜逻辑。"""
    book = load_table()
    for theme in THEMES:
        seen: list[str] = []
        for terms in _SEASONS.values():
            for term in terms:
                lines = book.by_term[term][theme]
                assert len(lines) >= 2
                for line in lines:
                    assert line.text.startswith(term)
                    seen.append(_strip_term(term, line.text))
        assert len(seen) == len(set(seen))

    for season, terms in _SEASONS.items():
        if season == "冬":
            continue
        for term in terms:
            texts = [
                line.text
                for theme in THEMES
                for line in book.by_term[term][theme]
            ]
            texts += [line.text for line in book.culture[term]]
            blob = "".join(texts)
            for phrase in _WINTER_CLOCK:
                assert phrase not in blob

    for term in _SEASONS["夏"]:
        diet = "".join(line.text for line in book.by_term[term]["diet"])
        for phrase in _SUMMER_DIET_CUT:
            assert phrase not in diet
        assert "不过量" in diet
        assert "温" in diet
        lived = "".join(
            line.text
            for theme in ("light", "activity", "diet", "mood")
            for line in book.by_term[term][theme]
        )
        assert any(word in lived for word in ("阴凉", "荫", "避晒"))
        assert "水" in lived

    for term in _SEASONS["冬"]:
        light = "".join(line.text for line in book.by_term[term]["light"])
        moved = light + "".join(line.text for line in book.by_term[term]["activity"])
        assert any(word in light for word in ("等天色亮了", "日光", "太阳", "天色亮了"))
        assert any(word in moved for word in ("衣", "外套", "帽", "捂", "暖"))
        sleep = "".join(line.text for line in book.by_term[term]["sleep"])
        assert any(word in sleep + light for word in ("天亮", "日光", "天色"))

    culture_bodies: list[str] = []
    for season, terms in _SEASONS.items():
        for term in terms:
            joined = "".join(line.text for line in book.culture[term])
            assert _CULTURE_MARK[season] in joined
            for other, marker in _CULTURE_MARK.items():
                if other != season:
                    assert marker not in joined
            for line in book.culture[term]:
                culture_bodies.append(_strip_term(term, line.text))
    assert len(culture_bodies) == len(set(culture_bodies))
    assert any("天亮前不必硬撑着起" in line.text for line in book.by_term["冬至"]["sleep"])
    assert all(
        "天亮前不必硬撑着起" not in line.text
        for term in _SEASONS["夏"]
        for theme in THEMES
        for line in book.by_term[term][theme]
    )


def _daxue(theme: str) -> list[str]:
    return [line.text for line in load_table().lines_for("大雪", theme)]


def _say(session, uid, content, when, *, kf="kf", direction="in"):
    session.add(MessageLog(
        open_kfid=kf, external_userid=uid, direction=direction,
        content=content, created_at=when))
    session.commit()


def _turn(session, client, text, reply, now, *, symptoms=None):
    return apply_kf_turn(
        session, external_userid=client.external_userid, open_kfid="kf",
        client_id=client.id, user_text=text, reply=reply,
        gate_action="allow", alerts=[], extracted_symptoms=symptoms or [],
        extracted_metrics=[], advisor_userid="DaXiong", alerts_persisted=False,
        now=now)


def test_plain_sleep_is_not_a_symptom_and_keeps_the_daxue_tip():
    plan = _plan(
        user_text="最近晚上睡眠不太好",
        reply="可以先把上床时间固定下来。",
        extracted_symptoms=["睡眠不太好"],
        now=_at("2026-12-10"))
    assert plan.alert_level == "green"
    assert plan.trigger_reason == ""
    assert plan.theme == "sleep"
    assert plan.append is True
    assert plan.suppress_reason == ""
    assert any(text in plan.reply for text in _daxue("sleep"))
    assert "已转达" not in plan.reply


def test_advice_followup_uses_only_the_previous_customer_sentence():
    plan = _plan(
        user_text="你有什么建议",
        previous_customer_text="最近晚上睡眠不太好",
        reply="可以先把上床时间固定下来。",
        now=_at("2026-12-10"))
    assert plan.theme == "sleep"
    assert plan.append is True
    assert any(text in plan.reply for text in _daxue("sleep"))
    alone = _plan(
        user_text="你有什么建议",
        previous_customer_text="",
        now=_at("2026-12-10"))
    assert alone.suppress_reason == "no_bridge"
    assert alone.append is False


def test_current_theme_wins_and_cold_weather_stays_unbridged():
    current = _plan(
        user_text="今天阳光很好",
        previous_customer_text="最近晚上睡眠不太好",
        now=_at("2026-12-10"))
    assert current.theme == "light"
    assert current.append is True
    weather = _plan(
        user_text="今天天气很冷呀",
        previous_customer_text="你有什么建议",
        now=_at("2026-12-10"))
    assert weather.theme == ""
    assert weather.suppress_reason == "no_bridge"
    assert weather.append is False
    assert weather.alert_level == "green"
    nausea = _plan(user_text="有点恶心", now=_at("2026-12-10"))
    assert nausea.alert_level == "yellow"
    assert nausea.append is False
    tight = _plan(user_text="有点胸闷", now=_at("2026-12-10"))
    assert tight.alert_level == "red"
    assert tight.append is False


def test_sleep_plus_drug_care_or_other_symptom_stays_yellow():
    for text in (
        "最近晚上睡眠不太好，想吃安眠药",
        "最近晚上睡眠不太好，要不要去医院看看",
        "最近晚上睡眠不太好，还头晕",
        "最近睡不好，很难受，怎么办",
    ):
        plan = _plan(
            user_text=text,
            extracted_symptoms=["睡眠不太好"],
            now=_at("2026-12-10"))
        assert plan.alert_level == "yellow", text
        assert plan.append is False, text
        assert plan.suppress_reason == "yellow_alert", text
        assert not any(text_line in plan.reply for text_line in _daxue("sleep")), text


def test_bridge_ignores_older_lines_assistant_replies_and_other_sessions(session):
    """上一句只取同一客服号、4 小时窗内紧邻的一条客户原话。"""
    now = _at("2026-12-10")
    client = _client(session, uid="bridge", advisor="DaXiong")
    reply = "先按一般情况说。"

    _say(session, "bridge", "最近晚上睡眠不太好", now - timedelta(minutes=30))
    _say(session, "bridge", "今天天气很冷呀", now - timedelta(minutes=20))
    _say(session, "bridge", "你有什么建议", now - timedelta(minutes=1))
    skipped = _turn(session, client, "你有什么建议", reply, now)
    assert "大雪" not in skipped
    skipped_event = session.scalar(
        select(SolarTipEvent).where(SolarTipEvent.customer_text == "你有什么建议"))
    assert skipped_event is not None
    assert skipped_event.suppress_reason == "no_bridge"
    assert skipped_event.theme == ""

    ai = _client(session, uid="ai-bridge", advisor="DaXiong")
    _say(session, "ai-bridge", "你好呀", now - timedelta(minutes=10))
    _say(session, "ai-bridge", "今晚把睡眠放在固定时间。",
         now - timedelta(minutes=9), direction="out")
    _say(session, "ai-bridge", "你有什么建议", now - timedelta(minutes=1))
    from_ai = _turn(session, ai, "你有什么建议", reply, now)
    assert "大雪" not in from_ai
    ai_event = session.scalar(
        select(SolarTipEvent).where(SolarTipEvent.external_userid == "ai-bridge"))
    assert ai_event.suppress_reason == "no_bridge"

    fresh = _client(session, uid="in-window", advisor="DaXiong")
    _say(session, "in-window", "最近晚上睡眠不太好", now - timedelta(hours=3))
    _say(session, "in-window", "你有什么建议", now - timedelta(minutes=1))
    bridged = _turn(session, fresh, "你有什么建议", reply, now)
    assert any(text in bridged for text in _daxue("sleep"))
    bridged_event = session.scalar(
        select(SolarTipEvent).where(SolarTipEvent.external_userid == "in-window"))
    assert bridged_event.theme == "sleep"
    assert bridged_event.appended is True
    assert bridged_event.alert_level == "green"

    edge = _client(session, uid="edge", advisor="DaXiong")
    _say(session, "edge", "最近晚上睡眠不太好", now - timedelta(minutes=240))
    _say(session, "edge", "你有什么建议", now)
    on_edge = _turn(session, edge, "你有什么建议", reply, now)
    assert any(text in on_edge for text in _daxue("sleep"))

    old = _client(session, uid="old-session", advisor="DaXiong")
    _say(session, "old-session", "最近晚上睡眠不太好",
         now - timedelta(minutes=240, seconds=1))
    _say(session, "old-session", "你有什么建议", now)
    expired = _turn(session, old, "你有什么建议", reply, now)
    assert "大雪" not in expired
    old_event = session.scalar(
        select(SolarTipEvent).where(
            SolarTipEvent.external_userid == "old-session"))
    assert old_event.suppress_reason == "no_bridge"

    other = _client(session, uid="mine", advisor="DaXiong")
    _say(session, "mine", "你好呀", now - timedelta(minutes=8))
    _say(session, "someone-else", "最近晚上睡眠不太好", now - timedelta(minutes=4))
    _say(session, "mine", "你有什么建议", now - timedelta(minutes=1))
    _say(session, "mine", "最近晚上睡眠不太好", now - timedelta(minutes=6), kf="other-kf")
    foreign = _turn(session, other, "你有什么建议", reply, now)
    assert "大雪" not in foreign
    foreign_event = session.scalar(
        select(SolarTipEvent).where(SolarTipEvent.external_userid == "mine"))
    assert foreign_event.suppress_reason == "no_bridge"

    themed = _client(session, uid="light", advisor="DaXiong")
    _say(session, "light", "最近晚上睡眠不太好", now - timedelta(minutes=5))
    _say(session, "light", "今天阳光很好", now - timedelta(minutes=1))
    lit = _turn(session, themed, "今天阳光很好", "白天见见光。", now)
    assert any(text in lit for text in _daxue("light"))
    assert not any(text in lit for text in _daxue("sleep"))
    lit_event = session.scalar(
        select(SolarTipEvent).where(SolarTipEvent.external_userid == "light"))
    assert lit_event.theme == "light"


def test_cooldown_blocks_a_second_append(session):
    client = _client(session, uid="c3")
    first = apply_kf_turn(
        session, external_userid="c3", open_kfid="kf", client_id=client.id,
        user_text="夜里睡不好", reply="先说睡眠。",
        gate_action="allow", alerts=[], extracted_symptoms=[],
        extracted_metrics=[], advisor_userid="", alerts_persisted=False,
        prior_inbound_count=2, now=_at("2026-02-05"))
    assert "\n" in first
    second = apply_kf_turn(
        session, external_userid="c3", open_kfid="kf", client_id=client.id,
        user_text="还是睡不好", reply="继续说睡眠。",
        gate_action="allow", alerts=[], extracted_symptoms=[],
        extracted_metrics=[], advisor_userid="", alerts_persisted=False,
        prior_inbound_count=3, now=_at("2026-02-06"))
    assert second == "继续说睡眠。"
    row = session.scalar(
        select(SolarTipEvent).where(
            SolarTipEvent.external_userid == "c3",
            SolarTipEvent.suppress_reason == "cooldown"))
    assert row is not None
    later = apply_kf_turn(
        session, external_userid="c3", open_kfid="kf", client_id=client.id,
        user_text="还是睡不好", reply="三天后再提。",
        gate_action="allow", alerts=[], extracted_symptoms=[],
        extracted_metrics=[], advisor_userid="", alerts_persisted=False,
        prior_inbound_count=4, now=_at("2026-02-05") + timedelta(days=3))
    assert later.startswith("三天后再提。")
    assert "\n" in later
