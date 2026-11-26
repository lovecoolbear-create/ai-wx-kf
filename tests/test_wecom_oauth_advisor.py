"""B-PR1：企微 OAuth 会话。伪造 ?advisor= 不能越权；code→UserId 用 fixture，不打外网。"""
from __future__ import annotations

import logging
from urllib.parse import parse_qs, unquote, urlparse

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from persistence import models
from persistence.repositories import ClientRepository

TOKEN = "oauth-wb-token"
SB = "oauth-sb-token"


def _env(monkeypatch, *, auth: str = ""):
    monkeypatch.setenv("ADVISOR_USERIDS", "DaXiong|jin")
    monkeypatch.setenv("ADVISOR_SESSION_SECRET", "test-session-secret")
    monkeypatch.setenv("WEWORK_CORPID", "ww_test")
    monkeypatch.setenv("WEWORK_AGENTID", "1000002")
    monkeypatch.setenv("WEWORK_SECRET", "kf-secret")
    monkeypatch.setenv("WEWORK_OAUTH_SECRET", "oauth-secret")
    monkeypatch.setenv("PUBLIC_BASE_URL", "https://landmill.com")
    if auth:
        monkeypatch.setenv("ADVISOR_AUTH", auth)
    else:
        monkeypatch.delenv("ADVISOR_AUTH", raising=False)


def _db(monkeypatch):
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    models.Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)

    def fake_session():
        return Session()

    monkeypatch.setattr("workbench.routes.get_session", fake_session)
    monkeypatch.setattr("sidebar.routes.get_session", fake_session)
    monkeypatch.setattr("sidebar.routes.init_db", lambda: None)
    return Session


def _app(monkeypatch, *, auth: str = ""):
    _env(monkeypatch, auth=auth)
    Session = _db(monkeypatch)
    from gateway.auth.routes import create_wecom_auth_router
    from sidebar.routes import create_sidebar_router
    from workbench.routes import create_workbench_router

    app = FastAPI()
    app.include_router(create_wecom_auth_router())
    app.include_router(create_workbench_router(TOKEN))
    app.include_router(create_sidebar_router(SB))
    return app, Session


def _seed(Session):
    s = Session()
    ClientRepository(s).get_or_create("u_dx", "kf")
    ClientRepository(s).get_or_create("u_jin", "kf")
    ClientRepository(s).get_or_create("u_free", "kf")
    ClientRepository(s).bind_advisor("u_dx", "kf", "DaXiong")
    ClientRepository(s).bind_advisor("u_jin", "kf", "jin")
    ClientRepository(s).set_nickname("u_dx", "熊客户")
    ClientRepository(s).set_nickname("u_jin", "金客户")
    ClientRepository(s).set_nickname("u_free", "普通用户")
    s.close()


def _session_cookie(userid: str) -> str:
    from gateway.auth.wecom_oauth import issue_session_value
    return issue_session_value(userid)


def _http_status(url: str, status: int) -> httpx.HTTPStatusError:
    request = httpx.Request("GET", url)
    response = httpx.Response(status, request=request)
    return httpx.HTTPStatusError(f"HTTP {status}", request=request, response=response)


def test_exchange_code_fixture_uses_getuserinfo(monkeypatch):
    _env(monkeypatch)
    from gateway.auth.wecom_oauth import (
        GETUSERINFO_URL,
        WeComOAuthError,
        clear_token_cache,
        exchange_code_for_userid,
    )
    clear_token_cache()
    calls = []

    def get_json(url, params):
        calls.append((url, dict(params)))
        if url.endswith("/gettoken"):
            assert params["corpid"] == "ww_test"
            assert params["corpsecret"] == "oauth-secret"
            return {"errcode": 0, "access_token": "atk", "expires_in": 7200}
        if url == GETUSERINFO_URL:
            assert params["code"] == "fixture-code"
            assert params["access_token"] == "atk"
            return {"errcode": 0, "errmsg": "ok", "UserId": "DaXiong"}
        raise AssertionError(url)

    assert exchange_code_for_userid("fixture-code", get_json=get_json) == "DaXiong"
    assert any(url == GETUSERINFO_URL for url, _ in calls)
    # 缓存后不再打 gettoken
    calls.clear()

    def get_json_cached(url, params):
        calls.append(url)
        assert url == GETUSERINFO_URL
        return {"errcode": 0, "UserId": "DaXiong"}

    assert exchange_code_for_userid("fixture-code", get_json=get_json_cached) == "DaXiong"
    assert calls == [GETUSERINFO_URL]

    def openid_only(url, params):
        if url.endswith("/gettoken"):
            return {"access_token": "atk"}
        assert url == GETUSERINFO_URL
        return {"errcode": 0, "OpenId": "external-openid-value"}

    clear_token_cache()
    with pytest.raises(WeComOAuthError) as raised:
        exchange_code_for_userid("x", get_json=openid_only)
    assert str(raised.value) == "不是企业成员"
    assert raised.value.has_openid is True
    assert raised.value.errcode is None
    assert "external-openid-value" not in str(raised.value)
    assert "external-openid-value" not in repr(raised.value)


