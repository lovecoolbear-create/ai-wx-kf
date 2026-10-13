"""S17 AI 初步健康评估：上传链路异步写入；H5 只读展示，绝不现场调模型。"""
import asyncio
import tempfile
from pathlib import Path

import pytest

from ai_platform.understand.report_ocr import ReportExtraction, ReportMetric
from ai_platform.understand.understander import Understander
from gateway.pipeline import CursorStore, KfPipeline
from h5.sign import sign_uid
from persistence import db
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
        return f"fake-image-{media_id}".encode()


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
    monkeypatch.setenv("PROFILE_LINK_SECRET", "test-only-secret")
    import gateway.pipeline as gp
    monkeypatch.setattr(gp, "LAB_REPORT_COALESCE_SEC", 0)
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


COMMENTS = (
    "【初步评估】空腹血糖略高于参考上限，需关注糖代谢。\n"
    "【饮食建议】减少精制糖摄入；主食粗细搭配。\n"
    "【运动与生活方式】每周150分钟中等强度运动。"
)


def test_async_fill_comments_into_draft(env):
    pipe, kf, monkeypatch = env
    from ai_platform.understand import health_comments
    monkeypatch.setattr(health_comments.HealthCommenter, "generate",
                        lambda self, ext: COMMENTS)
    # 捕获后台任务不立即执行：先回「稍等」，评估未写入；再跑任务写回并可能发链接
    pending = []
    import gateway.pipeline as gw
    monkeypatch.setattr(gw.asyncio, "create_task", lambda c: pending.append(c) or c)
    _send_image(pipe)
    assert any("稍等" in m or "识别整理" in m for m in kf.sent), kf.sent
    s = db.get_session()
    try:
        draft = DraftRepository(s).get_draft(USER)
        assert draft is not None
        assert draft.payload.get("comments") in ("", None)
    finally:
        s.close()
    assert len(pending) >= 1
    # 只跑评估+settle 协程（create_task 被劫持后返回的是 coroutine）
    coro = pending[0]
    if asyncio.iscoroutine(coro):
        asyncio.run(coro)
    s = db.get_session()
    try:
        draft = DraftRepository(s).get_draft(USER)
        assert draft.payload["comments"] == COMMENTS
        assert draft.payload.get("comments_assessed") is True
    finally:
        s.close()


def test_h5_shows_pending_or_empty_without_calling_model(env):
    """H5 GET 不再现场调 HealthCommenter：缺评估时只展示生成中/暂无。"""
    from fastapi.testclient import TestClient
    from fastapi import FastAPI
    from h5.routes import router as h5_router
    from ai_platform.understand import health_comments

    pipe, kf, monkeypatch = env

    def boom(self, ext):
        raise AssertionError("H5 must not call HealthCommenter")

    monkeypatch.setattr(health_comments.HealthCommenter, "generate", boom)
    # 跳过后台评估，草稿无 comments
    async def _noop(*a, **k):
        return None
    monkeypatch.setattr(pipe, "_assess_and_settle_report_link", _noop)
    _send_image(pipe)

    app = FastAPI()
    app.include_router(h5_router)
    r = TestClient(app).get(f"/h5/profile?u={USER}&sig={sign_uid(USER)}")
    assert r.status_code == 200
    assert "AI 初步评估与建议" in r.text
    assert ("评估生成中" in r.text) or ("暂无评估" in r.text)
    assert "空腹血糖略高于参考上限" not in r.text
    assert 'name="comments"' not in r.text


def test_h5_shows_existing_comments_readonly_area(env):
    from fastapi.testclient import TestClient
    from fastapi import FastAPI
    from h5.routes import router as h5_router

    pipe, kf, monkeypatch = env
    async def _noop(*a, **k):
        return None
    monkeypatch.setattr(pipe, "_assess_and_settle_report_link", _noop)
    _send_image(pipe)
    s = db.get_session()
    try:
        d = DraftRepository(s).get_draft(USER)
        p = dict(d.payload or {})
        p["comments"] = COMMENTS
        p["comments_assessed"] = True
        DraftRepository(s).save_draft(USER, KF, p)
    finally:
        s.close()

    app = FastAPI()
    app.include_router(h5_router)
    r = TestClient(app).get(f"/h5/profile?u={USER}&sig={sign_uid(USER)}")
    assert r.status_code == 200
    assert "空腹血糖略高于参考上限" in r.text
    assert "须顾问复核" in r.text
    assert 'name="comments"' in r.text


def test_comments_failure_degrades_gracefully(env):
    pipe, kf, monkeypatch = env
    from ai_platform.understand import health_comments
    monkeypatch.setattr(health_comments.HealthCommenter, "generate",
                        lambda self, ext: None)

    async def _drain():
        for _ in range(40):
            pending = [t for t in asyncio.all_tasks()
                       if t is not asyncio.current_task() and not t.done()]
            if not pending:
                break
            await asyncio.wait(pending, timeout=0.2)

    async def _run():
        msg = {"msgtype": "image", "origin": 3, "external_userid": USER,
               "msgid": "img1", "image": {"media_id": "mid1"}}
        await pipe._process_msg(KF, msg)
        await _drain()

    asyncio.run(_run())
    s = db.get_session()
    try:
        draft = DraftRepository(s).get_draft(USER)
        assert draft is not None
        assert draft.payload.get("comments") in ("", None)
        assert draft.payload.get("comments_assessed") is True
    finally:
        s.close()

    from fastapi.testclient import TestClient
    from fastapi import FastAPI
    from h5.routes import router as h5_router
    app = FastAPI()
    app.include_router(h5_router)
    r = TestClient(app).get(f"/h5/profile?u={USER}&sig={sign_uid(USER)}")
    assert r.status_code == 200
    assert "暂无评估" in r.text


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
    assert c2.generate(ReportExtraction(doc_kind="lab_report")) is None
