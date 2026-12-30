"""2026-12-09：目标体重不能落成实测。

客户问「你觉得我的体重减重到65公斤左右现实吗」。回复把 65 当目标，
并引用 2026-12-01 的 72 公斤。纠偏用「体重」后最多 4 个非数字去抓数字，
「减重到」只有 3 个字，65 被当成实测并强制 input，健康记录写成 65kg。
"""
from __future__ import annotations

import asyncio
import logging
import tempfile
from pathlib import Path

from ai_platform.understand.understander import UnderstandResult, Understander
from gateway.debounce.debouncer import Debouncer
from gateway.pipeline import CursorStore, KfPipeline
from persistence import db
from persistence.models import ClientProfile, HealthRecord
from persistence.repositories import ClientRepository
from shared.constants import service_messages as sm
from shared.schemas.understanding import (
    ExtractedData, Metric, UnderstandingOutput,
)
from shared.utils.utterance_metrics import extract_explicit_metrics
from sqlalchemy import select

KF = "kf_goal_w"
USER = "u_goal_w"

GOAL_QUESTION = "你觉得我的体重减重到65公斤左右现实吗"
GOAL_REPLY = (
    "减到65公斤左右可以当个目标来看。"
    "最近一次测到的体重是2026-12-01的72公斤。"
)


def _result(output: UnderstandingOutput) -> UnderstandResult:
    return UnderstandResult(output=output, parse_error=False, model="stub")


def _guard(text: str, output: UnderstandingOutput) -> UnderstandResult:
    return Understander._guard_metrics_against_utterance([text], _result(output))


def _qa(draft: str = GOAL_REPLY) -> UnderstandingOutput:
    return UnderstandingOutput(
        intent="qa",
        qa_subtype="lifestyle",
        extracted_data=ExtractedData(),
        draft_reply=draft,
    )


def _input_weight(value: float, draft: str) -> UnderstandingOutput:
    return UnderstandingOutput(
        intent="input",
        extracted_data=ExtractedData(metrics=[
            Metric(type="weight", value=value, unit="kg"),
        ]),
        draft_reply=draft,
    )


def test_goal_question_is_not_forced_into_a_weigh_in(caplog):
    """原文问的是目标。不记 65，也不改掉讨论目标和 72 公斤的回复。"""
    caplog.set_level(logging.INFO, logger="understand")
    clean = _guard(GOAL_QUESTION, _qa())
    assert clean.output.intent == "qa"
    assert clean.output.extracted_data.metrics == []
    assert clean.output.draft_reply == GOAL_REPLY

    out = _qa()
    out.extracted_data.metrics.append(Metric(type="weight", value=65, unit="kg"))
    got = _guard(GOAL_QUESTION, out)
    assert got.output.intent == "qa"
    assert got.output.extracted_data.metrics == []
    assert got.output.clarification_needed is False
    assert "2026-12-01" in got.output.draft_reply
    assert "72" in got.output.draft_reply
    assert "已记下" not in (got.output.draft_reply or "")
    assert "指标纠偏" not in caplog.text


def test_goal_phrases_are_not_measured_weights():
    phrases = [
        "减重到65公斤",
        "减到65公斤",
        "想减到65",
        "你觉得我的体重减重到65公斤左右现实吗",
    ]
    for text in phrases:
        got = _guard(text, _input_weight(65, GOAL_REPLY))
        assert got.output.extracted_data.metrics == [], text
        assert got.output.clarification_needed is False, text
        assert "72" in got.output.draft_reply


def test_unclear_weight_asks_instead_of_recording():
    got = _guard("体重到65公斤", _input_weight(65, "已记下体重 65kg。"))
    assert got.output.extracted_data.metrics == []
    assert got.output.clarification_needed is True
    question = got.output.clarification_question or ""
    assert "65" in question
    assert "目标" in question
    assert "现在测到" in question
    assert got.output.draft_reply == question
    assert "已记下" not in question


def test_clear_weight_checkins_still_record():
    poisoned = UnderstandingOutput(
        intent="chat",
        extracted_data=ExtractedData(metrics=[
            Metric(type="blood_glucose", value=6.8, unit="mmol/L"),
        ]),
        draft_reply="已记下空腹血糖 6.8",
    )
    for text, value in (
            ("我今天体重72公斤了", 72.0),
            ("今天体重70公斤", 70.0),
            ("我今天体重是70公斤", 70.0),
            ("体重大概70公斤", 70.0),
            ("70公斤的体重", 70.0),
    ):
        got = _guard(text, poisoned)
        metrics = got.output.extracted_data.metrics
        assert got.output.intent == "input", text
        assert [m.type for m in metrics] == ["weight"], text
        assert metrics[0].value == value, text
        assert got.output.clarification_needed is False, text
        assert "血糖" not in (got.output.draft_reply or "")


