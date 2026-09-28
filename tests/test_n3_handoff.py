"""N3 会话接管测试：接管态静默 + 工作台左右对话布局 + 发送"""
from __future__ import annotations

import tempfile

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import select

from persistence import db
from persistence.models import MessageLog
from persistence.repositories import HandoffRepository, MessageLogRepository
from workbench.routes import create_workbench_router

TOKEN = "n3-token"


class FakeKf:
    def __init__(self):
        self.sent = []
        self.trans = []

    def send_text(self, touser, open_kfid, content):
        self.sent.append((touser, open_kfid, content))
        return {}

    def trans_service_state(self, open_kfid, external_userid,
                           service_state=1, servicer_userid=""):
        self.trans.append((open_kfid, external_userid, service_state))
        return {}


@pytest.fixture()
def env(monkeypatch):
    workdir = tempfile.mkdtemp(prefix="ai_kf_n3_", dir="/tmp")
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{workdir}/t.db")
    db.reset_for_tests()
    db.init_db()
    kf = FakeKf()
    app = FastAPI()
    app.include_router(create_workbench_router(TOKEN, kf=kf))
    client = TestClient(app)
    return client, kf


def _log(rows):
    s = db.get_session()
    repo = MessageLogRepository(s)
    for uid, text, direction in rows:
        repo.log("kf1", uid, direction, text)
    s.close()


def test_sessions_lists_conversations(env):
    client, _ = env
    _log([("user_conv_a_0001", "我血糖 6.5", "in"),
          ("user_conv_a_0001", "已记录", "out"),
          ("user_conv_b_0002", "今天血压 130/85", "in")])
    resp = client.get(f"/workbench/sessions?t={TOKEN}")
    assert resp.status_code == 200
    assert "会话接管" in resp.text
    assert "0001" in resp.text
    assert "接管对话" in resp.text
    assert "session-layout" in resp.text
    assert "chat-compose" in resp.text


def test_take_shows_human_and_send_form(env):
    client, _ = env
    _log([("user_conv_c_0003", "你好", "in")])
    r = client.post(
        f"/workbench/sessions/take?t={TOKEN}",
        data={"u": "user_conv_c_0003", "open_kfid": "kf1"},
        follow_redirects=False)
    assert r.status_code == 303
    assert "u=user_conv_c_0003" in r.headers.get("location", "")
    s = db.get_session()
    assert HandoffRepository(s).is_human("user_conv_c_0003")
    s.close()
    resp = client.get(f"/workbench/sessions?t={TOKEN}&u=user_conv_c_0003")
    assert "人工接管" in resp.text
    assert "释放回 AI" in resp.text
    assert 'name="msg"' in resp.text
    assert "你好" in resp.text


def test_release_back_to_ai(env):
    client, _ = env
    _log([("user_conv_d_0004", "hi", "in")])
    client.post(
        f"/workbench/sessions/take?t={TOKEN}",
        data={"u": "user_conv_d_0004", "open_kfid": "kf1"})
    client.post(
        f"/workbench/sessions/release?t={TOKEN}",
        data={"u": "user_conv_d_0004"})
    s = db.get_session()
    assert not HandoffRepository(s).is_human("user_conv_d_0004")
    s.close()
    resp = client.get(f"/workbench/sessions?t={TOKEN}&u=user_conv_d_0004")
    assert "AI 接待" in resp.text


def test_send_calls_kf_and_logs(env):
    client, kf = env
    _log([("user_conv_e_0005", "在吗", "in")])
    r = client.post(
        f"/workbench/sessions/send?t={TOKEN}",
        data={"u": "user_conv_e_0005", "open_kfid": "kf1",
              "msg": "您好，我是您的营养师"},
        follow_redirects=False)
    assert r.status_code == 303
    assert len(kf.sent) == 1
    assert kf.sent[0][2] == "您好，我是您的营养师"
    s = db.get_session()
    assert HandoffRepository(s).is_human("user_conv_e_0005")  # 发送即接管
    out = s.scalars(select(MessageLog).where(
        MessageLog.external_userid == "user_conv_e_0005",
        MessageLog.direction == "out")).all()
    assert any("营养师" in o.content for o in out)
    s.close()


def test_send_empty_ignored(env):
    client, kf = env
    _log([("user_conv_f_0006", "在吗", "in")])
    client.post(
        f"/workbench/sessions/send?t={TOKEN}",
        data={"u": "user_conv_f_0006", "open_kfid": "kf1", "msg": "   "},
        follow_redirects=False)
    assert kf.sent == []


def test_take_rejects_bad_token(env):
    client, _ = env
    r = client.post(
        "/workbench/sessions/take?t=wrong",
        data={"u": "xxx", "open_kfid": "kf1"})
    assert r.status_code == 403


def test_ai_silenced_when_human(monkeypatch):
    workdir = tempfile.mkdtemp(prefix="ai_kf_n3p_", dir="/tmp")
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{workdir}/t.db")
    db.reset_for_tests()
    db.init_db()
    s = db.get_session()
    HandoffRepository(s).take("u_human_0001", "kf1", "nutri")
    s.close()
    from gateway.pipeline import KfPipeline
    fake = FakeKf()
    pipe = KfPipeline(fake, understander=object(), gate=object(),
                      report_extractor=object())
    pipe._send("kf1", "u_human_0001", "hi")
    assert fake.sent == []
    assert fake.trans == []


def test_ai_replies_when_not_human(monkeypatch):
    workdir = tempfile.mkdtemp(prefix="ai_kf_n3p2_", dir="/tmp")
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{workdir}/t.db")
    db.reset_for_tests()
    db.init_db()
    from gateway.pipeline import KfPipeline
    fake = FakeKf()
    pipe = KfPipeline(fake, understander=object(), gate=object(),
                      report_extractor=object())
    pipe._send("kf1", "u_normal_0009", "hi")
    assert len(fake.sent) == 1
