"""P0 修复回归测试（2026-10-11）：侧边栏越权 / H5 签名 fail-closed / 时区 / 游标 / token 脱敏。"""
from __future__ import annotations

import os

import pytest
from fastapi.testclient import TestClient

from persistence import db
from persistence.repositories import ClientRepository


@pytest.fixture()
def app_client(tmp_path, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path}/p0.db")
    monkeypatch.setenv("WEWORK_CORPID", "ww_test")
    monkeypatch.setenv("WEWORK_SECRET", "secret")
    monkeypatch.setenv("WEWORK_AGENTID", "1000001")
    monkeypatch.setenv("WEWORK_TOKEN", "tokentoken")
    import base64
    monkeypatch.setenv(
        "WEWORK_ENCODING_AES_KEY",
        base64.b64encode(os.urandom(32)).decode()[:43])
    monkeypatch.setenv("WORKBENCH_TOKEN", "p0-test-token")
    monkeypatch.setenv("ADVISOR_USERIDS", "adv_a|adv_b")
    # 本文件覆盖紧急回滚路径（?advisor= 自报）。默认 OAuth 见 test_wecom_oauth_advisor。
    monkeypatch.setenv("ADVISOR_AUTH", "legacy")
    db.reset_for_tests()

    from gateway.webhook.main import build_app
    client = TestClient(build_app())
    yield client
    db.reset_for_tests()


def _bind(session, uid, advisor):
    ClientRepository(session).bind_advisor(uid, "", advisor)


# ---------- P0-1：侧边栏归属校验 ----------

def test_sidebar_cross_advisor_forbidden(app_client):
    s = db.get_session()
    try:
        _bind(s, "u_p0_a", "adv_a")
    finally:
        s.close()
    r = app_client.get("/sidebar?t=p0-test-token&u=u_p0_a&advisor=adv_b")
    assert r.status_code == 403
    r = app_client.get("/sidebar?t=p0-test-token&u=u_p0_a&advisor=adv_a")
    assert r.status_code == 200


def test_sidebar_requires_advisor_when_whitelist_on(app_client):
    r = app_client.get("/sidebar?t=p0-test-token&u=u_p0_noadv")
    assert r.status_code == 403  # 白名单启用时必须带合法 advisor


def test_sidebar_bind_only_self(app_client):
    s = db.get_session()
    try:
        _bind(s, "u_p0_b", "adv_a")
    finally:
        s.close()
    # adv_b 试图把 adv_a 的客户改绑到自己名下 -> 403
    r = app_client.post(
        "/sidebar/bind?advisor=adv_b",
        data={"t": "p0-test-token", "u": "u_p0_b", "target_advisor": "adv_b"})
    assert r.status_code == 403
    # adv_a 给未绑定客户绑 -> 落到自己名下（表单写别人也无效）
    r = app_client.post(
        "/sidebar/bind?advisor=adv_a",
        data={"t": "p0-test-token", "u": "u_p0_new", "target_advisor": "adv_b"})
    assert r.status_code in (200, 303)
    s = db.get_session()
    try:
        c = ClientRepository(s).get_by_external_userid("u_p0_new")
        assert (c.bound_advisor_userid or "") == "adv_a"
    finally:
        s.close()


def test_sidebar_unbind_only_self(app_client):
    s = db.get_session()
    try:
        _bind(s, "u_p0_c", "adv_a")
    finally:
        s.close()
    r = app_client.post(
        "/sidebar/unbind?advisor=adv_b",
        data={"t": "p0-test-token", "u": "u_p0_c"})
    assert r.status_code == 403
    r = app_client.post(
        "/sidebar/unbind?advisor=adv_a",
        data={"t": "p0-test-token", "u": "u_p0_c"})
    assert r.status_code in (200, 303)
    s = db.get_session()
    try:
        c = ClientRepository(s).get_by_external_userid("u_p0_c")
        assert not (c.bound_advisor_userid or "")
    finally:
        s.close()


