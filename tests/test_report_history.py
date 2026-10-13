"""历次体检报告（step 1）：追加不覆盖、本人/亲属分开、模板映射、工作台日期前缀。纯离线。"""
from __future__ import annotations

import tempfile

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import select

from h5.routes import router as h5_router
from h5.sign import sign_uid
from persistence import db
from persistence.models import (
    ClientProfile, HealthRecord, HealthReport, RelativeProfile, ReportIndicator)
from persistence.report_repository import ReportRepository
from persistence.repositories import ClientRepository, DraftRepository
from shared.constants import lab_report_template_v1 as T

USER = "u_hist"
KF = "kf_test"


@pytest.fixture()
def client(monkeypatch):
    workdir = tempfile.mkdtemp(prefix="ai_kf_hist_", dir="/tmp")
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{workdir}/t.db")
    monkeypatch.setenv("PUBLIC_BASE_URL", "https://test.example.com")
    db.reset_for_tests()
    db.init_db()
    app = FastAPI()
    app.include_router(h5_router)
    return TestClient(app)


def _payload(date, glu, target="self", name=None, age=None, gender=None):
    p = {
        "doc_kind": "lab_report", "exam_date": date, "summary": "生化+CT",
        "metrics": [
            {"type": "other", "name": "糖类抗原CA19-9(*)", "value": 30.0, "unit": "U/mL",
             "category": "other", "ref_range": "0--25", "flag": "H"},
            {"type": "blood_glucose", "name": "葡萄糖(*)", "value": glu, "unit": "mmol/L",
             "category": "biochem", "ref_range": "3.9--6.1", "flag": "N"},
            {"type": "other", "name": "某新指标", "value": 1.0, "unit": "x",
             "category": "other", "ref_range": "", "flag": ""},
        ],
        "findings": ["影像所见A", "结论B"], "comments": "仅供参考",
    }
    if target == "relative":
        p.update(archive_target="relative", patient_name=name, age=age, gender=gender)
    return p


def _save(client, payload, extra=None):
    s = db.get_session()
    try:
        ClientRepository(s).get_or_create(USER, KF)
        DraftRepository(s).save_draft(USER, KF, payload)
    finally:
        s.close()
    data = {}
    for i, m in enumerate(payload["metrics"]):
        data.update({f"m{i}_on": "1", f"m{i}_value": str(m["value"]),
                     f"m{i}_type": m["type"], f"m{i}_unit": m["unit"], f"m{i}_name": m["name"]})
    data.update(extra or {})
    r = client.post(f"/h5/profile?u={USER}&sig={sign_uid(USER)}", data=data)
    assert r.status_code == 200
    return r


def _q(model, *where):
    s = db.get_session()
    try:
        return list(s.scalars(select(model).where(*where)))
    finally:
        s.close()


_ADDED = {
    "WBC", "RBC", "HGB", "HCT", "PLT", "NEUT_PCT", "LYMPH_PCT",
    "BUN", "CREA", "UA", "EGFR", "HBA1C",
    "URO", "PRO", "U_GLU", "BLD", "U_WBC",
    "TSH", "FT3", "FT4",
    "SBP", "DBP", "WEIGHT", "BMI", "WAIST",
    "AFP", "CEA", "CA125", "PSA",
}


def test_template_structure_no_values():
    assert T.TEMPLATE_VERSION == "lab_v1"
    assert len(T.INDICATORS) == 53
    codes = [i.code for i in T.INDICATORS]
    assert len(codes) == len(set(codes))
    secs = {s.code for s in T.SECTIONS}
    assert all(i.section in secs for i in T.INDICATORS)
    assert not hasattr(T.INDICATORS[0], "value")
    assert _ADDED <= set(codes)
    for code in _ADDED:
        ind = T.get_indicator(code)
        assert ind.name and ind.synonyms and ind.ref_range
        assert T.match_indicator(ind.name) == code
        assert T.match_indicator(ind.code) == code
        for syn in ind.synonyms:
            assert T.match_indicator(syn) == code, syn
    # 定性尿常规可以没有单位；其余补上的项要有单位
    for code in _ADDED - {"URO", "PRO", "U_GLU", "BLD", "U_WBC"}:
        assert T.get_indicator(code).unit, code


@pytest.mark.parametrize("raw,code", [
    ("糖类抗原CA19-9(*)", "CA19_9"), ("CA199", "CA19_9"), ("总胆红素(*)", "TBIL"),
    ("谷丙转氨酶", "ALT"), ("ALT", "ALT"), ("AST/ALT", "AST_ALT"), ("葡萄糖(*)", "GLU"),
    ("空腹血糖", "GLU"), ("HDL-C", "HDL_C"), ("低密度脂蛋白胆固醇", "LDL_C"),
    ("尿酸", "UA"), ("尿素氮", "BUN"), ("UREA", "BUN"), ("eGFR", "EGFR"),
    ("白细胞", "WBC"), ("尿白细胞", "U_WBC"), ("NEUT%", "NEUT_PCT"),
    ("尿糖", "U_GLU"), ("HbA1c", "HBA1C"), ("收缩压", "SBP"), ("腰围", "WAIST"),
    ("甲胎蛋白", "AFP"), ("CA-125", "CA125"), ("餐后2小时血糖", "other"),
])
def test_match_indicator(raw, code):
    assert T.match_indicator(raw, "blood_glucose" if "血糖" in raw else "") == code


def test_flag_copied_not_inferred():
    assert T.normalize_flag("h") == "H" and T.normalize_flag("↓") == "L"
    assert T.normalize_flag("可疑") == ""


