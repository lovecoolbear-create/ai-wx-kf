"""个人健康本 + 挂顾问 H5（ADR-005）"""
from __future__ import annotations

import os
import uuid

import pytest
from fastapi.testclient import TestClient

from h5.sign import bind_url, me_url, sign_uid
from persistence import db
from persistence.repositories import ClientRepository, ShadowRepository
from shared.constants.service_mode import MODE_ADVISOR_BOUND, MODE_SELF


@pytest.fixture()
def app_client(tmp_path, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path}/me.db")
    monkeypatch.setenv("WEWORK_CORPID", "ww_test")
    monkeypatch.setenv("WEWORK_SECRET", "secret")
    monkeypatch.setenv("WEWORK_AGENTID", "1000001")
    monkeypatch.setenv("WEWORK_TOKEN", "tokentoken")
    import base64
    monkeypatch.setenv(
        "WEWORK_ENCODING_AES_KEY",
        base64.b64encode(os.urandom(32)).decode()[:43])
    monkeypatch.setenv("WORKBENCH_TOKEN", "tok")
    monkeypatch.setenv("PROFILE_LINK_SECRET", "test-secret")
    db.reset_for_tests()
    from gateway.webhook.main import build_app
    yield TestClient(build_app())
    db.reset_for_tests()


def test_me_book_readonly_and_bind_flow(app_client):
    uid = f"u_{uuid.uuid4().hex[:8]}"
    # seed shadow
    s = db.get_session()
    try:
        ShadowRepository(s).ingest_message(
            "m1", uid, "血压 128/82，中午吃了清蒸鱼", "s1")
    finally:
        s.close()

    bad = app_client.get(f"/h5/me?u={uid}&sig=deadbeef")
    assert bad.status_code == 403

    page = app_client.get(f"/h5/me?u={uid}&sig={sign_uid(uid)}")
    assert page.status_code == 200
    assert "我的健康本" in page.text
    assert "自用模式" in page.text
    assert "清蒸鱼" in page.text or "128/82" in page.text
    assert "确认写入" not in page.text  # 无顾问待确认操作
    assert "待确认" not in page.text

    # bind via signed page
    b = app_client.get(
        f"/h5/bind?u={uid}&sig={sign_uid(uid)}&advisor=zhang_san")
    assert b.status_code == 200
    assert "确认挂顾问" in b.text

    r = app_client.post(
        "/h5/bind",
        data={"u": uid, "sig": sign_uid(uid), "advisor": "zhang_san"},
        follow_redirects=True,
    )
    assert r.status_code == 200
    assert "已挂顾问" in r.text or "已绑定" in r.text
    assert "zhang_san" in r.text

    s = db.get_session()
    try:
        c = ClientRepository(s).get_or_create(uid, "")
        assert c.service_mode == MODE_ADVISOR_BOUND
        assert c.bound_advisor_userid == "zhang_san"
    finally:
        s.close()

    # unbind
    u = app_client.post(
        "/h5/unbind",
        data={"u": uid, "sig": sign_uid(uid)},
        follow_redirects=True,
    )
    assert u.status_code == 200
    assert "自用模式" in u.text
    s = db.get_session()
    try:
        c = ClientRepository(s).get_or_create(uid, "")
        assert c.service_mode == MODE_SELF
    finally:
        s.close()


def test_sidebar_bind_and_me_link(app_client):
    uid = f"u_{uuid.uuid4().hex[:8]}"
    page = app_client.get(f"/sidebar?t=tok&u={uid}")
    assert page.status_code == 200
    assert "服务模式" in page.text
    assert "一键标记已挂" in page.text
    assert me_url(uid).split("?")[0] in page.text or "/h5/me?" in page.text

    r = app_client.post(
        "/sidebar/bind",
        data={"t": "tok", "u": uid, "advisor": "adv_li"},
        follow_redirects=True,
    )
    assert r.status_code == 200
    assert "已挂顾问" in r.text
    assert "adv_li" in r.text


def test_me_howami_personal_summary(app_client):
    uid = f"u_{uuid.uuid4().hex[:8]}"
    s = db.get_session()
    try:
        ShadowRepository(s).ingest_message(
            "m2", uid, "空腹血糖 6.2，饭后走了半小时", "s1")
    finally:
        s.close()
    page = app_client.get(f"/h5/me?u={uid}&sig={sign_uid(uid)}")
    assert page.status_code == 200
    assert "我最近怎么样" in page.text
    assert "生成摘要" in page.text

    r = app_client.post(
        "/h5/me/howami",
        data={"u": uid, "sig": sign_uid(uid)},
        follow_redirects=True,
    )
    assert r.status_code == 200
    assert "摘要已生成" in r.text
    assert "me-howami" in r.text or "血糖" in r.text or "运动" in r.text
