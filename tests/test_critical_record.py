"""危急值落库回归测试

背景（2026-09-25 实测发现）：qwen-max 会把「我血糖现在3.2」这类危急读数
的 intent 标成 escalate（它认为该升级），导致管道按 intent==input 的
旧条件跳过落库——告警发了、档案里却没有这条最该记的数据。

设计原则：危急读数必须落库，不能依赖 LLM 的意图标签。
"""
from __future__ import annotations

import asyncio
import tempfile
from pathlib import Path

import pytest
from sqlalchemy import select

from ai_platform.understand.understander import UnderstandResult
from gateway.pipeline import CursorStore, KfPipeline
from persistence import db
from persistence.models import ClientProfile, HealthRecord
from shared.constants import service_messages as sm
from shared.schemas.understanding import (
    ExtractedData, Metric, UnderstandingOutput,
)

KF = "kf_test"
USER = "u_critical"


class FakeKf:
    def __init__(self):
        self.sent: list[str] = []

    def trans_service_state(self, *a, **k):
        pass

    def send_text(self, external_userid, open_kfid, content):
        self.sent.append(content)

    def get_media(self, media_id):
        raise NotImplementedError


class StubEscalateUnderstander:
    """模拟 LLM 把危急读数标成 escalate（实测 qwen-max 行为）"""

    def understand(self, message_batch, client_context, session_summary=""):
        output = UnderstandingOutput(
            intent="escalate",
            qa_subtype=None,
            extracted_data=ExtractedData(
                metrics=[Metric(type="blood_glucose", value=3.2, unit="mmol/L")],
                diet=[], symptoms=[],
            ),
            risk_flags=["CRITICAL_HYPOGLYCEMIA"],
            clarification_needed=False,
            clarification_question="",
            draft_reply="",
        )
        return UnderstandResult(output=output, parse_error=False, model="stub", raw="")


@pytest.fixture()
def env(monkeypatch):
    workdir = tempfile.mkdtemp(prefix="ai_kf_test_", dir="/tmp")
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{workdir}/t.db")
    db.reset_for_tests()
    kf = FakeKf()
    pipe = KfPipeline(kf=kf, understander=StubEscalateUnderstander(),
                      cursor_store=CursorStore(Path(workdir) / "c.json"))
    return pipe, kf


def _say(pipe, text, msgid="m1"):
    msg = {"msgtype": "text", "origin": 3, "external_userid": USER,
           "msgid": msgid, "text": {"content": text}}
    asyncio.run(pipe._process_msg(KF, msg))
    # 不等 5s 防抖窗，直接手动冲刷
    from gateway.debounce.debouncer import Debouncer
    asyncio.run(pipe.debouncer.flush(Debouncer.make_key(KF, USER)))


def test_critical_value_saved_despite_escalate_intent(env):
    """intent=escalate 的危急读数也必须落 health_record"""
    pipe, kf = env
    # 先授权（授权门会拦截未授权消息）
    s = db.get_session()
    try:
        from persistence.repositories import ClientRepository
        ClientRepository(s).set_consent(USER, KF, sm.CONSENT_VERSION)
    finally:
        s.close()

    _say(pipe, "我血糖现在3.2", msgid="m_crit")

    s = db.get_session()
    try:
        client = s.scalar(select(ClientProfile).where(
            ClientProfile.external_userid == USER))
        records = s.scalars(select(HealthRecord).where(
            HealthRecord.client_id == client.id)).all()
        assert len(records) == 1, "危急读数必须落库"
        m = records[0].metrics[0]
        assert m["type"] == "blood_glucose" and m["value"] == 3.2
    finally:
        s.close()
    # 回复仍是危急硬话术
    assert any("低血糖" in r for r in kf.sent)
