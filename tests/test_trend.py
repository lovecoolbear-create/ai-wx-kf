"""S10 趋势可视化：意图路由（趋势 H5 vs S14 文字）+ H5 曲线渲染"""
from __future__ import annotations

import asyncio
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import select

from gateway.debounce.debouncer import Debouncer
from gateway.pipeline import CursorStore, KfPipeline
from h5.routes import router as h5_router
from h5.sign import sign_uid
from persistence import db
from persistence.models import ClientProfile, HealthRecord
from persistence.repositories import ClientRepository, RecordRepository
from shared.constants import service_messages as sm
from shared.schemas.understanding import ExtractedData, Metric

KF = "kf_trend"
USER = "u_trend"
UTC = timezone.utc


class FakeKf:
    def __init__(self):
        self.sent: list[str] = []

    def trans_service_state(self, *a, **k):
        pass

    def send_text(self, external_userid, open_kfid, content):
        self.sent.append(content)

    def get_media(self, media_id):
        raise NotImplementedError


class ChatUnderstander:
    def understand(self, message_batch, client_context, session_summary=""):
        from ai_platform.understand.understander import UnderstandResult
        from shared.schemas.understanding import UnderstandingOutput
        return UnderstandResult(
            output=UnderstandingOutput(
                intent="qa", qa_subtype="lifestyle",
                extracted_data=ExtractedData(),
                draft_reply="理解层先看过。",
            ),
            parse_error=False, model="stub", raw="")


@pytest.fixture()
def env(monkeypatch):
    workdir = tempfile.mkdtemp(prefix="ai_kf_trend_", dir="/tmp")
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{workdir}/t.db")
    db.reset_for_tests()
    db.init_db()
    kf = FakeKf()
    u = ChatUnderstander()
    pipe = KfPipeline(kf=kf, understander=u,
                      cursor_store=CursorStore(Path(workdir) / "c.json"))
    s = db.get_session()
    ClientRepository(s).set_consent(USER, KF, sm.CONSENT_VERSION)
    s.close()
    return pipe, kf, u


@pytest.fixture()
def app():
    a = FastAPI()
    a.include_router(h5_router)
    return TestClient(a)


def _seed(metrics: list[dict], days_ago: float = 0):
    s = db.get_session()
    p = s.scalar(select(ClientProfile).where(
        ClientProfile.external_userid == USER))
    rec = HealthRecord(
        client_id=p.id, raw_text="[seed]", confidence=1.0,
        msgid=f"seed{days_ago}", metrics=metrics,
        created_at=datetime.now(UTC) - timedelta(days=days_ago))
    s.add(rec)
    s.commit()
    s.close()


def _say(pipe, text, msgid):
    msg = {"msgtype": "text", "origin": 3, "external_userid": USER,
           "msgid": msgid, "text": {"content": text}}
    asyncio.run(pipe._process_msg(KF, msg))
    asyncio.run(pipe.debouncer.flush(Debouncer.make_key(KF, USER)))


# ---------- 意图路由（管道） ----------

def test_trend_link_when_has_data(env):
    pipe, kf, _ = env
    _seed([{"type": "blood_glucose", "value": 6.5, "unit": "mmol/L"}])
    _say(pipe, "看近7天血糖", "m1")
    links = [m for m in kf.sent if "h5/trend" in m]
    assert links, f"应返回趋势链接，实际发送: {kf.sent}"
    assert "趋势" in links[-1]


def test_trend_fallback_text_when_no_data(env):
    pipe, kf, _ = env
    _say(pipe, "看近7天血糖", "m1")
    assert any("还没有" in m for m in kf.sent)
    assert all("h5/trend" not in m for m in kf.sent)


def test_normal_query_stays_text(env):
    pipe, kf, _ = env
    _seed([{"type": "blood_glucose", "value": 6.5, "unit": "mmol/L"}])
    _say(pipe, "我上周血糖怎么样", "m1")
    assert any("平均" in m for m in kf.sent)
    assert all("h5/trend" not in m for m in kf.sent)


# ---------- H5 渲染 ----------

def test_h5_trend_renders_svg(env, app):
    _seed([{"type": "blood_glucose", "value": 6.0, "unit": "mmol/L"}], days_ago=3)
    _seed([{"type": "blood_glucose", "value": 7.0, "unit": "mmol/L"}], days_ago=1)
    since = (datetime.now(UTC) - timedelta(days=6)).isoformat()
    r = app.get(f"/h5/trend?u={USER}&sig={sign_uid(USER)}"
                f"&metric=blood_glucose&since={since}&label=近7天")
    assert r.status_code == 200
    assert "<svg" in r.text
    assert "血糖趋势" in r.text
    assert "打卡次数" in r.text
    assert "2" in r.text  # 次数=2


def test_h5_trend_bad_sig(env, app):
    r = app.get(f"/h5/trend?u={USER}&sig=deadbeef&metric=blood_glucose")
    assert r.status_code == 403


def test_h5_trend_no_data(env, app):
    sig = sign_uid(USER)
    r = app.get(f"/h5/trend?u={USER}&sig={sig}"
                f"&metric=blood_glucose&label=近7天")
    assert r.status_code == 200
    assert "还没有" in r.text


def test_h5_trend_blood_pressure_two_lines(env, app):
    _seed([{"type": "blood_pressure_sys", "value": 130, "unit": "mmHg"},
           {"type": "blood_pressure_dia", "value": 80, "unit": "mmHg"}], days_ago=2)
    _seed([{"type": "blood_pressure_sys", "value": 150, "unit": "mmHg"},
           {"type": "blood_pressure_dia", "value": 90, "unit": "mmHg"}], days_ago=1)
    since = (datetime.now(UTC) - timedelta(days=6)).isoformat()
    r = app.get(f"/h5/trend?u={USER}&sig={sign_uid(USER)}"
                f"&metric=blood_pressure&since={since}&label=近7天")
    assert r.status_code == 200
    assert "收缩压" in r.text and "舒张压" in r.text
    assert "mmHg" in r.text
