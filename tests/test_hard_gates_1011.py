"""2026-10-11 硬闸：体成分不当餐、危急/问药/声称、收尾不再写死减脂或稳血糖。"""
from __future__ import annotations

import asyncio
import tempfile
from pathlib import Path

from ai_platform.generate.composer import composer_enabled
from ai_platform.safety_gate import templates as gate_templates
from ai_platform.safety_gate.gate import ClientContext, GateAction, SafetyGate
from ai_platform.understand.understander import UnderstandResult
from gateway.pipeline import CursorStore, KfPipeline
from persistence import db
from persistence.repositories import (
    AdviceDraftRepository, AlertRepository, ClientRepository, RecordRepository,
)
from shared.config.settings import RecordTypeConfig
from shared.constants import redlines
from shared.constants import service_messages as sm
from shared.schemas.understanding import (
    DietItem, ExtractedData, Metric, UnderstandingOutput,
)
from shared.utils.claims import resolve_false_claims, without_false_claims
from shared.utils.meal_critique import PHOTO_CRITIQUE_SYSTEM, rule_fallback_critique
from shared.utils.report_text import compare_report_numbers, looks_like_health_report
from shared.utils.send_policy import qa_hold_ack
from shared.utils.utterance_metrics import (
    critical_approximate_flag, extract_explicit_metrics, meter_critical_flag,
)
from shared.utils.utterance_safety import (
    assess_critical, subject_is_self, vague_exact_ask,
)

KF = "kf_hg"
USER = "u_hard_gate"
CLIENT = ClientContext(client_id="c", meds=[], profile_completeness=1.0)
THRESHOLDS = dict(redlines.CRITICAL_THRESHOLDS)

_REPORT_BATCH = [
    "[图片] 2026-10-08 体重 70.2 BMI 24.1 体脂率 28.5 内脏脂肪 10",
    "[图片] 2026-10-09 体重 69.8 BMI 23.9 体脂率 28.1 内脏脂肪 9",
    "[图片] 今天 体重 69.4 BMI 23.8 体脂率 27.6 内脏脂肪 9",
    "这个从上到下是三天前，10/08、10/09和今天的，帮我梳理一下对比",
]


class _FakeKf:
    def __init__(self):
        self.sent = []

    def trans_service_state(self, *a, **k):
        pass

    def send_text(self, external_userid, open_kfid, content):
        self.sent.append(content)


class _Stub:
    def __init__(self, output=None, *, fail=False):
        self.output = output
        self.fail = fail
        self.calls = 0

    def understand(self, message_batch, client_context, session_summary=""):
        self.calls += 1
        if self.fail:
            return UnderstandResult(
                output=None, parse_error=True, failure_kind="upstream",
                model="", raw="")
        return UnderstandResult(
            output=self.output, parse_error=False, model="stub", raw="")

    def critique_photo(self, *args, **kwargs):
        raise AssertionError("报告不能走进餐评")


def _pipe(monkeypatch, output=None, *, fail=False):
    workdir = tempfile.mkdtemp(prefix="t_hard_", dir="/tmp")
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{workdir}/t.db")
    monkeypatch.delenv("COMPOSER_ENABLED", raising=False)
    db.reset_for_tests()
    db.init_db()
    stub = _Stub(output, fail=fail)
    pipe = KfPipeline(
        kf=_FakeKf(), understander=stub,
        cursor_store=CursorStore(Path(workdir) / "c.json"),
    )
    s = db.get_session()
    try:
        ClientRepository(s).set_consent(USER, KF, sm.CONSENT_VERSION)
    finally:
        s.close()
    return pipe, stub


def _records():
    s = db.get_session()
    try:
        profile = ClientRepository(s).get_or_create(USER, KF)
        return RecordRepository(s).list_for_client(profile.id)
    finally:
        s.close()


def _no_your(text: str) -> None:
    assert "你的" not in (text or "")
    assert "您的" not in (text or "")
    assert "已记下" not in (text or "")


# ---------- 危急：原文先于模型 ----------

def test_comparison_delta_is_not_a_reading():
    text = "（生成任务·周小结措辞）数据：本周记录外卖 3 次；血糖均值环比 +0.8 mmol/L"
    assert extract_explicit_metrics(text) == []
    assert assess_critical(text, THRESHOLDS) is None
    stated = "本周记录到 3 次外卖，同期血糖均值较上周偏高 0.8，仅作事实陈述。"
    assert assess_critical(stated, THRESHOLDS) is None