def test_self_reports_append_not_overwrite(client):
    _save(client, _payload("2026-03-01", 5.2))
    _save(client, _payload("2026-09-01", 6.3))
    reps = _q(HealthReport)
    assert len(reps) == 2 and all(r.subject_type == "self" for r in reps)
    assert all(r.source_record_id for r in reps)
    assert all(r.ai_comment_status == "pending" and r.advisor_status == "pending" for r in reps)
    s = db.get_session()
    try:
        cid = s.scalar(select(ClientProfile.id).where(ClientProfile.external_userid == USER))
        lst = ReportRepository(s).list_reports(cid, subject_type="self")
        assert [r.exam_date for r in lst] == ["2026-09-01", "2026-03-01"]
        inds = lst[0].indicators
        assert [i.code for i in inds] == ["CA19_9", "GLU", "other"]
        assert inds[0].ref_range == "0--25" and inds[0].abnormal_flag == "H"
        assert inds[1].value == 6.3 and inds[1].section == "glucose"
        assert inds[2].name == "某新指标" and inds[2].section == "other"
    finally:
        s.close()
    # 兼容：旧打卡记录照写（两条，带日期前缀）
    recs = _q(HealthRecord)
    assert len(recs) == 2 and all(r.raw_text.startswith("[体检报告:") for r in recs)


def test_relative_reports_append_and_profile(client):
    _save(client, _payload("2025-12-01", 5.0, "relative", "父", 70, "男"))
    _save(client, _payload("2026-06-01", 5.8, "relative", "父", 70, "男"))
    rels = _q(RelativeProfile)
    assert len(rels) == 1 and rels[0].slot == 1 and rels[0].age == 70
    reps = _q(HealthReport)
    assert len(reps) == 2
    assert all(r.subject_type == "relative" and r.relative_id == rels[0].id for r in reps)
    assert {r.exam_date for r in reps} == {"2025-12-01", "2026-06-01"}
    # 兼容：shadow_data.relatives 仍写（最新覆盖槽位是旧行为）
    s = db.get_session()
    try:
        assert len(ClientRepository(s).list_relatives(USER)) == 1
        p = s.scalar(select(ClientProfile).where(ClientProfile.external_userid == USER))
        assert p.age is None  # 本人档未被亲属报告改动
    finally:
        s.close()
    assert not _q(HealthRecord)


def test_self_and_relative_separate(client):
    _save(client, _payload("2026-01-01", 5.1))
    _save(client, _payload("2026-02-01", 5.5, "relative", "母", 65, "女"))
    s = db.get_session()
    try:
        cid = s.scalar(select(ClientProfile.id).where(ClientProfile.external_userid == USER))
        repo = ReportRepository(s)
        assert len(repo.list_reports(cid, subject_type="self")) == 1
        assert len(repo.list_reports(cid, subject_type="relative")) == 1
        rep = repo.list_reports(cid)[0]
        repo.confirm_by_advisor(rep.id)
        assert s.get(HealthReport, rep.id).advisor_status == "confirmed"
    finally:
        s.close()


def test_relative_full_no_report(client):
    for n, a in (("父", 70), ("母", 66)):
        _save(client, _payload("2026-01-01", 5.0, "relative", n, a, "男" if n == "父" else "女"))
    r = _save(client, _payload("2026-02-01", 5.0, "relative", "叔", 50, "男"))
    assert "已满" in r.text
    assert len(_q(HealthReport)) == 2 and len(_q(RelativeProfile)) == 2


def test_init_db_idempotent_tables(client):
    db.init_db()
    s = db.get_session()
    try:
        assert s.scalar(select(ReportIndicator).limit(1)) is None
    finally:
        s.close()


def test_workbench_ai_card_accepts_dated_prefix():
    import inspect
    from workbench import routes as wr
    src = inspect.getsource(wr)
    assert 'startswith(("[体检报告]", "[体检报告:"))' in src


def test_dated_lab_prefix_is_not_a_weight_checkin():
    """[体检报告:日期] 与 [体检报告] 一样，不能当成日常体重打卡。"""
    from shared.utils.report_text import (
        _is_plain_weight_checkin, looks_like_body_comp_compare, looks_like_health_report,
    )
    dated = "[体检报告:2026-03-01] 今天体重70"
    undated = "[体检报告] 今天体重70"
    assert "[体检报告]" not in dated
    assert looks_like_health_report(dated)
    assert _is_plain_weight_checkin(dated) is False
    assert _is_plain_weight_checkin(undated) is False
    assert _is_plain_weight_checkin("今天体重70") is True
    assert looks_like_body_comp_compare(dated) == looks_like_body_comp_compare(undated)


def test_flag_copied_not_inferred_on_save(client):
    """数值超出模板参考区间也不补 H/L；报告印了 H 就保留 H。"""
    s = db.get_session()
    try:
        profile = ClientRepository(s).get_or_create(USER, KF)
        ReportRepository(s).add_report(profile.id, exam_date="2026-01-01", metrics=[
            {"name": "白细胞", "type": "other", "value": 20, "unit": "10^9/L",
             "ref_range": "3.5-9.5", "flag": ""},
            {"name": "血红蛋白", "type": "other", "value": 140, "unit": "g/L",
             "ref_range": "男130-175/女115-150", "flag": "H"},
        ])
        inds = ReportRepository(s).list_reports(profile.id)[0].indicators
    finally:
        s.close()
    by_code = {i.code: i.abnormal_flag for i in inds}
    assert by_code["WBC"] == ""
    assert by_code["HGB"] == "H"
