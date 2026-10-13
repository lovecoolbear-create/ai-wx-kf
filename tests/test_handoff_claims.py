"""转交句必须对上真实动作：告警落库，或顾问暂缓且草稿已存。"""
from __future__ import annotations

import tempfile
from pathlib import Path

from ai_platform.safety_gate import templates as gate_templates
from ai_platform.understand.understander import UnderstandResult
from gateway.pipeline import CursorStore, KfPipeline
from persistence import db
from persistence.repositories import (
    AdviceDraftRepository, AlertRepository, ClientRepository,
)
from shared.constants import service_messages as sm
from shared.schemas.understanding import ExtractedData, UnderstandingOutput
from shared.utils.claims import (
    handoff_claimed, resolve_false_claims, without_unbacked_handoff,
)
from shared.utils.send_policy import QA_HOLD_ACK

KF = "kf_handoff"
USER = "u_handoff"


class _FakeKf:
    def __init__(self):
        self.sent: list[str] = []

    def trans_service_state(self, *a, **k):
        pass

    def send_text(self, external_userid, open_kfid, content):
        self.sent.append(content)


class _Stub:
    def __init__(self, output=None):
        self.output = output
        self.calls = 0

    def understand(self, message_batch, client_context, session_summary=""):
        self.calls += 1
        return UnderstandResult(
            output=self.output, parse_error=False, model="stub", raw="")


def _pipe(monkeypatch, output):
    workdir = tempfile.mkdtemp(prefix="t_handoff_", dir="/tmp")
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{workdir}/t.db")
    monkeypatch.delenv("COMPOSER_ENABLED", raising=False)
    db.reset_for_tests()
    db.init_db()
    pipe = KfPipeline(
        kf=_FakeKf(), understander=_Stub(output),
        cursor_store=CursorStore(Path(workdir) / "c.json"),
    )
    s = db.get_session()
    try:
        ClientRepository(s).set_consent(USER, KF, sm.CONSENT_VERSION)
    finally:
        s.close()
    return pipe


def _alerts():
    s = db.get_session()
    try:
        return AlertRepository(s).list_for_client(USER)
    finally:
        s.close()


def test_unbacked_handoff_sentence_is_dropped_after_one_rewrite():
    calls = {"n": 0}

    def rewriter(reply):
        calls["n"] += 1
        return "早餐可以换粗粮。已为您转交营养师，会尽快人工回复。"

    out = resolve_false_claims(
        "早餐可以换粗粮。已为您转交营养师，会尽快人工回复。",
        set(), set(), rewriter, handoff_ok=False)
    assert calls["n"] == 1
    assert "转交" not in out
    assert "人工回复" not in out
    assert "粗粮" in out
    assert without_unbacked_handoff("已转给顾问。") == "收到～"


def test_backed_handoff_is_kept():
    text = "已为您转交营养师，会尽快人工回复。"
    kept = resolve_false_claims(text, set(), set(), handoff_ok=True)
    assert kept == text


def test_negated_handoff_is_not_a_claim():
    for text in ("我没转交。", "没有转交营养师。", "不转人工。", "未通知顾问。"):
        assert handoff_claimed(text) is False, text
        assert resolve_false_claims(text, set(), set(), handoff_ok=False) == text


def test_pipeline_drops_unbacked_handoff(monkeypatch):
    out = UnderstandingOutput(
        intent="qa", qa_subtype="lifestyle",
        extracted_data=ExtractedData(),
        draft_reply="早餐可以换粗粮。已为您转交营养师，会尽快人工回复。",
        risk_flags=["NONE"],
    )
    pipe = _pipe(monkeypatch, out)
    reply = pipe._reply(["早餐怎么吃"], KF, USER, "plain-1")
    assert "粗粮" in reply
    assert "转交" not in reply
    assert "人工回复" not in reply
    assert "营养师" not in reply
    assert all(row.flag == "PROFILE_INCOMPLETE" for row in _alerts())