def test_exchange_falls_back_to_kf_secret(monkeypatch):
    _env(monkeypatch)
    monkeypatch.setenv("WEWORK_OAUTH_SECRET", "")
    from gateway.auth.wecom_oauth import GETUSERINFO_URL, clear_token_cache, exchange_code_for_userid
    clear_token_cache()
    seen = []

    def get_json(url, params):
        seen.append(url)
        if url.endswith("/gettoken"):
            assert params["corpsecret"] == "kf-secret"
            return {"access_token": "atk"}
        return {"userid": "jin"}

    assert exchange_code_for_userid("c", get_json=get_json) == "jin"
    assert GETUSERINFO_URL in seen


def test_exchange_openid_only_rejects_without_keeping_the_value(monkeypatch):
    _env(monkeypatch)
    from gateway.auth.wecom_oauth import (
        GETUSERINFO_URL,
        GETUSERINFO_URL_LEGACY,
        WeComOAuthError,
        clear_token_cache,
        exchange_code_for_userid,
    )

    def _run(body: dict):
        clear_token_cache()
        calls = []

        def get_json(url, params):
            calls.append(url)
            if url.endswith("/gettoken"):
                return {"access_token": "atk-secret"}
            assert url == GETUSERINFO_URL
            assert params["code"] == "once-code"
            return body

        return calls, get_json

    calls, get_json = _run({"errcode": 0, "openid": "o-lowercase-secret"})
    with pytest.raises(WeComOAuthError) as lower:
        exchange_code_for_userid("once-code", get_json=get_json)
    assert str(lower.value) == "不是企业成员"
    assert lower.value.has_openid is True
    assert lower.value.errcode is None
    assert "o-lowercase-secret" not in str(lower.value)
    assert GETUSERINFO_URL_LEGACY not in calls

    calls, get_json = _run({"errcode": 0, "OpenId": "o-uppercase-secret", "external_userid": "wm-secret"})
    with pytest.raises(WeComOAuthError) as upper:
        exchange_code_for_userid("once-code", get_json=get_json)
    assert upper.value.has_openid is True
    assert "o-uppercase-secret" not in str(upper.value)
    assert "wm-secret" not in str(upper.value)
    assert GETUSERINFO_URL_LEGACY not in calls

    _, get_json = _run({"errcode": 0, "errmsg": "ok", "external_userid": "wm-only"})
    with pytest.raises(WeComOAuthError) as empty:
        exchange_code_for_userid("once-code", get_json=get_json)
    assert str(empty.value) == "不是企业成员"
    assert empty.value.has_openid is False
    assert "wm-only" not in str(empty.value)

    _, get_json = _run({"errcode": 0, "userid": "jin", "openid": "o-ignored"})
    assert exchange_code_for_userid("once-code", get_json=get_json) == "jin"

    _, get_json = _run({"errcode": 0, "openid": "DaXiong"})
    with pytest.raises(WeComOAuthError) as whitelisted_name:
        exchange_code_for_userid("once-code", get_json=get_json)
    assert whitelisted_name.value.has_openid is True
    assert "DaXiong" not in str(whitelisted_name.value)

    calls, get_json = _run({"errcode": 40029, "errmsg": "invalid code", "openid": "should-not-leak"})
    with pytest.raises(WeComOAuthError) as invalid:
        exchange_code_for_userid("once-code", get_json=get_json)
    assert str(invalid.value) == "getuserinfo 失败"
    assert invalid.value.errcode == 40029
    assert invalid.value.has_openid is False
    assert "should-not-leak" not in str(invalid.value)
    assert GETUSERINFO_URL_LEGACY not in calls