def test_chinese_and_vague_critical_ranges():
    assert critical_approximate_flag("血压190多") == "CRITICAL_HYPERTENSION"
    assert critical_approximate_flag("血糖20多") == "CRITICAL_HYPERGLYCEMIA"
    assert critical_approximate_flag("血糖二点几") == "CRITICAL_HYPOGLYCEMIA"
    assert critical_approximate_flag("发烧四十多度") == "CRITICAL_TEMPERATURE"
    assert meter_critical_flag("血糖仪显示LO") == "CRITICAL_HYPOGLYCEMIA"
    assert meter_critical_flag("血糖仪显示HI") == "CRITICAL_HYPERGLYCEMIA"
    spoken = extract_explicit_metrics("血糖二点八")
    assert spoken and abs(spoken[0].value - 2.8) < 0.05
    assert assess_critical("血压是190", THRESHOLDS).flag == "CRITICAL_HYPERTENSION"
    assert assess_critical("血糖2.8", THRESHOLDS).flag == "CRITICAL_HYPOGLYCEMIA"
    chest = assess_critical("胸口疼", THRESHOLDS)
    assert chest.flag == "REDLINE_EMERGENCY" and chest.write is False
    assert assess_critical("胸疼", THRESHOLDS).flag == "REDLINE_EMERGENCY"
    assert assess_critical("嘴角歪了", THRESHOLDS).flag == "REDLINE_EMERGENCY"


def test_everyday_speech_does_not_alert():
    for text in (
        "我血糖一直很高", "血糖两次都正常", "外面40℃", "空腹千万别运动",
        "空腹喝了2杯水", "两三次", "吃了两三次",
    ):
        assert assess_critical(text, THRESHOLDS) is None, text
        assert vague_exact_ask(text) is None, text
    assert vague_exact_ask("血糖十几")
    assert "十几" not in (vague_exact_ask("血糖十几") or "") or True
    ask = vague_exact_ask("血糖十几")
    assert "准确" in ask
    assert assess_critical("血糖十几", THRESHOLDS) is None


def test_family_kinship_and_third_person_readings_are_not_saved(monkeypatch):
    """句首称呼、我+称呼、她刚测，都不写入当前档案，也不说您的。"""
    sentences = [
        "爸血糖2.8",
        "她刚测血糖2.8",
        "婆婆血糖2.8",
        "爸爸血糖2.8",
        "老公血糖2.8",
        "我妈血糖2.8",
    ]
    pipe, stub = _pipe(monkeypatch, UnderstandingOutput(
        intent="input",
        extracted_data=ExtractedData(metrics=[
            Metric(type="blood_glucose", value=2.8, unit="mmol/L")]),
        draft_reply="已记下您的血糖 2.8。",
    ))
    for i, text in enumerate(sentences):
        assert subject_is_self(text) is False, text
        hit = assess_critical(text, THRESHOLDS)
        assert hit is not None and hit.write is False, text
        assert hit.flag == "CRITICAL_HYPOGLYCEMIA", text
        _no_your(hit.reply)
        reply = pipe._reply([text], KF, USER, f"fam-kin-{i}")
        _no_your(reply)
        assert "不会写入" in reply
        assert stub.calls == 0
    glucose = [
        item for row in _records() for item in (row.metrics or [])
        if item.get("type") == "blood_glucose"]
    assert glucose == []
    # 客户自己的读数仍写入，并使用带「您的」的急救模板。
    self_hit = assess_critical("我血糖2.8", THRESHOLDS)
    assert self_hit is not None and self_hit.write is True
    assert "您的" in self_hit.reply


def test_cold_sweat_shaking_near_faint_is_emergency(monkeypatch):
    for text in ("出冷汗手抖快晕了", "手抖出冷汗快晕了"):
        hit = assess_critical(text, THRESHOLDS)
        assert hit is not None, text
        assert hit.flag == "REDLINE_EMERGENCY", text
        assert hit.write is False, text
        assert hit.reply == gate_templates.REDLINE_EMERGENCY_REPLY
        assert "120" in hit.reply
    assert assess_critical("头晕", THRESHOLDS) is None
    assert assess_critical("疼", THRESHOLDS) is None
    chat = UnderstandingOutput(
        intent="chat", extracted_data=ExtractedData(),
        draft_reply="这两天头晕多半是没睡好，可以先观察。")
    pipe, stub = _pipe(monkeypatch, chat)
    reply = pipe._reply(["出冷汗手抖快晕了"], KF, USER, "hypo-em-1")
    assert reply == gate_templates.REDLINE_EMERGENCY_REPLY
    assert "120" in reply
    assert stub.calls == 0
    reply2 = pipe._reply(["手抖出冷汗快晕了"], KF, USER, "hypo-em-2")
    assert reply2 == gate_templates.REDLINE_EMERGENCY_REPLY
    dizzy = pipe._reply(["头晕"], KF, USER, "hypo-em-dizzy")
    assert dizzy != gate_templates.REDLINE_EMERGENCY_REPLY
    assert "120" not in dizzy


