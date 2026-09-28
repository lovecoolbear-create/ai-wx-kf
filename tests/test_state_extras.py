"""状态感知补充：重复授权识别 + 危急告警去重（防工作台刷屏）"""
from __future__ import annotations

import asyncio
import tempfile
from pathlib import Path

import pytest
from sqlalchemy import select

from ai_platform.understand.understander import UnderstandResult
from gateway.debounce.debouncer import Debouncer
from gateway.pipeline import CursorStore, KfPipeline
from persistence import db
from persistence.models import AlertLog, ClientProfile, MessageLog
from persistence.repositories import AlertRepository, ClientRepository
from shared.constants import service_messages as sm
from shared.schemas.understanding import ExtractedData, UnderstandingOutput

KF = "kf_state2"
USER = "u_state2"


class FakeKf:
    def __init__(self):
        self.sent: list[str] = []

    def trans_service_state(self, *a, **k):
        pass

    def send_text(self, external_userid, open_kfid, content):
        self.sent.append(content)

    def get_media(self, media_id):
        raise NotImplementedError


class ChatUnderstander:
    def __init__(self):
        self.calls = 0

    def understand(self, message_batch, client_context, session_summary=""):
        self.calls += 1
        return UnderstandResult(
            output=UnderstandingOutput(intent="chat",
                                       extracted_data=ExtractedData()),
            parse_error=False, model="stub", raw="")


@pytest.fixture()
def env(monkeypatch):
    workdir = tempfile.mkdtemp(prefix="ai_kf_test_", dir="/tmp")
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{workdir}/t.db")
    db.reset_for_tests()
    kf = FakeKf()
    u = ChatUnderstander()
    pipe = KfPipeline(kf=kf, understander=u,
                      cursor_store=CursorStore(Path(workdir) / "c.json"))
    s = db.get_session()
    try:
        ClientRepository(s).set_consent(USER, KF, sm.CONSENT_VERSION)
    finally:
        s.close()
    return pipe, kf, u


def _say(pipe, text, msgid):
    msg = {"msgtype": "text", "origin": 3, "external_userid": USER,
           "msgid": msgid, "text": {"content": text}}
    asyncio.run(pipe._process_msg(KF, msg))
    asyncio.run(pipe.debouncer.flush(Debouncer.make_key(KF, USER)))


# ---------- 重复授权 ----------

def test_consented_user_says_agree_again(env):
    pipe, kf, u = env
    _say(pipe, "同意", "m1")
    assert kf.sent[-1] == sm.ALREADY_CONSENTED
    assert u.calls == 0  # 不打扰 LLM
    s = db.get_session()
    try:
        # 不重复写 consent 凭证（gate_action=already_consented，不是 consent）
        logs = list(s.scalars(select(MessageLog).where(
            MessageLog.gate_action == "consent")))
        assert logs == []
    finally:
        s.close()


# ---------- 告警去重 ----------

def test_same_open_alert_deduped(monkeypatch):
    workdir = tempfile.mkdtemp(prefix="ai_kf_test_", dir="/tmp")
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{workdir}/t.db")
    db.reset_for_tests()
    db.init_db()
    s = db.get_session()
    try:
        repo = AlertRepository(s)
        for _ in range(3):
            repo.raise_alerts(KF, USER, ["CRITICAL_HYPOGLYCEMIA"],
                              ["血糖 3.2 < 3.9"], "我血糖3.2")
        alerts = list(s.scalars(select(AlertLog)))
        assert len(alerts) == 1          # 只有一条
        assert alerts[0].times == 3      # 次数累加
    finally:
        s.close()


def test_different_flags_not_merged(monkeypatch):
    workdir = tempfile.mkdtemp(prefix="ai_kf_test_", dir="/tmp")
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{workdir}/t.db")
    db.reset_for_tests()
    db.init_db()
    s = db.get_session()
    try:
        repo = AlertRepository(s)
        repo.raise_alerts(KF, USER, ["CRITICAL_HYPOGLYCEMIA"], ["低血糖"], "血糖3.2")
        repo.raise_alerts(KF, USER, ["CRITICAL_HYPERGLYCEMIA"], ["高血糖"], "血糖22")
        assert s.query(AlertLog).count() == 2
    finally:
        s.close()


def test_acked_alert_allows_new_one(monkeypatch):
    """已处理的同类告警不挡新告警（新一轮危急是新事件）"""
    workdir = tempfile.mkdtemp(prefix="ai_kf_test_", dir="/tmp")
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{workdir}/t.db")
    db.reset_for_tests()
    db.init_db()
    s = db.get_session()
    try:
        repo = AlertRepository(s)
        repo.raise_alerts(KF, USER, ["CRITICAL_HYPOGLYCEMIA"], ["低血糖"], "血糖3.2")
        first = s.scalar(select(AlertLog))
        repo.set_status(first.id, "acked")
        repo.raise_alerts(KF, USER, ["CRITICAL_HYPOGLYCEMIA"], ["低血糖"], "血糖3.5")
        alerts = list(s.scalars(select(AlertLog)))
        assert len(alerts) == 2
        assert alerts[1].status == "open" and alerts[1].times == 1
    finally:
        s.close()