def test_getuserinfo_legacy_path_only_after_http_404(monkeypatch):
    _env(monkeypatch)
    from gateway.auth.wecom_oauth import (
        GETUSERINFO_URL,
        GETUSERINFO_URL_LEGACY,
        WeComOAuthError,
        clear_token_cache,
        exchange_code_for_userid,
    )
    clear_token_cache()
    calls = []

    def get_json(url, params):
        calls.append(url)
        if url.endswith("/gettoken"):
            return {"access_token": "atk"}
        if url == GETUSERINFO_URL:
            raise _http_status(url, 404)
        if url == GETUSERINFO_URL_LEGACY:
            assert params["code"] == "once-code"
            assert params["access_token"] == "atk"
            return {"errcode": 0, "UserId": "DaXiong"}
        raise AssertionError(url)

    assert exchange_code_for_userid("once-code", get_json=get_json) == "DaXiong"
    assert calls == [
        "https://qyapi.weixin.qq.com/cgi-bin/gettoken",
        GETUSERINFO_URL,
        GETUSERINFO_URL_LEGACY,
    ]

    clear_token_cache()
    calls.clear()

    def get_json_500(url, params):
        calls.append(url)
        if url.endswith("/gettoken"):
            return {"access_token": "atk"}
        if url == GETUSERINFO_URL:
            raise _http_status(url, 500)
        raise AssertionError(url)

    with pytest.raises(httpx.HTTPStatusError):
        exchange_code_for_userid("once-code", get_json=get_json_500)
    assert GETUSERINFO_URL_LEGACY not in calls

    clear_token_cache()
    calls.clear()

    def get_json_legacy_openid(url, params):
        calls.append(url)
        if url.endswith("/gettoken"):
            return {"access_token": "atk"}
        if url == GETUSERINFO_URL:
            raise _http_status(url, 404)
        if url == GETUSERINFO_URL_LEGACY:
            return {"errcode": 0, "OpenId": "DaXiong"}
        raise AssertionError(url)

    with pytest.raises(WeComOAuthError) as legacy_openid:
        exchange_code_for_userid("once-code", get_json=get_json_legacy_openid)
    assert str(legacy_openid.value) == "不是企业成员"
    assert legacy_openid.value.has_openid is True
    assert "DaXiong" not in str(legacy_openid.value)


def _login_state(client: TestClient) -> str:
    login = client.get("/auth/wecom/login", follow_redirects=False)
    assert login.status_code == 302
    return parse_qs(urlparse(login.headers["location"].split("#", 1)[0]).query)["state"][0]


def test_callback_openid_only_tells_user_to_open_wecom(monkeypatch, caplog):
    app, _ = _app(monkeypatch)
    from gateway.auth import wecom_oauth
    wecom_oauth.clear_token_cache()
    # OpenId 碰巧等于白名单 userid 时也不能发会话。
    secret_openid = "DaXiong"
    secret_code = "code-secret-value"
    secret_token = "token-secret-value"

    def get_json(url, params):
        if url.endswith("/gettoken"):
            return {"errcode": 0, "access_token": secret_token, "expires_in": 7200}
        assert url == wecom_oauth.GETUSERINFO_URL
        assert params["code"] == secret_code
        assert params["access_token"] == secret_token
        return {"errcode": 0, "openid": secret_openid, "external_userid": "wm-external-secret"}

    monkeypatch.setattr(wecom_oauth, "_default_get_json", get_json)
    c = TestClient(app)
    state = _login_state(c)
    caplog.set_level(logging.INFO, logger="gateway.auth")
    r = c.get(
        f"/auth/wecom/callback?code={secret_code}&state={state}",
        follow_redirects=False,
    )
    assert r.status_code == 502
    assert "请在企业微信内打开并登录，不要使用微信" in r.text
    assert "企微授权失败，请重试" not in r.text
    assert "已通过企业微信登录" not in r.text
    assert "白名单" not in r.text
    assert secret_openid not in r.text
    assert "OpenId" not in r.text
    cookies = " ".join(r.headers.get_list("set-cookie"))
    assert "wb_advisor_sess=" not in cookies
    auth_logs = "\n".join(
        rec.getMessage() for rec in caplog.records if rec.name == "gateway.auth"
    )
    assert "不是企业成员" in auth_logs
    assert "has_openid=True" in auth_logs
    assert "errcode=None" in auth_logs
    assert secret_openid not in auth_logs
    assert secret_code not in auth_logs
    assert secret_token not in auth_logs
    assert "wm-external-secret" not in auth_logs
    assert "oauth-secret" not in auth_logs