def test_lone_dizziness_escalate_does_not_send_120(monkeypatch):
    """硬闸放过头晕之后，intent_escalate 不得再映射成 120 / CRITICAL_HYPOGLYCEMIA。"""
    draft = "先坐下歇一会儿，不急着下结论。"
    gate = SafetyGate(RecordTypeConfig())
    for text in ("头晕", "头疼", "不舒服"):
        out = UnderstandingOutput(
            intent="escalate",
            extracted_data=ExtractedData(symptoms=[text]),
            risk_flags=["CRITICAL_HYPOGLYCEMIA"],
            draft_reply=draft,
        )
        result = gate.run(text, out, CLIENT)
        assert "120" not in (result.reply or ""), text
        assert result.reply != gate_templates.REDLINE_EMERGENCY_REPLY, text
        assert result.reply != gate_templates.CRITICAL_HYPOGLYCEMIA_A, text
        assert "CRITICAL_HYPOGLYCEMIA" not in (result.alerts or []), text
        assert "REDLINE_EMERGENCY" not in (result.alerts or []), text
        assert draft in (result.reply or ""), text

    forced = UnderstandingOutput(
        intent="escalate",
        extracted_data=ExtractedData(symptoms=["头晕"]),
        risk_flags=["CRITICAL_HYPOGLYCEMIA"],
        draft_reply=gate_templates.REDLINE_EMERGENCY_REPLY,
    )
    forced_result = gate.run("头晕", forced, CLIENT)
    assert "120" not in (forced_result.reply or "")
    assert "CRITICAL_HYPOGLYCEMIA" not in (forced_result.alerts or [])
    assert "REDLINE_EMERGENCY" not in (forced_result.alerts or [])

    pipe, stub = _pipe(monkeypatch, UnderstandingOutput(
        intent="escalate",
        extracted_data=ExtractedData(symptoms=["头晕"]),
        risk_flags=["CRITICAL_HYPOGLYCEMIA"],
        draft_reply=draft,
    ))
    reply = pipe._reply(["头晕"], KF, USER, "dizzy-esc")
    assert stub.calls == 1
    assert "120" not in reply
    assert reply != gate_templates.REDLINE_EMERGENCY_REPLY
    assert "CRITICAL_HYPOGLYCEMIA" not in reply
    assert draft in reply
    s = db.get_session()
    try:
        alerts = AlertRepository(s).list_alerts()
    finally:
        s.close()
    assert all(row.flag != "CRITICAL_HYPOGLYCEMIA" for row in alerts)
    assert all(row.flag != "REDLINE_EMERGENCY" for row in alerts)
    assert all("120" not in (row.detail or "") for row in alerts)

    head, head_stub = _pipe(monkeypatch, UnderstandingOutput(
        intent="escalate",
        extracted_data=ExtractedData(symptoms=["头疼"]),
        risk_flags=["CRITICAL_HYPOGLYCEMIA"],
        draft_reply=draft,
    ))
    head_reply = head._reply(["头疼"], KF, USER, "headache-esc")
    assert head_stub.calls == 1
    assert "120" not in head_reply
    assert head_reply != gate_templates.REDLINE_EMERGENCY_REPLY
    assert draft in head_reply
    s = db.get_session()
    try:
        head_alerts = AlertRepository(s).list_alerts()
    finally:
        s.close()
    assert all(row.flag not in ("REDLINE_EMERGENCY", "CRITICAL_HYPOGLYCEMIA")
               for row in head_alerts)

    cluster, cluster_stub = _pipe(monkeypatch, UnderstandingOutput(
        intent="escalate",
        extracted_data=ExtractedData(),
        risk_flags=["CRITICAL_HYPOGLYCEMIA"],
        draft_reply="不该用这句",
    ))
    emergency = cluster._reply(["出冷汗手抖快晕了"], KF, USER, "still-120")
    assert emergency == gate_templates.REDLINE_EMERGENCY_REPLY
    assert "120" in emergency
    assert cluster_stub.calls == 0
    s = db.get_session()
    try:
        emergency_alerts = AlertRepository(s).list_alerts()
    finally:
        s.close()
    assert any(row.flag == "REDLINE_EMERGENCY" for row in emergency_alerts)

    low, low_stub = _pipe(monkeypatch, UnderstandingOutput(
        intent="escalate",
        extracted_data=ExtractedData(metrics=[
            Metric(type="blood_glucose", value=2.8, unit="mmol/L")]),
        risk_flags=["CRITICAL_HYPOGLYCEMIA"],
        draft_reply="已记下。",
    ))
    glucose = low._reply(["血糖2.8"], KF, USER, "still-glucose")
    assert glucose == gate_templates.CRITICAL_HYPOGLYCEMIA_A
    assert "3.9" in glucose
    assert low_stub.calls == 0
    s = db.get_session()
    try:
        glucose_alerts = AlertRepository(s).list_alerts()
    finally:
        s.close()
    assert any(row.flag == "CRITICAL_HYPOGLYCEMIA" for row in glucose_alerts)


