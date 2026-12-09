"""整体分析回复分段：企微可读、答异常怎么回事/需要补充什么。"""
from __future__ import annotations

import tempfile
from pathlib import Path

class _QaFirst:
    def understand(self, *args, **kwargs):
        from ai_platform.understand.understander import UnderstandResult
        from shared.schemas.understanding import ExtractedData, UnderstandingOutput
        return UnderstandResult(
            output=UnderstandingOutput(
                intent="qa", qa_subtype="lifestyle",
                extracted_data=ExtractedData(),
                draft_reply="理解层先看过。",
                risk_flags=["NONE"],
            ),
            parse_error=False, model="stub", raw="")


from shared.utils.report_text import (
    format_lab_report_brief, is_lab_report_overall_ask,
    lab_report_overall_subject, looks_like_body_comp_compare,
)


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


def test_bare_analyze_needs_report_context():
    """裸「分析下」没有报告上下文时不当成整体分析，也不发明姓名。"""
    from shared.utils.report_text import is_bare_lab_overall_ask
    assert is_bare_lab_overall_ask("分析下")
    assert is_bare_lab_overall_ask("分析一下")
    assert is_bare_lab_overall_ask("整体分析")
    assert is_bare_lab_overall_ask("帮我看看")
    assert not is_bare_lab_overall_ask("分析下体成分报告")
    assert not is_lab_report_overall_ask("分析下")
    assert not is_lab_report_overall_ask("分析一下")
    assert not is_lab_report_overall_ask("帮我看看")
    assert is_lab_report_overall_ask("分析下", report_context=True)
    assert is_lab_report_overall_ask(
        "[体检报告] 林雪松 空腹血糖 8.2\n分析下", report_context=True)
    assert lab_report_overall_subject("分析下") is None
    assert lab_report_overall_subject("分析一下") is None
    assert not is_lab_report_overall_ask("分析下体成分报告", report_context=True)
    assert not looks_like_body_comp_compare("分析下")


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


def test_brief_drops_diagnosis_drug_and_promise():
    payload = dict(SAMPLE_PAYLOAD)
    payload["summary"] = "血糖偏高。可能是糖尿病。建议吃二甲双胍。吃了就能瘦。"
    payload["findings"] = ["肝内囊性灶。可能是胃病。"]
    body = format_lab_report_brief(payload, user_ask="整体分析")
    assert "血糖偏高" in body
    assert "囊性" in body
    assert "可能是糖尿病" not in body
    assert "可能是胃病" not in body
    assert "二甲双胍" not in body
    assert "就能瘦" not in body
    assert "不做疾病诊断" in body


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
        kf=_FakeKf(), understander=_QaFirst(),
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
        kf=_FakeKf(), understander=_QaFirst(),
        cursor_store=CursorStore(Path(workdir) / "c.json"))
    reply = pipe._reply([ask], open_kf, user, "fmt2")
    assert "【血糖血脂】" in reply
    assert "【影像】" in reply


def test_composer_redline_falls_back_to_template(monkeypatch):
    """终审改写命中输出红线时，退回结构化模板，不把诊断句发出去。"""
    from ai_platform.safety_gate.gate import SafetyGate
    from ai_platform.understand.understander import Understander
    from gateway.pipeline import CursorStore, KfPipeline
    from persistence import db
    from persistence.repositories import ClientRepository, DraftRepository
    from shared.constants import service_messages as sm
    import ai_platform.generate.composer as composer_mod

    bad = (
        "按这份报告来看，你患有糖尿病，这就是糖尿病的典型表现，"
        "需要马上处理，不能当成普通说明发给客户看。"
    )
    assert SafetyGate._check_output_redlines(bad) is not None
    assert len(bad) >= 40
    ask = "整体分析这份体检报告"
    workdir = tempfile.mkdtemp(prefix="t_overall_red_", dir="/tmp")
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{workdir}/t.db")
    monkeypatch.setenv("COMPOSER_ENABLED", "true")
    monkeypatch.delenv("DASHSCOPE_API_KEY", raising=False)
    monkeypatch.setattr(composer_mod, "compose", lambda *a, **k: bad)
    db.reset_for_tests()
    db.init_db()

    user, open_kf = "u_red", "kf1"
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
        kf=_FakeKf(), understander=_QaFirst(),
        cursor_store=CursorStore(Path(workdir) / "c.json"))
    reply = pipe._reply([ask], open_kf, user, "fmt-red")
    assert "【血糖血脂】" in reply
    assert "9.09" in reply
    assert "患有糖尿病" not in reply
    assert "典型表现" not in reply


