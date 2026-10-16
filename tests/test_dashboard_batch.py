"""N7 每日一屏：例行批量 / 例外逐条 / 红线不可批量"""
from __future__ import annotations

import tempfile
from datetime import datetime, timedelta, timezone

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import select

from persistence import db
from persistence.models import AlertLog, MessageLog, WeeklyReportDraft
from persistence.repositories import (
    AlertRepository, ClientRepository, PlanRepository, WeeklyReportRepository)
from workbench.routes import (
    _is_redline_or_critical, _is_routine_flag, create_workbench_router)

TOKEN = "n7b-token"
UID_R = "wmN7routine000001"


class _Kf:
    """方案打卡在客服未接入时不得记为已发出；成功路径要有可调用的客服。"""

    def send_text(self, external_userid, open_kfid, content):
        return {}

    def send_msgmenu(self, touser, open_kfid, *, head_content, clicks,
                     tail_content=""):
        return {}
UID_C = "wmN7crit000000002"
UID_W = "wmN7weekly000003"


@pytest.fixture()
def env(monkeypatch):
    workdir = tempfile.mkdtemp(prefix="ai_kf_n7b_", dir="/tmp")
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{workdir}/t.db")
    db.reset_for_tests()
    db.init_db()
    s = db.get_session()
    cr = ClientRepository(s).get_or_create(UID_R, "kf1")
    cc = ClientRepository(s).get_or_create(UID_C, "kf1")
    cw = ClientRepository(s).get_or_create(UID_W, "kf1")
    for c in (cr, cc, cw):
        c.recompute_completeness()
    s.commit()
    bj = datetime.now(timezone(timedelta(hours=8))).date()
    PlanRepository(s).upsert_active(
        cr.id, title="补充", items=[{"name": "鱼油", "dose": "1粒",
                                     "timing": "早餐后", "note": ""}],
        reminder_script="今天鱼油吃了吗？回我一声～",
        starts_on=bj)
    # 48h 内来过消息 → 可发
    for uid in (UID_R, UID_C, UID_W):
        s.add(MessageLog(open_kfid="kf1", external_userid=uid, direction="in",
                         content="你好",
                         created_at=datetime.utcnow() - timedelta(hours=2)))
    s.add(AlertLog(external_userid=UID_R, open_kfid="kf1",
                   flag="PLAN_MISS", detail="未吃", status="open"))
    s.add(AlertLog(external_userid=UID_C, open_kfid="kf1",
                   flag="CRITICAL_HYPOGLYCEMIA", detail="3.2", status="open"))
    # 已确认周报
    s.add(WeeklyReportDraft(
        client_id=cw.id, period="2026-09-21", status="approved",
        summary="本周共打卡 3 次。\n以上为记录汇总。", content={"checkins": 3}))
    s.commit()
    s.close()
    app = FastAPI()
    app.include_router(create_workbench_router(TOKEN, kf=_Kf()))
    yield TestClient(app)


def test_flag_helpers():
    assert _is_routine_flag("PLAN_MISS")
    assert _is_routine_flag("MISSING_CHECKIN")
    assert not _is_routine_flag("CRITICAL_HYPOGLYCEMIA")
    assert _is_redline_or_critical("REDLINE_DRUG_ADVICE")
    assert _is_redline_or_critical("CRITICAL_HYPERGLYCEMIA")
    assert not _is_redline_or_critical("PLAN_MISS")


def test_dashboard_daily_screen(env):
    resp = env.get(f"/workbench/dashboard?t={TOKEN}")
    assert resp.status_code == 200
    # 10 月改版：「每日一屏」更名为「今日任务」，已确认周/月报并入「材料待发」
    assert "今日任务" in resp.text
    assert "例行催办" in resp.text
    assert "例外 / 红线" in resp.text
    assert "不可批量" in resp.text
    assert "今天鱼油吃了吗" in resp.text
    assert "须本人处理" in resp.text
    assert "材料待发" in resp.text and "周报 1" in resp.text


def test_batch_nudge_sends_routine_only(env):
    s = db.get_session()
    routine = s.scalar(select(AlertLog).where(AlertLog.flag == "PLAN_MISS"))
    crit = s.scalar(select(AlertLog).where(
        AlertLog.flag == "CRITICAL_HYPOGLYCEMIA"))
    rid, cid = routine.id, crit.id
    s.close()
    # 试图把红线也勾上：服务端应拒绝非例行
    resp = env.post(
        f"/workbench/dashboard/batch-nudge?t={TOKEN}",
        data={"aid": [str(rid), str(cid)]},
        follow_redirects=False)
    assert resp.status_code == 303
    s = db.get_session()
    assert s.get(AlertLog, rid).status == "acked"
    assert s.get(AlertLog, cid).status == "open"  # 红线未动
    outs = list(s.scalars(select(MessageLog).where(
        MessageLog.external_userid == UID_R, MessageLog.direction == "out")))
    s.close()
    assert len(outs) == 1
    assert outs[0].gate_action == "plan_checkin"
    assert "鱼油" in outs[0].content
    assert "已吃 / 未吃" in outs[0].content


def test_batch_weekly_send(env):
    s = db.get_session()
    d = WeeklyReportRepository(s).list_approved()[0]
    did = d.id
    s.close()
    resp = env.post(
        f"/workbench/dashboard/batch-weekly?t={TOKEN}",
        data={"rid": str(did)}, follow_redirects=False)
    assert resp.status_code == 303
    s = db.get_session()
    assert s.get(WeeklyReportDraft, did).status == "sent"
    outs = list(s.scalars(select(MessageLog).where(
        MessageLog.external_userid == UID_W, MessageLog.direction == "out",
        MessageLog.gate_action == "weekly_send")))
    s.close()
    assert len(outs) == 1
    assert "打卡" in outs[0].content


def test_batch_monthly_send(env):
    from persistence.models import MonthlyReportDraft
    from persistence.repositories import MonthlyReportRepository
    s = db.get_session()
    cw = ClientRepository(s).get_or_create(UID_W, "kf1")
    s.add(MonthlyReportDraft(
        client_id=cw.id, period="2026-08", status="approved",
        content={"summary_text": "八月共打卡 12 天，血糖均值 6.1。"}))
    s.commit()
    did = MonthlyReportRepository(s).list_approved()[0].id
    s.close()
    resp = env.post(
        f"/workbench/dashboard/batch-monthly?t={TOKEN}",
        data={"rid": str(did)}, follow_redirects=False)
    assert resp.status_code == 303
    s = db.get_session()
    assert s.get(MonthlyReportDraft, did).status == "sent"
    outs = list(s.scalars(select(MessageLog).where(
        MessageLog.gate_action == "monthly_send")))
    s.close()
    assert len(outs) == 1
    assert "八月" in outs[0].content


def test_dashboard_shows_monthly_ready(env):
    from persistence.models import MonthlyReportDraft
    s = db.get_session()
    cw = ClientRepository(s).get_or_create(UID_W, "kf1")
    s.add(MonthlyReportDraft(
        client_id=cw.id, period="2026-08", status="approved",
        content={"summary_text": "八月小结"}))
    s.commit()
    s.close()
    resp = env.get(f"/workbench/dashboard?t={TOKEN}")
    # 月报正文与发送按钮已移到月报页；今日任务只给计数与入口
    assert "材料待发" in resp.text and "月报 1" in resp.text
    assert "/workbench/reports" in resp.text
