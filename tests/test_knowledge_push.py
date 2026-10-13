"""小知识推送开关 + 方案知识匹配（不自动直发；催办与开关无关）"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone as tz

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from ai_platform.scheduler.engine import run_daily_checks, run_knowledge_push
from persistence import db, models
from persistence.models import KnowledgePushLog, MessageLog
from persistence.repositories import (
    ClientRepository, KnowledgeRepository, PlanRepository)
from workbench.routes import create_workbench_router

TOKEN = "kb-push-token"
UID = "wmKbPushUser0001"


def _bj_today():
    return datetime.now(tz(timedelta(hours=8))).date()


@pytest.fixture()
def session():
    engine = create_engine("sqlite:///:memory:")
    models.Base.metadata.create_all(engine)
    s = sessionmaker(bind=engine)()
    yield s
    s.close()


@pytest.fixture()
def wb(monkeypatch):
    workdir = __import__("tempfile").mkdtemp(prefix="t_kbp_", dir="/tmp")
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{workdir}/t.db")
    db.reset_for_tests()
    db.init_db()
    s = db.get_session()
    ClientRepository(s).get_or_create(UID, "kf1")
    s.close()
    app = FastAPI()
    app.include_router(create_workbench_router(TOKEN))
    return TestClient(app)


class TestPlanTrackIndependentOfKbSwitch:
    def test_kb_off_still_plan_miss(self, session):
        """关掉小知识开关，方案打卡催办仍要追踪"""
        c = ClientRepository(session).get_or_create(UID, "kf1")
        ClientRepository(session).set_accept_outreach(c.id, False)
        PlanRepository(session).upsert_active(
            c.id, title="方案",
            items=[{"name": "鱼油", "dose": "1", "timing": "早", "note": ""}],
            reminder_script="吃了吗", starts_on=_bj_today())
        out = run_daily_checks(session)
        assert out["plan_miss"] == 1
        assert out["raised"] == 1


class TestKnowledgePush:
    def _seed(self, session, *, accept=True, with_inbound=True):
        c = ClientRepository(session).get_or_create(UID, "kf1")
        ClientRepository(session).set_accept_outreach(c.id, accept)
        PlanRepository(session).upsert_active(
            c.id, title="降脂",
            items=[{"name": "鱼油", "dose": "2", "timing": "晚", "note": ""}],
            reminder_script="吃了吗", starts_on=_bj_today())
        KnowledgeRepository(session).add(
            "鱼油小贴士", "深海鱼油有助于血脂健康管理，随餐服用吸收更好。",
            category="general", tags="鱼油")
        if with_inbound:
            session.add(MessageLog(
                open_kfid="kf1", external_userid=UID, direction="in",
                content="你好", created_at=datetime.utcnow()))
            session.commit()
        return c

    def test_push_sends_and_dedupes(self, session):
        self._seed(session)
        sent_msgs = []

        def send_fn(touser, okfid, content):
            sent_msgs.append(content)

        out = run_knowledge_push(session, send_fn=send_fn)
        assert out["sent"] == 1
        assert "鱼油小知识" in sent_msgs[0]
        logs = list(session.scalars(select(KnowledgePushLog)))
        assert len(logs) == 1
        out2 = run_knowledge_push(session, send_fn=send_fn)
        assert out2["sent"] == 0
        assert len(sent_msgs) == 1

    def test_off_skips_push(self, session):
        self._seed(session, accept=False)
        out = run_knowledge_push(session, send_fn=lambda *a: None)
        assert out["sent"] == 0
        assert out["skipped_off"] == 1

    def test_window_blocks(self, session):
        self._seed(session, with_inbound=False)
        out = run_knowledge_push(session, send_fn=lambda *a: None)
        assert out["sent"] == 0
        assert out["skipped_window"] == 1


def test_workbench_kb_switch_rename(wb):
    page = wb.get(f"/workbench/client?t={TOKEN}&u={UID}")
    assert "小知识" in page.text and "保存开关" in page.text
    assert "不影响方案催办" in page.text
    r = wb.post(
        f"/workbench/client/outreach?t={TOKEN}",
        data={"u": UID, "accept": "0"},
        follow_redirects=False)
    assert r.status_code == 303
    s = db.get_session()
    try:
        c = ClientRepository(s).get_or_create(UID, "kf1")
        assert ClientRepository.accepts_outreach(c) is False
    finally:
        s.close()
    page2 = wb.get(f"/workbench/client?t={TOKEN}&u={UID}")
    assert "小知识" in page2.text and "保存开关" in page2.text


def test_scheduler_has_no_auto_knowledge_job():
    from ai_platform.scheduler.engine import Scheduler
    src = __import__("inspect").getsource(Scheduler.start)
    assert "knowledge_push" not in src