def test_same_sentence_keeps_measured_weight_and_drops_goal():
    got = _guard(
        "我今天体重72公斤了，减到65现实吗",
        _input_weight(65, "今天体重 72 公斤，减到 65 可以当目标看。"),
    )
    metrics = got.output.extracted_data.metrics
    assert [m.value for m in metrics] == [72.0]
    assert metrics[0].type == "weight"
    assert "65" in (got.output.draft_reply or "")
    assert got.output.clarification_needed is False


def test_goal_and_unclear_weights_are_not_explicit_readings():
    for text in (
            GOAL_QUESTION,
            "减重到65公斤",
            "减到65公斤",
            "想减到65公斤",
            "体重到65公斤",
    ):
        assert extract_explicit_metrics(text) == [], text
    for text, value in (
            ("我今天体重72公斤了", 72.0),
            ("今天体重70公斤", 70.0),
            ("瘦了50斤，现在140斤", 140.0),
    ):
        rows = extract_explicit_metrics(text)
        assert rows and rows[0].type == "weight", text
        assert rows[0].value == value, text


class _Kf:
    def __init__(self):
        self.sent: list[str] = []

    def trans_service_state(self, *a, **k):
        pass

    def send_text(self, external_userid, open_kfid, content):
        self.sent.append(content)

    def get_media(self, media_id):
        raise NotImplementedError


class _Guarding:
    """模型输出先过原文纠偏，再交给管道。"""

    def __init__(self, output: UnderstandingOutput):
        self.output = output

    def understand(self, message_batch, client_context, session_summary=""):
        return Understander._guard_metrics_against_utterance(
            message_batch, _result(self.output))


def _say(pipe, text, msgid):
    msg = {"msgtype": "text", "origin": 3, "external_userid": USER,
           "msgid": msgid, "text": {"content": text}}
    asyncio.run(pipe._process_msg(KF, msg))
    asyncio.run(pipe.debouncer.flush(Debouncer.make_key(KF, USER)))


def _records():
    s = db.get_session()
    try:
        client = s.scalar(select(ClientProfile).where(
            ClientProfile.external_userid == USER))
        if client is None:
            return []
        return list(s.scalars(select(HealthRecord).where(
            HealthRecord.client_id == client.id)))
    finally:
        s.close()


def _weight_values(rows) -> list[float]:
    found = []
    for row in rows:
        for metric in row.metrics or []:
            if metric.get("type") == "weight":
                found.append(float(metric.get("value")))
    return found


def _pipe(monkeypatch, output: UnderstandingOutput):
    workdir = tempfile.mkdtemp(prefix="ai_kf_goal_", dir="/tmp")
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{workdir}/t.db")
    monkeypatch.delenv("COMPOSER_ENABLED", raising=False)
    db.reset_for_tests()
    kf = _Kf()
    pipe = KfPipeline(
        kf=kf, understander=_Guarding(output),
        cursor_store=CursorStore(Path(workdir) / "c.json"))
    s = db.get_session()
    try:
        ClientRepository(s).set_consent(USER, KF, sm.CONSENT_VERSION)
    finally:
        s.close()
    return pipe, kf


def test_goal_question_reply_cites_real_weight_and_does_not_save(monkeypatch):
    output = _qa()
    output.extracted_data.metrics.append(Metric(type="weight", value=65, unit="kg"))
    pipe, kf = _pipe(monkeypatch, output)
    _say(pipe, GOAL_QUESTION, "goal-1")
    reply = kf.sent[-1]
    assert "2026-12-01" in reply
    assert "72" in reply
    assert "已记下" not in reply
    assert _weight_values(_records()) == []


def test_unclear_weight_asks_and_does_not_save(monkeypatch):
    pipe, kf = _pipe(monkeypatch, _input_weight(65, "已记下体重 65kg。"))
    _say(pipe, "体重到65公斤", "unclear-1")
    reply = kf.sent[-1]
    assert "目标" in reply
    assert "已记下" not in reply
    assert _records() == []


def test_clear_checkin_still_saves(monkeypatch):
    pipe, kf = _pipe(
        monkeypatch,
        UnderstandingOutput(
            intent="chat",
            extracted_data=ExtractedData(),
            draft_reply="好的",
        ),
    )
    _say(pipe, "今天体重70公斤", "checkin-70")
    assert _weight_values(_records()) == [70.0]
    assert "体重" in kf.sent[-1]
