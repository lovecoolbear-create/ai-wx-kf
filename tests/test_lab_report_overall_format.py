"""整体分析回复分段：企微可读、答异常怎么回事/需要补充什么。"""
from __future__ import annotations

import tempfile
from pathlib import Path

from shared.utils.report_text import format_lab_report_brief, is_lab_report_overall_ask


SAMPLE_PAYLOAD = {
    "doc_kind": "lab_report",
    "patient_name": "张华斌",
    "age": 70,
    "gender": "男",
    "exam_date": "2026-10-12",
    "summary": "生化+上腹CT：血糖血脂偏高，肝酶与CA19-9偏高",
    "metrics": [
        {"type": "other", "name": "CA19-9", "value": 57.88,
         "unit": "U/mL", "flag": "H", "ref_range": "0-37"},
        {"type": "other", "name": "直接胆红素", "value": 4.1,
         "unit": "umol/L", "flag": "H", "category": "biochem"},
        {"type": "other", "name": "ALT", "value": 147.0,
         "unit": "U/L", "flag": "H"},
        {"type": "other", "name": "AST", "value": 100.0,
         "unit": "U/L", "flag": "H"},
        {"type": "blood_glucose", "name": "空腹血糖", "value": 9.09,
         "unit": "mmol/L", "flag": "H", "ref_range": "3.9-6.1"},
        {"type": "other", "name": "总胆固醇", "value": 6.64,
         "unit": "mmol/L", "flag": "H"},
        {"type": "other", "name": "甘油三酯", "value": 2.3,
         "unit": "mmol/L", "flag": "H"},
        {"type": "other", "name": "低密度脂蛋白", "value": 4.52,
         "unit": "mmol/L", "flag": "H"},
    ],
    "findings": [
        "肝内囊性低密度灶，较大者直径约20mm",
        "双肾多发囊性灶，较大者约40mm",
        "左下肺局限性支气管扩张改变",
    ],
    "comments": "【初步评估】多项偏高。\n【饮食建议】少油少糖。",
}


def test_ask_detects_abnormality_supplement_phrasing():
    ask = "帮我整体分析下这份体检报告，异常部分是怎么回事，需要补充什么"
    assert is_lab_report_overall_ask(ask)


def test_brief_has_sections_not_wall():
    body = format_lab_report_brief(SAMPLE_PAYLOAD, user_ask="异常怎么回事，需要补充什么")
    assert "【血糖血脂】" in body
    assert "【肝功 / 肿瘤标志】" in body
    assert "【影像】" in body
    assert "【异常怎么回事】" in body
    assert "【需要补充什么】" in body
    # 条目换行，而不是「需关注：A；B；C」一坨
    assert "需关注：" not in body
    assert body.count("\n") >= 8
    assert "· 空腹血糖 9.09" in body or "空腹血糖 9.09" in body
    assert "CA19-9" in body
    assert "囊性" in body
    # 非诊断 + 顾问复核
    assert "不做疾病诊断" in body or "不是诊断" in body
    assert "顾问复核" in body
    # 不再整段粘贴 HealthCommenter
    assert "【饮食建议】" not in body


def test_brief_explains_why_and_supplement():
    body = format_lab_report_brief(SAMPLE_PAYLOAD, user_ask="异常怎么回事需要补充什么")
    assert "血糖" in body and ("饮食" in body or "糖代谢" in body)
    assert "肿瘤标志" in body or "CA19" in body.lower() or "专科" in body
    assert "补发" in body or "复测" in body or "复查" in body or "随访" in body
    # 不是医嘱口吻
    assert "必须立刻" not in body
    assert "你确诊" not in body


def test_brief_no_flag_still_structured():
    payload = {
        "patient_name": "李某", "age": 40, "gender": "女",
        "summary": "指标大致正常",
        "metrics": [
            {"type": "blood_glucose", "name": "空腹血糖", "value": 5.2,
             "unit": "mmol/L", "flag": "N"},
        ],
        "findings": [],
        "comments": "",
    }
    body = format_lab_report_brief(payload)
    assert "报告：李某" in body
    assert "未见明确偏高" in body
    assert "顾问复核" in body


def test_pipeline_overall_structured(monkeypatch):
    """端到端：整体分析走草稿，回复含分段标题。"""
    from ai_platform.understand.understander import Understander
    from gateway.pipeline import CursorStore, KfPipeline
    from persistence import db
    from persistence.repositories import ClientRepository, DraftRepository
    from shared.constants import service_messages as sm

    ask = "帮我整体分析下这份体检报告，异常部分是怎么回事，需要补充什么"
    workdir = tempfile.mkdtemp(prefix="t_overall_fmt_", dir="/tmp")
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{workdir}/t.db")
    monkeypatch.delenv("DASHSCOPE_API_KEY", raising=False)
    monkeypatch.delenv("COMPOSER_ENABLED", raising=False)
    db.reset_for_tests()
    db.init_db()

    user, open_kf = "u_fmt", "kf1"
    s = db.get_session()
    try:
        ClientRepository(s).set_consent(user, open_kf, sm.CONSENT_VERSION)
        ClientRepository(s).update_profile(user, open_kf, age=45, gender="男")
        DraftRepository(s).save_draft(user, open_kf, SAMPLE_PAYLOAD)
    finally:
        s.close()

    class _FakeKf:
        def send_text(self, *a, **k):
            return {"errcode": 0}
        def send_msg_on_event(self, *a, **k):
            return {"errcode": 0}

    pipe = KfPipeline(
        kf=_FakeKf(), understander=Understander(api_key=""),
        cursor_store=CursorStore(Path(workdir) / "c.json"))
    reply = pipe._reply([ask], open_kf, user, "fmt1")
    assert "BMI" not in reply
    assert "【血糖血脂】" in reply
    assert "【异常怎么回事】" in reply
    assert "【需要补充什么】" in reply
    assert "9.09" in reply
    assert "顾问复核" in reply
    # 不应是分号堆指标
    assert "需关注：" not in reply


def test_composer_fallback_to_template(monkeypatch):
    """COMPOSER 开着但合成失败 → 仍用分段模板。"""
    from ai_platform.understand.understander import Understander
    from gateway.pipeline import CursorStore, KfPipeline
    from persistence import db
    from persistence.repositories import ClientRepository, DraftRepository
    from shared.constants import service_messages as sm
    import ai_platform.generate.composer as composer_mod

    ask = "整体分析这份体检报告"
    workdir = tempfile.mkdtemp(prefix="t_overall_comp_", dir="/tmp")
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{workdir}/t.db")
    monkeypatch.setenv("COMPOSER_ENABLED", "true")
    monkeypatch.delenv("DASHSCOPE_API_KEY", raising=False)
    monkeypatch.setattr(composer_mod, "compose", lambda *a, **k: None)
    db.reset_for_tests()
    db.init_db()

    user, open_kf = "u_comp", "kf1"
    s = db.get_session()
    try:
        ClientRepository(s).set_consent(user, open_kf, sm.CONSENT_VERSION)
        DraftRepository(s).save_draft(user, open_kf, SAMPLE_PAYLOAD)
    finally:
        s.close()

    class _FakeKf:
        def send_text(self, *a, **k):
            return {"errcode": 0}
        def send_msg_on_event(self, *a, **k):
            return {"errcode": 0}

    pipe = KfPipeline(
        kf=_FakeKf(), understander=Understander(api_key=""),
        cursor_store=CursorStore(Path(workdir) / "c.json"))
    reply = pipe._reply([ask], open_kf, user, "fmt2")
    assert "【血糖血脂】" in reply
    assert "【影像】" in reply
