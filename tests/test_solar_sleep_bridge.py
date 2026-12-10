"""线上两处裁定：单说睡眠不转交，紧邻上一句客户原话可以当桥。"""
from __future__ import annotations

import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from sqlalchemy import select

from ai_platform.understand.understander import UnderstandResult
from gateway.pipeline import CursorStore, KfPipeline
from persistence import db
from persistence.models import AlertLog, MessageLog, SolarTipEvent
from persistence.repositories import ClientRepository
from shared.constants import service_messages as sm
from shared.schemas.understanding import ExtractedData, Metric, UnderstandingOutput
from shared.solar.table import load_table
from shared.utils.clarify_followup import symptom_for_advisor_hold, symptom_hold_detail
from shared.utils.handoff_copy import receipt_for

KF = "kf_sleep"
USER = "u_sleep_rule"
ADVISOR = "DaXiong"
_WHEN = datetime(2026, 12, 10, 6, 35, tzinfo=timezone.utc)
DRAFT = "可以先把上床时间固定下来。"
SLEEP = "最近晚上睡眠不太好"
RECEIPT = receipt_for(
    advisor_userid=ADVISOR, alert_created=True, include_window=False)


class _FrozenDateTime(datetime):
    @classmethod
    def now(cls, tz=None):
        if tz is None:
            return _WHEN.replace(tzinfo=None)
        return _WHEN.astimezone(tz)


class _FakeKf:
    def trans_service_state(self, *a, **k):
        pass

    def send_text(self, external_userid, open_kfid, content):
        pass


class _Stub:
    def __init__(self, output):
        self.output = output
        self.calls = 0

    def understand(self, message_batch, client_context, session_summary=""):
        self.calls += 1
        return UnderstandResult(
            output=self.output, parse_error=False, model="stub", raw="")


@pytest.fixture(autouse=True)
def _daxue_day(monkeypatch):
    monkeypatch.setattr("shared.solar.apply.datetime", _FrozenDateTime)


def _lines(theme: str) -> list[str]:
    return [line.text for line in load_table().lines_for("大雪", theme)]


def _chat(draft: str, symptoms=None, metrics=None) -> UnderstandingOutput:
    return UnderstandingOutput(
        intent="chat",
        extracted_data=ExtractedData(
            symptoms=list(symptoms or []),
            metrics=list(metrics or [])),
        draft_reply=draft,
    )


def _pipe(monkeypatch, output):
    workdir = tempfile.mkdtemp(prefix="t_sleep_", dir="/tmp")
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{workdir}/t.db")
    monkeypatch.delenv("COMPOSER_ENABLED", raising=False)
    monkeypatch.delenv("HANDOFF_REPLY_WINDOW", raising=False)
    db.reset_for_tests()
    db.init_db()
    pipe = KfPipeline(
        kf=_FakeKf(), understander=_Stub(output),
        cursor_store=CursorStore(Path(workdir) / "c.json"),
    )
    s = db.get_session()
    try:
        ClientRepository(s).set_consent(USER, KF, sm.CONSENT_VERSION)
        ClientRepository(s).bind_advisor(USER, KF, ADVISOR)
    finally:
        s.close()
    return pipe


def _log(content, when, *, direction="in", uid=USER, kf=KF):
    s = db.get_session()
    try:
        s.add(MessageLog(
            open_kfid=kf, external_userid=uid, direction=direction,
            content=content, created_at=when))
        s.commit()
    finally:
        s.close()


def _rows(model):
    s = db.get_session()
    try:
        return list(s.scalars(select(model)))
    finally:
        s.close()


def _handoff():
    rows = [row for row in _rows(AlertLog) if row.flag == "ESCALATE_HANDOFF"]
    assert len(rows) == 1
    return rows[0]


def test_plain_sleep_answers_and_appends_daxue_sleep_tip(monkeypatch):
    pipe = _pipe(monkeypatch, _chat(DRAFT, symptoms=["睡眠不太好"]))
    _log("早上好", _WHEN - timedelta(minutes=20))
    _log(SLEEP, _WHEN - timedelta(minutes=1))
    reply = pipe._reply([SLEEP], KF, USER, "sleep-plain")
    assert DRAFT in reply
    assert RECEIPT not in reply
    assert "已转达您的顾问" not in reply
    assert any(text in reply for text in _lines("sleep"))
    assert reply.index(DRAFT) < reply.index("大雪")
    event = _rows(SolarTipEvent)[-1]
    assert event.theme == "sleep"
    assert event.appended is True
    assert event.alert_level == "green"
    assert event.suppress_reason == ""
    assert event.trigger_reason == ""
    assert not any(row.flag == "ESCALATE_HANDOFF" for row in _rows(AlertLog))
    assert symptom_for_advisor_hold(SLEEP, _chat(DRAFT, symptoms=["失眠"])) is False
    assert symptom_for_advisor_hold(SLEEP, _chat(DRAFT, symptoms=["睡眠不太好"])) is False


