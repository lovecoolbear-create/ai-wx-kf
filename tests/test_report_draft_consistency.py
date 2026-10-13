"""S17 多报告草稿：合并指标 + 异步评估指纹防错位 + 评估文案接地"""
from __future__ import annotations

import asyncio
import tempfile
from pathlib import Path

import pytest

from ai_platform.understand.health_comments import comments_grounded
from ai_platform.understand.report_ocr import (
    ReportExtraction, ReportMetric, merge_report_metrics, merge_report_payload,
    metrics_fingerprint,
)
from ai_platform.understand.understander import Understander
from gateway.pipeline import CursorStore, KfPipeline
from persistence import db
from persistence.repositories import ClientRepository, DraftRepository
from shared.constants import service_messages as sm

USER = "u_race"
KF = "kf1"


def _workdir():
    return tempfile.mkdtemp(prefix="t_race_", dir="/tmp")


class FakeKf:
    def __init__(self):
        self.sent = []

    def trans_service_state(self, *a, **k):
        pass

    def send_text(self, u, k, c):
        self.sent.append(c)

    def get_media(self, media_id):
        # 每张 media 不同字节，避免 sha1 去重把多页合成一页
        return f"fake-image-{media_id}".encode()


BIOCHEM = ReportExtraction(
    doc_kind="lab_report", age=70, gender="男",
    metrics=[
        ReportMetric(type="blood_glucose", name="空腹血糖", value=9.09,
                     unit="mmol/L", category="biochem",
                     ref_range="3.9-6.1", flag="H"),
        ReportMetric(type="blood_lipid_tc", name="总胆固醇", value=6.5,
                     unit="mmol/L", category="biochem", flag="H"),
        ReportMetric(type="blood_lipid_tg", name="甘油三酯", value=2.8,
                     unit="mmol/L", category="biochem", flag="H"),
        ReportMetric(type="blood_lipid_ldl", name="低密度脂蛋白", value=4.2,
                     unit="mmol/L", category="biochem", flag="H"),
    ],
    summary="生化检验报告：空腹血糖9.09偏高，总胆固醇、甘油三酯、低密度脂蛋白均偏高",
)

CT = ReportExtraction(
    doc_kind="lab_report", age=70, gender="男",
    metrics=[
        ReportMetric(type="other", name="肝内囊性低密度灶长径", value=20.0,
                     unit="mm", category="other"),
        ReportMetric(type="other", name="双肾囊性低密度灶较大者长径", value=40.0,
                     unit="mm", category="other"),
    ],
    summary="上腹部CT平扫报告，提示肝内及双肾囊性灶",
)


class SeqExtractor:
    """Return next extraction from a queue (simulates multi-image sends)."""

    def __init__(self, items):
        self._items = list(items)

    def extract(self, image_bytes):
        return self._items.pop(0)


@pytest.fixture()
def env(monkeypatch):
    workdir = _workdir()
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{workdir}/t.db")
    db.reset_for_tests()
    db.init_db()
    kf = FakeKf()
    understander = Understander(api_key="x")
    understander.api_key = ""
    import gateway.pipeline as gp
    monkeypatch.setattr(gp, "LAB_REPORT_COALESCE_SEC", 0)
    # default extractor overwritten per test
    pipe = KfPipeline(kf=kf, understander=understander,
                      report_extractor=SeqExtractor([BIOCHEM]),
                      cursor_store=CursorStore(Path(workdir) / "c.json"))

    async def _noop_settle(*a, **k):
        return None
    monkeypatch.setattr(pipe, "_assess_and_settle_report_link", _noop_settle)
    s = db.get_session()
    ClientRepository(s).set_consent(USER, KF, sm.CONSENT_VERSION)
    s.close()
    return pipe, kf, monkeypatch


def test_metrics_fingerprint_stable_and_order_insensitive():
    a = [{"name": "A", "type": "other", "value": 1, "unit": "mm"},
         {"name": "B", "type": "other", "value": 2, "unit": "mm"}]
    b = [{"name": "B", "type": "other", "value": 2, "unit": "mm"},
         {"name": "A", "type": "other", "value": 1, "unit": "mm"}]
    assert metrics_fingerprint(a) == metrics_fingerprint(b)
    c = [{"name": "A", "type": "other", "value": 9, "unit": "mm"},
         {"name": "B", "type": "other", "value": 2, "unit": "mm"}]
    assert metrics_fingerprint(a) != metrics_fingerprint(c)


def test_merge_report_metrics_union_newer_wins():
    old = [{"name": "空腹血糖", "type": "blood_glucose", "value": 8.0, "unit": "mmol/L"}]
    new = [{"name": "空腹血糖", "type": "blood_glucose", "value": 9.09, "unit": "mmol/L"},
           {"name": "肝内囊性低密度灶长径", "type": "other", "value": 20.0, "unit": "mm"}]
    merged = merge_report_metrics(old, new)
    assert len(merged) == 2
    by_name = {m["name"]: m for m in merged}
    assert by_name["空腹血糖"]["value"] == 9.09
    assert by_name["肝内囊性低密度灶长径"]["value"] == 20.0