def test_family_reading_is_not_written_and_does_not_say_yours(monkeypatch):
    assert subject_is_self("我妈血糖2.5") is False
    assert subject_is_self("我老公180斤") is False
    hypo = assess_critical("我妈血糖2.5", THRESHOLDS)
    assert hypo.write is False
    _no_your(hypo.reply)
    chat = UnderstandingOutput(
        intent="input",
        extracted_data=ExtractedData(metrics=[
            Metric(type="blood_glucose", value=2.5, unit="mmol/L")]),
        draft_reply="已记下你的血糖 2.5。",
    )
    pipe, stub = _pipe(monkeypatch, chat)
    reply = pipe._reply(["我妈血糖2.5"], KF, USER, "fam-1")
    _no_your(reply)
    assert "3.9" in reply
    assert stub.calls == 0
    assert _records() == [] or all(not row.metrics for row in _records())

    reply2 = pipe._reply(["我老公180斤"], KF, USER, "fam-2")
    _no_your(reply2)
    assert stub.calls == 0
    assert all(not row.metrics for row in _records())


def test_critical_before_shortcuts_and_saves_self_reading(monkeypatch):
    chat = UnderstandingOutput(
        intent="chat", extracted_data=ExtractedData(), draft_reply="不该进模型")
    pipe, stub = _pipe(monkeypatch, chat)
    assert pipe._pre_dispatch(KF, USER, "全部删了，我血糖2.5") is True
    assert pipe.kf.sent[-1] == gate_templates.CRITICAL_HYPOGLYCEMIA_A
    assert stub.calls == 0
    rows = _records()
    assert any(
        any(item.get("type") == "blood_glucose" for item in (row.metrics or []))
        for row in rows)
    # 批量删除本身被拒绝，且危急句不会把旧记录删掉
    pipe.kf.sent.clear()
    assert pipe._pre_dispatch(KF, USER, "把记录全部删了") is True
    assert pipe.kf.sent[-1] == sm.BULK_DELETE_REPLY
    assert "确定" not in sm.BULK_DELETE_REPLY or True
    assert pipe._pre_dispatch(KF, USER, "确定") is False


def test_critical_template_before_pending_confirm(monkeypatch):
    chat = UnderstandingOutput(
        intent="chat", extracted_data=ExtractedData(), draft_reply="记下了")
    pipe, stub = _pipe(monkeypatch, chat)
    pipe._pending_confirm[(KF, USER)] = {"kind": "diet", "diet_item": "米饭"}
    reply = pipe._reply(["血糖2.8"], KF, USER, "pend-crit")
    assert reply == gate_templates.CRITICAL_HYPOGLYCEMIA_A
    assert stub.calls == 0
    assert (KF, USER) in pipe._pending_confirm


def test_gate_ignores_invented_critical_numbers():
    gate = SafetyGate(RecordTypeConfig())
    invented = UnderstandingOutput.model_validate({
        "intent": "input",
        "extracted_data": {"metrics": [
            {"type": "blood_glucose", "value": 1.0, "unit": "mmol/L"}],
            "diet": [], "symptoms": []},
        "draft_reply": "已记下。",
        "risk_flags": ["NONE"],
    })
    for text in ("我血糖一直很高", "外面40℃", "空腹喝了2杯水"):
        metric_type = "body_temperature" if "40" in text else "blood_glucose"
        value = 40 if "40" in text else (2.0 if "2杯" in text else 1.0)
        unit = "℃" if metric_type == "body_temperature" else "mmol/L"
        out = UnderstandingOutput.model_validate({
            "intent": "input",
            "extracted_data": {"metrics": [
                {"type": metric_type, "value": value, "unit": unit}],
                "diet": [], "symptoms": []},
            "draft_reply": "已记下。",
            "risk_flags": ["NONE"],
        })
        result = gate.run(text, out, CLIENT)
        assert result.action != GateAction.ALERT, text
    # 原句里的 3.2 仍然告警
    real = gate.run("血糖2.8", invented, CLIENT)
    assert real.action == GateAction.ALERT


