"""成长曲线：周期解析、依从聚合、H5 页面、微信入口"""
from __future__ import annotations

import asyncio
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from ai_platform.understand.understander import Understander
from gateway.pipeline import CursorStore, KfPipeline
from h5.routes import router as h5_router
from h5.sign import growth_url, sign_uid
from persistence import db
from persistence.models import HealthRecord
from persistence.repositories import ClientRepository, PlanRepository, RecordRepository
from shared.constants import service_messages as sm
from shared.schemas.understanding import AdherenceStatus, ExtractedData
from shared.utils.growth import (
    adherence_summary, build_adherence_by_day, build_metric_series,
    primary_metrics, resolve_period)

USER = "u_growth"
KF = "kf1"


def _workdir():
    return tempfile.mkdtemp(prefix="t_growth_", dir="/tmp")


class FakeKf:
    def __init__(self):
        self.sent = []

    def trans_service_state(self, *a, **k):
        pass

    def send_text(self, u, k, c):
        self.sent.append(c)


@pytest.fixture()
def env(monkeypatch):
    workdir = _workdir()
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{workdir}/t.db")
    db.reset_for_tests()
    db.init_db()
    s = db.get_session()
    c = ClientRepository(s).set_consent(USER, KF, sm.CONSENT_VERSION)
    # 打卡：体重 + 血糖 + 依从
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    for i, (w, g, adh) in enumerate([
        (70.0, 6.5, "yes"), (69.5, 6.2, "yes"), (69.0, 6.8, "no"),
    ]):
        s.add(HealthRecord(
            client_id=c.id, raw_text=f"打卡{i}",
            metrics=[{"type": "weight", "value": w, "unit": "kg"},
                     {"type": "blood_glucose", "value": g, "unit": "mmol/L"}],
            diet=[], symptoms=[], adherence=adh, confidence=0.9,
            created_at=now - timedelta(days=2 - i)))
    PlanRepository(s).upsert_active(
        c.id, title="控糖营",
        items=[{"name": "鱼油", "dose": "1粒", "timing": "早", "note": ""}],
        reminder_script="吃了吗")
    s.commit()
    s.close()
    return workdir


class TestGrowthUtils:
    def test_resolve_period(self):
        start = datetime(2026, 9, 1, tzinfo=timezone.utc)
        since, label = resolve_period("plan", start)
        assert label == "方案执行期"
        assert since == start
        _, lab7 = resolve_period("7d", None)
        assert lab7 == "近 7 天"

    def test_series_and_adherence(self, env):
        s = db.get_session()
        try:
            c = ClientRepository(s).get_or_create(USER, KF)
            recs = RecordRepository(s).list_for_client(c.id)
            series = build_metric_series(recs)
            assert "weight" in series and len(series["weight"]) == 3
            assert primary_metrics(series)[0] == "weight"
            by_day = build_adherence_by_day(recs)
            assert len(by_day) >= 1
            summ = adherence_summary(by_day)
            assert summ["yes"] >= 1 and summ["rate"] is not None
        finally:
            s.close()


def test_h5_growth_page(env):
    app = FastAPI()
    app.include_router(h5_router)
    client = TestClient(app)
    r = client.get(f"/h5/growth?u={USER}&sig={sign_uid(USER)}&range=plan")
    assert r.status_code == 200
    assert "健康成长曲线" in r.text
    assert "体重" in r.text or "血糖" in r.text
    assert "补充方案依从" in r.text
    assert "方案期" in r.text


def test_growth_url_sign():
    url = growth_url(USER, "30d")
    assert "/h5/growth" in url and "range=30d" in url


def test_wechat_growth_keyword(env, monkeypatch):
    from ai_platform.understand.understander import UnderstandResult
    from shared.schemas.understanding import UnderstandingOutput

    class _Qa:
        def understand(self, *args, **kwargs):
            return UnderstandResult(
                output=UnderstandingOutput(
                    intent="qa", qa_subtype="lifestyle",
                    extracted_data=ExtractedData(),
                    draft_reply="理解层先看过。",
                    risk_flags=["NONE"],
                ),
                parse_error=False, model="stub", raw="")

    kf = FakeKf()
    pipe = KfPipeline(kf=kf, understander=_Qa(),
                      cursor_store=CursorStore(Path(env) / "c.json"))
    msg = {"msgtype": "text", "origin": 3, "external_userid": USER,
           "msgid": "g1", "text": {"content": "看看我的成长曲线"}}

    async def _go():
        await pipe._process_msg(KF, msg)
        await pipe.debouncer.flush_all()

    asyncio.run(_go())
    assert len(kf.sent) == 1
    assert "h5/growth" in kf.sent[0]
    assert "成长曲线" in kf.sent[0]
