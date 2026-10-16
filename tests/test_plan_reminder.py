"""客户要求的每日打卡提醒：落库、不走饮食澄清、到点真的发。"""
from __future__ import annotations

import inspect
import tempfile
from datetime import datetime, timedelta, timezone as tz
from pathlib import Path

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from ai_platform.safety_gate.gate import ClientContext, GateAction, SafetyGate
from ai_platform.safety_gate.templates import CLARIFICATION_FALLBACK
from ai_platform.scheduler.engine import (
    Scheduler, make_kf_sender, next_plan_reminder_fire, run_due_plan_reminders,
)
from ai_platform.understand.understander import UnderstandResult
from gateway.pipeline import CursorStore, KfPipeline
from persistence import db, models
from persistence.models import HealthRecord, MessageLog
from persistence.repositories import (
    ClientRepository, PlanReminderRepository, PlanRepository,
)
from shared.config.settings import RecordTypeConfig
from shared.constants import service_messages as sm
from shared.schemas.understanding import UnderstandingOutput
from shared.utils.reminder_pref import (
    looks_like_reminder_request, parse_reminder_preference, render_need_clock_ack,
    render_set_ack,
)

KF = "kf_remind"
USER = "u_remind"
_SH = tz(timedelta(hours=8))


def _bj_day():
    return datetime.now(_SH).date()


def _at(hour: int, minute: int = 0) -> datetime:
    day = _bj_day()
    return datetime(day.year, day.month, day.day, hour, minute, tzinfo=_SH)


@pytest.fixture()
def session():
    engine = create_engine("sqlite:///:memory:")
    models.Base.metadata.create_all(engine)
    s = sessionmaker(bind=engine)()
    yield s
    s.close()


def _client(s, ext="u1", kf="kf1"):
    return ClientRepository(s).get_or_create(ext, kf)


def _plan(s, client, *, script="今天鱼油按时吃了吗？", starts=None):
    return PlanRepository(s).upsert_active(
        client.id, title="E2E补剂测试",
        items=[{"name": "鱼油", "dose": "1粒", "timing": "早餐后", "note": ""}],
        reminder_script=script,
        starts_on=starts if starts is not None else _bj_day())


def _inbound(s, client, when: datetime | None = None):
    created = when or datetime.now(tz.utc).replace(tzinfo=None)
    if created.tzinfo is not None:
        created = created.astimezone(tz.utc).replace(tzinfo=None)
    s.add(MessageLog(
        open_kfid=client.open_kfid, external_userid=client.external_userid,
        direction="in", content="在", created_at=created))
    s.commit()


def _reminder(s, client, *, hour=9, minute=0, fire_at: datetime):
    naive = fire_at.astimezone(tz.utc).replace(tzinfo=None)
    plan = PlanRepository(s).get_active(client.id)
    row, _changed = PlanReminderRepository(s).upsert_active(
        client_id=client.id, external_userid=client.external_userid,
        open_kfid=client.open_kfid, hour=hour, minute=minute,
        next_fire_at=naive, plan_id=getattr(plan, "id", None))
    return row


class _FakeKf:
    def __init__(self):
        self.sent: list[str] = []

    def trans_service_state(self, *a, **k):
        pass

    def send_text(self, external_userid, open_kfid, content):
        self.sent.append(content)


class _Stub:
    def __init__(self):
        self.calls = 0

    def understand(self, message_batch, client_context, session_summary=""):
        self.calls += 1
        return UnderstandResult(
            output=UnderstandingOutput(
                intent="input", extracted_data={"metrics": [], "diet": []},
                draft_reply="", clarification_needed=True),
            parse_error=False, model="stub", raw="")


def _pipe(monkeypatch):
    workdir = tempfile.mkdtemp(prefix="t_remind_", dir="/tmp")
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{workdir}/t.db")
    monkeypatch.delenv("COMPOSER_ENABLED", raising=False)
    db.reset_for_tests()
    db.init_db()
    stub = _Stub()
    pipe = KfPipeline(
        kf=_FakeKf(), understander=stub,
        cursor_store=CursorStore(Path(workdir) / "c.json"))
    s = db.get_session()
    try:
        ClientRepository(s).set_consent(USER, KF, sm.CONSENT_VERSION)
        profile = ClientRepository(s).get_or_create(USER, KF)
        _plan(s, profile, script="今天鱼油按时吃了吗？")
    finally:
        s.close()
    return pipe, stub


