"""客户 H5 挂顾问链接：顾问 userid 必须进签名，且必须在白名单内。"""
from __future__ import annotations

import base64
import os
import uuid
from urllib.parse import parse_qs, unquote, urlencode, urlparse

import pytest
from fastapi.testclient import TestClient

from h5.sign import bind_url, sign_uid
from persistence import db
from persistence.repositories import ClientRepository
from shared.constants.service_mode import MODE_ADVISOR_BOUND, MODE_SELF


@pytest.fixture()
def app_client(tmp_path, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path}/bind.db")
    monkeypatch.setenv("WEWORK_CORPID", "ww_test")
    monkeypatch.setenv("WEWORK_SECRET", "secret")
    monkeypatch.setenv("WEWORK_AGENTID", "1000001")
    monkeypatch.setenv("WEWORK_TOKEN", "tokentoken")
    monkeypatch.setenv(
        "WEWORK_ENCODING_AES_KEY",
        base64.b64encode(os.urandom(32)).decode()[:43])
    monkeypatch.setenv("WORKBENCH_TOKEN", "tok")
    monkeypatch.setenv("PROFILE_LINK_SECRET", "test-only-signing-secret")
    monkeypatch.setenv("ADVISOR_USERIDS", "DaXiong|jin")
    db.reset_for_tests()
    from gateway.webhook.main import build_app
    yield TestClient(build_app())
    db.reset_for_tests()


def _uid() -> str:
    return f"u_{uuid.uuid4().hex[:8]}"


def _parts(url: str) -> dict[str, str]:
    qs = parse_qs(urlparse(url).query)
    return {key: values[0] for key, values in qs.items()}


def _bind_path(parts: dict[str, str]) -> str:
    return "/h5/bind?" + urlencode(
        {"u": parts["u"], "sig": parts["sig"], "advisor": parts["advisor"]})


def _bound(uid: str) -> tuple[str, str] | None:
    session = db.get_session()
    try:
        row = ClientRepository(session).get_by_external_userid(uid)
        if row is None:
            return None
        return ((row.bound_advisor_userid or ""), row.service_mode or "")
    finally:
        session.close()


def test_signed_in_whitelist_advisor_still_binds(app_client):
    """未改动的签名链接仍可绑定；签名覆盖顾问，不能只签客户。"""
    uid = _uid()
    issued = _parts(bind_url(uid, "DaXiong"))
    assert issued["u"] == uid
    assert issued["advisor"] == "DaXiong"
    assert issued["sig"] != sign_uid(uid)
    assert issued["sig"] != _parts(bind_url(uid, "jin"))["sig"]

    page = app_client.get(_bind_path(issued))
    assert page.status_code == 200
    assert "确认挂顾问" in page.text
    assert "确认绑定" in page.text
    assert "DaXiong" in page.text
    assert 'name=\'advisor\' value=\'DaXiong\'' in page.text

    posted = app_client.post(
        "/h5/bind",
        data={"u": uid, "sig": issued["sig"], "advisor": "DaXiong"},
        follow_redirects=False,
    )
    assert posted.status_code == 303
    assert _bound(uid) == ("DaXiong", MODE_ADVISOR_BOUND)

    other = _uid()
    jin = _parts(bind_url(other, "jin"))
    other_post = app_client.post(
        "/h5/bind",
        data={"u": other, "sig": jin["sig"], "advisor": "jin"},
        follow_redirects=False,
    )
    assert other_post.status_code == 303
    assert _bound(other) == ("jin", MODE_ADVISOR_BOUND)


def test_tampered_advisor_does_not_bind(app_client):
    """把已签名链接里的顾问换成另一名白名单顾问，不得写入。"""
    uid = _uid()
    issued = _parts(bind_url(uid, "DaXiong"))
    tampered = {**issued, "advisor": "jin"}

    page = app_client.get(_bind_path(tampered))
    assert page.status_code == 403
    assert "确认绑定" not in page.text
    assert "确认挂顾问" not in page.text

    posted = app_client.post(
        "/h5/bind",
        data={"u": uid, "sig": issued["sig"], "advisor": "jin"},
        follow_redirects=False,
    )
    assert posted.status_code == 403
    assert _bound(uid) in (None, ("", MODE_SELF))

    legacy = app_client.post(
        "/h5/bind",
        data={"u": uid, "sig": sign_uid(uid), "advisor": "DaXiong"},
        follow_redirects=False,
    )
    assert legacy.status_code == 403
    assert _bound(uid) in (None, ("", MODE_SELF))

    outside = {**issued, "advisor": "attacker"}
    outside_page = app_client.get(_bind_path(outside))
    assert outside_page.status_code == 403
    assert "确认绑定" not in outside_page.text
    outside_post = app_client.post(
        "/h5/bind",
        data={"u": uid, "sig": issued["sig"], "advisor": "attacker"},
        follow_redirects=False,
    )
    assert outside_post.status_code == 403
    assert _bound(uid) in (None, ("", MODE_SELF))


def test_bound_customer_post_does_not_rebind(app_client):
    """已绑定客户再提交别人的签名链接，不改绑。"""
    uid = _uid()
    first = _parts(bind_url(uid, "DaXiong"))
    posted = app_client.post(
        "/h5/bind",
        data={"u": uid, "sig": first["sig"], "advisor": "DaXiong"},
        follow_redirects=False,
    )
    assert posted.status_code == 303
    assert _bound(uid) == ("DaXiong", MODE_ADVISOR_BOUND)

    other = _parts(bind_url(uid, "jin"))
    again = app_client.post(
        "/h5/bind",
        data={"u": uid, "sig": other["sig"], "advisor": "jin"},
        follow_redirects=False,
    )
    assert again.status_code == 303
    assert "不会改绑" in unquote(again.headers.get("location") or "")
    assert _bound(uid) == ("DaXiong", MODE_ADVISOR_BOUND)


def test_walk_in_confirm_link_can_bind(app_client):
    """散户走原来的确认链接，可以绑到链接上的顾问。"""
    uid = _uid()
    issued = _parts(bind_url(uid, "jin"))
    posted = app_client.post(
        "/h5/bind",
        data={"u": uid, "sig": issued["sig"], "advisor": "jin"},
        follow_redirects=False,
    )
    assert posted.status_code == 303
    assert _bound(uid) == ("jin", MODE_ADVISOR_BOUND)


def test_advisor_outside_whitelist_does_not_bind(app_client):
    """白名单外的顾问，即使链接按该 id 签发，也不得展示为可绑定或写入。"""
    uid = _uid()
    issued = _parts(bind_url(uid, "attacker"))
    assert issued["advisor"] == "attacker"

    page = app_client.get(_bind_path(issued))
    assert page.status_code == 403
    assert "确认绑定" not in page.text
    assert "确认挂顾问" not in page.text

    posted = app_client.post(
        "/h5/bind",
        data={"u": uid, "sig": issued["sig"], "advisor": "attacker"},
        follow_redirects=False,
    )
    assert posted.status_code == 403
    got = _bound(uid)
    assert got in (None, ("", MODE_SELF))
    assert not got or got[0] != "attacker"
