"""客户页：方案打卡 / 生活记录拆分与筛选"""
from __future__ import annotations

import tempfile
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from persistence import db
from persistence.repositories import ClientRepository, PlanRepository, RecordRepository
from shared.schemas.understanding import AdherenceStatus, ExtractedData
from workbench.routes import (
    _missed_checkin_days, _record_log_types, _record_slot,
    create_workbench_router,
)

TOKEN = "split-token"
UID = "wmSplitCheckin0001"


def test_slot_from_meal_field():
    r = SimpleNamespace(
        diet=[{"item": "鸡蛋", "meal": "breakfast"}],
        created_at=datetime(2026, 10, 2, 16, 0, tzinfo=timezone.utc),
    )
    assert _record_slot(r) == "morning"


def test_slot_from_hour_beijing():
    # UTC 02:00 → 北京 10:00 → 早
    r = SimpleNamespace(
        diet=[],
        created_at=datetime(2026, 10, 2, 2, 0, tzinfo=timezone.utc),
    )
    assert _record_slot(r) == "morning"


def test_log_types_split():
    r = SimpleNamespace(
        diet=[{"item": "面"}],
        exercise=[{"activity": "走"}],
        metrics=[{"type": "weight", "value": 70}],
        symptoms=[],
        raw_text="午饭后面，走了两圈，体重70",
        adherence="yes",
    )
    types = _record_log_types(r)
    assert "meal" in types and "exercise" in types and "vital" in types


def test_missed_checkin_days_only_in_window():
    today = date(2026, 10, 2)
    plan = SimpleNamespace(
        status="active",
        starts_on=date(2026, 9, 30),
        ends_on=None,
    )
    # 10-01 已吃，其余监督日应标未打卡
    missed = _missed_checkin_days(
        plan, {"2026-10-01": "yes"}, today, lookback=4)
    assert "2026-10-02" in missed
    assert "2026-09-30" in missed
    assert "2026-10-01" not in missed
    assert "2026-09-29" not in missed  # 开始日之前


@pytest.fixture()
def client(monkeypatch):
    workdir = tempfile.mkdtemp(prefix="ai_kf_split_", dir="/tmp")
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{workdir}/t.db")
    monkeypatch.setenv("ADVISOR_USERIDS", "")
    db.reset_for_tests()
    db.init_db()
    s = db.get_session()
    c = ClientRepository(s).get_or_create(UID, "kf1")
    PlanRepository(s).upsert_active(
        c.id, title="测试方案",
        items=[{"name": "维C", "dose": "1片", "timing": "早餐后"}],
        reminder_script="吃了吗",
        starts_on=date.today() - timedelta(days=3),
    )
    RecordRepository(s).save_input(
        c.id, "今天中午吃了面",
        ExtractedData(diet=[{"item": "面", "meal": "lunch"}]),
        None, 0.9, msgid="meal1")
    rec = RecordRepository(s).save_input(
        c.id, "昨天吃了",
        ExtractedData(adherence=AdherenceStatus.YES),
        None, 0.9, msgid="adh1")
    rec.created_at = datetime.utcnow() - timedelta(days=1)
    s.commit()
    s.close()
    app = FastAPI()
    app.include_router(create_workbench_router(TOKEN))
    return TestClient(app)


def test_client_page_shows_missed_and_log_quick(client):
    r = client.get(f"/workbench/client?t={TOKEN}&u={UID}")
    assert r.status_code == 200
    assert "未打卡" in r.text
    assert "log_span=today" in r.text
    assert "log_span=week" in r.text
    assert 'value="missed"' in r.text


def test_log_span_today_filters(client):
    r = client.get(f"/workbench/client?t={TOKEN}&u={UID}&log_span=today")
    assert r.status_code == 200
    assert "生活记录" in r.text
    assert "log_span=today" in r.text
