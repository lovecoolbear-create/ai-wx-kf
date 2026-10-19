"""工作台按营养师隔离客户"""
from __future__ import annotations

from urllib.parse import unquote

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from persistence import models
from persistence.repositories import ClientRepository
from workbench.routes import create_workbench_router

TOKEN = "scope-token"


def _app(monkeypatch):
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
    monkeypatch.setenv("ADVISOR_USERIDS", "DaXiong|jin")
    # 本文件覆盖紧急回滚：?advisor= / Cookie 自报。默认 OAuth 见 test_wecom_oauth_advisor。
    monkeypatch.setenv("ADVISOR_AUTH", "legacy")
    app = FastAPI()
    app.include_router(create_workbench_router(TOKEN))
    return app, Session


def test_picker_without_advisor(monkeypatch):
    app, _ = _app(monkeypatch)
    c = TestClient(app)
    r = c.get(f"/workbench/clients?t={TOKEN}")
    assert r.status_code == 200
    assert "选择你的营养师身份" in r.text
    assert "DaXiong" in r.text


def test_clients_filtered_by_advisor(monkeypatch):
    app, Session = _app(monkeypatch)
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

    c = TestClient(app)
    r = c.get(f"/workbench/clients?t={TOKEN}&advisor=DaXiong")
    assert r.status_code == 200
    assert "熊客户" in r.text
    assert "普通用户" in r.text
    assert "金客户" not in r.text


def test_other_advisor_client_forbidden(monkeypatch):
    app, Session = _app(monkeypatch)
    s = Session()
    ClientRepository(s).get_or_create("u_jin", "kf")
    ClientRepository(s).bind_advisor("u_jin", "kf", "jin")
    s.close()
    c = TestClient(app)
    r = c.get(f"/workbench/client?t={TOKEN}&advisor=DaXiong&u=u_jin")
    assert r.status_code == 403


def test_claim_unbound_client(monkeypatch):
    app, Session = _app(monkeypatch)
    s = Session()
    ClientRepository(s).get_or_create("u_free", "kf")
    ClientRepository(s).set_nickname("u_free", "普通用户")
    s.close()
    c = TestClient(app)
    page = c.get(f"/workbench/clients?t={TOKEN}&advisor=DaXiong")
    assert "认领" in page.text
    r = c.post(
        f"/workbench/clients/claim?t={TOKEN}&advisor=DaXiong",
        data={"u": "u_free"},
        follow_redirects=False,
    )
    assert r.status_code == 303
    s = Session()
    client = ClientRepository(s).get_or_create("u_free", "kf")
    assert client.bound_advisor_userid == "DaXiong"
    s.close()
    page2 = c.get(f"/workbench/clients?t={TOKEN}&advisor=DaXiong")
    assert "已挂到你名下" in page2.text or "已在你名下" in page2.text


def test_reports_hide_other_advisor_drafts(monkeypatch):
    app, Session = _app(monkeypatch)
    s = Session()
    mine = ClientRepository(s).get_or_create("u_dx", "kf")
    other = ClientRepository(s).get_or_create("u_jin", "kf")
    mine_id, other_id = mine.id, other.id
    ClientRepository(s).bind_advisor("u_dx", "kf", "DaXiong")
    ClientRepository(s).bind_advisor("u_jin", "kf", "jin")
    ClientRepository(s).set_nickname("u_dx", "熊客户")
    ClientRepository(s).set_nickname("u_jin", "金客户")
    from persistence.repositories import MonthlyReportRepository
    MonthlyReportRepository(s).generate(mine_id, "2026-09", reviewer="t")
    MonthlyReportRepository(s).generate(other_id, "2026-09", reviewer="t")
    s.close()
    c = TestClient(app)
    r = c.get(f"/workbench/reports?t={TOKEN}&advisor=DaXiong")
    assert r.status_code == 200
    assert "熊客户" in r.text
    assert "金客户" not in r.text


def test_claim_cannot_steal(monkeypatch):
    app, Session = _app(monkeypatch)
    s = Session()
    ClientRepository(s).get_or_create("u_jin", "kf")
    ClientRepository(s).bind_advisor("u_jin", "kf", "jin")
    s.close()
    c = TestClient(app)
    r = c.post(
        f"/workbench/clients/claim?t={TOKEN}&advisor=DaXiong",
        data={"u": "u_jin"},
        follow_redirects=False,
    )
    assert r.status_code == 303
    assert "其他营养师" in unquote(r.headers.get("location") or "")
