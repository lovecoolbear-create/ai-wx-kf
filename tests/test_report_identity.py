"""报告身份不符闸门 + 亲属档容量 + 选择解析（无 DashScope）"""
from __future__ import annotations

import tempfile
from pathlib import Path
from types import SimpleNamespace

from shared.utils.report_identity import (
    MAX_RELATIVES,
    can_accept_relative,
    identity_mismatch,
    report_identity_choice,
)


class _P:
    def __init__(self, age=None, gender=None):
        self.age = age
        self.gender = gender


def test_mismatch_gender():
    m = identity_mismatch(_P(66, "女"), SimpleNamespace(age=70, gender="男", patient_name="张三"))
    assert m is not None
    assert "性别" in (m.reasons[0] if m.reasons else "")
    assert "70" in m.report_who()


def test_mismatch_age_delta():
    m = identity_mismatch(_P(36, "男"), {"age": 70, "gender": "男"})
    assert m is not None
    assert any("年龄" in r for r in (m.reasons or []))


def test_no_mismatch_close_age():
    assert identity_mismatch(_P(66, "女"), {"age": 68, "gender": "女"}) is None


def test_no_mismatch_incomplete_profile():
    assert identity_mismatch(_P(None, None), {"age": 70, "gender": "男"}) is None


def test_no_mismatch_report_without_identity():
    assert identity_mismatch(_P(66, "女"), {"age": None, "gender": None}) is None


def test_choice_parsing():
    assert report_identity_choice("记到亲属档") == "relative"
    assert report_identity_choice("只解读，不建档") == "analyze_only"
    assert report_identity_choice("新建客户") == "new_client"
    assert report_identity_choice("2") == "analyze_only"
    assert report_identity_choice("随便聊聊") is None


def test_relative_capacity():
    assert can_accept_relative([], age=70, gender="男") is True
    one = [{"slot": 1, "age": 70, "gender": "男", "name": "父"}]
    assert can_accept_relative(one, age=65, gender="女") is True
    two = one + [{"slot": 2, "age": 65, "gender": "女", "name": "母"}]
    assert len(two) == MAX_RELATIVES
    assert can_accept_relative(two, age=40, gender="男") is False
    # 对齐已有槽可更新
    assert can_accept_relative(two, age=70, gender="男", name="父") is True


def test_merge_keeps_findings_and_exam_date():
    from ai_platform.understand.report_ocr import merge_report_payload
    old = {
        "metrics": [{"name": "空腹血糖", "type": "blood_glucose", "value": 9.0, "unit": "mmol/L"}],
        "findings": ["肝囊肿"],
        "exam_date": "2025-01-10",
        "patient_name": "张三",
        "summary": "生化",
    }
    new = {
        "metrics": [{"name": "肝内囊性低密度灶长径", "type": "other", "value": 20.0, "unit": "mm"}],
        "findings": ["双肾囊性灶"],
        "summary": "CT",
    }
    merged = merge_report_payload(old, new)
    assert merged["exam_date"] == "2025-01-10"
    assert merged["patient_name"] == "张三"
    assert "肝囊肿" in merged["findings"] and "双肾囊性灶" in merged["findings"]
    names = {m["name"] for m in merged["metrics"]}
    assert "空腹血糖" in names and "肝内囊性低密度灶长径" in names


def test_full_relative_keeps_pending_then_analyze_only(monkeypatch):
    """亲属档已满时不丢掉挂起包，随后「只解读」无需重发图片。"""
    from ai_platform.understand.understander import Understander
    from gateway.pipeline import CursorStore, KfPipeline
    from persistence import db
    from persistence.repositories import ClientRepository, DraftRepository
    from shared.constants import service_messages as sm

    workdir = tempfile.mkdtemp(prefix="t_ri_", dir="/tmp")
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{workdir}/t.db")
    monkeypatch.delenv("DASHSCOPE_API_KEY", raising=False)
    db.reset_for_tests()
    db.init_db()

    class _Kf:
        def __init__(self):
            self.sent = []

        def send_text(self, u, k, c):
            self.sent.append(c)

    understander = Understander(api_key="")
    pipe = KfPipeline(
        kf=_Kf(), understander=understander,
        cursor_store=CursorStore(Path(workdir) / "c.json"))

    def _no_llm(self, ext):
        raise AssertionError("只解读不得调用 DashScope")

    monkeypatch.setattr(
        "ai_platform.understand.health_comments.HealthCommenter.generate",
        _no_llm,
    )

    user, kf = "u_rel_full", "kf1"
    s = db.get_session()
    try:
        ClientRepository(s).set_consent(user, kf, sm.CONSENT_VERSION)
        repo = ClientRepository(s)
        repo.upsert_relative_archive(user, age=40, gender="男", name="父")
        repo.upsert_relative_archive(user, age=38, gender="女", name="母")
        assert len(repo.list_relatives(user)) == MAX_RELATIVES
    finally:
        s.close()

    payload = {
        "doc_kind": "lab_report",
        "patient_name": "张三",
        "age": 70,
        "gender": "男",
        "exam_date": "2025-01-10",
        "metrics": [{
            "type": "blood_glucose", "name": "空腹血糖", "value": 9.0,
            "unit": "mmol/L", "category": "biochem", "ref_range": "", "flag": "H",
        }],
        "findings": ["肝囊肿"],
        "summary": "生化检验：空腹血糖偏高",
        "comments": "【初步评估】空腹血糖偏高，建议咨询医生复查。",
    }
    key = (kf, user)
    pipe._pending_report_identity[key] = {
        "payload": payload,
        "mismatch": {
            "profile_age": 66,
            "profile_gender": "女",
            "report_age": 70,
            "report_gender": "男",
            "report_name": "张三",
            "reasons": ["性别 女≠男"],
        },
        "open_kfid": kf,
    }

    full = pipe._reply(["记到亲属档"], kf, user, "rel-full")
    assert full == sm.REPORT_RELATIVE_FULL
    assert key in pipe._pending_report_identity
    kept = pipe._pending_report_identity[key]["payload"]
    assert kept["patient_name"] == "张三"
    assert kept["exam_date"] == "2025-01-10"
    assert kept["findings"] == ["肝囊肿"]

    s = db.get_session()
    try:
        assert DraftRepository(s).get_draft(user) is None
        assert len(ClientRepository(s).list_relatives(user)) == MAX_RELATIVES
    finally:
        s.close()

    analyzed = pipe._reply(["只解读"], kf, user, "analyze-only")
    assert analyzed.startswith(sm.REPORT_ANALYZE_ONLY_PREFIX)
    assert "空腹血糖偏高" in analyzed
    assert key not in pipe._pending_report_identity

    s = db.get_session()
    try:
        assert DraftRepository(s).get_draft(user) is None
    finally:
        s.close()