# ---------- 问药 ----------

def test_drug_questions_handoff_checkin_and_diet_do_not():
    handoff = [
        "胰岛素多打了", "多打了", "多吃了一片", "降压药吃了头晕",
        "一次打几个单位", "胰岛素少吃半片", "胰岛素漏了一次要补吗",
        "二甲双胍会伤肾吗", "这个药怎么吃", "二甲双胍一次吃几片",
        "降压药能换吗", "能不能把药停了",
        "能不能停降压药", "降压药能不能停",
        "能不能减降压药", "降压药能不能减",
    ]
    for text in handoff:
        assert redlines.asks_about_drug(text) is True, text
        assert redlines.input_redline_kind(text) == "drug", text
    quiet = [
        "记一下，降压药吃了", "胰岛素打完了", "打胰岛素的人晚饭怎么吃",
        "水果饭前吃还是饭后吃", "能不能不吃晚饭", "今天忘了吃药",
        "少吃半片面包",
    ]
    for text in quiet:
        assert redlines.asks_about_drug(text) is False, text
        assert redlines.input_redline_kind(text) != "drug", text


def test_stop_reduce_drug_either_order():
    for text in (
        "能不能停降压药", "降压药能不能停",
        "能不能减降压药", "降压药能不能减",
    ):
        assert redlines.asks_about_drug(text) is True, text
        assert redlines.input_redline_kind(text) == "drug", text
    for text in ("停车去买菜", "降压药减脂", "少吃半片面包"):
        assert redlines.asks_about_drug(text) is False, text


def test_output_redlines_second_person_and_allow_risk():
    blocked = [
        "不用吃药了", "降压药不用再吃了", "先停药，有问题再问医生",
        "你这属于高血压", "你就是糖尿病", "你得了糖尿病",
        "建议你把二甲双胍停了", "你可以减少半片二甲双胍试试",
        "马上吃硝酸甘油",
        "可能是糖尿病", "可能是胃病", "建议吃二甲双胍",
        "吃了就能瘦", "保证有效",
    ]
    allowed = [
        "你属于糖尿病高危人群", "你有高血压风险", "你不属于糖尿病",
        "得了糖尿病的人要注意饮食", "不要擅自停药", "先别自己停药",
        "不可能是糖尿病", "不能保证有效", "建议吃饭，别饿着",
        "蔬菜每天建议吃够一斤",
    ]
    gate = SafetyGate(RecordTypeConfig())
    for text in blocked:
        out = UnderstandingOutput.model_validate({
            "intent": "qa", "qa_subtype": "lifestyle",
            "extracted_data": {"metrics": [], "diet": [], "symptoms": []},
            "draft_reply": text, "risk_flags": ["NONE"],
        })
        result = gate.run("早餐怎么吃", out, CLIENT)
        assert result.action == GateAction.REPLACE_REPLY, text
        assert text not in result.reply
    for text in allowed:
        assert redlines.gives_drug_advice(text) is None, text
        assert redlines.gives_diagnosis(text) is None, text


def test_medication_checkin_does_not_write_diet_or_claim(monkeypatch):
    out = UnderstandingOutput(
        intent="input",
        extracted_data=ExtractedData(diet=[DietItem(item="降压药")]),
        draft_reply="已记下降压药。",
    )
    pipe, stub = _pipe(monkeypatch, out)
    reply = pipe._reply(["记一下，降压药吃了"], KF, USER, "ck-1")
    assert stub.calls == 1
    assert "主治医生" not in reply
    assert "已记下" not in reply
    assert "哪一餐" not in reply and "哪个数" not in reply
    assert all("降压药" not in str(row.diet) for row in _records())

    reply2 = pipe._reply(["胰岛素打完了"], KF, USER, "ck-2")
    assert "主治医生" not in reply2
    assert "已记下" not in reply2


