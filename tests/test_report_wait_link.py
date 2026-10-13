"""P0：体检报告先稍等、评估后再发链接；H5 不调 HealthCommenter；去重与单飞。"""
from __future__ import annotations

import asyncio
import hashlib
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

USER = "u_wait_link"
KF = "kf1"


class FakeKf:
    def __init__(self):
        self.sent = []
        self.media_calls = 0

    def trans_service_state(self, *a, **k):
        pass

    def send_text(self, u, k, c):
        self.sent.append(c)

    def get_media(self, media_id):
        self.media_calls += 1
        # 不同 media_id 给不同字节，便于测 sha1；同 id 同字节
        return f"img-{media_id}".encode()


class StubLab:
    def __init__(self, pages=None):
        self.calls = 0
        self._pages = list(pages or [
            ReportExtraction(
                doc_kind="lab_report", age=46, gender="男",
                metrics=[ReportMetric(
                    type="blood_glucose", name="空腹血糖", value=6.8,
                    unit="mmol/L", category="biochem", flag="H")],
                summary="空腹血糖偏高"),
        ])

    def extract(self, image_bytes):
        self.calls += 1
        if not self._pages:
            return ReportExtraction(doc_kind="lab_report", summary="empty",
                                    metrics=[])
        return self._pages.pop(0)


async def _drain():
    for _ in range(50):
        pending = [t for t in asyncio.all_tasks()
                   if t is not asyncio.current_task() and not t.done()]
        if not pending:
            break
        await asyncio.wait(pending, timeout=0.2)


@pytest.fixture()
def env(monkeypatch):
    workdir = tempfile.mkdtemp(prefix="t_wait_", dir="/tmp")
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{workdir}/t.db")
    monkeypatch.setenv("PROFILE_LINK_SECRET", "test-only-secret")
    monkeypatch.delenv("DASHSCOPE_API_KEY", raising=False)
    import gateway.pipeline as gp
    monkeypatch.setattr(gp, "LAB_REPORT_COALESCE_SEC", 0)
    db.reset_for_tests()
    db.init_db()
    kf = FakeKf()
    extractor = StubLab()
    pipe = KfPipeline(
        kf=kf, understander=Understander(api_key=""),
        report_extractor=extractor,
        cursor_store=CursorStore(Path(workdir) / "c.json"))
    s = db.get_session()
    ClientRepository(s).set_consent(USER, KF, sm.CONSENT_VERSION)
    s.close()
    return pipe, kf, extractor, monkeypatch


def _send(pipe, msgid="i1", media_id="m1"):
    msg = {"msgtype": "image", "origin": 3, "external_userid": USER,
           "msgid": msgid, "image": {"media_id": media_id}}

    async def _run():
        await pipe._process_msg(KF, msg)
        await _drain()

    asyncio.run(_run())


def test_wait_then_link_never_link_before_assess(env, monkeypatch):
    pipe, kf, extractor, mp = env
    order = []

    real_fill = pipe._fill_report_comments

    async def tracked_fill(*a, **k):
        order.append("assess")
        await real_fill(*a, **k)
        order.append("assess_done")

    real_send = pipe._send

    def tracked_send(ok, uid, content):
        if "稍等" in content or "识别整理" in content:
            order.append("wait")
        if "/h5/profile" in content:
            order.append("link")
        real_send(ok, uid, content)

    mp.setattr(pipe, "_fill_report_comments", tracked_fill)
    mp.setattr(pipe, "_send", tracked_send)

    _send(pipe)
    assert "wait" in order and "link" in order
    assert order.index("wait") < order.index("assess")
    assert order.index("assess_done") < order.index("link")
    assert order.count("link") == 1
    assert order.count("wait") == 1


def test_h5_get_never_calls_health_commenter(env, monkeypatch):
    pipe, kf, extractor, mp = env
    _send(pipe)

    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from h5.routes import router as h5_router
    import ai_platform.understand.health_comments as hc

    def boom(self, extraction):
        raise AssertionError("H5 GET must not call HealthCommenter")

    monkeypatch.setattr(hc.HealthCommenter, "generate", boom)

    app = FastAPI()
    app.include_router(h5_router)
    client = TestClient(app)
    r = client.get(f"/h5/profile?u={USER}&sig={sign_uid(USER)}")
    assert r.status_code == 200
    # 空 API → comments_assessed 且无文案 → 暂无；或仍生成中
    assert ("评估生成中" in r.text) or ("暂无评估" in r.text) or ("初步评估" in r.text)


def test_image_dedup_skips_second_ocr(env):
    pipe, kf, extractor, _ = env
    _send(pipe, msgid="a", media_id="same")
    calls_after_first = extractor.calls
    assert calls_after_first >= 1
    _send(pipe, msgid="b", media_id="same")
    assert extractor.calls == calls_after_first  # 同 media_id 不重跑 OCR