def test_parse_nine_am_request_and_ignore_metric_or_when_question():
    pref = parse_reminder_preference("上午9点你发消息提醒我吧")
    assert pref is not None
    assert (pref.hour, pref.minute) == (9, 0)
    assert pref.label == "上午9点"
    spaced = parse_reminder_preference("上午 9 点你发消息提醒我吧")
    assert spaced is not None and spaced.hour == 9
    assert parse_reminder_preference("每天9点发消息提醒我") is not None
    assert parse_reminder_preference("每天9点提醒我吃方案").hour == 9
    assert parse_reminder_preference("每天9点提醒我打卡").hour == 9
    assert parse_reminder_preference("刚才那个数值好像是 7") is None
    assert parse_reminder_preference("哦，我看你还没有提醒我，一般什么时候提醒？") is None
    assert parse_reminder_preference("晚上7点吃了晚饭") is None
    assert parse_reminder_preference("上午9点会提醒我吗") is None
    assert parse_reminder_preference("下午3点提醒我") is None
    assert parse_reminder_preference("9点开会提醒我") is None
    assert parse_reminder_preference("9点开会提醒") is None
    assert parse_reminder_preference("提醒我吃药") is None
    assert parse_reminder_preference("提醒我多喝水") is None
    assert looks_like_reminder_request("提醒我吃药") is False
    assert looks_like_reminder_request("提醒我多喝水") is False
    assert looks_like_reminder_request("9点开会提醒我") is False


def test_ack_confirms_the_send_and_names_the_script():
    pref = parse_reminder_preference("上午9点你发消息提醒我吧")
    text = render_set_ack(pref, script="今天鱼油按时吃了吗？", plan_title="E2E补剂测试")
    assert "设好了" in text
    assert "上午9点" in text
    assert "今天鱼油按时吃了吗？" in text
    assert "取消" in text
    assert "未开启" not in text
    assert "记饮食" not in text
    assert CLARIFICATION_FALLBACK not in text


def test_utterance_creates_reminder_and_skips_the_model(monkeypatch):
    pipe, stub = _pipe(monkeypatch)
    assert pipe._pre_dispatch(KF, USER, "上午9点你发消息提醒我吧") is True
    assert stub.calls == 0
    sent = pipe.kf.sent[-1]
    assert "设好了" in sent
    assert "上午9点" in sent
    assert "今天鱼油按时吃了吗？" in sent
    assert "记饮食" not in sent
    assert "运动或身体指标" not in sent
    assert "未开启" not in sent
    s = db.get_session()
    try:
        profile = ClientRepository(s).get_or_create(USER, KF)
        row = PlanReminderRepository(s).get_active(profile.id)
        assert row is not None
        assert row.hour == 9 and row.minute == 0
        assert row.status == "active"
        assert row.plan_id is not None
    finally:
        s.close()


def test_cancel_stops_the_reminder(monkeypatch):
    pipe, stub = _pipe(monkeypatch)
    assert pipe._pre_dispatch(KF, USER, "上午9点你发消息提醒我吧") is True
    assert pipe._pre_dispatch(KF, USER, "不用提醒了") is True
    assert stub.calls == 0
    assert "已取消" in pipe.kf.sent[-1]
    s = db.get_session()
    try:
        profile = ClientRepository(s).get_or_create(USER, KF)
        assert PlanReminderRepository(s).get_active(profile.id) is None
    finally:
        s.close()


def _low_conf_output():
    return UnderstandingOutput.model_validate({
        "intent": "input",
        "qa_subtype": None,
        "extracted_data": {"metrics": [], "diet": [], "symptoms": []},
        "risk_flags": ["NONE"],
        "clarification_needed": True,
        "clarification_question": None,
        "draft_reply": "",
    })


def _active_reminder(userid=USER):
    s = db.get_session()
    try:
        profile = ClientRepository(s).get_or_create(userid, KF)
        return PlanReminderRepository(s).get_active(profile.id)
    finally:
        s.close()


def test_meeting_and_generic_reminders_do_not_set_plan_reminder(monkeypatch):
    pipe, stub = _pipe(monkeypatch)
    for text in ("9点开会提醒我", "提醒我吃药", "提醒我多喝水"):
        assert pipe._pre_dispatch(KF, USER, text) is False
        assert _active_reminder() is None
    assert stub.calls == 0
    gate = SafetyGate(RecordTypeConfig())
    client = ClientContext(client_id="c1", meds=[], profile_completeness=0.9)
    clock_ack = render_need_clock_ack()
    for text in ("提醒我吃药", "提醒我多喝水", "9点开会提醒我"):
        result = gate.run(text, _low_conf_output(), client)
        assert "plan_reminder" not in (result.reasons or [])
        assert clock_ack not in (result.reply or "")
        assert "告诉我几点" not in (result.reply or "")
        assert "设好了" not in (result.reply or "")