def test_callback_other_exchange_errors_stay_generic(monkeypatch, caplog):
    app, _ = _app(monkeypatch)
    from gateway.auth import wecom_oauth
    wecom_oauth.clear_token_cache()
    secret_code = "invalid-code-secret"

    def get_json(url, params):
        if url.endswith("/gettoken"):
            return {"errcode": 0, "access_token": "atk", "expires_in": 7200}
        assert url == wecom_oauth.GETUSERINFO_URL
        return {"errcode": 40029, "errmsg": "invalid code"}

    monkeypatch.setattr(wecom_oauth, "_default_get_json", get_json)
    c = TestClient(app)
    state = _login_state(c)
    caplog.set_level(logging.INFO, logger="gateway.auth")
    r = c.get(
        f"/auth/wecom/callback?code={secret_code}&state={state}",
        follow_redirects=False,
    )
    assert r.status_code == 502
    assert "企微授权失败，请重试" in r.text
    assert "不要使用微信" not in r.text
    assert "wb_advisor_sess=" not in " ".join(r.headers.get_list("set-cookie"))
    auth_logs = "\n".join(
        rec.getMessage() for rec in caplog.records if rec.name == "gateway.auth"
    )
    assert "getuserinfo 失败" in auth_logs
    assert "errcode=40029" in auth_logs
    assert "has_openid=False" in auth_logs
    assert secret_code not in auth_logs


_WECOM_UA = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 16_0 like Mac OS X) "
    "AppleWebKit/605.1.15 (KHTML, like Gecko) Mobile/15E148 "
    "wxwork/4.1.26 MicroMessenger/7.0.1"
)
_SAFARI_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Safari/605.1.15"
)
_WECHAT_UA = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 16_0 like Mac OS X) "
    "AppleWebKit/605.1.15 (KHTML, like Gecko) Mobile/15E148 "
    "MicroMessenger/8.0.0"
)


def test_in_wecom_client_requires_wxwork():
    from gateway.auth.wecom_oauth import in_wecom_client
    assert in_wecom_client(_WECOM_UA)
    assert in_wecom_client("WXWORK/4.0")
    assert not in_wecom_client(_SAFARI_UA)
    assert not in_wecom_client(_WECHAT_UA)
    assert not in_wecom_client("")


def test_login_builds_snsapi_base_url(monkeypatch):
    app, _ = _app(monkeypatch)
    r = TestClient(app).get(
        "/auth/wecom/login?next=/workbench/clients?t=oauth-wb-token",
        headers={"User-Agent": _WECOM_UA},
        follow_redirects=False,
    )
    assert r.status_code == 302
    loc = r.headers["location"]
    assert loc.startswith("https://open.weixin.qq.com/connect/oauth2/authorize?")
    assert loc.endswith("#wechat_redirect")
    q = parse_qs(urlparse(loc.split("#", 1)[0]).query)
    assert q["scope"] == ["snsapi_base"]
    assert q["agentid"] == ["1000002"]
    assert q["appid"] == ["ww_test"]
    assert q["response_type"] == ["code"]
    assert q["redirect_uri"] == ["https://landmill.com/auth/wecom/callback"]
    assert "wb_oauth_state" in r.headers.get("set-cookie", "").lower() or any(
        "wb_oauth_state" in c.lower() for c in r.headers.get_list("set-cookie"))
    set_cookie = " ".join(r.headers.get_list("set-cookie")).lower()
    assert "httponly" in set_cookie


def _assert_corpapp_qr(location: str) -> None:
    assert location.startswith("https://login.work.weixin.qq.com/wwlogin/sso/login?")
    assert "snsapi_base" not in location
    assert "#wechat_redirect" not in location
    q = parse_qs(urlparse(location).query)
    assert q["login_type"] == ["CorpApp"]
    assert q["appid"] == ["ww_test"]
    assert q["agentid"] == ["1000002"]
    assert q["redirect_uri"] == ["https://landmill.com/auth/wecom/callback"]
    assert q["lang"] == ["zh"]
    assert q["state"]
    assert "t=" not in location


def test_browser_login_uses_official_qr(monkeypatch):
    app, Session = _app(monkeypatch)
    _seed(Session)
    c = TestClient(app)
    r = c.get(
        "/auth/wecom/login",
        headers={"User-Agent": _SAFARI_UA},
        follow_redirects=False,
    )
    assert r.status_code == 302
    _assert_corpapp_qr(r.headers["location"])
    wechat = c.get(
        "/auth/wecom/login",
        headers={"User-Agent": _WECHAT_UA},
        follow_redirects=False,
    )
    _assert_corpapp_qr(wechat.headers["location"])
    nxt = "/workbench/dashboard"
    posted = c.post(
        "/auth/wecom/login",
        data={"next": nxt},
        headers={"User-Agent": _SAFARI_UA},
        follow_redirects=False,
    )
    assert posted.status_code == 302
    _assert_corpapp_qr(posted.headers["location"])
    assert "t=" not in urlparse(posted.headers["location"]).query
    from gateway.auth import routes as auth_routes
    monkeypatch.setattr(auth_routes, "exchange_code_for_userid", lambda code: "DaXiong")
    state = parse_qs(urlparse(posted.headers["location"]).query)["state"][0]
    back = c.get(
        f"/auth/wecom/callback?code=fixture-code&state={state}",
        follow_redirects=False,
    )
    assert back.status_code == 302
    assert back.headers["location"] == nxt
    assert "wb_advisor_sess=" in " ".join(back.headers.get_list("set-cookie"))
    page = c.get("/workbench/clients")
    assert page.status_code == 200
    assert "熊客户" in page.text
    assert "金客户" not in page.text