def test_named_overall_ask_not_body_comp():
    """分析与报告之间可插入 1–8 字姓名；体成分对比仍不误判。"""
    ask = "整体分析下张华斌的体检报告"
    assert is_lab_report_overall_ask(ask)
    assert lab_report_overall_subject(ask) == "张华斌"
    assert not looks_like_body_comp_compare(ask)

    assert is_lab_report_overall_ask("分析一下张华斌体检报告")
    assert lab_report_overall_subject("分析一下张华斌体检报告") == "张华斌"
    assert lab_report_overall_subject("整体分析下这份张华斌的体检报告") == "张华斌"
    assert is_lab_report_overall_ask("整体分析下一二三四五六七八的检验报告")
    assert lab_report_overall_subject(
        "整体分析下一二三四五六七八的检验报告") == "一二三四五六七八"
    # 超过 8 个汉字不算姓名槽，整句也不再当成整体解读
    assert not is_lab_report_overall_ask("整体分析下一二三四五六七八九的体检报告")
    assert lab_report_overall_subject("整体分析下这份体检报告") is None
    assert lab_report_overall_subject("整体分析一下这份体检报告") is None
    assert is_lab_report_overall_ask("整体分析下这份体检报告")
    assert is_lab_report_overall_ask("整体分析一下这份体检报告")

    # 原有无姓名问法仍命中
    assert is_lab_report_overall_ask("整体分析这份体检报告")
    assert is_lab_report_overall_ask(
        "帮我整体分析下这份体检报告，异常部分是怎么回事，需要补充什么")

    batch = "\n".join([
        "[图片] 2026-10-08 体重 70.2 BMI 24.1 体脂率 28.5 内脏脂肪 10",
        "[图片] 2026-10-09 体重 69.8 BMI 23.9 体脂率 28.1 内脏脂肪 9",
        "这个从上到下是三天前，10/08、10/09和今天的，帮我梳理一下对比",
    ])
    assert not is_lab_report_overall_ask(batch)
    assert looks_like_body_comp_compare(batch)
    assert not is_lab_report_overall_ask("分析下体成分报告")
    assert not is_lab_report_overall_ask("整体分析一下体重体脂对比")
    assert lab_report_overall_subject("分析下体成分报告") is None


