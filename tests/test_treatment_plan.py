"""第 2 步：营养素补充方案 + 依从打卡 + 方案未吃巡检"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone as tz

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from ai_platform.scheduler.engine import (
    MISSING_CHECKIN_FLAG, PLAN_MISS_FLAG, run_daily_checks)
from persistence import db, models
from persistence.models import HealthRecord, TreatmentPlan
from persistence.repositories import (
    AlertRepository, ClientRepository, PlanRepository, RecordRepository)
from shared.schemas.understanding import AdherenceStatus, ExtractedData
from shared.utils.adherence import infer_adherence
from workbench.routes import create_workbench_router

TOKEN = "plan-token"
UID = "wmPlanUser0001"


@pytest.fixture()
def session():
    engine = create_engine("sqlite:///:memory:")
    models.Base.metadata.create_all(engine)
    s = sessionmaker(bind=engine)()
    yield s
    s.close()


class TestInferAdherence:
    def test_yes_no(self):
        assert infer_adherence("今天吃了") == AdherenceStatus.YES
        assert infer_adherence("忘记吃了") == AdherenceStatus.NO
        assert infer_adherence("没吃") == AdherenceStatus.NO
        assert infer_adherence("空腹血糖 6.5") is None

    def test_skip_meal_is_not_adherence(self):
        assert infer_adherence("我今天没吃晚饭……") is None
        assert infer_adherence("我今天没吃早饭……") is None


def _bj_today():
    return datetime.now(tz(timedelta(hours=8))).date()


class TestPlanRepo:
    def test_upsert_and_pause(self, session):
        c = ClientRepository(session).get_or_create(UID, "kf1")
        repo = PlanRepository(session)
        p = repo.upsert_active(
            c.id, title="控糖补充",
            items=[{"name": "鱼油", "dose": "1粒", "timing": "早餐后", "note": ""}],
            reminder_script="今天鱼油吃了吗？", notes="内部")
        assert p.status == "active"
        assert repo.get_active(c.id).items[0]["name"] == "鱼油"
        # 新建默认从次日开始监督
        assert p.starts_on == _bj_today() + timedelta(days=1)
        assert p.ends_on is None
        # 再保存覆盖（不传日期则保留）
        repo.upsert_active(
            c.id, title="控糖补充",
            items=[{"name": "鱼油", "dose": "2粒", "timing": "早餐后", "note": ""}],
            reminder_script="今天鱼油吃了吗？")
        assert len(repo.list_active_clients()) == 1
        assert repo.get_active(c.id).items[0]["dose"] == "2粒"
        assert repo.get_active(c.id).starts_on == _bj_today() + timedelta(days=1)
        assert repo.pause(c.id) is True
        assert repo.get_active(c.id) is None
        paused = repo.get_current(c.id)
        assert paused is not None and paused.status == "paused"
        assert repo.resume(c.id) is True
        assert repo.get_active(c.id).status == "active"
        # 再保存已暂停方案应恢复为 active，不另建一份
        repo.pause(c.id)
        repo.upsert_active(
            c.id, title="控糖补充",
            items=[{"name": "鱼油", "dose": "3粒", "timing": "早餐后", "note": ""}],
            reminder_script="吃了吗")
        assert len(list(session.scalars(
            __import__("sqlalchemy").select(TreatmentPlan)))) == 1
        assert repo.get_active(c.id).items[0]["dose"] == "3粒"
        assert repo.delete(c.id) is True
        assert repo.get_current(c.id) is None


class TestAdherenceSave:
    def test_save_adherence(self, session):
        c = ClientRepository(session).get_or_create(UID, "kf1")
        ex = ExtractedData(adherence=AdherenceStatus.YES)
        rec = RecordRepository(session).save_input(
            c.id, "吃了", ex, None, 0.9, msgid="a1")
        assert rec.adherence == "yes"
        assert RecordRepository(session).adhered_today(c.id) is True
        assert RecordRepository(session).today_adherence(c.id) == "yes"


class TestSchedulerPlanMiss:
    def test_plan_miss_not_missing_checkin(self, session):
        c = ClientRepository(session).get_or_create(UID, "kf1")
        PlanRepository(session).upsert_active(
            c.id, title="方案",
            items=[{"name": "鱼油", "dose": "1", "timing": "早", "note": ""}],
            reminder_script="吃了吗", starts_on=_bj_today())
        out = run_daily_checks(session)
        assert out["plan_miss"] == 1
        assert out["missing"] == 0
        alerts = AlertRepository(session).list_alerts("open")
        assert any(a.flag == PLAN_MISS_FLAG for a in alerts)

    def test_before_start_no_plan_miss(self, session):
        c = ClientRepository(session).get_or_create(UID, "kf1")
        PlanRepository(session).upsert_active(
            c.id, title="方案",
            items=[{"name": "鱼油", "dose": "1", "timing": "早", "note": ""}],
            reminder_script="吃了吗",
            starts_on=_bj_today() + timedelta(days=1))
        out = run_daily_checks(session)
        assert out["plan_miss"] == 0
        # 未开始监督时仍可走断录巡检
        assert out["missing"] == 1

    def test_after_end_no_plan_miss(self, session):
        c = ClientRepository(session).get_or_create(UID, "kf1")
        PlanRepository(session).upsert_active(
            c.id, title="方案",
            items=[{"name": "鱼油", "dose": "1", "timing": "早", "note": ""}],
            reminder_script="吃了吗",
            starts_on=_bj_today() - timedelta(days=10),
            ends_on=_bj_today() - timedelta(days=1))
        out = run_daily_checks(session)
        assert out["plan_miss"] == 0

    def test_adhered_clears_plan_miss(self, session):
        c = ClientRepository(session).get_or_create(UID, "kf1")
        PlanRepository(session).upsert_active(
            c.id, title="方案",
            items=[{"name": "鱼油", "dose": "1", "timing": "早", "note": ""}],
            reminder_script="吃了吗", starts_on=_bj_today())
        # created_at 与库内其它记录一致，存 naive UTC。写成北京钟点会在
        # 北京时间 16:00 之后落到「次日」窗口，当日依从查不到。
        now = datetime.utcnow()
        session.add(HealthRecord(
            client_id=c.id, raw_text="吃了", metrics=[], diet=[], symptoms=[],
            adherence="yes", confidence=1.0, created_at=now))
        session.commit()
        out = run_daily_checks(session)
        assert out["plan_miss"] == 0

    def test_no_plan_still_missing_checkin(self, session):
        ClientRepository(session).get_or_create("u2", "kf1")
        out = run_daily_checks(session)
        assert out["missing"] >= 1
        alerts = AlertRepository(session).list_alerts("open")
        assert any(a.flag == MISSING_CHECKIN_FLAG for a in alerts)


@pytest.fixture()
def wb(monkeypatch):
    workdir = __import__("tempfile").mkdtemp(prefix="t_plan_", dir="/tmp")
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{workdir}/t.db")
    db.reset_for_tests()
    db.init_db()
    s = db.get_session()
    ClientRepository(s).get_or_create(UID, "kf1")
    s.close()
    app = FastAPI()
    app.include_router(create_workbench_router(TOKEN))
    return TestClient(app)


def test_workbench_save_plan(wb):
    start = (_bj_today() + timedelta(days=1)).isoformat()
    end = (_bj_today() + timedelta(days=28)).isoformat()
    r = wb.post(
        f"/workbench/client/plan?t={TOKEN}",
        data={
            "u": UID, "action": "save", "title": "控糖营补充",
            "items_text": "鱼油|1粒|早餐后|\n维生素D|1粒|晚饭后|随餐",
            "reminder_script": "今天补剂吃了吗？",
            "notes": "注意鱼腥味",
            "starts_on": start,
            "ends_on": end,
        },
        follow_redirects=False)
    assert r.status_code == 303
    page = wb.get(f"/workbench/client?t={TOKEN}&u={UID}")
    assert page.status_code == 200
    assert "营养素补充方案" in page.text
    assert "鱼油" in page.text
    assert "今天补剂吃了吗" in page.text
    assert "开始日期" in page.text
    s = db.get_session()
    try:
        c = ClientRepository(s).get_or_create(UID, "kf1")
        plan = PlanRepository(s).get_active(c.id)
        assert plan is not None
        assert len(plan.items) == 2
        assert plan.items[0]["name"] == "鱼油"
        assert plan.starts_on.isoformat() == start
        assert plan.ends_on.isoformat() == end
        assert "编辑" in page.text
        assert "删除" in page.text
        assert "保存修改" in page.text
    finally:
        s.close()


def test_workbench_delete_plan(wb):
    start = (_bj_today() + timedelta(days=1)).isoformat()
    wb.post(
        f"/workbench/client/plan?t={TOKEN}",
        data={
            "u": UID, "action": "save", "title": "待删方案",
            "items_text": "鱼油|1粒|早餐后|",
            "reminder_script": "吃了吗",
            "starts_on": start,
        },
        follow_redirects=False)
    r = wb.post(
        f"/workbench/client/plan?t={TOKEN}",
        data={"u": UID, "action": "delete"},
        follow_redirects=False)
    assert r.status_code == 303
    s = db.get_session()
    try:
        c = ClientRepository(s).get_or_create(UID, "kf1")
        assert PlanRepository(s).get_current(c.id) is None
    finally:
        s.close()
    page = wb.get(f"/workbench/client?t={TOKEN}&u={UID}")
    assert "未建方案" in page.text
