"""S8 首次授权 + S16 AI 身份披露 测试

合规要点：
- 未授权前：不答健康提问、不落任何客户数据（message_log 入站也不记）
- 授权动作本身（同意 + 确认）作为合规凭证留痕
- 身份披露无论是否授权都必须如实回答
"""
from __future__ import annotations

import asyncio
import re

import pytest
from sqlalchemy import select

from ai_platform.understand.understander import Understander
from gateway.pipeline import CursorStore, KfPipeline
from persistence import db
from persistence.models import ClientProfile, HealthRecord, MessageLog
from shared.constants import service_messages as sm

KF = "kf_test"
USER = "u_consent"


class FakeKf:
    """KfClient 桩：只拦截发送与接管"""

    def __init__(self):
        self.sent: list[str] = []

    def trans_service_state(self, *a, **k):
        pass

    def send_text(self, external_userid, open_kfid, content):
        self.sent.append(content)

    def get_media(self, media_id):
        raise NotImplementedError


@pytest.fixture()
def env(monkeypatch):
    # 沙箱拦截 pytest 默认 basetemp（/var/folders），改用 /tmp
    import tempfile
    workdir = tempfile.mkdtemp(prefix="ai_kf_test_", dir="/tmp")
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{workdir}/t.db")
    db.reset_for_tests()
    kf = FakeKf()
    understander = Understander(api_key="x")
    understander.api_key = ""  # 强制不可用：授权后消息走 Schema 损坏兜底，不调真 API
    from pathlib import Path
    pipe = KfPipeline(kf=kf, understander=understander,
                      cursor_store=CursorStore(Path(workdir) / "c.json"))
    return pipe, kf


def say(pipe: KfPipeline, text: str, user: str = USER) -> None:
    msg = {"msgtype": "text", "origin": 3, "external_userid": user,
           "msgid": f"m_{text[:6]}", "text": {"content": text}}
    asyncio.run(pipe._process_msg(KF, msg))


def rows(model):
    s = db.get_session()
    try:
        return s.scalars(select(model)).all()
    finally:
        s.close()


# ---------- S8 授权门 ----------

def test_unconsented_health_msg_blocked_and_nothing_stored(env):
    pipe, kf = env
    say(pipe, "我空腹血糖 7.8")
    assert kf.sent[-1] == sm.CONSENT_NOTICE
    assert "保留 2 年" in kf.sent[-1]
    assert "绑定的顾问" in kf.sent[-1]
    assert rows(HealthRecord) == []
    assert rows(MessageLog) == []  # 未授权不留任何数据（含审计入站）


def test_notice_on_request(env):
    pipe, kf = env
    say(pipe, "告知书")
    assert kf.sent[-1] == sm.CONSENT_NOTICE


def test_consent_activates_and_audited(env):
    pipe, kf = env
    say(pipe, "我同意。")
    assert sm.CONSENT_CONFIRMED in kf.sent
    assert "/h5/profile?u=" in kf.sent[-1]
    assert "/h5/me?u=" in kf.sent[-1]  # 授权后推健康本
    s = db.get_session()
    try:
        p = s.scalar(select(ClientProfile).where(ClientProfile.external_userid == USER))
        assert p.consented_at is not None
        assert p.consent_version == sm.CONSENT_VERSION
        assert p.consent_channel in ("kf", "kf_walk_in", "kf_advisor_qr")
    finally:
        s.close()
    logs = rows(MessageLog)
    assert len(logs) == 2 and all(l.gate_action == "consent" for l in logs)


def test_consent_strict_match(env):
    """「我不同意」「同意吗」不能误判为授权"""
    assert re.fullmatch(sm.CONSENT_AGREE_PATTERN, "同意")
    assert re.fullmatch(sm.CONSENT_AGREE_PATTERN, "我同意。")
    assert not re.fullmatch(sm.CONSENT_AGREE_PATTERN, "我不同意")
    assert not re.fullmatch(sm.CONSENT_AGREE_PATTERN, "同意吗")
    assert not re.fullmatch(sm.CONSENT_AGREE_PATTERN, "同意，但我有个问题")


def test_consented_flow_passes_gate(env):
    pipe, kf = env
    say(pipe, "同意")
    kf.sent.clear()
    # 已授权消息进防抖合批（5s 定时器，测试不等待），直接调 _reply 验证链路
    reply = pipe._reply(["今天有点累"], KF, USER)
    assert reply != sm.CONSENT_REQUIRED
    # Key 空 → failure_kind=no_key → 临时不可用话术（与 Schema 澄清区分）
    assert reply == sm.LLM_TEMP_UNAVAILABLE
    logs = [l for l in rows(MessageLog) if l.gate_action != "consent"]
    assert any(l.direction == "out" and l.gate_action == "llm_unavailable"
               for l in logs)


# ---------- S16 身份披露 ----------

def test_identity_reply_without_consent(env):
    pipe, kf = env
    say(pipe, "你是真人吗")
    assert kf.sent[-1] == sm.AI_IDENTITY_REPLY_SELF
    assert "工作时间" not in kf.sent[-1]
    assert rows(HealthRecord) == []


def test_identity_reply_after_consent(env):
    pipe, kf = env
    say(pipe, "同意")
    say(pipe, "你是机器人吗")
    assert kf.sent[-1] == sm.AI_IDENTITY_REPLY_SELF
    assert "营养师会在工作时间回复您" not in kf.sent[-1]
    assert "还没有指定顾问" in kf.sent[-1]