def test_workbench_gate_mentions_qr_only_outside_wecom(monkeypatch):
    app, Session = _app(monkeypatch)
    _seed(Session)
    safari = TestClient(app)
    page = safari.get("/workbench/", headers={"User-Agent": _SAFARI_UA})
    assert page.status_code == 403
    assert "扫码" in page.text
    assert "通过企业微信登录" in page.text
    assert "熊客户" not in page.text
    phone = TestClient(app)
    inside = phone.get("/workbench/", headers={"User-Agent": _WECOM_UA})
    assert inside.status_code == 403
    assert "扫码" not in inside.text
    assert "通过企业微信登录" in inside.text
    assert "熊客户" not in inside.text


def test_login_post_keeps_return_path_out_of_the_query(monkeypatch):
    app, _ = _app(monkeypatch)
    c = TestClient(app)
    nxt = f"/workbench/clients?t={TOKEN}"
    login = c.post("/auth/wecom/login", data={"next": nxt}, follow_redirects=False)
    assert login.status_code == 302
    assert "t=" not in urlparse(login.headers["location"]).query
    state = parse_qs(urlparse(login.headers["location"].split("#", 1)[0]).query)["state"][0]
    from gateway.auth import routes as auth_routes
    monkeypatch.setattr(auth_routes, "exchange_code_for_userid", lambda code: "DaXiong")
    back = c.get(
        f"/auth/wecom/callback?code=fixture-code&state={state}",
        follow_redirects=False,
    )
    assert back.status_code == 302
    assert back.headers["location"] == nxt


def test_login_rejects_open_redirect_and_callback_sets_session(monkeypatch):
    app, Session = _app(monkeypatch)
    _seed(Session)
    from gateway.auth import routes as auth_routes

    def fake_exchange(code: str) -> str:
        assert code == "fixture-code"
        return "DaXiong"

    monkeypatch.setattr(auth_routes, "exchange_code_for_userid", fake_exchange)
    c = TestClient(app)
    login = c.get(
        "/auth/wecom/login?next=https://evil.example/phish",
        follow_redirects=False,
    )
    state = parse_qs(urlparse(login.headers["location"].split("#", 1)[0]).query)["state"][0]
    bad = c.get(
        f"/auth/wecom/callback?code=fixture-code&state={state}x",
        follow_redirects=False,
    )
    assert bad.status_code == 403
    assert "wb_advisor_sess=" not in " ".join(bad.headers.get_list("set-cookie"))

    ok = c.get(
        f"/auth/wecom/callback?code=fixture-code&state={state}",
        follow_redirects=False,
    )
    # next 被拒绝，不能跳到外部
    assert ok.status_code == 200
    assert "evil.example" not in ok.text
    assert "DaXiong" in ok.text
    sess = " ".join(ok.headers.get_list("set-cookie"))
    assert "wb_advisor_sess=" in sess
    assert "httponly" in sess.lower()
    page = c.get(f"/workbench/clients?t={TOKEN}&advisor=jin")
    assert page.status_code == 200
    assert "熊客户" in page.text
    assert "普通用户" in page.text
    assert "金客户" not in page.text


def test_callback_rejects_userid_outside_whitelist(monkeypatch):
    app, _ = _app(monkeypatch)
    from gateway.auth import routes as auth_routes
    monkeypatch.setattr(auth_routes, "exchange_code_for_userid", lambda code: "eve")
    c = TestClient(app)
    login = c.get("/auth/wecom/login", follow_redirects=False)
    state = parse_qs(urlparse(login.headers["location"].split("#", 1)[0]).query)["state"][0]
    r = c.get(f"/auth/wecom/callback?code=fixture-code&state={state}", follow_redirects=False)
    assert r.status_code == 403
    assert "白名单" in r.text
    assert "wb_advisor_sess=" not in " ".join(r.headers.get_list("set-cookie"))