# ---------- P0-2：H5 签名 fail-closed ----------

def test_sign_secret_fail_closed(monkeypatch):
    from h5 import sign
    monkeypatch.delenv("PROFILE_LINK_SECRET", raising=False)
    monkeypatch.delenv("WEWORK_SECRET", raising=False)
    monkeypatch.delenv("ALLOW_DEV_SECRET", raising=False)
    with pytest.raises(RuntimeError):
        sign._secret()
    with pytest.raises(RuntimeError):
        sign.ensure_signing_secret()


def test_sign_secret_dev_opt_in(monkeypatch):
    from h5 import sign
    monkeypatch.delenv("PROFILE_LINK_SECRET", raising=False)
    monkeypatch.delenv("WEWORK_SECRET", raising=False)
    monkeypatch.setenv("ALLOW_DEV_SECRET", "true")
    assert sign._secret() == sign.DEV_FALLBACK_SECRET.encode()
    sign.ensure_signing_secret()  # 不抛错


def test_sign_secret_explicit_ok(monkeypatch):
    from h5 import sign
    monkeypatch.setenv("PROFILE_LINK_SECRET", "s3cr3t-for-test")
    assert sign._secret() == b"s3cr3t-for-test"
    sig = sign.sign_uid("u1")
    assert sign.verify_uid("u1", sig)
    assert not sign.verify_uid("u1", "deadbeefdeadbeef")


# ---------- P0-3：时区 ----------

def test_beijing_today_start_is_utc_midnight():
    from datetime import datetime, timedelta, timezone
    from persistence.repositories import _beijing_today_start
    got = _beijing_today_start()
    assert got.tzinfo is None
    bj = datetime.now(timezone(timedelta(hours=8)))
    expected = (bj.replace(hour=0, minute=0, second=0, microsecond=0)
                .astimezone(timezone.utc).replace(tzinfo=None))
    assert abs((got - expected).total_seconds()) < 5


# ---------- P0-4：游标只在冲刷完成后推进 ----------

def test_cursor_waits_for_flush():
    from gateway.pipeline import KfPipeline
    p = KfPipeline.__new__(KfPipeline)
    p._unflushed = {}
    p._pending_cursor = {}
    stored = {}

    class FakeStore:
        def get(self, k):
            return stored.get(k, "")
        def set(self, k, v):
            stored[k] = v
    p.cursors = FakeStore()

    p._track_buffered("kf1")
    p._track_buffered("kf1")
    p._pending_cursor["kf1"] = "cursor-123"
    p._maybe_persist_cursor("kf1")
    assert "kf1" not in stored  # 还有未冲刷消息，不写盘
    p._unflushed["kf1"] = 0
    p._maybe_persist_cursor("kf1")
    assert stored["kf1"] == "cursor-123"  # 冲刷完成才写盘


# ---------- P0-5：token 日志脱敏 ----------

def test_token_masked_in_startup_logs(tmp_path, monkeypatch, caplog):
    import logging
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path}/p0mask.db")
    monkeypatch.setenv("WEWORK_CORPID", "ww_test")
    monkeypatch.setenv("WEWORK_SECRET", "secret")
    monkeypatch.setenv("WEWORK_AGENTID", "1000001")
    monkeypatch.setenv("WEWORK_TOKEN", "tokentoken")
    import base64
    monkeypatch.setenv(
        "WEWORK_ENCODING_AES_KEY",
        base64.b64encode(os.urandom(32)).decode()[:43])
    monkeypatch.setenv("WORKBENCH_TOKEN", "p0-test-token")
    monkeypatch.setenv("ADVISOR_USERIDS", "")
    db.reset_for_tests()
    from gateway.webhook.main import _mask_token, build_app
    assert _mask_token("p0-test-token") != "p0-test-token"
    assert "p0-test-token" not in _mask_token("p0-test-token")
    with caplog.at_level(logging.INFO, logger="gateway"):
        build_app()
    assert "p0-test-token" not in caplog.text
    db.reset_for_tests()
