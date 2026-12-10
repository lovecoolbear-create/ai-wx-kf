"""N1 告警工作台测试：仓储查询/状态更新 + 路由 token 控制"""
from __future__ import annotations

import tempfile

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from persistence import db
from persistence.repositories import AlertRepository
from workbench.routes import create_workbench_router

TOKEN = "test-token"


@pytest.fixture()
def repo(monkeypatch):
    workdir = tempfile.mkdtemp(prefix="ai_kf_wb_", dir="/tmp")
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{workdir}/t.db")
    db.reset_for_tests()
    db.init_db()
    s = db.get_session()
    r = AlertRepository(s)
    r.raise_alerts("kf1", "user_a" * 8, ["CRITICAL_HYPOGLYCEMIA"],
                   ["critical_value", "blood_glucose=3.2mmol/L"], "我血糖 3.2")
    r.raise_alerts("kf1", "user_b" * 8, ["REDLINE_DRUG_ADVICE"],
                   ["input_drug_ask"], "能不能停药")
    yield r
    s.close()


@pytest.fixture()
def client(repo):
    app = FastAPI()
    app.include_router(create_workbench_router(TOKEN))
    return TestClient(app)


# ---------- 仓储 ----------

def test_list_open_only(repo):
    open_alerts = repo.list_alerts("open")
    assert len(open_alerts) == 2
    assert repo.count_by_status() == {"open": 2}


def test_set_status(repo):
    alert = repo.list_alerts("open")[0]
    assert repo.set_status(alert.id, "acked")
    assert repo.count_by_status() == {"open": 1, "acked": 1}
    assert repo.set_status(alert.id, "closed")
    assert repo.count_by_status() == {"open": 1, "closed": 1}
    assert not repo.set_status(9999, "acked")


# ---------- 路由 ----------

def test_page_requires_token(client):
    assert client.get("/workbench/alerts").status_code == 403
    assert client.get("/workbench/alerts?t=wrong").status_code == 403


def test_page_lists_alerts(client):
    resp = client.get(f"/workbench/alerts?t={TOKEN}")
    assert resp.status_code == 200
    assert "低血糖危急" in resp.text
    assert "我血糖 3.2" in resp.text


def test_mark_processed(client):
    from persistence.models import AlertLog
    from sqlalchemy import select
    s = db.get_session()
    alert_id = s.scalars(select(AlertLog.id)).first()
    s.close()
    resp = client.post(
        f"/workbench/alerts/{alert_id}/status?t={TOKEN}&status=acked",
        data={"outcome": "误报"},
        follow_redirects=False)
    assert resp.status_code == 303
    s = db.get_session()
    assert s.get(AlertLog, alert_id).status == "acked"
    s.close()


def test_mark_processed_rejects_bad_token(client):
    resp = client.post("/workbench/alerts/1/status?t=wrong&status=acked")
    assert resp.status_code == 403
