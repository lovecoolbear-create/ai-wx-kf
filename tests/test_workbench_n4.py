"""N4 手动补录 测试：360 消息卡片 + 补录表单 + 落库 source=manual

验收标准：选一条客户消息 → 手动标提取结果 → 等价落库 source=manual
"""
from __future__ import annotations

import tempfile

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from persistence import db
from persistence.repositories import (
    ClientRepository, MessageLogRepository, RecordRepository)
from workbench.routes import create_workbench_router

TOKEN = "n4-token"
UID = "wmN4testuser0001"


@pytest.fixture()
def env(monkeypatch):
    workdir = tempfile.mkdtemp(prefix="ai_kf_n4_", dir="/tmp")
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{workdir}/t.db")
    db.reset_for_tests()
    db.init_db()
    s = db.get_session()
    client = ClientRepository(s).get_or_create(UID, "kf1")
    client.age = 58
    client.gender = "男"
    client.recompute_completeness()
    s.commit()
    # 客户来消息（AI 漏记，待营养师手动补录）
    MessageLogRepository(s).log("kf1", UID, "in", "空腹 7.8", "text")
    s.close()
    app = FastAPI()
    app.include_router(create_workbench_router(TOKEN))
    yield TestClient(app)


def _msgid(env) -> int:
    s = db.get_session()
    msgs = MessageLogRepository(s).list_for_client(UID, direction="in")
    s.close()
    return msgs[0].id


def _records(env) -> list:
    s = db.get_session()
    cid = ClientRepository(s).get_or_create(UID, "kf1").id
    recs = RecordRepository(s).list_for_client(cid)
    s.close()
    return recs


def test_client_360_shows_messages(env):
    resp = env.get(f"/workbench/client?t={TOKEN}&u={UID}")
    assert resp.status_code == 200
    assert "消息记录" in resp.text
    assert "空腹 7.8" in resp.text
    assert "补录" in resp.text           # 每条消息带补录入口


def test_manual_page_requires_token(env):
    mid = _msgid(env)
    assert env.get(f"/workbench/manual?u={UID}&mid={mid}").status_code == 403


def test_manual_page_renders(env):
    mid = _msgid(env)
    resp = env.get(f"/workbench/manual?t={TOKEN}&u={UID}&mid={mid}")
    assert resp.status_code == 200
    assert "手动补录" in resp.text
    assert "空腹 7.8" in resp.text         # 展示原消息内容
    assert "datetime-local" in resp.text   # 测量时间输入


def test_manual_submit_records_source_manual(env):
    mid = _msgid(env)
    resp = env.post(
        f"/workbench/manual?t={TOKEN}",
        data={"u": UID, "mid": str(mid), "metric_type": "blood_glucose",
              "value1": "7.8", "unit": "mmol/L", "context": "fasting",
              "measured_at": "2026-09-25T08:00"},
        follow_redirects=False)
    assert resp.status_code == 303
    assert "/workbench/client" in resp.headers["location"]
    recs = _records(env)
    assert len(recs) == 1
    r = recs[0]
    assert r.source == "manual"             # 核心：来源标记 manual
    assert r.raw_text.startswith("[手动补录]")
    assert r.msgid == f"manual_{mid}"       # 关联原始消息可溯源
    m = r.metrics[0]
    assert m["type"] == "blood_glucose"
    assert m["value"] == 7.8
    assert m["context"] == "fasting"
    assert m["measured_at"] == "2026-09-25T08:00"


def test_manual_submit_blood_pressure(env):
    mid = _msgid(env)
    resp = env.post(
        f"/workbench/manual?t={TOKEN}",
        data={"u": UID, "mid": str(mid), "metric_type": "blood_pressure",
              "value1": "130", "value2": "85", "unit": "mmHg",
              "measured_at": "2026-09-25T09:00"},
        follow_redirects=False)
    assert resp.status_code == 303
    mets = {m["type"]: m for m in _records(env)[0].metrics}
    assert "blood_pressure_sys" in mets
    assert "blood_pressure_dia" in mets
    assert mets["blood_pressure_sys"]["value"] == 130
    assert mets["blood_pressure_dia"]["value"] == 85


def test_manual_submit_invalid_value(env):
    mid = _msgid(env)
    resp = env.post(
        f"/workbench/manual?t={TOKEN}",
        data={"u": UID, "mid": str(mid), "metric_type": "blood_glucose",
              "value1": "abc", "unit": "mmol/L"},
        follow_redirects=False)
    assert resp.status_code == 200          # 回表单带错误提示
    assert "数值无效" in resp.text
    assert _records(env) == []              # 未落库