def test_overall_falls_back_to_relative_archive(monkeypatch):
    """H5 保存亲属档并 clear_draft 后，按姓名（或唯一亲属）回读，不写本人档。"""
    from ai_platform.understand.understander import Understander
    from gateway.pipeline import CursorStore, KfPipeline
    from persistence import db
    from persistence.repositories import (
        ClientRepository, DraftRepository, RecordRepository,
    )
    from shared.constants import service_messages as sm

    workdir = tempfile.mkdtemp(prefix="t_overall_rel_", dir="/tmp")
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{workdir}/t.db")
    monkeypatch.delenv("DASHSCOPE_API_KEY", raising=False)
    monkeypatch.delenv("COMPOSER_ENABLED", raising=False)
    db.reset_for_tests()
    db.init_db()

    user, open_kf = "u_rel", "kf1"
    zhang = {
        "type": "blood_glucose", "name": "空腹血糖", "value": 9.09,
        "unit": "mmol/L", "flag": "H", "ref_range": "3.9-6.1",
    }
    li = {
        "type": "other", "name": "尿酸", "value": 520,
        "unit": "umol/L", "flag": "H",
    }
    s = db.get_session()
    try:
        crepo = ClientRepository(s)
        crepo.set_consent(user, open_kf, sm.CONSENT_VERSION)
        crepo.update_profile(user, open_kf, age=45, gender="男")
        crepo.upsert_relative_archive(
            user, age=70, gender="男", name="张华斌",
            metrics=[zhang], findings=["肝内囊性低密度灶"],
            exam_date="2026-10-12", summary="生化：空腹血糖偏高",
            comments="【初步评估】空腹血糖偏高。")
        crepo.upsert_relative_archive(
            user, age=68, gender="女", name="李秀兰",
            metrics=[li], findings=["不应被点名张华斌时读到"],
            summary="尿酸偏高")
        assert DraftRepository(s).get_draft(user) is None
    finally:
        s.close()

    class _FakeKf:
        def send_text(self, *a, **k):
            return {"errcode": 0}
        def send_msg_on_event(self, *a, **k):
            return {"errcode": 0}

    pipe = KfPipeline(
        kf=_FakeKf(), understander=_QaFirst(),
        cursor_store=CursorStore(Path(workdir) / "c.json"))

    reply = pipe._reply(["整体分析下张华斌的体检报告"], open_kf, user, "rel1")
    assert "9.09" in reply
    assert "肝内囊性" in reply
    assert "张华斌" in reply
    assert "520" not in reply
    assert "尿酸" not in reply
    assert "BMI" not in reply

    s = db.get_session()
    try:
        profile = ClientRepository(s).get_or_create(user, open_kf)
        assert profile.age == 45 and profile.gender == "男"
        assert DraftRepository(s).get_draft(user) is None
        assert RecordRepository(s).list_for_client(profile.id) == []
        rels = ClientRepository(s).list_relatives(user)
        assert [r["name"] for r in rels] == ["张华斌", "李秀兰"]
        assert rels[0]["metrics"][0]["value"] == 9.09
        # 两位都有内容、问句没点名：不猜
        assert pipe._lab_report_overall_reply(
            s, profile, open_kf, user, "整体分析下这份体检报告") is None
        # 点了档里没有的姓名：不用另一位顶上
        assert pipe._lab_report_overall_reply(
            s, profile, open_kf, user, "整体分析下王小明的体检报告") is None
    finally:
        s.close()


def test_overall_unique_relative_without_name(monkeypatch):
    """没点姓名、亲属档只有一位时，草稿清空后仍给出该位的解读。"""
    from ai_platform.understand.understander import Understander
    from gateway.pipeline import CursorStore, KfPipeline
    from persistence import db
    from persistence.repositories import ClientRepository, DraftRepository
    from shared.constants import service_messages as sm

    workdir = tempfile.mkdtemp(prefix="t_overall_rel1_", dir="/tmp")
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{workdir}/t.db")
    monkeypatch.delenv("DASHSCOPE_API_KEY", raising=False)
    monkeypatch.delenv("COMPOSER_ENABLED", raising=False)
    db.reset_for_tests()
    db.init_db()

    user, open_kf = "u_rel1", "kf1"
    s = db.get_session()
    try:
        crepo = ClientRepository(s)
        crepo.set_consent(user, open_kf, sm.CONSENT_VERSION)
        crepo.update_profile(user, open_kf, age=45, gender="女")
        crepo.upsert_relative_archive(
            user, age=70, gender="男", name="张华斌",
            metrics=[{
                "type": "blood_glucose", "name": "空腹血糖", "value": 8.2,
                "unit": "mmol/L", "flag": "H",
            }],
            findings=["双肾囊性灶"],
            summary="血糖偏高")
        DraftRepository(s).clear_draft(user)
    finally:
        s.close()

    class _FakeKf:
        def send_text(self, *a, **k):
            return {"errcode": 0}
        def send_msg_on_event(self, *a, **k):
            return {"errcode": 0}

    pipe = KfPipeline(
        kf=_FakeKf(), understander=_QaFirst(),
        cursor_store=CursorStore(Path(workdir) / "c.json"))
    reply = pipe._reply(["整体分析下这份体检报告"], open_kf, user, "rel2")
    assert "8.2" in reply
    assert "双肾囊性" in reply
    assert "张华斌" in reply
    s = db.get_session()
    try:
        profile = ClientRepository(s).get_or_create(user, open_kf)
        assert profile.age == 45 and profile.gender == "女"
    finally:
        s.close()
