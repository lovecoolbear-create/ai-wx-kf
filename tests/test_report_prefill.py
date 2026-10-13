"""S17 体检报告智能预填：提取 → 草稿 → H5 预填 → 确认落档 + 指标落打卡"""
import asyncio
import os
import tempfile
from pathlib import Path

import pytest
from sqlalchemy import select

from ai_platform.understand.report_ocr import ReportExtraction, ReportMetric
from ai_platform.understand.understander import Understander
from gateway.pipeline import CursorStore, KfPipeline
from h5.sign import sign_uid
from persistence import db
from persistence.models import ClientProfile, HealthRecord, ProfileDraft
from persistence.repositories import ClientRepository, DraftRepository
from shared.constants import service_messages as sm

USER = "u_report"
KF = "kf1"


def _workdir():
    return tempfile.mkdtemp(prefix="t_report_", dir="/tmp")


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
            tags=["高血压"], meds=["缬沙坦"],
            metrics=[ReportMetric(type="blood_glucose", name="空腹血糖",
                                  value=6.8, unit="mmol/L",
                                  category="biochem", ref_range="3.9-6.1", flag="H"),
                     ReportMetric(type="uric_acid", name="尿酸",
                                  value=480, unit="μmol/L",
                                  category="biochem", ref_range="210-430", flag="H"),
                     ReportMetric(type="other", name="白细胞数",
                                  value=5.02, unit="10^9/L",
                                  category="blood_rt", ref_range="4-10", flag="N")],
            summary="入职体检：空腹血糖偏高，尿酸偏高")


class StubOtherExtractor:
    def extract(self, image_bytes):
        return ReportExtraction(doc_kind="other")


class NoneExtractor:
    def extract(self, image_bytes):
        return None


@pytest.fixture()
def env(monkeypatch):
    workdir = _workdir()
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{workdir}/t.db")
    db.reset_for_tests()
    db.init_db()
    kf = FakeKf()
    understander = Understander(api_key="x")
    understander.api_key = ""  # LLM 不可用，走兜底
    import gateway.pipeline as gp
    monkeypatch.setattr(gp, "LAB_REPORT_COALESCE_SEC", 0)
    pipe = KfPipeline(kf=kf, understander=understander,
                      report_extractor=StubLabExtractor(),
                      cursor_store=CursorStore(Path(workdir) / "c.json"))
    s = db.get_session()
    ClientRepository(s).set_consent(USER, KF, sm.CONSENT_VERSION)
    s.close()
    return pipe, kf


async def _drain():
    """跑完 _process_msg 后的后台评估/发链接任务。"""
    for _ in range(40):
        pending = [t for t in asyncio.all_tasks()
                   if t is not asyncio.current_task() and not t.done()]
        if not pending:
            break
        await asyncio.wait(pending, timeout=0.2)


def _send_image(pipe, msgid="img1", media_id="mid1"):
    msg = {"msgtype": "image", "origin": 3, "external_userid": USER,
           "msgid": msgid, "image": {"media_id": media_id}}

    async def _run():
        await pipe._process_msg(KF, msg)
        await _drain()

    asyncio.run(_run())


def test_lab_report_creates_draft_and_sends_link(env):
    pipe, kf = env
    _send_image(pipe)
    # 先「稍等」，评估落定（空 API → 暂无）后再发带链接的预填
    assert any("稍等" in m or "识别整理" in m for m in kf.sent), kf.sent
    links = [m for m in kf.sent if "/h5/profile" in m]
    assert len(links) == 1, kf.sent
    assert "体检报告" in links[0] or "预填" in links[0]
    s = db.get_session()
    try:
        draft = DraftRepository(s).get_draft(USER)
        assert draft is not None
        assert draft.payload["tags"] == ["高血压"]
        assert len(draft.payload["metrics"]) == 3
    finally:
        s.close()
    # 铁律：草稿≠档案，档案此时不能被动过
    s = db.get_session()
    try:
        p = s.scalar(select(ClientProfile).where(ClientProfile.external_userid == USER))
        assert p.age is None and not p.tags
    finally:
        s.close()