def test_forged_advisor_query_cannot_escalate(monkeypatch):
    app, Session = _app(monkeypatch)
    _seed(Session)
    c = TestClient(app)
    c.cookies.set("wb_advisor_sess", _session_cookie("DaXiong"))

    listed = c.get(f"/workbench/clients?t={TOKEN}&advisor=jin")
    assert listed.status_code == 200
    assert "熊客户" in listed.text and "金客户" not in listed.text

    other = c.get(f"/workbench/client?t={TOKEN}&advisor=jin&u=u_jin")
    assert other.status_code == 403

    claim = c.post(
        f"/workbench/clients/claim?t={TOKEN}&advisor=jin",
        data={"u": "u_free"},
        follow_redirects=False,
    )
    assert claim.status_code == 303
    s = Session()
    free = ClientRepository(s).get_or_create("u_free", "kf")
    assert free.bound_advisor_userid == "DaXiong"
    s.close()

    stolen = c.post(
        f"/workbench/clients/claim?t={TOKEN}&advisor=jin",
        data={"u": "u_jin"},
        follow_redirects=False,
    )
    assert stolen.status_code == 303
    assert "其他营养师" in unquote(stolen.headers.get("location") or "")

    write = c.post(
        f"/workbench/products/add?t={TOKEN}&advisor=jin",
        data={"name": "不该以 jin 的身份写入"},
    )
    assert write.status_code in (303, 200, 400)
    # 会话是 DaXiong，请求没有被拒绝成「未登录」；身份仍不是 jin
    who = c.get(f"/workbench/whoami?t={TOKEN}&advisor=jin")
    assert who.status_code == 200
    assert "DaXiong" in who.text
    assert "选择你的营养师身份" not in who.text


def test_forged_advisor_without_session_cannot_read_or_write(monkeypatch):
    app, Session = _app(monkeypatch)
    _seed(Session)
    c = TestClient(app)
    c.cookies.set("wb_advisor", "DaXiong")
    page = c.get(f"/workbench/clients?t={TOKEN}&advisor=DaXiong")
    assert page.status_code == 403
    assert "熊客户" not in page.text and "金客户" not in page.text
    assert "选择你的营养师身份" not in page.text
    assert "通过企业微信登录" in page.text
    assert "DaXiong" not in page.text and "jin" not in page.text

    claim = c.post(
        f"/workbench/clients/claim?t={TOKEN}&advisor=DaXiong",
        data={"u": "u_free"},
        follow_redirects=False,
    )
    assert claim.status_code == 403
    s = Session()
    free = ClientRepository(s).get_or_create("u_free", "kf")
    assert not (free.bound_advisor_userid or "")
    s.close()

    side = c.get(f"/sidebar?t={SB}&u=u_dx&advisor=DaXiong")
    assert side.status_code == 403
    bind = c.post(
        f"/sidebar/bind?advisor=jin",
        data={"t": SB, "u": "u_free", "target_advisor": "jin"},
    )
    assert bind.status_code == 403
    s = Session()
    free = ClientRepository(s).get_or_create("u_free", "kf")
    assert not (free.bound_advisor_userid or "")
    s.close()


def test_sidebar_session_cannot_be_overridden_by_query(monkeypatch):
    app, Session = _app(monkeypatch)
    _seed(Session)
    c = TestClient(app)
    c.cookies.set("wb_advisor_sess", _session_cookie("DaXiong"))
    denied = c.get(f"/sidebar?t={SB}&u=u_jin&advisor=jin")
    assert denied.status_code == 403
    own = c.get(f"/sidebar?t={SB}&u=u_dx&advisor=jin")
    assert own.status_code == 200
    bind = c.post(
        "/sidebar/bind?advisor=jin",
        data={"t": SB, "u": "u_new", "target_advisor": "jin"},
        follow_redirects=False,
    )
    assert bind.status_code in (200, 303)
    s = Session()
    created = ClientRepository(s).get_by_external_userid("u_new")
    assert created is not None
    assert (created.bound_advisor_userid or "") == "DaXiong"
    s.close()


def test_tampered_or_expired_session_is_ignored(monkeypatch):
    app, Session = _app(monkeypatch)
    _seed(Session)
    from gateway.auth import wecom_oauth
    c = TestClient(app)
    good = _session_cookie("DaXiong")
    c.cookies.set("wb_advisor_sess", good[:-2] + "aa")
    tampered = c.get(f"/workbench/clients?t={TOKEN}&advisor=DaXiong")
    assert tampered.status_code == 403
    assert "熊客户" not in tampered.text

    monkeypatch.setattr(wecom_oauth, "_now", lambda: 1_700_000_000)
    expired = wecom_oauth.issue_session_value("DaXiong")
    monkeypatch.setattr(wecom_oauth, "_now", lambda: 1_700_000_000 + 9 * 3600)
    c.cookies.set("wb_advisor_sess", expired)
    late = c.get(f"/workbench/clients?t={TOKEN}")
    assert late.status_code == 403
    assert "熊客户" not in late.text