def test_merge_payload_clears_stale_comments():
    old = BIOCHEM.model_dump()
    old["comments"] = "【初步评估】空腹血糖偏高。"
    old["comments_assessed"] = True
    merged = merge_report_payload(old, CT.model_dump())
    assert merged["comments"] == ""
    assert merged.get("comments_assessed") is False
    names = {m["name"] for m in merged["metrics"]}
    assert "空腹血糖" in names and "肝内囊性低密度灶长径" in names
    assert merged["metrics_fp"] == metrics_fingerprint(merged["metrics"])


def test_comments_grounded_rejects_metabolic_on_cyst_brief():
    brief = "肝内囊性低密度灶长径 20.0mm\n双肾囊性低密度灶较大者长径 40.0mm"
    bad = ("【初步评估】您的空腹血糖、总胆固醇、甘油三酯及低密度脂蛋白均偏高，"
           "提示存在糖尿病和高血脂的风险。")
    assert comments_grounded(bad, brief) is False
    ok = "【初步评估】影像提示肝内及双肾囊性灶，建议咨询医生复查确认。"
    assert comments_grounded(ok, brief) is True


def test_multi_report_merges_metrics(env):
    pipe, kf, monkeypatch = env
    pipe.report_extractor = SeqExtractor([BIOCHEM, CT])

    # suppress async LLM (no key); we only care about draft metrics merge
    async def _noop(*a, **k):
        return None
    monkeypatch.setattr(pipe, "_fill_report_comments", _noop)

    for i, mid in enumerate(("m1", "m2")):
        msg = {"msgtype": "image", "origin": 3, "external_userid": USER,
               "msgid": f"img{i}", "image": {"media_id": mid}}
        asyncio.run(pipe._process_msg(KF, msg))

    s = db.get_session()
    try:
        draft = DraftRepository(s).get_draft(USER)
        assert draft is not None
        names = {m["name"] for m in (draft.payload or {}).get("metrics") or []}
        assert "空腹血糖" in names
        assert "肝内囊性低密度灶长径" in names
        assert "双肾囊性低密度灶较大者长径" in names
        assert (draft.payload or {}).get("comments") in ("", None)
        assert (draft.payload or {}).get("metrics_fp")
    finally:
        s.close()


def test_stale_comments_writeback_skipped(env):
    pipe, kf, monkeypatch = env
    pipe.report_extractor = SeqExtractor([BIOCHEM])

    # First image: save draft with biochem fp, but don't run real fill yet
    async def _noop(*a, **k):
        return None
    monkeypatch.setattr(pipe, "_fill_report_comments", _noop)
    msg = {"msgtype": "image", "origin": 3, "external_userid": USER,
           "msgid": "img1", "image": {"media_id": "m1"}}
    asyncio.run(pipe._process_msg(KF, msg))

    s = db.get_session()
    draft = DraftRepository(s).get_draft(USER)
    bio_fp = (draft.payload or {}).get("metrics_fp")
    # Simulate newer CT merge overwriting draft
    merged = merge_report_payload(draft.payload, CT.model_dump())
    DraftRepository(s).save_draft(USER, KF, merged)
    ct_fp = merged["metrics_fp"]
    s.close()
    assert bio_fp != ct_fp

    # Stale biochem comments must not stamp onto CT-merged draft
    from ai_platform.understand import health_comments
    monkeypatch.setattr(
        health_comments.HealthCommenter, "generate",
        lambda self, ext: "【初步评估】空腹血糖、总胆固醇偏高。")
    # restore real fill
    asyncio.run(pipe.__class__._fill_report_comments(
        pipe, USER, KF, BIOCHEM, expected_fp=bio_fp))

    s = db.get_session()
    try:
        draft = DraftRepository(s).get_draft(USER)
        assert (draft.payload or {}).get("metrics_fp") == ct_fp
        # comments still empty (stale write skipped)
        assert not (draft.payload or {}).get("comments")
    finally:
        s.close()


def test_merge_same_fp_keeps_comments():
    """指纹未变时保留评估，避免连发同页清空后重跑。"""
    old = BIOCHEM.model_dump()
    old["comments"] = "【初步评估】空腹血糖偏高。"
    old["comments_assessed"] = True
    old["metrics_fp"] = metrics_fingerprint(old["metrics"])
    # 同指标再合并一次
    merged = merge_report_payload(old, BIOCHEM.model_dump())
    assert merged["comments"] == "【初步评估】空腹血糖偏高。"
    assert merged.get("comments_assessed") is True
    assert merged["metrics_fp"] == old["metrics_fp"]
