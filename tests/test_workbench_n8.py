"""N8 主动随访（48h 窗口）测试

验收标准：仅客户最后来消息 48h 内可主动发；窗口外明确提示「等客户先发」。
"""
from __future__ import annotations

import tempfile
from datetime import datetime, timedelta

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from persistence import db
from persistence.models import MessageLog
from persistence.repositories import (
    ClientRepository, MessageLogRepository)
from sqlalchemy import select
from workbench.routes import _outreach_eligible, create_workbench_router

TOKEN = "n8-token"
UID_WIN = "wmN8within000001"    # 1h 前来消息 → 可发
UID_OUT = "wmN8outside000002"   # 49h 前来消息 → 窗口外


@pytest.fixture()
def env(monkeypatch):
    workdir = tempfile.mkdtemp(prefix="ai_kf_n8_", dir="/tmp")
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{workdir}/t.db")
    db.reset_for_tests()
    db.init_db()
    s = db.get_session()
    cw = ClientRepository(s).get_or_create(UID_WIN, "kf1")
    cw.recompute_completeness(); s.commit()
    co = ClientRepository(s).get_or_create(UID_OUT, "kf1")
    co.recompute_completeness(); s.commit()
    s.add(MessageLog(open_kfid="kf1", external_userid=UID_WIN, direction="in",
                     content="你好", created_at=datetime.utcnow() - timedelta(hours=1)))
    s.add(MessageLog(open_kfid="kf1", external_userid=UID_OUT, direction="in",
                     content="你好", created_at=datetime.utcnow() - timedelta(hours=49)))
    s.commit()
    s.close()
    app = FastAPI()
    app.include_router(create_workbench_router(TOKEN))
    yield TestClient(app)


def test_eligible_helper():
    assert _outreach_eligible(datetime.utcnow() - timedelta(hours=1))[0] is True
    assert _outreach_eligible(datetime.utcnow() - timedelta(hours=49))[0] is False
    assert _outreach_eligible(None)[0] is False


def test_outreach_page_shows_window(env):
    resp = env.get(f"/workbench/outreach?t={TOKEN}")
    assert resp.status_code == 200
    assert "可主动发" in resp.text
    assert "窗口外" in resp.text
    assert "48 小时" in resp.text


def test_outreach_send_within_window(env):
    resp = env.post(
        f"/workbench/outreach/send?t={TOKEN}",
        data={"u": UID_WIN, "open_kfid": "kf1",
              "msg": "记得今天测一下血糖哦"}, follow_redirects=False)
    assert resp.status_code == 303
    s = db.get_session()
    outs = s.scalars(select(MessageLog).where(
        MessageLog.external_userid == UID_WIN,
        MessageLog.direction == "out")).all()
    s.close()
    assert len(outs) == 1
    assert outs[0].content == "记得今天测一下血糖哦"
    assert outs[0].gate_action == "outreach_send"


def test_outreach_send_outside_window_blocked(env):
    resp = env.post(
        f"/workbench/outreach/send?t={TOKEN}",
        data={"u": UID_OUT, "open_kfid": "kf1",
              "msg": "打扰一下"}, follow_redirects=False)
    assert resp.status_code == 303
    s = db.get_session()
    outs = s.scalars(select(MessageLog).where(
        MessageLog.external_userid == UID_OUT,
        MessageLog.direction == "out")).all()
    s.close()
    assert outs == []   # 窗口外不发，仅重定向带错误提示