def test_previous_sleep_sentence_bridges_what_advice_do_you_have(monkeypatch):
    pipe = _pipe(monkeypatch, _chat("可以先把上床和起床时间固定下来。"))
    _log(SLEEP, _WHEN - timedelta(minutes=5))
    _log("你有什么建议", _WHEN - timedelta(minutes=1))
    reply = pipe._reply(["你有什么建议"], KF, USER, "sleep-advice")
    assert "可以先把上床和起床时间固定下来。" in reply
    assert RECEIPT not in reply
    assert any(text in reply for text in _lines("sleep"))
    event = _rows(SolarTipEvent)[-1]
    assert event.theme == "sleep"
    assert event.appended is True
    assert event.suppress_reason == ""
    assert not any(row.flag == "ESCALATE_HANDOFF" for row in _rows(AlertLog))


def test_sleep_with_drug_care_distress_or_other_symptom_still_holds(monkeypatch):
    cases = (
        "最近晚上睡眠不太好，想吃安眠药",
        "最近晚上睡眠不太好，要不要去医院看看",
        "最近晚上睡眠不太好，还头晕",
        "最近睡不好，很难受，怎么办",
    )
    for text in cases:
        pipe = _pipe(monkeypatch, _chat(DRAFT, symptoms=["睡眠不太好"]))
        _log("早上好", _WHEN - timedelta(minutes=20))
        _log(text, _WHEN - timedelta(minutes=1))
        reply = pipe._reply([text], KF, USER, "sleep-concern")
        assert reply == RECEIPT, text
        assert DRAFT not in reply, text
        assert "大雪" not in reply, text
        assert _handoff().detail == "symptom_hold", text


def test_dizziness_and_palpitation_still_hold(monkeypatch):
    dizzy = _pipe(monkeypatch, _chat("先歇一歇。"))
    reply = dizzy._reply(["这两天有点头晕"], KF, USER, "dizzy")
    assert reply == RECEIPT
    assert "先歇一歇" not in reply
    assert "大雪" not in reply
    assert _handoff().detail == "symptom_hold"

    palp = _pipe(monkeypatch, _chat("先停下来。"))
    reply = palp._reply(["最近老是心慌"], KF, USER, "palp")
    assert reply == RECEIPT
    assert "大雪" not in reply
    assert _handoff().detail == "symptom_hold"


def test_non_sleep_extraction_on_a_sleep_sentence_still_holds(monkeypatch):
    """单说睡眠只豁免睡眠说法本身。抽出别的症状仍转交，并注明字段。"""
    pipe = _pipe(monkeypatch, _chat(DRAFT, symptoms=["乏力"]))
    _log("早上好", _WHEN - timedelta(minutes=20))
    _log(SLEEP, _WHEN - timedelta(minutes=1))
    reply = pipe._reply([SLEEP], KF, USER, "sleep-fatigue")
    assert reply == RECEIPT
    assert "大雪" not in reply
    detail = _handoff().detail
    assert "trigger_field=extracted_data.symptoms" in detail
    assert "values=乏力" in detail


def test_extraction_that_triggers_handoff_is_stored_with_the_field(monkeypatch):
    pipe = _pipe(monkeypatch, _chat("先热敷一下。", symptoms=["胃胀"]))
    reply = pipe._reply(["胃胀了两天"], KF, USER, "bloat")
    assert reply == RECEIPT
    assert "先热敷一下" not in reply
    detail = _handoff().detail
    assert detail.startswith("symptom_hold;")
    assert "trigger_field=extracted_data.symptoms" in detail
    assert "values=胃胀" in detail
    event = _rows(SolarTipEvent)[-1]
    assert event.alert_level == "yellow"
    assert event.suppress_reason == "yellow_alert"
    assert event.appended is False


def test_critical_metric_extraction_names_its_field():
    output = _chat(
        "先坐下。",
        metrics=[Metric(type="blood_glucose", value=2.5, unit="mmol/L")])
    assert symptom_for_advisor_hold("今天感觉怪怪的", output) is True
    detail = symptom_hold_detail("今天感觉怪怪的", output)
    assert "trigger_field=extracted_data.metrics" in detail
    assert "blood_glucose=2.5" in detail
    assert symptom_hold_detail("这两天有点头晕", _chat("先歇。")) == "symptom_hold"
