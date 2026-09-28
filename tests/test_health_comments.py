"""S17 AI 初步健康评估：生成 → 随草稿存库 → H5 只读展示 + 失败降级"""
import asyncio
import tempfile
from pathlib import Path

import pytest
from sqlalchemy import select

from ai_platform.understand.report_ocr import ReportExtraction, ReportMetric
from ai_platform.understand.understander import Understander
from gateway.pipeline import CursorStore, KfPipeline
from h5.sign import sign_uid
from persistence import db
from persistence.models import ClientProfile
from persistence.repositories import ClientRepository, DraftRepository
from shared.constants import service_messages as sm

USER = "u_comments"
KF = "kf1"


def _workdir():
    return tempfile.mkdtemp(prefix="t_comments_", dir="/tmp")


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
            metrics=[ReportMetric(type="blood_glucose", name="空腹血糖",
                                  value=6.8, unit="mmol/L",
                                  category="biochem", ref_range="3.9-6.1", flag="H")],
            summary="空腹血糖偏高")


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
    return pipe, kf, monkeypatch


def _send_image(pipe):
    msg = {"msgtype": "image", "origin": 3, "external_userid": USER,
           "msgid": "img1", "image": {"media_id": "mid1"}}
    asyncio.run(pipe._process_msg(KF, msg))


COMMENTS = "【初步评估】空腹血糖略高于参考上限，需关注糖代谢。\n【饮食建议】减少精制糖摄入；主食粗细搭配。\n【运动与生活方式】每周150分钟中等强度运动。"


def test_async_fill_comments_into_draft(env):
    pipe, kf, monkeypatch = env
    from ai_platform.understand import health_comments
    monkeypatch.setattr(health_comments.HealthCommenter, "generate",
                        lambda self, ext: COMMENTS)
    # 捕获后台任务不立即执行，验证回执先行
    pending = []
    import gateway.pipeline as gw
    monkeypatch.setattr(gw.asyncio, "create_task", lambda c: pending.append(c))
    _send_image(pipe)
    s = db.get_session()
    try:
        draft = DraftRepository(s).get_draft(USER)
        assert draft is not None
        assert draft.payload["comments"] == ""   # 回执已发，评估未写入
    finally:
        s.close()
    assert len(pending) == 1                      # 评估任务已排队后台
    # 后台任务补写评估
    asyncio.run(pending[0])
    s = db.get_session()
    try:
        draft = DraftRepository(s).get_draft(USER)
        assert draft.payload["comments"] == COMMENTS
    finally:
        s.close()


def test_h5_fallback_generates_comments_when_missing(env):
    from fastapi.testclient import TestClient
    from fastapi import FastAPI
    from h5.routes import router as h5_router

    pipe, kf, monkeypatch = env
    from ai_platform.understand import health_comments
    monkeypatch.setattr(health_comments.HealthCommenter, "generate",
                        lambda self, ext: COMMENTS)
    _send_image(pipe)

    app = FastAPI()
    app.include_router(h5_router)
    r = TestClient(app).get(f"/h5/profile?u={USER}&sig={sign_uid(USER)}")
    assert r.status_code == 200
    assert "AI 初步评估与建议" in r.text
    assert "空腹血糖略高于参考上限" in r.text
    assert "须顾问复核" in r.text
    assert 'name="comments"' in r.text


def test_comments_failure_degrades_gracefully(env):
    pipe, kf, monkeypatch = env
    from ai_platform.understand import health_comments
    monkeypatch.setattr(health_comments.HealthCommenter, "generate",
                        lambda self, ext: None)
    _send_image(pipe)
    s = db.get_session()
    try:
        draft = DraftRepository(s).get_draft(USER)
        assert draft is not None                # 草稿主流程不受影响
        assert draft.payload["comments"] == ""
    finally:
        s.close()

    from fastapi.testclient import TestClient
    from fastapi import FastAPI
    from h5.routes import router as h5_router
    app = FastAPI()
    app.include_router(h5_router)
    r = TestClient(app).get(f"/h5/profile?u={USER}&sig={sign_uid(USER)}")
    assert r.status_code == 200
    assert "AI 初步评估与建议" not in r.text    # 无评估则整块不展示


def test_metrics_brief_format():
    from ai_platform.understand.health_comments import _metrics_brief
    ext = ReportExtraction(
        doc_kind="lab_report",
        metrics=[ReportMetric(type="blood_glucose", name="空腹血糖", value=6.8,
                              unit="mmol/L", ref_range="3.9-6.1", flag="H"),
                 ReportMetric(type="other", name="白细胞数", value=5.02,
                              unit="10^9/L", ref_range="4-10", flag="N")])
    brief = _metrics_brief(ext)
    assert "空腹血糖 6.8mmol/L（参考 3.9-6.1） ↑偏高" in brief
    assert "白细胞数 5.02" in brief and "↑" not in brief.split("\n")[1]


def test_generate_unavailable_or_no_metrics():
    from ai_platform.understand.health_comments import HealthCommenter
    c = HealthCommenter(api_key="")
    assert not c.available
    ext = ReportExtraction(doc_kind="lab_report",
                           metrics=[ReportMetric(name="x", value=1.0)])
    assert c.generate(ext) is None
    c2 = HealthCommenter(api_key="k")
    assert c2.generate(ReportExtraction(doc_kind="lab_report")) is None  # 无指标