def test_plan_checkin_phrases_set_reminder(monkeypatch):
    pipe, stub = _pipe(monkeypatch)
    assert pipe._pre_dispatch(KF, USER, "每天9点提醒我吃方案") is True
    assert stub.calls == 0
    row = _active_reminder()
    assert row is not None and row.hour == 9 and row.status == "active"
    assert "设好了" in pipe.kf.sent[-1]
    assert pipe._pre_dispatch(KF, USER, "不用提醒了") is True
    assert pipe._pre_dispatch(KF, USER, "每天9点提醒我打卡") is True
    row = _active_reminder()
    assert row is not None and row.hour == 9


def test_empty_metric_still_uses_diet_clarifier():
    gate = SafetyGate(RecordTypeConfig())
    client = ClientContext(client_id="c1", meds=[], profile_completeness=0.9)
    result = gate.run("刚才那个数值好像是 7", _low_conf_output(), client)
    assert result.action == GateAction.CLARIFY
    assert CLARIFICATION_FALLBACK in (result.reply or "")
    assert "告诉我几点" not in (result.reply or "")
    assert "plan_reminder" not in (result.reasons or [])


def test_gate_does_not_fall_back_to_diet_clarifier():
    gate = SafetyGate(RecordTypeConfig())
    out = UnderstandingOutput.model_validate({
        "intent": "input",
        "qa_subtype": None,
        "extracted_data": {"metrics": [], "diet": [], "symptoms": []},
        "risk_flags": ["NONE"],
        "clarification_needed": True,
        "clarification_question": None,
        "draft_reply": "",
    })
    client = ClientContext(client_id="c1", meds=[], profile_completeness=0.9)
    result = gate.run("上午9点你发消息提醒我吧", out, client)
    assert result.action != GateAction.CLARIFY
    assert CLARIFICATION_FALLBACK not in (result.reply or "")
    assert "记饮食" not in (result.reply or "")
    assert "运动或身体指标" not in (result.reply or "")
    assert "设好" in result.reply


def test_due_reminder_sends_once_and_skips_second_run(session):
    client = _client(session)
    _plan(session, client)
    _inbound(session, client)
    now = _at(10, 0)
    _reminder(session, client, fire_at=_at(9, 0))
    dry = run_due_plan_reminders(session, None, now=now)
    assert dry["due"] == 1 and dry["sent"] == 0
    assert PlanReminderRepository(session).get_active(client.id).last_sent_on is None
    sent: list[dict] = []
    first = run_due_plan_reminders(session, sent.append, now=now)
    assert first["sent"] == 1
    assert len(sent) == 1
    assert sent[0]["mode"] == "menu"
    assert "今天鱼油按时吃了吗？" in sent[0]["head"]
    assert sent[0]["clicks"]
    second = run_due_plan_reminders(session, sent.append, now=now)
    assert second["sent"] == 0
    assert len(sent) == 1
    row = PlanReminderRepository(session).get_active(client.id)
    assert row.last_sent_on == now.date().isoformat()


def test_already_checked_in_does_not_send(session):
    client = _client(session, "u_ate")
    _plan(session, client)
    _inbound(session, client)
    now = datetime.now(tz.utc).replace(tzinfo=None)
    session.add(HealthRecord(
        client_id=client.id, raw_text="吃了", metrics=[], diet=[], symptoms=[],
        adherence="yes", confidence=1.0, created_at=now))
    session.commit()
    _reminder(session, client, fire_at=_at(9, 0))
    sent: list[dict] = []
    out = run_due_plan_reminders(session, sent.append, now=_at(10, 0))
    assert sent == []
    assert out["sent"] == 0
    row = PlanReminderRepository(session).get_active(client.id)
    assert row.last_skip_reason == "already_checked_in"
    assert row.last_sent_on is None


def test_outside_48h_does_not_send(session):
    client = _client(session, "u_window")
    _plan(session, client)
    _reminder(session, client, fire_at=_at(9, 0))
    sent: list[dict] = []
    out = run_due_plan_reminders(session, sent.append, now=_at(10, 0))
    assert sent == []
    assert out["sent"] == 0
    row = PlanReminderRepository(session).get_active(client.id)
    assert row.last_skip_reason == "outside_48h"


def test_before_the_slot_does_not_send(session):
    client = _client(session, "u_early")
    _plan(session, client)
    _inbound(session, client)
    _reminder(session, client, fire_at=_at(9, 0))
    sent: list[dict] = []
    early = run_due_plan_reminders(session, sent.append, now=_at(8, 0))
    assert early["sent"] == 0 and sent == []


