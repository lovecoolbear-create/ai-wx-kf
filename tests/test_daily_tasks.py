"""今日任务聚合 + 工作台确认/略过"""
from __future__ import annotations

import tempfile
from datetime import datetime

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from ai_platform.shadow.daily_tasks import (
    beijing_today, draft_summary_text, run_daily_advisor_tasks,
    _flag_title, _human_detail,
)
from persistence import db, models
from persistence.models import (
    AlertLog, MessageLog, MonthlyReportDraft, ProfilePending,
)
from persistence.repositories import (
    AdvisorTaskRepository, ClientRepository,
)
from workbench.routes import create_workbench_router

TOKEN = "daily-task-token"
UID = "wmDailyTask0001"


@pytest.fixture()
def env(monkeypatch):
    workdir = tempfile.mkdtemp(prefix="ai_kf_dt_", dir="/tmp")
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{workdir}/t.db")
    monkeypatch.setenv("WORKBENCH_TOKEN", TOKEN)
    db.reset_for_tests()
    db.init_db()
    s = db.get_session()
    c = ClientRepository(s).get_or_create(UID, "kf1")
    s.add(AlertLog(
        open_kfid="kf1", external_userid=UID,
        flag="CRITICAL_HYPOGLYCEMIA", detail="血糖 3.2", status="open"))
    s.add(AlertLog(
        open_kfid="kf1", external_userid=UID,
        flag="MISSING_CHECKIN", detail="未打卡", status="open"))
    s.add(MessageLog(
        open_kfid="kf1", external_userid=UID, direction="in",
        content="hi", created_at=datetime.utcnow()))
    s.commit()
    cid = c.id
    s.close()
    app = FastAPI()
    app.include_router(create_workbench_router(token=TOKEN))
    return TestClient(app), cid


def test_profile_incomplete_copy_is_human():
    assert "PROFILE" not in _flag_title("PROFILE_INCOMPLETE")
    assert "档案" in _flag_title("PROFILE_INCOMPLETE")
    d = _human_detail("PROFILE_INCOMPLETE", "profile_completeness_gate; 0.00 < 0.8")
    assert "profile_completeness" not in d
    assert "完整度" in d or "年龄" in d


def test_run_creates_critical_and_plan():
    engine = create_engine("sqlite:///:memory:")
    models.Base.metadata.create_all(engine)
    s = sessionmaker(bind=engine)()
    ClientRepository(s).get_or_create(UID, "kf1")
    s.add(AlertLog(
        open_kfid="kf1", external_userid=UID,
        flag="CRITICAL_HYPOGLYCEMIA", detail="低血糖", status="open"))
    s.add(AlertLog(
        open_kfid="kf1", external_userid=UID,
        flag="PLAN_MISS", detail="未吃", status="open"))
    s.commit()
    rep = run_daily_advisor_tasks(s)
    assert rep["open"] >= 2
    tasks = AdvisorTaskRepository(s).list_open(rep["task_date"])
    kinds = {t.kind for t in tasks}
    assert "critical" in kinds
    assert "plan_adherence" in kinds
    s.close()


def test_resolved_task_not_recreated():
    engine = create_engine("sqlite:///:memory:")
    models.Base.metadata.create_all(engine)
    s = sessionmaker(bind=engine)()
    ClientRepository(s).get_or_create("u_resolved", "kf")
    s.add(ProfilePending(
        external_userid="u_resolved", field_category="safety",
        extracted_data={"kind": "allergy", "text": "青霉素"},
        status="pending"))
    s.commit()
    run_daily_advisor_tasks(s)
    day = beijing_today()
    open1 = AdvisorTaskRepository(s).list_open(day)
    assert any(t.kind == "safety_pending" for t in open1)
    tid = next(t.id for t in open1 if t.kind == "safety_pending")
    AdvisorTaskRepository(s).set_status(tid, "skipped")
    run_daily_advisor_tasks(s)
    open2 = AdvisorTaskRepository(s).list_open(day)
    assert not any(t.kind == "safety_pending" for t in open2)
    s.close()


def test_draft_summary_missing_is_empty():
    class _NoSummary:
        content = None

    class _Boom:
        @property
        def summary(self):
            raise RuntimeError("summary column missing")

        @property
        def content(self):
            raise RuntimeError("content missing")

    assert draft_summary_text(_NoSummary()) == ""
    assert draft_summary_text(_Boom()) == ""
    assert draft_summary_text(type("M", (), {
        "content": {"summary_text": "九月打卡 10 天。"},
    })()) == "九月打卡 10 天。"
    assert draft_summary_text(type("W", (), {"summary": "本周 3 次"})()) == "本周 3 次"


