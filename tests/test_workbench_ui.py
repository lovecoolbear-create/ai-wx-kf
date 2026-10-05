"""工作台统一外壳 UI 测试：品牌栏 / 导航高亮 / 告警红点"""
from __future__ import annotations

import tempfile

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from persistence import db
from persistence.repositories import (
    AlertRepository, ClientRepository, RecordRepository)
from workbench.routes import create_workbench_router

TOKEN = "ui-token"
UID = "wmUItestuser0001"


@pytest.fixture()
def client(monkeypatch):
    workdir = tempfile.mkdtemp(prefix="ai_kf_ui_", dir="/tmp")
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{workdir}/t.db")
    db.reset_for_tests()
    db.init_db()
    s = db.get_session()
    c = ClientRepository(s).get_or_create(UID, "kf1")
    c.recompute_completeness()
    s.commit()
    AlertRepository(s).raise_alerts(
        "kf1", UID, ["CRITICAL_HYPOGLYCEMIA"],
        ["critical_value"], "我血糖 3.2")
    s.close()
    app = FastAPI()
    app.include_router(create_workbench_router(TOKEN))
    return TestClient(app)


def test_alerts_page_has_shell_and_active_nav(client):
    resp = client.get(f"/workbench/alerts?t={TOKEN}")
    assert resp.status_code == 200
    # 品牌栏
    assert "AI 健康助理" in resp.text
    assert "营养师工作台" in resp.text
    # 当前页导航高亮
    assert 'class="navitem active"' in resp.text
    assert "告警" in resp.text
    # 告警红点徽标
    assert "badge" in resp.text


def test_clients_page_nav_links_to_alerts(client):
    resp = client.get(f"/workbench/clients?t={TOKEN}")
    assert resp.status_code == 200
    assert "客户" in resp.text
    # 导航含跳转到告警的链接
    assert "/workbench/alerts?t=" in resp.text
    assert "更多" in resp.text


def test_client_360_back_to_list(client):
    resp = client.get(f"/workbench/client?t={TOKEN}&u={UID}")
    assert resp.status_code == 200
    # 档案页可回到客户列表，并有页内锚点
    assert "/workbench/clients?t=" in resp.text
    assert "← 客户列表" in resp.text
    assert "#sec-adh" in resp.text
    assert "方案打卡" in resp.text
    assert "生活记录" in resp.text
    assert "高级设置" in resp.text