def test_request_made_after_todays_slot_waits_until_tomorrow(session):
    client = _client(session, "u_later")
    _plan(session, client)
    _inbound(session, client)
    afternoon = _at(13, 0)
    fire = next_plan_reminder_fire(9, 0, now=afternoon)
    _reminder(session, client, fire_at=fire.replace(tzinfo=tz.utc))
    sent: list[dict] = []
    later = run_due_plan_reminders(
        session, sent.append, now=afternoon + timedelta(minutes=5))
    assert later["sent"] == 0
    assert sent == []
    row = PlanReminderRepository(session).get_active(client.id)
    assert row.last_sent_on is None


def test_no_plan_sends_short_text_once(session):
    client = _client(session, "u_noplan")
    _inbound(session, client)
    now = _at(10, 0)
    _reminder(session, client, fire_at=_at(9, 0))
    sent: list[dict] = []
    out = run_due_plan_reminders(session, sent.append, now=now)
    assert out["sent"] == 1
    assert sent[0]["mode"] == "text"
    assert "记饮食" not in sent[0]["visible"]
    assert "到点提醒" in sent[0]["visible"]
    again = run_due_plan_reminders(session, sent.append, now=now)
    assert again["sent"] == 0
    assert len(sent) == 1


def test_send_failure_does_not_mark_sent_and_retries(session):
    client = _client(session, "u_fail")
    _plan(session, client)
    _inbound(session, client)
    now = _at(10, 0)
    _reminder(session, client, fire_at=_at(9, 0))

    def boom(_dispatch):
        raise RuntimeError("wecom down")

    failed = run_due_plan_reminders(session, boom, now=now)
    assert failed["failed"] == 1 and failed["sent"] == 0
    row = PlanReminderRepository(session).get_active(client.id)
    assert row.last_sent_on is None
    sent: list[dict] = []
    retried = run_due_plan_reminders(session, sent.append, now=now)
    assert retried["sent"] == 1
    assert len(sent) == 1


def test_make_kf_sender_sends_menu_without_live_wecom():
    class _Kf:
        def __init__(self):
            self.calls: list[tuple] = []

        def trans_service_state(self, open_kfid, userid, service_state=1):
            self.calls.append(("state", service_state, userid))

        def send_msgmenu(self, userid, open_kfid, *, head_content, clicks, tail_content=""):
            self.calls.append(("menu", head_content, list(clicks)))

        def send_text(self, userid, open_kfid, content):
            self.calls.append(("text", content))

    kf = _Kf()
    make_kf_sender(kf)({
        "mode": "menu",
        "external_userid": "u",
        "open_kfid": "kf",
        "head": "今天鱼油按时吃了吗？",
        "tail": "",
        "clicks": [("yes", "已吃")],
        "visible": "今天鱼油按时吃了吗？",
    })
    assert kf.calls[0][0] == "state"
    assert kf.calls[1][0] == "menu"
    assert "鱼油" in kf.calls[1][1]


def test_change_after_today_send_waits_until_tomorrow(monkeypatch):
    pipe, _stub = _pipe(monkeypatch)
    assert pipe._pre_dispatch(KF, USER, "上午9点你发消息提醒我吧") is True
    s = db.get_session()
    try:
        profile = ClientRepository(s).get_or_create(USER, KF)
        _inbound(s, profile)
        row = PlanReminderRepository(s).get_active(profile.id)
        row.next_fire_at = _at(9, 0).astimezone(tz.utc).replace(tzinfo=None)
        s.commit()
        sent: list[dict] = []
        fired = run_due_plan_reminders(s, sent.append, now=_at(10, 0))
        assert fired["sent"] == 1 and sent
    finally:
        s.close()
    assert pipe._pre_dispatch(KF, USER, "改成下午3点提醒我") is True
    assert "已经改成" in pipe.kf.sent[-1]
    assert "下午3点" in pipe.kf.sent[-1]
    assert "今天已经提醒过了" in pipe.kf.sent[-1]
    s = db.get_session()
    try:
        profile = ClientRepository(s).get_or_create(USER, KF)
        row = PlanReminderRepository(s).get_active(profile.id)
        assert row.hour == 15
        again: list[dict] = []
        later = run_due_plan_reminders(s, again.append, now=_at(15, 5))
        assert later["sent"] == 0 and again == []
        assert row.last_sent_on == _bj_day().isoformat()
    finally:
        s.close()


def test_scheduler_job_and_gateway_hook_are_wired():
    src = inspect.getsource(Scheduler.start)
    assert "_add_plan_reminder_job" in src
    job = inspect.getsource(Scheduler._add_plan_reminder_job)
    assert "plan_reminder_dispatch" in job
    only = inspect.getsource(Scheduler.start_plan_reminders)
    assert "_add_plan_reminder_job" in only
    main = Path("gateway/webhook/main.py").read_text(encoding="utf-8")
    assert "install_plan_reminder_scheduler" in main