def test_monthly_draft_without_summary_still_creates_plan_tasks():
    """月报没有 summary 列。刷新不能 500，后面的客户仍要生成方案打卡任务。"""
    engine = create_engine("sqlite:///:memory:")
    models.Base.metadata.create_all(engine)
    s = sessionmaker(bind=engine)()
    a = ClientRepository(s).get_or_create("u_month", "kf")
    b = ClientRepository(s).get_or_create("u_later", "kf")
    s.add(AlertLog(
        open_kfid="kf", external_userid="u_month",
        flag="PLAN_MISS", detail="未吃", status="open"))
    s.add(AlertLog(
        open_kfid="kf", external_userid="u_later",
        flag="PLAN_MISS", detail="未吃", status="open"))
    s.add(MonthlyReportDraft(
        client_id=a.id, period="2026-09", status="draft",
        content={"summary_text": "九月打卡 10 天。"}))
    s.commit()
    rep = run_daily_advisor_tasks(s)
    tasks = AdvisorTaskRepository(s).list_open(rep["task_date"])
    by = {(t.client_id, t.kind): t for t in tasks}
    assert (a.id, "plan_adherence") in by
    assert (b.id, "plan_adherence") in by
    review = by[(a.id, "draft_review")]
    assert "九月打卡" in (review.draft_text or "")
    assert "月报 2026-09" in review.title
    s.close()


def test_dashboard_refresh_survives_monthly_draft(env):
    client, cid = env
    s = db.get_session()
    try:
        s.add(AlertLog(
            open_kfid="kf1", external_userid=UID,
            flag="PLAN_MISS", detail="未吃", status="open"))
        s.add(MonthlyReportDraft(
            client_id=cid, period="2026-09", status="draft", content={}))
        s.commit()
    finally:
        s.close()
    r = client.post(
        f"/workbench/dashboard/refresh?t={TOKEN}",
        follow_redirects=False)
    assert r.status_code == 303
    s = db.get_session()
    try:
        tasks = AdvisorTaskRepository(s).list_open(beijing_today())
        assert any(t.kind == "plan_adherence" for t in tasks)
        assert any(t.kind == "draft_review" for t in tasks)
    finally:
        s.close()


def test_dashboard_shows_today_tasks(env):
    client, _ = env
    r = client.get(f"/workbench/dashboard?t={TOKEN}")
    assert r.status_code == 200
    assert "今日任务" in r.text
    assert "现在先做这条" in r.text
    assert "低血糖" in r.text
    assert "还有 1 条" in r.text
    assert "确认催促" in r.text or "确认已处理" in r.text
    assert "略过" in r.text
    assert "例外 / 红线" in r.text
    assert "例行催办" in r.text


def test_pick_next_prefers_critical_over_same_client_checkin():
    from types import SimpleNamespace
    from ai_platform.shadow.daily_tasks import pick_next
    critical = SimpleNamespace(
        id=1, client_id=1, kind="critical", priority=10, status="pending",
        title="低血糖")
    gap = SimpleNamespace(
        id=2, client_id=1, kind="vital_gap", priority=40, status="pending",
        title="未打卡")
    other = SimpleNamespace(
        id=3, client_id=2, kind="vital_gap", priority=40, status="pending",
        title="另一人未打卡")
    report = SimpleNamespace(
        id=4, client_id=3, kind="draft_review", priority=60, status="pending",
        title="周报")
    chosen, why = pick_next([gap, report, other, critical])
    assert chosen is critical
    assert "危急" in why or "红线" in why


def test_pick_next_skips_report_only():
    from types import SimpleNamespace
    from ai_platform.shadow.daily_tasks import pick_next
    report = SimpleNamespace(
        id=9, client_id=1, kind="draft_review", priority=60, status="pending")
    chosen, why = pick_next([report])
    assert chosen is None
    assert why == ""


def test_skip_and_confirm(env):
    client, _ = env
    client.get(f"/workbench/dashboard?t={TOKEN}")
    s = db.get_session()
    try:
        tasks = AdvisorTaskRepository(s).list_open(beijing_today())
        assert tasks
        vital = next((t for t in tasks if t.can_nudge), tasks[0])
        tid = vital.id
        can = vital.can_nudge
    finally:
        s.close()

    if can:
        r = client.post(
            f"/workbench/dashboard/task-confirm?t={TOKEN}",
            data={"rid": str(tid), "draft": "今天方便打个卡吗？"},
            follow_redirects=False,
        )
        assert r.status_code == 303
        assert "msg=" in r.headers["location"]
    else:
        r = client.post(
            f"/workbench/dashboard/task-skip?t={TOKEN}",
            data={"rid": str(tid)},
            follow_redirects=False,
        )
        assert r.status_code == 303

    # 刷新后不应再冒出来
    client.get(f"/workbench/dashboard?t={TOKEN}")
    s = db.get_session()
    try:
        t = AdvisorTaskRepository(s).get(tid)
        assert t.status in ("done", "skipped")
        open_again = AdvisorTaskRepository(s).list_open(beijing_today())
        assert all(x.id != tid for x in open_again)
    finally:
        s.close()