def test_gate_transfer_escalate_and_critical_stay_intact(monkeypatch):
    critical = UnderstandingOutput(
        intent="chat", extracted_data=ExtractedData(), draft_reply="不该发出")
    pipe = _pipe(monkeypatch, critical)
    assert pipe._reply(["血糖2.8"], KF, USER, "crit-1") == (
        gate_templates.CRITICAL_HYPOGLYCEMIA_A)
    assert "紧急工单" in gate_templates.CRITICAL_HYPOGLYCEMIA_A
    assert any(row.flag == "CRITICAL_HYPOGLYCEMIA" for row in _alerts())

    escalate = UnderstandingOutput(
        intent="escalate", extracted_data=ExtractedData(),
        draft_reply="短", risk_flags=["NONE"])
    pipe = _pipe(monkeypatch, escalate)
    assert pipe._reply(["想问问这个情况"], KF, USER, "esc-1") == (
        gate_templates.ESCALATE_HANDOFF_REPLY)

    s = db.get_session()
    try:
        profile = ClientRepository(s).get_or_create(USER, KF)
        profile.meds = ["二甲双胍"]
        profile.meds_confirmed = True
        s.commit()
    finally:
        s.close()
    transfer = UnderstandingOutput(
        intent="qa", qa_subtype="lifestyle",
        extracted_data=ExtractedData(),
        draft_reply="鱼油可以搭配着吃。",
        risk_flags=["NONE"])
    pipe = _pipe(monkeypatch, transfer)
    s = db.get_session()
    try:
        profile = ClientRepository(s).get_or_create(USER, KF)
        profile.meds = ["二甲双胍"]
        profile.meds_confirmed = True
        s.commit()
    finally:
        s.close()
    assert pipe._reply(["能不能吃鱼油"], KF, USER, "drug-1") == (
        gate_templates.DRUG_CONFLICT_TRANSFER_REPLY)


def test_hold_ack_unchanged_and_failure_still_saves_draft(monkeypatch):
    out = UnderstandingOutput(
        intent="chat", extracted_data=ExtractedData(),
        draft_reply="这两天头晕多半是没睡好，可以先观察。")
    pipe = _pipe(monkeypatch, out)
    s = db.get_session()
    try:
        ClientRepository(s).bind_advisor(USER, KF, "adv_1")
    finally:
        s.close()
    held = pipe._reply(["这两天有点头晕"], KF, USER, "hold-1")
    assert held == QA_HOLD_ACK
    s = db.get_session()
    try:
        drafts = AdviceDraftRepository(s).list_for_client(USER)
    finally:
        s.close()
    assert any("头晕" in (row.draft_text or "") for row in drafts)

    failed = _pipe(monkeypatch, out)
    failed.understander.understand = lambda *a, **k: UnderstandResult(
        output=None, parse_error=True, failure_kind="upstream", model="", raw="")
    s = db.get_session()
    try:
        ClientRepository(s).set_consent(USER, KF, sm.CONSENT_VERSION)
        ClientRepository(s).bind_advisor(USER, KF, "adv_1")
    finally:
        s.close()
    down = failed._reply(["这两天有点头晕"], KF, USER, "hold-down")
    assert down == QA_HOLD_ACK
    s = db.get_session()
    try:
        fail_drafts = AdviceDraftRepository(s).list_for_client(USER)
    finally:
        s.close()
    assert any("模型暂不可用" in (row.draft_text or "") for row in fail_drafts)


def test_controlled_defer_keeps_phrase_because_alert_is_raised(monkeypatch):
    out = UnderstandingOutput(
        intent="qa", qa_subtype="lifestyle",
        extracted_data=ExtractedData(),
        draft_reply="我们是可以退费的哦",
        risk_flags=["NONE"])
    pipe = _pipe(monkeypatch, out)
    reply = pipe._reply(["你们退费政策怎么算"], KF, USER, "fee-1")
    from ai_platform.generate.generator import CONTROLLED_DEFER, CONTROLLED_TOPIC_HANDOFF
    assert reply == CONTROLLED_DEFER
    assert "转接" in reply
    assert any(row.flag == CONTROLLED_TOPIC_HANDOFF for row in _alerts())
