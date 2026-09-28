"""S17 体检报告 AI 建议：客户保存后 pending，顾问确认才算正式落档"""
from __future__ import annotations

import asyncio
import tempfile
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import select

from ai_platform.understand.report_ocr import ReportExtraction, ReportMetric
from ai_platform.understand.understander import Understander
from gateway.pipeline import CursorStore, KfPipeline
from h5.routes import router as h5_router
from h5.sign import sign_uid
from persistence import db
from persistence.models import HealthRecord
from persistence.repositories import ClientRepository, DraftRepository, RecordRepository
from shared.constants import service_messages as sm
from workbench.routes import create_workbench_router

USER = "u_review"
KF = "kf1"
TOKEN = "review-token"
COMMENTS = "【初步评估】空腹血糖略高。\n【饮食建议】少糖。\n【运动与生活方式】每周运动。"


def _workdir():
    return tempfile.mkdtemp(prefix="t_review_", dir="/tmp")


class FakeKf:
    def __init__(self):
        self.sent = []

    def trans_service_state(self, *a, **k):
        pass

    def send_text(self, u, k, c):
        self.sent.append(c)

    def get_media(self, media_id):
        return b"fake-image-bytes"


class StubLabExtractor:
    def extract(self, image_bytes):
        return ReportExtraction(
            doc_kind="lab_report", age=46, gender="男",
            tags=["高血压"], meds=["缬沙坦"],
            metrics=[ReportMetric(type="blood_glucose", name="空腹血糖",
                                  value=6.8, unit="mmol/L",
                                  category="biochem", ref_range="3.9-6.1", flag="H")],
            summary="空腹血糖偏高",
            comments=COMMENTS)


@pytest.fixture()
def env(monkeypatch):
    workdir = _workdir()
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{workdir}/t.db")
    db.reset_for_tests()
    db.init_db()
    kf = FakeKf()
    understander = Understander(api_key="x")
    understander.api_key = ""
    pipe = KfPipeline(kf=kf, understander=understander,
                      report_extractor=StubLabExtractor(),
                      cursor_store=CursorStore(Path(workdir) / "c.json"))
    s = db.get_session()
    ClientRepository(s).set_consent(USER, KF, sm.CONSENT_VERSION)
    s.close()
    return pipe, kf


def _send_and_confirm_h5(pipe, monkeypatch, comments=COMMENTS):
    from ai_platform.understand import health_comments
    monkeypatch.setattr(health_comments.HealthCommenter, "generate",
                        lambda self, ext: comments)
    msg = {"msgtype": "image", "origin": 3, "external_userid": USER,
           "msgid": "img1", "image": {"media_id": "mid1"}}
    asyncio.run(pipe._process_msg(KF, msg))
    # 确保草稿带 comments（异步任务可能未跑，直接写入）
    s = db.get_session()
    draft = DraftRepository(s).get_draft(USER)
    payload = dict(draft.payload or {})
    payload["comments"] = comments
    DraftRepository(s).save_draft(USER, KF, payload)
    s.close()

    app = FastAPI()
    app.include_router(h5_router)
    client = TestClient(app)
    sig = sign_uid(USER)
    r = client.get(f"/h5/profile?u={USER}&sig={sig}")
    assert r.status_code == 200
    assert "须顾问复核" in r.text
    assert 'name="comments"' in r.text
    r = client.post(
        f"/h5/profile?u={USER}&sig={sig}",
        data={"age": "46", "gender": "男", "tags": ["高血压"], "meds": "缬沙坦",
              "comments": comments,
              "m0_on": "1", "m0_value": "6.8", "m0_type": "blood_glucose",
              "m0_unit": "mmol/L", "m0_name": "空腹血糖"})
    assert r.status_code == 200
    assert "顾问复核" in r.text
    return r


def test_h5_save_leaves_ai_comment_pending(env, monkeypatch):
    pipe, _ = env
    _send_and_confirm_h5(pipe, monkeypatch)
    s = db.get_session()
    try:
        rec = s.scalar(select(HealthRecord).where(
            HealthRecord.raw_text.startswith("[体检报告]")))
        assert rec is not None
        assert rec.ai_comment == COMMENTS
        assert rec.ai_comment_status == "pending"
        assert RecordRepository(s).count_pending_ai_comments() == 1
    finally:
        s.close()


def test_advisor_confirm_and_reject(env, monkeypatch):
    pipe, _ = env
    _send_and_confirm_h5(pipe, monkeypatch)

    app = FastAPI()
    app.include_router(create_workbench_router(TOKEN))
    client = TestClient(app)

    r = client.get(f"/workbench/report-reviews?t={TOKEN}")
    assert r.status_code == 200
    assert "待复核" in r.text
    assert "空腹血糖略高" in r.text

    s = db.get_session()
    rid = s.scalar(select(HealthRecord.id).where(
        HealthRecord.raw_text.startswith("[体检报告]")))
    s.close()

    edited = COMMENTS + "\n（顾问已改）"
    r = client.post(f"/workbench/report-reviews/confirm?t={TOKEN}",
                    data={"rid": str(rid), "comment": edited})
    assert r.status_code == 200
    s = db.get_session()
    try:
        rec = s.get(HealthRecord, rid)
        assert rec.ai_comment_status == "confirmed"
        assert "顾问已改" in rec.ai_comment
        assert RecordRepository(s).count_pending_ai_comments() == 0
    finally:
        s.close()

    # 360 展示已确认
    r = client.get(f"/workbench/client?t={TOKEN}&u={USER}")
    assert "顾问已确认" in r.text
    assert "顾问已改" in r.text


def test_advisor_reject(env, monkeypatch):
    pipe, _ = env
    _send_and_confirm_h5(pipe, monkeypatch)
    s = db.get_session()
    rid = s.scalar(select(HealthRecord.id).where(
        HealthRecord.raw_text.startswith("[体检报告]")))
    s.close()

    app = FastAPI()
    app.include_router(create_workbench_router(TOKEN))
    client = TestClient(app)
    r = client.post(f"/workbench/report-reviews/reject?t={TOKEN}",
                    data={"rid": str(rid)})
    assert r.status_code == 200
    s = db.get_session()
    try:
        rec = s.get(HealthRecord, rid)
        assert rec.ai_comment_status == "rejected"
        assert RecordRepository(s).count_pending_ai_comments() == 0
    finally:
        s.close()
    r = client.get(f"/workbench/client?t={TOKEN}&u={USER}")
    assert "已不采纳" in r.text
