"""会话上下文测试：理解层必须收到近期对话摘要（澄清追问场景）

场景：客户「今天体重」→ 助手追问 → 客户「70」，
理解层收到「70」时必须带上前序对话，否则无法理解为体重打卡。
"""
from __future__ import annotations

import asyncio
import tempfile
from pathlib import Path

import pytest

from ai_platform.understand.understander import UnderstandResult
from gateway.debounce.debouncer import Debouncer
from gateway.pipeline import CursorStore, KfPipeline
from persistence import db
from persistence.repositories import ClientRepository, MessageLogRepository
from shared.constants import service_messages as sm
from shared.schemas.understanding import ExtractedData, UnderstandingOutput

KF = "kf_ctx"
USER = "u_ctx"


class FakeKf:
    def __init__(self):
        self.sent: list[str] = []

    def trans_service_state(self, *a, **k):
        pass

    def send_text(self, external_userid, open_kfid, content):
        self.sent.append(content)

    def get_media(self, media_id):
        raise NotImplementedError


class CapturingUnderstander:
    """记录 understand() 调用参数，返回固定 chat 输出"""

    def __init__(self):
        self.calls: list[dict] = []

    def understand(self, message_batch, client_context, session_summary=""):
        self.calls.append({"batch": message_batch, "summary": session_summary})
        return UnderstandResult(
            output=UnderstandingOutput(intent="chat", extracted_data=ExtractedData()),
            parse_error=False, model="stub", raw="")


@pytest.fixture()
def env(monkeypatch):
    workdir = tempfile.mkdtemp(prefix="ai_kf_test_", dir="/tmp")
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{workdir}/t.db")
    db.reset_for_tests()
    kf = FakeKf()
    u = CapturingUnderstander()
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


def test_followup_answer_gets_dialog_context(env):
    pipe, kf, u = env
    _say(pipe, "今天体重", "m1")   # 第一轮
    assert u.calls[0]["summary"] == ""  # 第一轮无历史

    _say(pipe, "70", "m2")         # 第二轮：简短回答
    summary = u.calls[1]["summary"]
    assert "客户: 今天体重" in summary        # 含前一轮客户消息
    assert "助手:" in summary                  # 含助手的追问
    assert "70" not in summary.split("客户: 今天体重")[0]  # 当前消息不算历史


def test_old_messages_excluded(env):
    """30 分钟前的消息不进摘要"""
    pipe, kf, u = env
    s = db.get_session()
    try:
        repo = MessageLogRepository(s)
        repo.log(KF, USER, "in", "陈年旧事")
        # 手动把这条改到 1 小时前
        from persistence.models import MessageLog
        from sqlalchemy import select, update
        from datetime import datetime, timedelta
        s.execute(update(MessageLog).values(
            created_at=datetime.utcnow() - timedelta(hours=1)))
        s.commit()
    finally:
        s.close()

    _say(pipe, "你好", "m9")
    assert "陈年旧事" not in u.calls[-1]["summary"]