def test_other_image_falls_back_to_s6(env):
    pipe, kf = env
    pipe.report_extractor = StubOtherExtractor()
    _send_image(pipe)
    # describe_image 不可用（api_key 空）→ 看不清兜底文案；关键是不进草稿流程
    s = db.get_session()
    try:
        assert DraftRepository(s).get_draft(USER) is None
    finally:
        s.close()
    assert all("/h5/profile" not in m for m in kf.sent)


def test_extractor_failure_falls_back(env):
    pipe, kf = env
    pipe.report_extractor = NoneExtractor()
    _send_image(pipe)
    s = db.get_session()
    try:
        assert DraftRepository(s).get_draft(USER) is None
    finally:
        s.close()


def test_h5_prefill_from_draft_and_confirm_flushes(env, monkeypatch):
    from fastapi.testclient import TestClient
    from fastapi import FastAPI
    from h5.routes import router as h5_router

    pipe, kf = env
    _send_image(pipe)

    app = FastAPI()
    app.include_router(h5_router)
    client = TestClient(app)
    sig = sign_uid(USER)

    # GET：草稿预填优先，出现核对横幅；指标区分组渲染（生化/血常规）+ 参考范围 + 异常徽标
    r = client.get(f"/h5/profile?u={USER}&sig={sig}")
    assert r.status_code == 200
    assert "逐项核对" in r.text
    assert 'value="46"' in r.text
    assert "生化检验" in r.text and "血常规" in r.text
    assert "3.9-6.1" in r.text          # 参考范围照抄
    assert "偏高 ↑" in r.text           # 异常徽标
    assert "共 3 项" in r.text

    # POST：客户只勾选前两项，并把血糖改成 6.9 → 落勾选值，第三项（白细胞）不入库
    r = client.post(
        f"/h5/profile?u={USER}&sig={sig}",
        data={"age": "46", "gender": "男", "tags": ["高血压"],
              "meds": "缬沙坦",
              "m0_on": "1", "m0_value": "6.9", "m0_type": "blood_glucose",
              "m0_unit": "mmol/L", "m0_name": "空腹血糖",
              "m1_on": "1", "m1_value": "480", "m1_type": "uric_acid",
              "m1_unit": "μmol/L", "m1_name": "尿酸",
              # m2（白细胞）未勾选
              })
    assert r.status_code == 200
    assert "已同步 2 项（共提取 3 项）" in r.text

    s = db.get_session()
    try:
        p = s.scalar(select(ClientProfile).where(ClientProfile.external_userid == USER))
        assert p.age == 46 and p.tags == ["高血压"] and p.meds == ["缬沙坦"]
        recs = s.scalars(select(HealthRecord).where(
            HealthRecord.client_id == p.id)).all()
        assert len(recs) == 1
        assert recs[0].raw_text.startswith("[体检报告]")
        by_type = {m["type"]: m for m in recs[0].metrics}
        assert set(by_type) == {"blood_glucose", "uric_acid"}  # 未勾选的白细胞不在
        assert by_type["blood_glucose"]["value"] == 6.9        # 客户改过的值生效
        assert by_type["uric_acid"]["name"] == "尿酸"          # 原始项目名保留
        assert DraftRepository(s).get_draft(USER) is None
        # 影子档案：侧边栏 / 健康本可读
        shadow = p.shadow_data or {}
        vitals = shadow.get("vitals") or []
        assert vitals
        by_shadow = {}
        for v in vitals:
            key = v.get("name") or v.get("type")
            by_shadow[key] = v
        assert any(v.get("type") == "blood_sugar" and str(v.get("value")) == "6.9"
                   for v in vitals)
        assert any(
            (v.get("name") == "尿酸" or v.get("type") == "other")
            and str(v.get("value")) in ("480", "480.0")
            for v in vitals)
        assert not any(
            "白" in str(v.get("name") or "") for v in vitals)  # 未勾选不进影子
    finally:
        s.close()