def test_legacy_kill_switch_restores_query_self_assert(monkeypatch):
    app, Session = _app(monkeypatch, auth="legacy")
    _seed(Session)
    c = TestClient(app)
    page = c.get(f"/workbench/clients?t={TOKEN}&advisor=DaXiong")
    assert page.status_code == 200
    assert "熊客户" in page.text and "金客户" not in page.text
    # 第一次点选会写下未签名 Cookie；同一浏览器不带 ?advisor= 仍是该身份
    sticky = c.get(f"/workbench/clients?t={TOKEN}")
    assert sticky.status_code == 200
    assert "熊客户" in sticky.text and "金客户" not in sticky.text
    fresh = TestClient(app)
    pick = fresh.get(f"/workbench/clients?t={TOKEN}")
    assert pick.status_code == 200
    assert "选择你的营养师身份" in pick.text
    side = c.get(f"/sidebar?t={SB}&u=u_jin&advisor=DaXiong")
    assert side.status_code == 403
    side_ok = c.get(f"/sidebar?t={SB}&u=u_dx&advisor=DaXiong")
    assert side_ok.status_code == 200


def test_drop_token_query_keeps_other_params():
    from workbench.routes import _drop_token_query, _scrub_html_token
    assert _drop_token_query("/workbench/alerts?t=x&status=open") == (
        "/workbench/alerts?status=open")
    assert _drop_token_query("/workbench/products/add?t=x") == (
        "/workbench/products/add")
    assert _drop_token_query("/workbench/dashboard?t=x#followup-window") == (
        "/workbench/dashboard#followup-window")
    assert _drop_token_query("/workbench/clients?advisor=DaXiong") == (
        "/workbench/clients?advisor=DaXiong")
    page = '<a href="/workbench/alerts?t=x">告警</a><p>客户原文 t=留着</p>'
    cleaned = _scrub_html_token(page)
    assert 'href="/workbench/alerts"' in cleaned
    assert "t=留着" in cleaned
    assert "t=x" not in cleaned


def test_workbench_without_token_or_session_shows_wecom_gate(monkeypatch):
    app, Session = _app(monkeypatch)
    _seed(Session)
    c = TestClient(app)
    for path in ("/workbench/", "/workbench/dashboard", "/workbench/clients",
                 "/workbench/alerts"):
        page = c.get(path)
        assert page.status_code == 403, path
        assert "通过企业微信登录" in page.text
        assert "访问令牌" not in page.text
        assert "令牌无效" not in page.text
        assert "熊客户" not in page.text
        assert "金客户" not in page.text
        assert "普通用户" not in page.text
        assert 'action="/auth/wecom/login"' in page.text
        assert 'action="/auth/wecom/login?' not in page.text
        assert 'name="next"' in page.text
    forged = c.get("/workbench/clients?advisor=DaXiong")
    assert forged.status_code == 403
    assert "熊客户" not in forged.text
    assert "通过企业微信登录" in forged.text
    bad = c.get("/workbench/?t=not-the-token")
    assert bad.status_code == 403
    assert "通过企业微信登录" in bad.text
    assert "访问令牌" not in bad.text
    assert "熊客户" not in bad.text


def test_gate_posts_next_so_leftover_token_stays_out_of_login_url(monkeypatch):
    import html as html_lib
    import re
    app, Session = _app(monkeypatch)
    _seed(Session)
    c = TestClient(app)
    page = c.get(f"/workbench/clients?t={TOKEN}")
    assert page.status_code == 403
    assert "熊客户" not in page.text
    assert 'method="post"' in page.text
    match = re.search(r'name="next" value="([^"]*)"', page.text)
    assert match
    nxt = html_lib.unescape(match.group(1))
    assert nxt.startswith("/workbench/clients")
    login = c.post("/auth/wecom/login", data={"next": nxt}, follow_redirects=False)
    assert login.status_code == 302
    assert "t=" not in urlparse(login.headers["location"]).query


def test_valid_session_opens_workbench_without_token(monkeypatch):
    app, Session = _app(monkeypatch)
    _seed(Session)
    c = TestClient(app)
    c.cookies.set("wb_advisor_sess", _session_cookie("DaXiong"))
    home = c.get("/workbench/")
    assert home.status_code == 200
    assert "通过企业微信登录" not in home.text
    assert "访问令牌" not in home.text
    assert "金客户" not in home.text
    clients = c.get("/workbench/clients")
    assert clients.status_code == 200
    assert "熊客户" in clients.text
    assert "普通用户" in clients.text
    assert "金客户" not in clients.text
    assert f"t={TOKEN}" not in clients.text
    assert "?t=" not in clients.text and "&t=" not in clients.text
    assert "/workbench/alerts" in clients.text
    poisoned = c.get("/workbench/clients?t=leftover-token&advisor=jin")
    assert poisoned.status_code == 200
    assert "熊客户" in poisoned.text
    assert "金客户" not in poisoned.text
    assert "leftover-token" not in poisoned.text
    who = c.get("/workbench/whoami")
    assert who.status_code == 200
    assert "DaXiong" in who.text
    assert "选择你的营养师身份" not in who.text
    alerts = c.get("/workbench/alerts")
    assert alerts.status_code == 200