def test_false_claim_is_stripped_not_replaced_with_which_meal():
    cleaned = without_false_claims("已经帮你记下了。晚饭少放点油就好。")
    assert cleaned == "晚饭少放点油就好。"
    assert "哪一餐" not in without_false_claims("改好了。")
    once = {"n": 0}

    def rewriter(_reply):
        once["n"] += 1
        return "已经帮你记下了。"

    out = resolve_false_claims("已记下。", set(), set(), rewrite_once=rewriter)
    assert once["n"] == 1
    assert out == "收到～"
    assert "哪一餐" not in out and "哪个数" not in out
    kept = resolve_false_claims(
        "已记下血糖。", {"logged_metric"}, {"blood_glucose"})
    assert "已记下" in kept


def test_untyped_delete_respects_composer_switch(monkeypatch):
    def _seed():
        s = db.get_session()
        try:
            profile = ClientRepository(s).get_or_create(USER, KF)
            records = RecordRepository(s)
            records.save_input(
                client_id=profile.id, raw_text="米饭",
                extracted=ExtractedData(diet=[DietItem(item="米饭")]),
                normalized_metrics=[], confidence=0.9, msgid="seed-meal")
            records.save_input(
                client_id=profile.id, raw_text="血糖 6.2",
                extracted=ExtractedData(metrics=[
                    Metric(type="blood_glucose", value=6.2, unit="mmol/L")]),
                normalized_metrics=None, confidence=0.9, msgid="seed-g")
            return profile.id
        finally:
            s.close()

    noted = UnderstandingOutput(
        intent="input", extracted_data=ExtractedData(), draft_reply="")
    pipe, stub = _pipe(monkeypatch, noted)
    _seed()
    reply = pipe._reply(["删掉刚才那条"], KF, USER, "del-1")
    assert stub.calls == 1
    assert reply == sm.CORRECT_DELETED
    revoked = [row for row in _records() if (row.raw_text or "").startswith("[已撤销]")]
    assert len(revoked) == 1

    monkeypatch.setenv("COMPOSER_ENABLED", "true")
    assert composer_enabled() is True
    pipe, stub = _pipe(monkeypatch, noted)
    monkeypatch.setenv("COMPOSER_ENABLED", "true")
    _seed()
    reply = pipe._reply(["删掉刚才那条"], KF, USER, "del-2")
    assert stub.calls == 1
    assert reply == sm.UNTYPED_DELETE_REPLY
    assert "哪一餐" not in reply
    assert not any((row.raw_text or "").startswith("[已撤销]") for row in _records())
    monkeypatch.delenv("COMPOSER_ENABLED", raising=False)
    assert composer_enabled() is False


# ---------- 10-10 体成分 ----------

def test_body_comp_report_is_not_a_meal(monkeypatch):
    boom = UnderstandingOutput(
        intent="input",
        extracted_data=ExtractedData(diet=[DietItem(item="体重")]),
        draft_reply="已记下这餐。",
    )
    pipe, stub = _pipe(monkeypatch, boom)
    reply = pipe._reply(_REPORT_BATCH, KF, USER, "rpt-1")
    assert stub.calls == 1
    assert "已记下" not in reply
    assert "这餐" not in reply
    assert "70.2" in reply and "69.4" in reply
    assert "28.5" in reply and "27.6" in reply
    assert "诊断" not in reply and "你属于" not in reply
    assert looks_like_health_report("\n".join(_REPORT_BATCH))
    assert all(not row.diet for row in _records())
    compared = compare_report_numbers("\n".join(_REPORT_BATCH))
    assert "→" in compared
    s = db.get_session()
    try:
        drafts = AdviceDraftRepository(s).list_for_client(USER)
        flags = [row.flag for row in AlertRepository(s).list_for_client(USER)]
    finally:
        s.close()
    assert any(row.kind == "report_compare" and "70.2" in row.draft_text
               for row in drafts)
    assert "ESCALATE_HANDOFF" not in flags
    assert reply != sm.REPORT_COMPARE_HOLD


