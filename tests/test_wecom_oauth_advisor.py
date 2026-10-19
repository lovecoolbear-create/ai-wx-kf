"""B-PR1：企微 OAuth 会话。伪造 ?advisor= 不能越权；code→UserId 用 fixture，不打外网。"""
from __future__ import annotations

from urllib.parse import parse_qs, unquote, urlparse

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


def test_exchange_code_fixture_uses_getuserinfo(monkeypatch):
    _env(monkeypatch)
    from gateway.auth.wecom_oauth import WeComOAuthError, clear_token_cache, exchange_code_for_userid
    clear_token_cache()
    calls = []

    def get_json(url, params):
        calls.append((url, dict(params)))
        if url.endswith("/gettoken"):
            assert params["corpid"] == "ww_test"
            assert params["corpsecret"] == "oauth-secret"
            return {"errcode": 0, "access_token": "atk", "expires_in": 7200}
        if url.endswith("/user/getuserinfo"):
            assert params["code"] == "fixture-code"
            assert params["access_token"] == "atk"
            return {"errcode": 0, "errmsg": "ok", "UserId": "DaXiong"}
        raise AssertionError(url)

    assert exchange_code_for_userid("fixture-code", get_json=get_json) == "DaXiong"
    assert any(url.endswith("/user/getuserinfo") for url, _ in calls)
    # 缓存后不再打 gettoken
    calls.clear()

    def get_json_cached(url, params):
        calls.append(url)
        assert url.endswith("/user/getuserinfo")
        return {"errcode": 0, "UserId": "DaXiong"}

    assert exchange_code_for_userid("fixture-code", get_json=get_json_cached) == "DaXiong"
    assert calls == ["https://qyapi.weixin.qq.com/cgi-bin/user/getuserinfo"]

    def openid_only(url, params):
        if url.endswith("/gettoken"):
            return {"access_token": "atk"}
        return {"errcode": 0, "OpenId": "external"}

    clear_token_cache()
    try:
        exchange_code_for_userid("x", get_json=openid_only)
        raised = False
    except WeComOAuthError:
        raised = True
    assert raised


def test_exchange_falls_back_to_kf_secret(monkeypatch):
    _env(monkeypatch)
    monkeypatch.setenv("WEWORK_OAUTH_SECRET", "")
    from gateway.auth.wecom_oauth import clear_token_cache, exchange_code_for_userid
    clear_token_cache()

    def get_json(url, params):
        if url.endswith("/gettoken"):
            assert params["corpsecret"] == "kf-secret"
            return {"access_token": "atk"}
        return {"userid": "jin"}

    assert exchange_code_for_userid("c", get_json=get_json) == "jin"


def test_login_builds_snsapi_base_url(monkeypatch):
    app, _ = _app(monkeypatch)
    r = TestClient(app).get(
        "/auth/wecom/login?next=/workbench/clients?t=oauth-wb-token",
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