def test_bad_or_expired_session_without_token_stays_logged_out(monkeypatch):
    app, Session = _app(monkeypatch)
    _seed(Session)
    from gateway.auth import wecom_oauth
    c = TestClient(app)
    c.cookies.set("wb_advisor_sess", _session_cookie("eve"))
    outsider = c.get("/workbench/clients")
    assert outsider.status_code == 403
    assert "熊客户" not in outsider.text
    assert "普通用户" not in outsider.text
    assert "通过企业微信登录" in outsider.text

    c.cookies.set("wb_advisor_sess", "v1.not-a-session")
    tampered = c.get("/workbench/")
    assert tampered.status_code == 403
    assert "熊客户" not in tampered.text
    assert "访问令牌" not in tampered.text

    monkeypatch.setattr(wecom_oauth, "_now", lambda: 1_700_000_000)
    expired = wecom_oauth.issue_session_value("DaXiong")
    monkeypatch.setattr(wecom_oauth, "_now", lambda: 1_700_000_000 + 9 * 3600)
    c.cookies.set("wb_advisor_sess", expired)
    late = c.get("/workbench/dashboard")
    assert late.status_code == 403
    assert "熊客户" not in late.text
    assert "通过企业微信登录" in late.text


def test_writes_still_require_session_and_session_can_omit_token(monkeypatch):
    app, Session = _app(monkeypatch)
    _seed(Session)
    anon = TestClient(app)
    denied = anon.post(
        f"/workbench/clients/claim?t={TOKEN}",
        data={"u": "u_free"},
        follow_redirects=False,
    )
    assert denied.status_code == 403
    s = Session()
    assert not (ClientRepository(s).get_or_create("u_free", "kf").bound_advisor_userid or "")
    s.close()

    c = TestClient(app)
    c.cookies.set("wb_advisor_sess", _session_cookie("DaXiong"))
    claim = c.post(
        "/workbench/clients/claim",
        data={"u": "u_free"},
        follow_redirects=False,
    )
    assert claim.status_code == 303
    loc = claim.headers.get("location") or ""
    assert TOKEN not in loc
    assert "t=" not in urlparse(loc).query
    s = Session()
    free = ClientRepository(s).get_or_create("u_free", "kf")
    assert free.bound_advisor_userid == "DaXiong"
    s.close()


def test_without_whitelist_token_is_still_required(monkeypatch):
    app, Session = _app(monkeypatch)
    _seed(Session)
    monkeypatch.setenv("ADVISOR_USERIDS", "")
    c = TestClient(app)
    c.cookies.set("wb_advisor_sess", _session_cookie("DaXiong"))
    blocked = c.get("/workbench/clients")
    assert blocked.status_code == 403
    assert "熊客户" not in blocked.text
    bad = c.get("/workbench/clients?t=nope")
    assert bad.status_code == 403
    assert "熊客户" not in bad.text
    opened = c.get(f"/workbench/clients?t={TOKEN}")
    assert opened.status_code == 200
    assert "熊客户" in opened.text
    assert "金客户" in opened.text
    form = c.get("/workbench/")
    assert "访问令牌" in form.text
    assert "熊客户" not in form.text


def test_legacy_dashboard_still_asks_for_token(monkeypatch):
    app, Session = _app(monkeypatch, auth="legacy")
    _seed(Session)
    c = TestClient(app)
    page = c.get("/workbench/")
    assert page.status_code == 200
    assert "访问令牌" in page.text
    assert "通过企业微信登录" not in page.text
    assert "熊客户" not in page.text
    bad = c.get("/workbench/clients?t=nope")
    assert bad.status_code == 403
    assert "熊客户" not in bad.text
    pick = c.get(f"/workbench/clients?t={TOKEN}")
    assert pick.status_code == 200
    assert "选择你的营养师身份" in pick.text


def test_sidebar_still_requires_its_own_token(monkeypatch):
    app, Session = _app(monkeypatch)
    _seed(Session)
    c = TestClient(app)
    c.cookies.set("wb_advisor_sess", _session_cookie("DaXiong"))
    missing = c.get("/sidebar?u=u_dx")
    assert missing.status_code == 403
    ok = c.get(f"/sidebar?t={SB}&u=u_dx")
    assert ok.status_code == 200
