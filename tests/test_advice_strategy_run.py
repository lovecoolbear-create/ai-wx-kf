"""沟通策略批跑 + 工作台入口"""
from __future__ import annotations

import tempfile
from datetime import datetime, timedelta, timezone

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from ai_platform.scheduler.engine import run_advice_strategies
from ai_platform.shadow.advice_strategy_run import (
    create_followup_draft, decide_trigger,
)
from persistence import db, models
from persistence.models import AlertLog
from persistence.repositories import (
    AdviceDraftRepository, ClientRepository, ShadowRepository,
)
from workbench.routes import create_workbench_router

TOKEN = "advice-strat-token"
UID = "wmAdviceStrat001"


@pytest.fixture()
def session():
    engine = create_engine("sqlite:///:memory:")
    models.Base.metadata.create_all(engine)
    s = sessionmaker(bind=engine)()
    yield s
    s.close()


@pytest.fixture()
def env(monkeypatch):
    workdir = tempfile.mkdtemp(prefix="ai_kf_adv_", dir="/tmp")
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{workdir}/t.db")
    monkeypatch.setenv("WORKBENCH_TOKEN", TOKEN)
    db.reset_for_tests()
    db.init_db()
    s = db.get_session()
    client = ClientRepository(s).get_or_create(UID, "kf1")
    # 灌近窗影子数据
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    client.shadow_data = {
        "vitals": [{
            "type": "blood_pressure", "value": "138/86", "unit": "mmHg",
            "recorded_at": now.isoformat(timespec="seconds"),
        }],
        "meals": [{
            "text": "番茄炒蛋", "features": [],
            "recorded_at": (now - timedelta(hours=5)).isoformat(timespec="seconds"),
        }],
        "safety": [],
    }
    from sqlalchemy.orm.attributes import flag_modified
    flag_modified(client, "shadow_data")
    s.commit()
    cid = client.id
    s.close()

    app = FastAPI()
    assert callable(create_workbench_router)
    router = create_workbench_router(token=TOKEN)
    app.include_router(router)
    return TestClient(app), cid


def test_decide_trigger_new_data(session):
    c = ClientRepository(session).get_or_create("u_new", "kf")
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    c.shadow_data = {
        "vitals": [{"type": "weight", "value": "70", "unit": "kg",
                    "recorded_at": now.isoformat(timespec="seconds")}],
    }
    from sqlalchemy.orm.attributes import flag_modified
    flag_modified(c, "shadow_data")
    session.commit()
    shadow = ShadowRepository(session).get_shadow("u_new")
    assert decide_trigger(session, c, shadow) == "new_data"


def test_decide_trigger_missed_dose_priority(session):
    c = ClientRepository(session).get_or_create("u_miss", "kf")
    session.add(AlertLog(
        open_kfid="kf", external_userid="u_miss",
        flag="PLAN_MISS", detail="未吃", raw_text="巡检"))
    session.commit()
    shadow = {"vitals": [], "meals": [], "safety": []}
    assert decide_trigger(session, c, shadow) == "missed_dose"


def test_create_and_idempotent(session):
    c = ClientRepository(session).get_or_create("u_idem", "kf")
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    c.shadow_data = {
        "vitals": [{"type": "blood_sugar", "value": "6.2", "unit": "mmol/L",
                    "recorded_at": now.isoformat(timespec="seconds")}],
    }
    from sqlalchemy.orm.attributes import flag_modified
    flag_modified(c, "shadow_data")
    session.commit()

    out = create_followup_draft(session, c, trigger="new_data", force=False)
    assert out["ok"] is True
    assert out["auto_send"] is False
    d = AdviceDraftRepository(session).get(out["draft_id"])
    assert d.kind == "followup"
    assert "6.2" in d.draft_text

    out2 = create_followup_draft(session, c, trigger="new_data", force=False)
    assert out2["skipped"] is True
    assert out2["reason"] == "open_exists"


def test_batch_generates(session):
    c = ClientRepository(session).get_or_create("u_batch", "kf")
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    c.shadow_data = {
        "meals": [{"text": "燕麦", "recorded_at": now.isoformat(timespec="seconds")}],
    }
    from sqlalchemy.orm.attributes import flag_modified
    flag_modified(c, "shadow_data")
    session.commit()
    rep = run_advice_strategies(session)
    assert rep["generated"] >= 1
    pending = AdviceDraftRepository(session).list_pending(kind="followup")
    assert any(d.external_userid == "u_batch" for d in pending)


def test_report_ready_copy(session):
    c = ClientRepository(session).get_or_create("u_rep", "kf")
    out = create_followup_draft(
        session, c, trigger="report_ready", force=True)
    assert out["ok"] is True
    d = AdviceDraftRepository(session).get(out["draft_id"])
    assert "不会自动" in d.draft_text or "决定是否" in d.draft_text
    assert "营养师" in d.draft_text


def test_workbench_generate_and_later(env):
    client, cid = env
    r = client.get(f"/workbench/advice?t={TOKEN}")
    assert r.status_code == 200
    assert "生成沟通策略草稿" in r.text
    assert "默认不发送" in r.text

    r2 = client.post(
        f"/workbench/advice/generate?t={TOKEN}",
        data={"client_id": str(cid), "trigger": "new_data"},
        follow_redirects=False,
    )
    assert r2.status_code == 303
    assert "/advice/view" in r2.headers["location"]

    page = client.get(r2.headers["location"].replace("http://testserver", ""))
    assert page.status_code == 200
    assert "138/86" in page.text or "番茄炒蛋" in page.text
    assert "复制全文" in page.text

    # 从列表取 id 点稍后
    listing = client.get(f"/workbench/advice?t={TOKEN}")
    assert "沟通策略" in listing.text
    assert "稍后" in listing.text

    s = db.get_session()
    try:
        drafts = AdviceDraftRepository(s).list_pending(kind="followup")
        assert drafts
        did = drafts[0].id
    finally:
        s.close()

    r3 = client.post(
        f"/workbench/advice/later?t={TOKEN}",
        data={"rid": str(did)},
        follow_redirects=False,
    )
    assert r3.status_code == 303
    s = db.get_session()
    try:
        d = AdviceDraftRepository(s).get(did)
        assert d.status == "later"
    finally:
        s.close()
