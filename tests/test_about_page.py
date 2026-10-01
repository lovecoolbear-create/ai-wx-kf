"""对外一页 /about"""
from __future__ import annotations

import base64
import os

import pytest
from fastapi.testclient import TestClient

from persistence import db


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path}/about.db")
    monkeypatch.setenv("WEWORK_CORPID", "ww_test")
    monkeypatch.setenv("WEWORK_SECRET", "secret")
    monkeypatch.setenv("WEWORK_AGENTID", "1000001")
    monkeypatch.setenv("WEWORK_TOKEN", "tokentoken")
    monkeypatch.setenv(
        "WEWORK_ENCODING_AES_KEY",
        base64.b64encode(os.urandom(32)).decode()[:43])
    monkeypatch.setenv("WORKBENCH_TOKEN", "about-token")
    db.reset_for_tests()
    from gateway.webhook.main import build_app
    return TestClient(build_app())


def test_about_page_public(client):
    r = client.get("/about")
    assert r.status_code == 200
    body = r.text
    assert "私域动态健康助理" in body
    assert "普通人" in body and "顾问" in body
    assert "不诊断" in body
    assert "不荐品" in body
    assert "挂顾问 ≠ 丢掉助手" in body
