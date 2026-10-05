"""N7 每日工作面板测试

验收标准：首屏例行催办可批量、例外/红线不可批量、周报待发。
"""
from __future__ import annotations

import tempfile
from datetime import datetime

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from persistence import db
from persistence.models import AlertLog, ClientProfile, HealthRecord, MessageLog
from persistence.repositories import (
    AlertRepository, ClientRepository, RecordRepository)
from sqlalchemy import select
from workbench.routes import create_workbench_router

TOKEN = "n7-token"
UID_BROKEN = "wmN7broken000001"     # 今日无打卡
UID_OK = "wmN7checked000002"        # 今日已打卡


@pytest.fixture()
def env(monkeypatch):
    workdir = tempfile.mkdtemp(prefix="ai_kf_n7_", dir="/tmp")
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{workdir}/t.db")
    db.reset_for_tests()
    db.init_db()
    s = db.get_session()
    cb = ClientRepository(s).get_or_create(UID_BROKEN, "kf1")
    cb.recompute_completeness(); s.commit()
    ck = ClientRepository(s).get_or_create(UID_OK, "kf1")
    ck.recompute_completeness(); s.commit()
    s.add(HealthRecord(
        client_id=ck.id, raw_text="空腹 6.1", confidence=0.9,
        metrics=[{"type": "blood_glucose", "value": 6.1, "unit": "mmol/L",
                  "raw_value": 6.1, "raw_unit": "mmol/L", "context": "fasting",
                  "measured_at": None}], diet=[], symptoms=[]))
    s.add(AlertLog(external_userid=UID_BROKEN, open_kfid="kf1",
                   flag="CRITICAL_HYPOGLYCEMIA", detail="血糖 3.2", status="open"))
    s.add(AlertLog(external_userid=UID_BROKEN, open_kfid="kf1",
                   flag="MISSING_CHECKIN", detail="未打卡", status="open"))
    s.add(MessageLog(open_kfid="kf1", external_userid=UID_BROKEN, direction="in",
                     content="hi", created_at=datetime.utcnow()))
    s.commit()
    s.close()
    app = FastAPI()
    app.include_router(create_workbench_router(TOKEN))
    yield TestClient(app)


def test_dashboard_renders(env):
    resp = env.get(f"/workbench/dashboard?t={TOKEN}")
    assert resp.status_code == 200
    assert "今日任务" in resp.text or "每日一屏" in resp.text
    assert "例行催办" in resp.text
    assert "例外 / 红线" in resp.text
    assert "不可批量" in resp.text


def test_dashboard_broken_detection(env):
    s = db.get_session()
    cb = s.scalar(select(ClientProfile).where(
        ClientProfile.external_userid == UID_BROKEN))
    ck = s.scalar(select(ClientProfile).where(
        ClientProfile.external_userid == UID_OK))
    assert RecordRepository(s).checked_in_today(cb.id) is False
    assert RecordRepository(s).checked_in_today(ck.id) is True
    s.close()


def test_dashboard_separates_routine_and_critical(env):
    resp = env.get(f"/workbench/dashboard?t={TOKEN}")
    assert "须本人处理" in resp.text
    assert "发送所选催办" in resp.text
    s = db.get_session()
    assert AlertRepository(s).count_by_status().get("open", 0) >= 2
    s.close()