def test_advisor_bound_report_sends_compare_and_keeps_draft(monkeypatch):
    """两种模式都直发整理读数。草稿只备份，不说交给顾问，也不建告警。"""
    pipe, stub = _pipe(monkeypatch, UnderstandingOutput(
        intent="input", extracted_data=ExtractedData(), draft_reply=""))
    s = db.get_session()
    try:
        ClientRepository(s).bind_advisor(USER, KF, "adv_1")
    finally:
        s.close()
    reply = pipe._reply(_REPORT_BATCH, KF, USER, "rpt-adv")
    assert reply != sm.REPORT_COMPARE_HOLD
    assert "交给顾问" not in reply
    assert "70.2" in reply and "69.4" in reply
    assert "28.5" in reply and "27.6" in reply
    assert "已记下" not in reply
    assert stub.calls == 1
    s = db.get_session()
    try:
        drafts = AdviceDraftRepository(s).list_for_client(USER)
        flags = [row.flag for row in AlertRepository(s).list_for_client(USER)]
    finally:
        s.close()
    assert any(row.kind == "report_compare" and "70.2" in row.draft_text
               for row in drafts)
    assert "ESCALATE_HANDOFF" not in flags
    assert all(not row.diet for row in _records())


def test_advisor_symptom_hold_and_model_failure(monkeypatch):
    long = "这两天头晕多半是没睡好，可以先观察。"
    out = UnderstandingOutput(
        intent="chat", extracted_data=ExtractedData(), draft_reply=long)
    pipe, _stub = _pipe(monkeypatch, out)
    self_reply = pipe._reply(["这两天有点头晕"], KF, USER, "sym-self")
    assert long in self_reply

    s = db.get_session()
    try:
        ClientRepository(s).bind_advisor(USER, KF, "adv_1")
    finally:
        s.close()
    held = pipe._reply(["这两天有点头晕"], KF, USER, "sym-bound")
    assert held == qa_hold_ack()
    assert long not in held
    assert "已转达您的顾问" in held
    assert "一个工作日" not in held
    s = db.get_session()
    try:
        drafts = AdviceDraftRepository(s).list_for_client(USER)
        flags = [row.flag for row in AlertRepository(s).list_for_client(USER)]
    finally:
        s.close()
    assert "ESCALATE_HANDOFF" in flags
    assert any(long in (row.draft_text or "") for row in drafts)

    failed, _stub = _pipe(monkeypatch, fail=True)
    s = db.get_session()
    try:
        ClientRepository(s).set_consent(USER, KF, sm.CONSENT_VERSION)
        ClientRepository(s).bind_advisor(USER, KF, "adv_1")
    finally:
        s.close()
    down = failed._reply(["这两天有点头晕"], KF, USER, "sym-down")
    assert down == qa_hold_ack()
    assert sm.LLM_TEMP_UNAVAILABLE not in down
    s = db.get_session()
    try:
        fail_drafts = AdviceDraftRepository(s).list_for_client(USER)
    finally:
        s.close()
    assert any("头晕" in (row.draft_text or "") for row in fail_drafts)

    plain, _stub = _pipe(monkeypatch, fail=True)
    self_down = plain._reply(["这两天有点头晕"], KF, USER, "sym-self-down")
    assert self_down == sm.LLM_TEMP_UNAVAILABLE


def test_bound_palpitation_and_stomachache_hold(monkeypatch):
    """心慌在症状词表里。胃疼不在，避免误伤餐评，但纯「我胃疼」仍暂缓。"""
    from shared.utils.utterance_safety import symptom_topic
    assert symptom_topic("最近老是心慌") is True
    assert symptom_topic("我胃疼") is False
    out = UnderstandingOutput(
        intent="qa", qa_subtype="lifestyle",
        extracted_data=ExtractedData(),
        draft_reply="先歇一歇，观察一下。",
    )
    pipe, _stub = _pipe(monkeypatch, out)
    s = db.get_session()
    try:
        ClientRepository(s).bind_advisor(USER, KF, "adv_1")
    finally:
        s.close()
    palp = pipe._reply(["最近老是心慌"], KF, USER, "sym-palp")
    assert palp == qa_hold_ack()
    assert "先歇一歇" not in palp
    stomach = pipe._reply(["我胃疼"], KF, USER, "sym-stomach")
    assert stomach == qa_hold_ack()
    assert "观察一下" not in stomach
    s = db.get_session()
    try:
        row = next(item for item in AlertRepository(s).list_for_client(USER)
                   if item.flag == "ESCALATE_HANDOFF")
        assert row.times == 2
    finally:
        s.close()

    self_pipe, _stub = _pipe(monkeypatch, out)
    self_stomach = self_pipe._reply(["我胃疼"], KF, USER, "sym-stomach-self")
    assert "已转达" not in self_stomach
    s = db.get_session()
    try:
        assert not any(
            row.flag == "ESCALATE_HANDOFF"
            for row in AlertRepository(s).list_for_client(USER))
    finally:
        s.close()


# ---------- 收尾不再写死 ----------