def test_same_bytes_different_media_dedup_by_sha1(env):
    pipe, kf, extractor, _ = env
    # FakeKf 按 media_id 生成不同字节；这里强制相同字节缓存
    raw = b"identical-report-bytes"
    pipe.kf.get_media = lambda mid: raw
    _send(pipe, msgid="a", media_id="mA")
    n = extractor.calls
    _send(pipe, msgid="b", media_id="mB")
    assert extractor.calls == n


def test_coalesce_one_wait_one_link(env, monkeypatch):
    pipe, kf, extractor, mp = env
    import gateway.pipeline as gp
    monkeypatch.setattr(gp, "LAB_REPORT_COALESCE_SEC", 0.3)
    pages = [
        ReportExtraction(
            doc_kind="lab_report", age=46, gender="男",
            metrics=[ReportMetric(
                type="blood_glucose", name="空腹血糖", value=6.8,
                unit="mmol/L", category="biochem", flag="H")],
            summary="页1"),
        ReportExtraction(
            doc_kind="lab_report", age=46, gender="男",
            metrics=[ReportMetric(
                type="uric_acid", name="尿酸", value=480,
                unit="μmol/L", category="biochem", flag="H")],
            summary="页2"),
    ]
    pipe.report_extractor = StubLab(pages)

    async def _noop_fill(*a, **k):
        # 标记 assessed，模拟一次尝试后暂无
        s = db.get_session()
        try:
            d = DraftRepository(s).get_draft(USER)
            if d:
                p = dict(d.payload or {})
                p["comments_assessed"] = True
                DraftRepository(s).save_draft(USER, KF, p)
        finally:
            s.close()

    mp.setattr(pipe, "_fill_report_comments", _noop_fill)

    async def _run():
        for i in range(2):
            msg = {"msgtype": "image", "origin": 3, "external_userid": USER,
                   "msgid": f"p{i}", "image": {"media_id": f"mx{i}"}}
            await pipe._process_msg(KF, msg)
        # 等窗口安静后再收割 settle 任务
        await asyncio.sleep(0.35)
        await _drain()

    asyncio.run(_run())
    waits = [m for m in kf.sent if "稍等" in m or "识别整理" in m]
    links = [m for m in kf.sent if "/h5/profile" in m]
    assert len(waits) == 1, kf.sent
    assert len(links) == 1, kf.sent
    s = db.get_session()
    try:
        draft = DraftRepository(s).get_draft(USER)
        names = {m["name"] for m in (draft.payload or {}).get("metrics") or []}
        assert "空腹血糖" in names and "尿酸" in names
    finally:
        s.close()


def test_skip_assess_when_fp_unchanged_and_comments_set(env, monkeypatch):
    pipe, kf, extractor, mp = env
    calls = {"n": 0}
    real = KfPipeline._fill_report_comments

    async def counting(self, *a, **k):
        calls["n"] += 1
        return await real(self, *a, **k)

    mp.setattr(KfPipeline, "_fill_report_comments", counting)

    # 同一指标再发一次（合并后 fp 不变）
    page = ReportExtraction(
        doc_kind="lab_report", age=46, gender="男",
        metrics=[ReportMetric(
            type="blood_glucose", name="空腹血糖", value=6.8,
            unit="mmol/L", category="biochem", flag="H")],
        summary="同指标")
    pipe.report_extractor = StubLab([page, page.model_copy()])

    # 第一次评估写死文案
    from ai_platform.understand import health_comments as hc
    mp.setattr(hc.HealthCommenter, "generate",
               lambda self, ext: "【初步评估】空腹血糖偏高。")

    async def _run():
        for i in range(2):
            msg = {"msgtype": "image", "origin": 3, "external_userid": USER,
                   "msgid": f"s{i}", "image": {"media_id": f"s{i}"}}
            await pipe._process_msg(KF, msg)
        await _drain()

    asyncio.run(_run())
    # 第二页 fp 未变且已有 comments → 不应再进 fill（或进了也被 should_skip）
    assert calls["n"] <= 1, calls


def test_extract_uses_to_thread_not_blocking_api(env, monkeypatch):
    """回归：extract 必须走 to_thread（用包装计数验证调用路径）。"""
    pipe, kf, extractor, mp = env
    seen = {"to_thread": 0}
    real_to_thread = asyncio.to_thread

    async def wrap_to_thread(fn, *a, **k):
        seen["to_thread"] += 1
        return await real_to_thread(fn, *a, **k)

    mp.setattr(asyncio, "to_thread", wrap_to_thread)
    _send(pipe)
    assert seen["to_thread"] >= 1  # get_media 和/或 extract