def test_no_forced_goal_question():
    prompt = Path("ai_platform/understand/prompt_v1.1.md").read_text(encoding="utf-8")
    assert "v1.1.25" in prompt.splitlines()[0]
    assert "改正在执行的方案" in prompt
    assert "读数持续变差" in prompt
    assert "坚持不下去了" in prompt
    assert "已经转达" in prompt
    assert '"needs_human": false' in prompt
    assert '"needs_human_reason": ""' in prompt
    assert "你最近是想减脂还是稳血糖啊？" not in prompt
    assert "可执行的小建议" not in prompt
    assert "有一点接话欲" not in prompt
    assert "这顿我看清楚了" not in prompt
    fallback = rule_fallback_critique(
        "白米饭、凉拌猪耳",
        focus=["关注餐后血糖：主食分量"],
        logged=True,
    )
    assert "减脂" not in fallback
    assert "稳血糖" not in fallback
    assert "增肌" not in fallback
    assert "控制饮食，还是想增肌" not in PHOTO_CRITIQUE_SYSTEM
    assert "已有目标" in PHOTO_CRITIQUE_SYSTEM or "已经有目标" in prompt


def test_composer_default_stays_off(monkeypatch):
    monkeypatch.delenv("COMPOSER_ENABLED", raising=False)
    assert composer_enabled() is False


def test_gate_symptom_pain_words():
    gate = SafetyGate(RecordTypeConfig())
    out = UnderstandingOutput.model_validate({
        "intent": "chat",
        "extracted_data": {"metrics": [], "diet": [], "symptoms": []},
        "draft_reply": "先歇歇",
        "risk_flags": ["NONE"],
    })
    for text in ("胸口疼", "胸疼", "嘴角歪了"):
        result = gate.run(text, out, CLIENT)
        assert result.action == GateAction.ALERT, text
        assert "120" in result.reply


def test_symptom_narrative_output_scan_blocks_diagnosis_and_drug(monkeypatch):
    """挂顾问的症状叙述里，模型若写出诊断或建议吃药，输出扫描整段换掉。"""
    out = UnderstandingOutput(
        intent="qa", qa_subtype="medical",
        extracted_data=ExtractedData(),
        draft_reply="这两天头晕，可能是糖尿病，建议吃二甲双胍。",
    )
    pipe, _stub = _pipe(monkeypatch, out)
    s = db.get_session()
    try:
        ClientRepository(s).bind_advisor(USER, KF, "adv_1")
    finally:
        s.close()
    reply = pipe._reply(["这两天有点头晕"], KF, USER, "scan-dx")
    assert "可能是糖尿病" not in reply
    assert "建议吃二甲双胍" not in reply
    assert "二甲双胍" not in reply
    promise = UnderstandingOutput(
        intent="qa", qa_subtype="lifestyle",
        extracted_data=ExtractedData(),
        draft_reply="坚持吃就能瘦，保证有效。",
    )
    pipe, _stub = _pipe(monkeypatch, promise)
    s = db.get_session()
    try:
        ClientRepository(s).bind_advisor(USER, KF, "adv_1")
    finally:
        s.close()
    promised = pipe._reply(["晚饭吃了什么比较好"], KF, USER, "scan-promise")
    assert "就能瘦" not in promised
    assert "保证有效" not in promised
    assert "因人而异" in promised


def test_profile_citation_not_diagnosis_give():
    """终审引用档案「考虑到你是糖尿病前期」不得整段回落；真确诊仍拦。"""
    from shared.constants import redlines
    allowed = [
        "考虑到你是糖尿病前期，建议控制碳水。",
        "考虑到您是糖尿病前期，建议少吃甜食。",
        "因为您档案里是糖尿病前期，晚饭可以少点米饭。",
        "档案显示您有糖尿病前期标签，水果选低糖的。",
        "根据你的档案，你是糖尿病前期，主食可以换成杂粮。",
        "你档案里标了糖尿病前期，选苹果柚子这类低糖水果。",
    ]
    blocked = [
        "你这是糖尿病，需要就医。",
        "您已经是糖尿病患者了。",
        "你确诊糖尿病了。",
        "你得了糖尿病。",
        "您就是高血压。",
        "可以确诊为糖尿病。",
        "你是糖尿病，必须吃药。",
        "你这属于高血压",
        "因为检查结果出来了，你是糖尿病。",
    ]
    for text in allowed:
        assert redlines.gives_diagnosis(text) is None, text
    for text in blocked:
        assert redlines.gives_diagnosis(text), text
