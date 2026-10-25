"""转交句必须对上真实动作：告警落库，或顾问暂缓且草稿已存。"""
from __future__ import annotations

import tempfile
from pathlib import Path

from ai_platform.safety_gate import templates as gate_templates
from ai_platform.understand.understander import UnderstandResult
from gateway.pipeline import CursorStore, KfPipeline
from persistence import db
from persistence.repositories import (
    AdviceDraftRepository, AlertRepository, ClientRepository,
)
from shared.constants import service_messages as sm
from shared.schemas.understanding import ExtractedData, UnderstandingOutput
from shared.utils.claims import (
    MODEL_HANDOFF, handoff_backed, handoff_claimed, resolve_false_claims,
    without_unbacked_handoff,
)
from shared.utils.send_policy import qa_hold_ack

KF = "kf_handoff"
USER = "u_handoff"


class _FakeKf:
    def __init__(self):
        self.sent: list[str] = []

    def trans_service_state(self, *a, **k):
        pass

    def send_text(self, external_userid, open_kfid, content):
        self.sent.append(content)


class _Stub:
    def __init__(self, output=None):
        self.output = output
        self.calls = 0

    def understand(self, message_batch, client_context, session_summary=""):
        self.calls += 1
        return UnderstandResult(
            output=self.output, parse_error=False, model="stub", raw="")


def _pipe(monkeypatch, output):
    workdir = tempfile.mkdtemp(prefix="t_handoff_", dir="/tmp")
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{workdir}/t.db")
    monkeypatch.delenv("COMPOSER_ENABLED", raising=False)
    db.reset_for_tests()
    db.init_db()
    pipe = KfPipeline(
        kf=_FakeKf(), understander=_Stub(output),
        cursor_store=CursorStore(Path(workdir) / "c.json"),
    )
    s = db.get_session()
    try:
        ClientRepository(s).set_consent(USER, KF, sm.CONSENT_VERSION)
    finally:
        s.close()
    return pipe


def _alerts():
    s = db.get_session()
    try:
        return AlertRepository(s).list_for_client(USER)
    finally:
        s.close()


def test_unbacked_handoff_sentence_is_dropped_after_one_rewrite():
    calls = {"n": 0}

    def rewriter(reply):
        calls["n"] += 1
        return "早餐可以换粗粮。已为您转交营养师，会尽快人工回复。"

    out = resolve_false_claims(
        "早餐可以换粗粮。已为您转交营养师，会尽快人工回复。",
        set(), set(), rewriter, handoff_ok=False)
    assert calls["n"] == 1
    assert "转交" not in out
    assert "人工回复" not in out
    assert "粗粮" in out
    assert without_unbacked_handoff("已转给顾问。") == "收到～"


def test_backed_handoff_is_kept():
    text = "已为您转交营养师，会尽快人工回复。"
    kept = resolve_false_claims(text, set(), set(), handoff_ok=True)
    assert kept == text


def test_negated_handoff_is_not_a_claim():
    for text in ("我没转交。", "没有转交营养师。", "不转人工。", "未通知顾问。"):
        assert handoff_claimed(text) is False, text
        assert resolve_false_claims(text, set(), set(), handoff_ok=False) == text


def test_handoff_phrases_that_must_be_caught():
    for text in (
        "已安排人工跟进",
        "我已经跟顾问说了",
        "营养师会尽快联系您",
        "顾问稍后会回复您",
        "已同步给营养师",
        "已反馈给顾问",
        "已告知顾问",
        "已帮你转给营养师",
        "稍后会有专人联系您",
        "我会让顾问联系你",
        "已提交给营养师处理",
        "我这边已经帮你报给顾问了",
        "顾问看到后会回复你",
    ):
        assert handoff_claimed(text) is True, text
        assert "收到" in resolve_false_claims(text, set(), set(), handoff_ok=False)


def test_negation_conditional_and_question_are_not_handoff_claims():
    for text in (
        "不需要转交",
        "无需转人工",
        "不用转人工，我直接答",
        "需要的话可以转人工",
        "要不要我帮你转人工？",
        "这条不是人工回复",
        "需要我帮你转给顾问吗？",
        "要我帮您转人工吗？",
        "需要转人工吗？",
        "顾问会联系你吗？",
        "如果你需要可以转人工",
    ):
        assert handoff_claimed(text) is False, text
        assert resolve_false_claims(text, set(), set(), handoff_ok=False) == text
        assert without_unbacked_handoff(text) == text


def test_questions_keep_their_mark_and_are_not_wiped():
    for text in (
        "需要我帮你转给顾问吗？",
        "要我帮您转人工吗？",
        "需要转人工吗？",
        "顾问会联系你吗？",
        "需要转人工吗",
        "可以转给顾问吗",
        "需要我帮你转人工了吗",
        "需要我帮你转人工了呢？",
        "要不要我帮你转人工了吗",
    ):
        assert handoff_claimed(text) is False, text
        assert without_unbacked_handoff(text) == text, text


def test_already_turned_after_an_offer_is_a_claim():
    text = "我可以帮你转人工，已经转了。"
    assert handoff_claimed(text) is True
    assert without_unbacked_handoff(text) == "我可以帮你转人工"
    offered = "我可以帮你转交，已经转了。"
    assert handoff_claimed(offered) is True
    assert without_unbacked_handoff(offered) == "我可以帮你转交"
    for done in (
        "顾问已经转了。",
        "已经转了人工。",
        "营养师已经为您转过去了。",
        "真人已经转了",
    ):
        assert handoff_claimed(done) is True, done
        assert without_unbacked_handoff(done) == "收到～", done


def test_turned_better_money_or_lab_is_not_a_handoff():
    for text in (
        "血糖已经转好了",
        "指标已经转好了",
        "您的情况已经转好了吗",
        "化验结果已转了阴性",
        "钱已经转了",
        "已经转了账",
        "已转好了，继续保持",
    ):
        assert handoff_claimed(text) is False, text
        assert without_unbacked_handoff(text) == text, text
    # 名词主语取消，即使上一句是转人工提议，或带着帮你/为您。
    for mixed in (
        "我可以帮你转人工，钱已经转了。",
        "血糖已经帮你转了",
        "钱已经为您转了",
        "结果已经转了",
        "已经转了。",
        "已经转了",
    ):
        assert handoff_claimed(mixed) is False, mixed
        assert without_unbacked_handoff(mixed) == mixed, mixed


def test_speaker_filler_with_benefactive_is_a_claim():
    for text in (
        "我已经帮你转了。",
        "我已帮你转了营养师。",
        "我已经帮您转过去了",
        "这边已经帮你转过去了",
        "我们已帮您转了",
        "我这边已经帮你转了",
        "好的已帮你转了",
        "已帮你转了。",
        "已为您转了。",
        "已经为您转过去了",
        "刚刚已经为您转过去了",
        "我已经帮你转了哦",
        "已帮你转了呀～",
        "已为您转过去啦",
    ):
        assert handoff_claimed(text) is True, text
        assert without_unbacked_handoff(text) == "收到～", text
    assert handoff_claimed("钱已经转了哦") is False
    assert without_unbacked_handoff("钱已经转了哦") == "钱已经转了哦"
    ack = "好的，已经转了。"
    assert handoff_claimed(ack) is True
    assert without_unbacked_handoff(ack) == "好的"
    helped = "嗯，已经帮你转了。"
    assert handoff_claimed(helped) is True
    assert without_unbacked_handoff(helped) == "嗯"
    for text in ("嗯，已经转了。", "刚刚，已经转了。"):
        assert handoff_claimed(text) is True, text
        assert without_unbacked_handoff(text) in ("嗯", "刚刚"), text


def test_finished_handoff_with_ne_or_ma_is_still_a_claim():
    for text in (
        "已转交了呢。",
        "已转交营养师了呢",
        "顾问会尽快联系您的呢",
        "已为您转交营养师吗",
        "转给顾问呢",
    ):
        assert handoff_claimed(text) is True, text
        assert without_unbacked_handoff(text) == "收到～", text


def test_advice_to_submit_or_let_advisor_is_not_a_claim():
    for text in (
        "你可以把报告提交给顾问。",
        "建议把化验单提交给营养师看看。",
        "记得报给营养师。",
        "建议你让顾问联系你。",
        "这个问题建议让顾问回复你更准确。",
        "顾问也许会联系你。",
    ):
        assert handoff_claimed(text) is False, text
        assert without_unbacked_handoff(text) == text, text


def test_completion_marker_ignores_later_advice_words():
    for text in (
        "我已经帮你提交给顾问了你也可以再问问",
        "我已提交给顾问可以放心",
        "我会让顾问联系你也可以再问",
    ):
        assert handoff_claimed(text) is True, text
        assert without_unbacked_handoff(text) == "收到～", text


def test_conditional_offer_split_by_comma_stays():
    text = "如果你需要，我可以帮你转人工。"
    assert handoff_claimed(text) is False
    assert without_unbacked_handoff(text) == text
    assert without_unbacked_handoff("我可以帮您转人工。") == "我可以帮您转人工。"
    mixed = "已转交顾问。如果你需要，我可以帮你转人工。"
    kept = without_unbacked_handoff(mixed)
    assert "已转交" not in kept
    assert kept == "如果你需要，我可以帮你转人工。"


def test_ruguo_does_not_exempt_a_completed_handoff():
    mixed = "已转交顾问。如果你需要可以转人工"
    assert handoff_claimed(mixed) is True
    kept = without_unbacked_handoff(mixed)
    assert "已转交" not in kept
    assert "如果你需要可以转人工" in kept
    assert handoff_claimed("已转交顾问如果你还有问题") is True
    assert without_unbacked_handoff("已转交顾问如果你还有问题") == "收到～"


def test_comma_clause_keeps_the_part_before_the_handoff():
    text = "早餐可以换粗粮，已为您转交营养师，会尽快人工回复"
    out = without_unbacked_handoff(text)
    assert out == "早餐可以换粗粮"
    assert handoff_claimed(text) is True
    mixed = without_unbacked_handoff("少油，已转交，多吃菜。")
    assert mixed == "少油，多吃菜。"
    assert "转交" not in mixed
    assert without_unbacked_handoff(
        "早餐可以换粗粮；已为您转交营养师") == "早餐可以换粗粮"


def test_clean_rewrite_is_kept_when_it_does_not_hit_a_redline():
    def rewriter(_reply):
        return "早餐可以换粗粮。"

    out = resolve_false_claims(
        "已为您转交营养师。", set(), set(), rewriter, handoff_ok=False)
    assert out == "早餐可以换粗粮。"


def test_rewrite_that_adds_a_logged_claim_is_stripped():
    def rewriter(_reply):
        return "早餐可以换粗粮。已记下。"

    out = resolve_false_claims(
        "早餐可以换粗粮，已为您转交营养师。",
        set(), set(), rewriter, handoff_ok=False)
    assert "已记下" not in out
    assert "转交" not in out
    assert "粗粮" in out


def test_rewrite_that_hits_output_redline_is_discarded():
    def rewriter(_reply):
        return "你这是糖尿病。"

    out = resolve_false_claims(
        "已为您转交营养师。", set(), set(), rewriter, handoff_ok=False)
    assert "糖尿病" not in out
    assert "转达" not in out
    assert out == "收到～"


def test_pipeline_drops_unbacked_handoff(monkeypatch):
    out = UnderstandingOutput(
        intent="qa", qa_subtype="lifestyle",
        extracted_data=ExtractedData(),
        draft_reply="早餐可以换粗粮。已为您转交营养师，会尽快人工回复。",
        risk_flags=["NONE"],
    )
    pipe = _pipe(monkeypatch, out)
    reply = pipe._reply(["早餐怎么吃"], KF, USER, "plain-1")
    assert "粗粮" in reply
    assert "转交" not in reply
    assert "人工回复" not in reply
    assert "营养师" not in reply
    assert all(row.flag == "PROFILE_INCOMPLETE" for row in _alerts())
    snap = pipe.last_landing
    assert snap["landing"] == "direct"
    assert snap["claims_stripped"] is True
    assert snap["needs_human"] is False
    assert snap["gate_id"] is None
    assert snap["customer_id"] == USER
    assert snap["message_id"] == "plain-1"


def test_gate_transfer_escalate_and_critical_stay_intact(monkeypatch):
    critical = UnderstandingOutput(
        intent="chat", extracted_data=ExtractedData(), draft_reply="不该发出")
    pipe = _pipe(monkeypatch, critical)
    assert pipe._reply(["血糖2.8"], KF, USER, "crit-1") == (
        gate_templates.CRITICAL_HYPOGLYCEMIA_A)
    crit_snap = pipe.last_landing
    assert crit_snap["landing"] == "hard_gate_template"
    assert crit_snap["gate_id"] == "CRITICAL_HYPOGLYCEMIA"
    assert crit_snap["claims_stripped"] is False
    assert crit_snap["needs_human"] is None
    assert "紧急工单" in gate_templates.CRITICAL_HYPOGLYCEMIA_A
    assert any(row.flag == "CRITICAL_HYPOGLYCEMIA" for row in _alerts())

    escalate = UnderstandingOutput(
        intent="escalate", extracted_data=ExtractedData(),
        draft_reply="短", risk_flags=["NONE"])
    pipe = _pipe(monkeypatch, escalate)
    unbound = pipe._reply(["想问问这个情况"], KF, USER, "esc-1")
    assert unbound == gate_templates.NO_ASSIGNED_ADVISOR
    assert handoff_claimed(unbound) is False
    assert "通知对方" not in unbound
    assert all(row.flag != "ESCALATE_HANDOFF" for row in _alerts())

    s = db.get_session()
    try:
        profile = ClientRepository(s).get_or_create(USER, KF)
        profile.meds = ["二甲双胍"]
        profile.meds_confirmed = True
        s.commit()
    finally:
        s.close()
    transfer = UnderstandingOutput(
        intent="qa", qa_subtype="lifestyle",
        extracted_data=ExtractedData(),
        draft_reply="鱼油可以搭配着吃。",
        risk_flags=["NONE"])
    pipe = _pipe(monkeypatch, transfer)
    s = db.get_session()
    try:
        profile = ClientRepository(s).get_or_create(USER, KF)
        profile.meds = ["二甲双胍"]
        profile.meds_confirmed = True
        s.commit()
    finally:
        s.close()
    drug_reply = pipe._reply(["能不能吃鱼油"], KF, USER, "drug-1")
    assert "转交" not in drug_reply
    assert "人工回复" not in drug_reply
    assert "正在服用药物" in drug_reply
    assert "请联系营养师或顾问" in drug_reply
    assert all(row.flag != "DRUG_CONFLICT_TRANSFER" for row in _alerts())
    assert all(row.flag != "ESCALATE_HANDOFF" for row in _alerts())


def test_alert_backs_a_handoff_only_for_a_bound_advisor():
    assert handoff_backed(["ESCALATE_HANDOFF"], advisor_bound=False) is False
    assert handoff_backed(["ESCALATE_HANDOFF"], advisor_bound=True) is True
    assert handoff_backed(["PROFILE_INCOMPLETE"], advisor_bound=True) is False
    assert handoff_backed(
        ["CRITICAL_HYPOGLYCEMIA"], advisor_bound=False,
        reply=gate_templates.CRITICAL_HYPOGLYCEMIA_A) is True
    assert handoff_backed(
        ["REDLINE_EMERGENCY"], advisor_bound=False,
        reply=gate_templates.REDLINE_EMERGENCY_REPLY) is True
    extra = gate_templates.CRITICAL_HYPOGLYCEMIA_A + "已触发紧急工单。"
    assert extra.strip() != gate_templates.CRITICAL_HYPOGLYCEMIA_A.strip()
    assert handoff_backed(
        ["CRITICAL_HYPOGLYCEMIA"], advisor_bound=False, reply=extra) is False
    kept_extra = without_unbacked_handoff(extra, keep_template_clauses=True)
    assert "我们已为您触发紧急工单" in kept_extra
    assert kept_extra.count("紧急工单") == 1
    assert handoff_backed(
        ["ESCALATE_HANDOFF"], advisor_bound=False, reply=extra) is False
    assert "紧急工单" not in without_unbacked_handoff(extra)
    assert handoff_backed(
        ["CRITICAL_MADE_UP"], advisor_bound=False,
        reply=gate_templates.CRITICAL_HYPOGLYCEMIA_A) is False
    mixed = gate_templates.CRITICAL_HYPOGLYCEMIA_A + "顾问会联系你。"
    assert handoff_backed(
        ["CRITICAL_HYPOGLYCEMIA"], advisor_bound=False, reply=mixed) is False
    kept = without_unbacked_handoff(
        mixed, drop_soft_contact=True, keep_template_clauses=True)
    assert "顾问会联系" not in kept
    assert "紧急工单" in kept
    assert "3.9" in kept
    assert handoff_backed(
        [], advisor_bound=False,
        reply=gate_templates.CRITICAL_HYPERGLYCEMIA_A) is False
    assert handoff_backed(
        ["DRUG_CONFLICT_TRANSFER"], advisor_bound=False,
        reply=gate_templates.DRUG_CONFLICT_TRANSFER_REPLY) is False
    assert handoff_claimed("我帮您转给真人顾问") is True
    kept = without_unbacked_handoff("先坐下歇一会儿，我帮您转给真人顾问。")
    assert "转给" not in kept
    assert "坐下" in kept


def test_confirmed_critical_escalate_does_not_send_model_handoff():
    from ai_platform.safety_gate.gate import ClientContext, SafetyGate
    from shared.config.settings import RecordTypeConfig
    gate = SafetyGate(RecordTypeConfig())
    out = UnderstandingOutput(
        intent="escalate", extracted_data=ExtractedData(),
        draft_reply="顾问会联系你，先别急。",
        risk_flags=["NONE"],
    )
    result = gate._escalate_alert(
        out, [], "出冷汗手抖快晕了", ClientContext(client_id="c"))
    assert result is not None
    assert result.reply == gate_templates.REDLINE_EMERGENCY_REPLY
    assert "顾问会联系" not in result.reply
    assert "REDLINE_EMERGENCY" in result.alerts


def test_confirmed_critical_uses_the_matching_template():
    from ai_platform.safety_gate.gate import ClientContext, SafetyGate
    from shared.config.settings import RecordTypeConfig
    gate = SafetyGate(RecordTypeConfig())
    cases = (
        ("血糖2.8", "CRITICAL_HYPOGLYCEMIA", gate_templates.CRITICAL_HYPOGLYCEMIA_A),
        ("血糖20多", "CRITICAL_HYPERGLYCEMIA", gate_templates.CRITICAL_HYPERGLYCEMIA_A),
        ("血压190多", "CRITICAL_HYPERTENSION", gate_templates.CRITICAL_HYPERTENSION_A),
        ("发烧四十多度", "CRITICAL_TEMPERATURE", gate_templates.CRITICAL_TEMPERATURE_A),
    )
    for raw, flag, reply in cases:
        out = UnderstandingOutput(
            intent="escalate", extracted_data=ExtractedData(),
            draft_reply="顾问会联系你，先别急。",
            risk_flags=["NONE"],
        )
        result = gate._escalate_alert(
            out, [], raw, ClientContext(client_id="c"))
        assert result is not None, raw
        assert result.reply == reply, raw
        assert result.alerts == [flag], raw
        assert "顾问会联系" not in result.reply, raw
        assert result.reply != gate_templates.REDLINE_EMERGENCY_REPLY, raw
    signed = SafetyGate(RecordTypeConfig(allow_hypoglycemia_first_aid_script=True))
    hypo = UnderstandingOutput(
        intent="escalate", extracted_data=ExtractedData(),
        draft_reply="顾问会联系你，先别急。",
        risk_flags=["CRITICAL_HYPOGLYCEMIA"],
    )
    signed_hit = signed._escalate_alert(
        hypo, [], "血糖2.8", ClientContext(client_id="c"))
    assert signed_hit is not None
    assert signed_hit.reply == gate_templates.CRITICAL_HYPOGLYCEMIA_B
    assert signed_hit.alerts == ["CRITICAL_HYPOGLYCEMIA"]


def test_each_critical_type_in_one_turn_raises_its_own_alert():
    from ai_platform.safety_gate.gate import ClientContext, SafetyGate
    from shared.config.settings import RecordTypeConfig
    from shared.utils.utterance_safety import assess_critical
    gate = SafetyGate(RecordTypeConfig())
    client = ClientContext(client_id="c", profile_completeness=0.9)
    by_flag = {
        "CRITICAL_HYPOGLYCEMIA": gate_templates.CRITICAL_HYPOGLYCEMIA_A,
        "CRITICAL_HYPERGLYCEMIA": gate_templates.CRITICAL_HYPERGLYCEMIA_A,
        "CRITICAL_HYPERTENSION": gate_templates.CRITICAL_HYPERTENSION_A,
        "CRITICAL_TEMPERATURE": gate_templates.CRITICAL_TEMPERATURE_A,
        "REDLINE_EMERGENCY": gate_templates.REDLINE_EMERGENCY_REPLY,
    }
    def joined(flags):
        return "\n".join(by_flag[flag] for flag in flags)

    uttered = assess_critical("血糖2.8，血压190", gate.thresholds)
    assert uttered is not None
    assert uttered.flags == ["CRITICAL_HYPOGLYCEMIA", "CRITICAL_HYPERTENSION"]
    assert uttered.reply == joined(uttered.flags)
    assert "120" not in uttered.reply
    approx = assess_critical("血糖20多，血压190多，发烧四十多度", gate.thresholds)
    assert approx is not None
    assert approx.flags == [
        "CRITICAL_HYPERTENSION", "CRITICAL_HYPERGLYCEMIA", "CRITICAL_TEMPERATURE"]
    assert approx.reply == joined(approx.flags)
    assert "120" not in approx.reply
    assert "120" not in gate_templates.CRITICAL_HYPERGLYCEMIA_A
    assert "120" not in gate_templates.CRITICAL_HYPERTENSION_A
    assert "120" not in gate_templates.CRITICAL_TEMPERATURE_A
    symptom = assess_critical("出冷汗，血糖2.8", gate.thresholds)
    assert symptom is not None
    assert symptom.flags == ["REDLINE_EMERGENCY", "CRITICAL_HYPOGLYCEMIA"]
    assert symptom.reply == joined(symptom.flags)
    assert symptom.reply.count("120") == gate_templates.REDLINE_EMERGENCY_REPLY.count("120")
    empty = UnderstandingOutput(
        intent="input", extracted_data=ExtractedData(),
        draft_reply="记下了。", risk_flags=["NONE"])
    direct = gate.run("血糖2.8，血压190", empty, client)
    assert direct.alerts == ["CRITICAL_HYPOGLYCEMIA", "CRITICAL_HYPERTENSION"]
    assert direct.reply == joined(direct.alerts)
    both = UnderstandingOutput.model_validate({
        "intent": "input",
        "extracted_data": {"metrics": [
            {"type": "blood_glucose", "value": 2.8, "unit": "mmol/L"},
            {"type": "blood_pressure_sys", "value": 190, "unit": "mmHg"},
            {"type": "body_temperature", "value": 40.2, "unit": "℃"},
        ], "diet": [], "symptoms": []},
        "risk_flags": ["NONE"],
        "draft_reply": "顾问会联系你。",
    })
    recorded = gate.run("血糖2.8，血压190，体温40.2", both, client)
    assert recorded.alerts == [
        "CRITICAL_HYPOGLYCEMIA", "CRITICAL_HYPERTENSION", "CRITICAL_TEMPERATURE"]
    assert recorded.reply == joined(recorded.alerts)
    assert "120" not in recorded.reply
    pair = UnderstandingOutput.model_validate({
        "intent": "input",
        "extracted_data": {"metrics": [
            {"type": "blood_pressure_sys", "value": 190, "unit": "mmHg"},
            {"type": "blood_pressure_dia", "value": 130, "unit": "mmHg"},
        ], "diet": [], "symptoms": []},
        "risk_flags": ["NONE"],
        "draft_reply": "记下了。",
    })
    bp = gate.run("血压190/130", pair, client)
    assert bp.alerts == ["CRITICAL_HYPERTENSION"]
    assert bp.reply == gate_templates.CRITICAL_HYPERTENSION_A


def test_self_use_strips_maybe_advisor_contact(monkeypatch):
    out = UnderstandingOutput(
        intent="qa", qa_subtype="lifestyle",
        extracted_data=ExtractedData(),
        draft_reply="燕麦更稳一些。顾问也许会联系你。",
        risk_flags=["NONE"])
    pipe = _pipe(monkeypatch, out)
    reply = pipe._reply(["燕麦和米饭有什么区别"], KF, USER, "maybe-1")
    assert "燕麦" in reply
    assert "也许" not in reply
    assert "联系" not in reply
    assert without_unbacked_handoff(
        "顾问也许会联系你。", drop_soft_contact=True) == "收到～"
    assert without_unbacked_handoff("顾问也许会联系你。") == "顾问也许会联系你。"


def test_self_use_drug_redline_does_not_promise_a_person(monkeypatch):
    out = UnderstandingOutput(
        intent="qa", qa_subtype="medical",
        extracted_data=ExtractedData(),
        draft_reply="把药停了就行。",
        risk_flags=["NONE"])
    pipe = _pipe(monkeypatch, out)
    reply = pipe._reply(["我能不能把药停了，换成阿卡波糖？"], KF, USER, "drug-redline")
    assert reply == gate_templates.REDLINE_DRUG_REPLY_SELF
    assert "专业人员" not in reply
    assert "会同步" not in reply
    assert "主治医生" in reply
    assert any(row.flag == "REDLINE_DRUG_ADVICE" for row in _alerts())

    pipe = _pipe(monkeypatch, out)
    s = db.get_session()
    try:
        ClientRepository(s).bind_advisor(USER, KF, "adv_1")
    finally:
        s.close()
    bound = pipe._reply(["我能不能把药停了，换成阿卡波糖？"], KF, USER, "drug-redline-bound")
    assert bound == gate_templates.REDLINE_DRUG_REPLY
    assert "专业人员" in bound


def test_self_use_escalate_keeps_medical_guidance(monkeypatch):
    from ai_platform.safety_gate.gate import ClientContext, SafetyGate
    from shared.config.settings import RecordTypeConfig
    guidance = (
        ("最近老是头晕", "头晕可能和血糖波动有关，先休息测血糖，如持续请及时就医。",
         ("血糖波动", "测血糖", "就医")),
        ("心慌手麻", "心慌手麻先坐下休息，测一下血糖。", ("心慌", "坐下", "血糖")),
        ("心里不舒服", "心里不舒服可以先观察，持续的话去医院看看。", ("观察", "医院")),
    )
    for i, (user, draft, bits) in enumerate(guidance):
        out = UnderstandingOutput(
            intent="escalate", extracted_data=ExtractedData(),
            draft_reply=draft, risk_flags=["NONE"])
        pipe = _pipe(monkeypatch, out)
        reply = pipe._reply([user], KF, USER, f"esc-guide-{i}")
        for bit in bits:
            assert bit in reply, (user, reply)
        assert gate_templates.NO_ASSIGNED_ADVISOR in reply, reply
        assert "联系顾问" not in reply
        assert "转交" not in reply
        assert "营养师会" not in reply
        assert handoff_claimed(reply) is False
        assert reply != gate_templates.NO_ASSIGNED_ADVISOR
    # 血糖十几在原文硬闸就会追问，升级草稿这条直接走闸门。
    gate = SafetyGate(RecordTypeConfig())
    vague = UnderstandingOutput(
        intent="escalate", extracted_data=ExtractedData(),
        draft_reply="血糖十几这个范围还没法判断，把仪器上的准确数字发过来。",
        risk_flags=["NONE"])
    result = gate.run(
        "血糖十几", vague, ClientContext(client_id="c"))
    assert "准确数字" in result.reply
    assert gate_templates.NO_ASSIGNED_ADVISOR in result.reply
    assert "联系顾问" not in result.reply
    assert handoff_claimed(result.reply) is False


def test_self_use_escalate_empty_ack_is_only_the_no_advisor_sentence(monkeypatch):
    drafts = (
        "好的，我会帮您联系顾问来定制饮食方案。",
        "好的，请稍等一下。",
    )
    for i, draft in enumerate(drafts):
        out = UnderstandingOutput(
            intent="escalate", extracted_data=ExtractedData(),
            draft_reply=draft, risk_flags=["NONE"])
        pipe = _pipe(monkeypatch, out)
        reply = pipe._reply(["想问问这个情况"], KF, USER, f"esc-draft-{i}")
        assert reply == gate_templates.NO_ASSIGNED_ADVISOR, draft
        assert "联系顾问" not in reply
        assert "请稍等" not in reply
        assert "好的" not in reply
        assert all(row.flag != "ESCALATE_HANDOFF" for row in _alerts())
    polite = UnderstandingOutput(
        intent="escalate", extracted_data=ExtractedData(),
        draft_reply="好的呢，请您稍等哦～。", risk_flags=["NONE"])
    pipe = _pipe(monkeypatch, polite)
    polite_reply = pipe._reply(["想问问这个情况"], KF, USER, "esc-polite")
    assert polite_reply == gate_templates.NO_ASSIGNED_ADVISOR
    assert "好的" not in polite_reply
    assert "稍等" not in polite_reply
    already = UnderstandingOutput(
        intent="escalate", extracted_data=ExtractedData(),
        draft_reply="先休息测血糖。" + gate_templates.NO_ASSIGNED_ADVISOR,
        risk_flags=["NONE"])
    pipe = _pipe(monkeypatch, already)
    once = pipe._reply(["最近老是头晕"], KF, USER, "esc-once")
    assert once.count(gate_templates.NO_ASSIGNED_ADVISOR) == 1
    assert "测血糖" in once
    assert handoff_claimed("好的，我会帮您联系顾问来定制饮食方案。") is True
    assert handoff_claimed("我会帮您联系顾问") is True
    assert handoff_claimed("帮你联系营养师") is True


def test_bound_escalate_empty_ack_uses_handoff_template(monkeypatch):
    ack = UnderstandingOutput(
        intent="escalate", extracted_data=ExtractedData(),
        draft_reply="好的，请稍等一下。", risk_flags=["NONE"])
    pipe = _pipe(monkeypatch, ack)
    s = db.get_session()
    try:
        ClientRepository(s).bind_advisor(USER, KF, "adv_1")
    finally:
        s.close()
    assert pipe._reply(["想问问这个情况"], KF, USER, "esc-bound-ack") == (
        gate_templates.escalate_handoff_reply())
    assert any(row.flag == "ESCALATE_HANDOFF" for row in _alerts())

    phrase = UnderstandingOutput(
        intent="escalate", extracted_data=ExtractedData(),
        draft_reply="好的，我会帮您联系顾问来定制饮食方案。",
        risk_flags=["NONE"])
    pipe = _pipe(monkeypatch, phrase)
    s = db.get_session()
    try:
        ClientRepository(s).bind_advisor(USER, KF, "adv_1")
    finally:
        s.close()
    bound = pipe._reply(["想问问这个情况"], KF, USER, "esc-bound-offer")
    assert "联系顾问" in bound
    assert bound != gate_templates.NO_ASSIGNED_ADVISOR


def test_self_use_escalate_phrase_does_not_promise_a_human(monkeypatch):
    out = UnderstandingOutput(
        intent="escalate", extracted_data=ExtractedData(),
        draft_reply="我帮您转给真人顾问", risk_flags=["NONE"])
    pipe = _pipe(monkeypatch, out)
    reply = pipe._reply(["想问问这个情况"], KF, USER, "esc-phrase")
    assert reply == gate_templates.NO_ASSIGNED_ADVISOR
    assert "转给真人顾问" not in reply
    assert "还没有指定顾问" in reply
    assert all(row.flag != "ESCALATE_HANDOFF" for row in _alerts())


def test_bound_escalate_and_drug_conflict_keep_the_handoff(monkeypatch):
    escalate = UnderstandingOutput(
        intent="escalate", extracted_data=ExtractedData(),
        draft_reply="短", risk_flags=["NONE"])
    pipe = _pipe(monkeypatch, escalate)
    s = db.get_session()
    try:
        ClientRepository(s).bind_advisor(USER, KF, "adv_1")
    finally:
        s.close()
    assert pipe._reply(["想问问这个情况"], KF, USER, "esc-bound") == (
        gate_templates.escalate_handoff_reply())

    phrase = UnderstandingOutput(
        intent="escalate", extracted_data=ExtractedData(),
        draft_reply="我帮您转给真人顾问", risk_flags=["NONE"])
    pipe = _pipe(monkeypatch, phrase)
    s = db.get_session()
    try:
        ClientRepository(s).bind_advisor(USER, KF, "adv_1")
    finally:
        s.close()
    bound_phrase = pipe._reply(["想问问这个情况"], KF, USER, "esc-bound-phrase")
    assert "转给真人顾问" in bound_phrase
    assert any(row.flag == "ESCALATE_HANDOFF" for row in _alerts())

    transfer = UnderstandingOutput(
        intent="qa", qa_subtype="lifestyle",
        extracted_data=ExtractedData(),
        draft_reply="鱼油可以搭配着吃。",
        risk_flags=["NONE"])
    pipe = _pipe(monkeypatch, transfer)
    s = db.get_session()
    try:
        profile = ClientRepository(s).get_or_create(USER, KF)
        profile.meds = ["二甲双胍"]
        profile.meds_confirmed = True
        ClientRepository(s).bind_advisor(USER, KF, "adv_1")
    finally:
        s.close()
    assert pipe._reply(["能不能吃鱼油"], KF, USER, "drug-bound") == (
        gate_templates.DRUG_CONFLICT_TRANSFER_REPLY)


def test_self_use_identity_does_not_promise_a_nutritionist(monkeypatch):
    out = UnderstandingOutput(
        intent="chat", extracted_data=ExtractedData(), draft_reply="不该用到")
    pipe = _pipe(monkeypatch, out)
    assert pipe._pre_dispatch(KF, USER, "你是机器人吗") is True
    sent = pipe.kf.sent[-1]
    assert sent == sm.AI_IDENTITY_REPLY_SELF
    assert "营养师会在工作时间回复您" not in sent
    assert "还没有指定顾问" in sent

    s = db.get_session()
    try:
        ClientRepository(s).bind_advisor(USER, KF, "adv_1")
    finally:
        s.close()
    assert pipe._pre_dispatch(KF, USER, "你是机器人吗") is True
    assert pipe.kf.sent[-1] == sm.AI_IDENTITY_REPLY
    assert "营养师会在工作时间回复您" in pipe.kf.sent[-1]


def test_transfer_request_reaches_the_model_flag(monkeypatch):
    """「转人工」不再被身份关键词短路。有顾问才落升级告警。"""
    out = UnderstandingOutput(
        intent="qa", qa_subtype="lifestyle",
        extracted_data=ExtractedData(),
        draft_reply="已为您转交营养师。",
        risk_flags=["NONE"],
        needs_human=True,
        needs_human_reason="客户要转人工",
    )
    pipe = _pipe(monkeypatch, out)
    assert pipe._pre_dispatch(KF, USER, "能帮我转人工吗") is False
    reply = pipe._reply(["能帮我转人工吗"], KF, USER, "ask-human-self")
    assert reply == gate_templates.NO_ASSIGNED_ADVISOR
    assert "转交" not in reply
    assert "ESCALATE_HANDOFF" not in _handoff_flags()

    s = db.get_session()
    try:
        ClientRepository(s).bind_advisor(USER, KF, "adv_1")
    finally:
        s.close()
    bound = pipe._reply(["能帮我转人工吗"], KF, USER, "ask-human-bound")
    assert bound == gate_templates.escalate_handoff_reply()
    assert bound != qa_hold_ack()
    assert sm.CHAT_OFFTOPIC_REPLY not in bound
    assert _handoff_flags() == ["ESCALATE_HANDOFF"]
    row = next(item for item in _alerts() if item.flag == "ESCALATE_HANDOFF")
    assert "客户要转人工" in (row.detail or "")


def test_hold_ack_unchanged_and_failure_still_saves_draft(monkeypatch):
    out = UnderstandingOutput(
        intent="chat", extracted_data=ExtractedData(),
        draft_reply="这两天头晕多半是没睡好，可以先观察。")
    pipe = _pipe(monkeypatch, out)
    s = db.get_session()
    try:
        ClientRepository(s).bind_advisor(USER, KF, "adv_1")
    finally:
        s.close()
    held = pipe._reply(["这两天有点头晕"], KF, USER, "hold-1")
    assert held == qa_hold_ack()
    assert "已转达您的顾问" in held
    assert "一个工作日" not in held
    assert "没睡好" not in held
    assert _handoff_flags() == ["ESCALATE_HANDOFF"]
    s = db.get_session()
    try:
        held_drafts = AdviceDraftRepository(s).list_for_client(USER)
    finally:
        s.close()
    assert any("没睡好" in (row.draft_text or "") for row in held_drafts)

    failed = _pipe(monkeypatch, out)
    failed.understander.understand = lambda *a, **k: UnderstandResult(
        output=None, parse_error=True, failure_kind="upstream", model="", raw="")
    s = db.get_session()
    try:
        ClientRepository(s).set_consent(USER, KF, sm.CONSENT_VERSION)
        ClientRepository(s).bind_advisor(USER, KF, "adv_1")
    finally:
        s.close()
    down = failed._reply(["这两天有点头晕"], KF, USER, "hold-down")
    assert down == qa_hold_ack()
    s = db.get_session()
    try:
        fail_drafts = AdviceDraftRepository(s).list_for_client(USER)
    finally:
        s.close()
    assert any("模型暂不可用" in (row.draft_text or "") for row in fail_drafts)


def test_pipeline_keeps_clause_before_unbacked_handoff(monkeypatch):
    out = UnderstandingOutput(
        intent="qa", qa_subtype="lifestyle",
        extracted_data=ExtractedData(),
        draft_reply="早餐可以换粗粮，已为您转交营养师，会尽快人工回复",
        risk_flags=["NONE"],
    )
    pipe = _pipe(monkeypatch, out)
    reply = pipe._reply(["早餐怎么吃"], KF, USER, "comma-1")
    assert "粗粮" in reply
    assert reply != "收到～"
    assert "转交" not in reply
    assert "人工回复" not in reply


def test_self_use_controlled_topic_does_not_promise_transfer(monkeypatch):
    out = UnderstandingOutput(
        intent="qa", qa_subtype="lifestyle",
        extracted_data=ExtractedData(),
        draft_reply="我们是可以退费的哦",
        risk_flags=["NONE"])
    pipe = _pipe(monkeypatch, out)
    reply = pipe._reply(["你们退费政策怎么算"], KF, USER, "fee-self")
    from ai_platform.generate.generator import (
        CONTROLLED_NO_TRANSFER, CONTROLLED_TOPIC_HANDOFF,
    )
    assert reply == CONTROLLED_NO_TRANSFER
    assert "1999" not in reply
    assert "全额退费" not in reply
    assert "转接" not in reply
    assert "还没有指定顾问" not in reply
    assert not any(row.flag == CONTROLLED_TOPIC_HANDOFF for row in _alerts())
    assert not any(row.flag == "ESCALATE_HANDOFF" for row in _alerts())


def test_advisor_bound_keyword_alone_does_not_open_handoff(monkeypatch):
    """退费关键词不再建单。无知识命中只把不能确认放进草稿。"""
    out = UnderstandingOutput(
        intent="qa", qa_subtype="lifestyle",
        extracted_data=ExtractedData(),
        draft_reply="7天无理由全额退费，1999元",
        risk_flags=["NONE"])
    pipe = _pipe(monkeypatch, out)
    s = db.get_session()
    try:
        ClientRepository(s).bind_advisor(USER, KF, "adv_1")
    finally:
        s.close()
    reply = pipe._reply(["你们退费政策怎么算"], KF, USER, "fee-bound")
    from ai_platform.generate.generator import (
        CONTROLLED_DEFER, CONTROLLED_NO_TRANSFER, CONTROLLED_TOPIC_HANDOFF,
    )
    assert reply == CONTROLLED_NO_TRANSFER
    assert reply != qa_hold_ack()
    assert not any(row.flag == CONTROLLED_TOPIC_HANDOFF for row in _alerts())
    assert not any(row.flag == "ESCALATE_HANDOFF" for row in _alerts())
    s = db.get_session()
    try:
        drafts = AdviceDraftRepository(s).list_for_client(USER)
    finally:
        s.close()
    from ai_platform.generate.generator import CONTROLLED_NO_TRANSFER
    assert any(CONTROLLED_NO_TRANSFER in (row.draft_text or "") for row in drafts)
    assert not any("1999" in (row.draft_text or "") for row in drafts)
    assert not any(CONTROLLED_DEFER in (row.draft_text or "") for row in drafts)


def _handoff_flags():
    return [row.flag for row in _alerts() if row.flag != "PROFILE_INCOMPLETE"]


def test_meal_critique_preserve_full_still_raises_model_handoff(monkeypatch):
    """餐评定稿是直发。预检必须带上 preserve_full，不能误当成 hold 而不落告警。"""
    out = UnderstandingOutput(
        intent="qa", qa_subtype="lifestyle",
        extracted_data=ExtractedData(),
        draft_reply="这顿我看清楚了：米饭。已为您转交营养师。",
        risk_flags=["NONE"],
        reply_lock="meal_critique",
        needs_human=True,
        needs_human_reason="餐评里要顾问看",
    )
    pipe = _pipe(monkeypatch, out)
    s = db.get_session()
    try:
        ClientRepository(s).bind_advisor(USER, KF, "adv_1")
    finally:
        s.close()
    reply = pipe._reply(["燕麦和米饭有什么区别"], KF, USER, "nh-critique")
    assert _handoff_flags() == ["ESCALATE_HANDOFF"]
    assert "看清楚了" in reply
    assert "转交" in reply
    assert reply != qa_hold_ack()


def test_held_draft_and_needs_human_are_one_handoff_alert(monkeypatch):
    """顾问暂缓草稿照旧。needs_human 再落一条 ESCALATE_HANDOFF，不另起旗标。"""
    out = UnderstandingOutput(
        intent="qa", qa_subtype="lifestyle",
        extracted_data=ExtractedData(),
        draft_reply="早餐可以换粗粮，已为您转交营养师。",
        risk_flags=["NONE"],
        needs_human=True,
        needs_human_reason="客户要顾问看一眼",
    )
    pipe = _pipe(monkeypatch, out)
    s = db.get_session()
    try:
        ClientRepository(s).bind_advisor(USER, KF, "adv_1")
    finally:
        s.close()
    reply = pipe._reply(["燕麦和米饭有什么区别"], KF, USER, "nh-hold")
    assert _handoff_flags() == ["ESCALATE_HANDOFF"]
    assert reply == qa_hold_ack()
    s = db.get_session()
    try:
        drafts = AdviceDraftRepository(s).list_for_client(USER)
    finally:
        s.close()
    assert any("转交" in (item.draft_text or "") for item in drafts)


def test_needs_human_without_advisor_makes_no_promise(monkeypatch):
    out = UnderstandingOutput(
        intent="qa", qa_subtype="lifestyle",
        extracted_data=ExtractedData(),
        draft_reply="早餐可以换粗粮，已为您转交营养师，会尽快人工回复",
        risk_flags=["NONE"],
        needs_human=True,
        needs_human_reason="想转给顾问",
    )
    pipe = _pipe(monkeypatch, out)
    reply = pipe._reply(["燕麦和米饭有什么区别"], KF, USER, "nh-self")
    assert "粗粮" in reply
    assert "转交" not in reply
    assert "人工回复" not in reply
    assert "会尽快" not in reply
    assert "请联系营养师或顾问" in reply
    assert "还没有指定顾问" in reply
    assert MODEL_HANDOFF not in _handoff_flags()
    assert "ESCALATE_HANDOFF" not in _handoff_flags()


def test_self_plan_change_does_not_send_adjustment(monkeypatch):
    """未绑定客户要求改方案：不发模型写的调整，不建单，请其联系营养师或顾问。"""
    adjustment = "把晚饭主食减半，加一份蛋白，方案改成隔天鱼油。"
    out = UnderstandingOutput(
        intent="qa", qa_subtype="lifestyle",
        extracted_data=ExtractedData(),
        draft_reply=adjustment,
        risk_flags=["NONE"],
        needs_human=False,
    )
    pipe = _pipe(monkeypatch, out)
    reply = pipe._reply(["帮我调整一下饮食方案"], KF, USER, "plan-self")
    assert reply == gate_templates.NO_ASSIGNED_ADVISOR
    assert "请联系营养师或顾问" in reply
    assert "主食" not in reply
    assert "鱼油" not in reply
    assert "ESCALATE_HANDOFF" not in _handoff_flags()
    assert "DRUG_CONFLICT_TRANSFER" not in _handoff_flags()
    s = db.get_session()
    try:
        drafts = AdviceDraftRepository(s).list_for_client(USER)
    finally:
        s.close()
    assert not any("主食" in (row.draft_text or "") or "鱼油" in (row.draft_text or "")
                   for row in drafts)


def test_bound_plan_change_still_holds_with_one_alert(monkeypatch):
    adjustment = "把晚饭主食减半，方案我先写一版。"
    out = UnderstandingOutput(
        intent="qa", qa_subtype="lifestyle",
        extracted_data=ExtractedData(),
        draft_reply=adjustment,
        risk_flags=["NONE"],
        needs_human=False,
    )
    pipe = _pipe(monkeypatch, out)
    s = db.get_session()
    try:
        profile = ClientRepository(s).get_or_create(USER, KF)
        profile.age = 40
        profile.gender = "女"
        profile.tags_confirmed = True
        profile.meds_confirmed = True
        profile.recompute_completeness()
        ClientRepository(s).bind_advisor(USER, KF, "adv_1")
        s.commit()
    finally:
        s.close()
    reply = pipe._reply(["帮我调整一下饮食方案"], KF, USER, "plan-bound")
    assert reply == qa_hold_ack()
    assert "已转达您的顾问" in reply
    assert "主食" not in reply
    assert _handoff_flags() == ["ESCALATE_HANDOFF"]
    s = db.get_session()
    try:
        drafts = AdviceDraftRepository(s).list_for_client(USER)
    finally:
        s.close()
    assert any("主食" in (row.draft_text or "") for row in drafts)


def test_needs_human_false_strips_model_handoff_sentence(monkeypatch):
    out = UnderstandingOutput(
        intent="qa", qa_subtype="lifestyle",
        extracted_data=ExtractedData(),
        draft_reply="早餐可以换粗粮，已为您转交营养师。",
        risk_flags=["NONE"],
        needs_human=False,
    )
    pipe = _pipe(monkeypatch, out)
    reply = pipe._reply(["燕麦和米饭有什么区别"], KF, USER, "nh-false")
    assert "粗粮" in reply
    assert "转交" not in reply
    assert "还没有指定顾问" not in reply
    assert MODEL_HANDOFF not in _handoff_flags()
    assert "ESCALATE_HANDOFF" not in _handoff_flags()


def test_needs_human_does_not_override_hard_gates(monkeypatch):
    critical = UnderstandingOutput(
        intent="chat", extracted_data=ExtractedData(),
        draft_reply="已为您转交营养师。",
        needs_human=True, needs_human_reason="不该盖过危急",
    )
    pipe = _pipe(monkeypatch, critical)
    s = db.get_session()
    try:
        ClientRepository(s).bind_advisor(USER, KF, "adv_1")
    finally:
        s.close()
    assert pipe._reply(["血糖2.8"], KF, USER, "nh-crit") == (
        gate_templates.CRITICAL_HYPOGLYCEMIA_A)
    assert "MODEL_HANDOFF" not in _handoff_flags()
    assert "ESCALATE_HANDOFF" not in _handoff_flags()
    assert "CRITICAL_HYPOGLYCEMIA" in _handoff_flags()

    escalate = UnderstandingOutput(
        intent="escalate", extracted_data=ExtractedData(),
        draft_reply="短", risk_flags=["NONE"],
        needs_human=True, needs_human_reason="不该盖过升级",
    )
    pipe = _pipe(monkeypatch, escalate)
    s = db.get_session()
    try:
        ClientRepository(s).bind_advisor(USER, KF, "adv_1")
    finally:
        s.close()
    assert pipe._reply(["想问问这个情况"], KF, USER, "nh-esc") == (
        gate_templates.escalate_handoff_reply())
    assert "MODEL_HANDOFF" not in _handoff_flags()
    assert _handoff_flags().count("ESCALATE_HANDOFF") == 1

    transfer = UnderstandingOutput(
        intent="qa", qa_subtype="lifestyle",
        extracted_data=ExtractedData(),
        draft_reply="鱼油可以搭配着吃。",
        risk_flags=["NONE"],
        needs_human=True, needs_human_reason="不该盖过用药冲突",
    )
    pipe = _pipe(monkeypatch, transfer)
    s = db.get_session()
    try:
        profile = ClientRepository(s).get_or_create(USER, KF)
        profile.meds = ["二甲双胍"]
        profile.meds_confirmed = True
        ClientRepository(s).bind_advisor(USER, KF, "adv_1")
    finally:
        s.close()
    assert pipe._reply(["能不能吃鱼油"], KF, USER, "nh-drug") == (
        gate_templates.DRUG_CONFLICT_TRANSFER_REPLY)
    assert "MODEL_HANDOFF" not in _handoff_flags()
    assert "ESCALATE_HANDOFF" not in _handoff_flags()
    assert "DRUG_CONFLICT_TRANSFER" in _handoff_flags()

    symptom = UnderstandingOutput(
        intent="chat", extracted_data=ExtractedData(),
        draft_reply="这两天头晕多半是没睡好，已为您转交营养师。",
        needs_human=True, needs_human_reason="症状仍由代码暂缓",
    )
    pipe = _pipe(monkeypatch, symptom)
    s = db.get_session()
    try:
        ClientRepository(s).bind_advisor(USER, KF, "adv_1")
    finally:
        s.close()
    symptom_reply = pipe._reply(["这两天有点头晕"], KF, USER, "nh-sym")
    assert symptom_reply == qa_hold_ack()
    assert "MODEL_HANDOFF" not in _handoff_flags()
    assert _handoff_flags() == ["ESCALATE_HANDOFF"]


def test_controlled_topic_and_needs_human_raise_one_handoff_alert(monkeypatch):
    out = UnderstandingOutput(
        intent="qa", qa_subtype="lifestyle",
        extracted_data=ExtractedData(),
        draft_reply="我们是可以退费的哦",
        risk_flags=["NONE"],
        needs_human=True,
        needs_human_reason="也想转",
    )
    pipe = _pipe(monkeypatch, out)
    s = db.get_session()
    try:
        ClientRepository(s).bind_advisor(USER, KF, "adv_1")
    finally:
        s.close()
    pipe._reply(["你们退费政策怎么算"], KF, USER, "nh-dedupe")
    from ai_platform.generate.generator import CONTROLLED_TOPIC_HANDOFF
    assert CONTROLLED_TOPIC_HANDOFF not in _handoff_flags()
    assert _handoff_flags() == ["ESCALATE_HANDOFF"]


def test_composer_needs_human_is_what_the_alert_follows(monkeypatch):
    from ai_platform.generate.composer import ComposerTurn
    import ai_platform.generate.composer as composer_mod

    monkeypatch.setattr(
        composer_mod, "compose",
        lambda *a, **k: ComposerTurn(
            reply="早餐可以换粗粮，已为您转交营养师。",
            needs_human=True,
            reason="终审要顾问看",
        ),
    )
    out = UnderstandingOutput(
        intent="chat",
        extracted_data=ExtractedData(),
        draft_reply="先这样。",
        risk_flags=["NONE"],
        needs_human=False,
    )
    pipe = _pipe(monkeypatch, out)
    monkeypatch.setenv("COMPOSER_ENABLED", "true")
    s = db.get_session()
    try:
        ClientRepository(s).bind_advisor(USER, KF, "adv_1")
    finally:
        s.close()
    reply = pipe._reply(["随便聊一句"], KF, USER, "nh-composer")
    assert _handoff_flags() == ["ESCALATE_HANDOFF"]
    row = next(item for item in _alerts() if item.flag == "ESCALATE_HANDOFF")
    assert "终审要顾问看" in (row.detail or "")
    assert reply == qa_hold_ack()
    assert "您的顾问" in reply
    assert "转交" not in reply


def _chat_ask(monkeypatch, *, needs_human: bool, text: str, reason: str = ""):
    out = UnderstandingOutput(
        intent="chat",
        extracted_data=ExtractedData(),
        draft_reply="已为您转交营养师。",
        risk_flags=["NONE"],
        needs_human=needs_human,
        needs_human_reason=reason,
    )
    pipe = _pipe(monkeypatch, out)
    assert pipe._pre_dispatch(KF, USER, text) is False
    return pipe


def test_chat_flagged_self_use_is_not_offtopic(monkeypatch):
    text = "能帮我转人工吗"
    pipe = _chat_ask(
        monkeypatch, needs_human=True, text=text, reason="客户要转人工")
    reply = pipe._reply([text], KF, USER, "chat-flag-self")
    assert reply == gate_templates.NO_ASSIGNED_ADVISOR
    assert sm.CHAT_OFFTOPIC_REPLY not in reply
    assert "ESCALATE_HANDOFF" not in _handoff_flags()


def test_chat_missed_self_use_still_refuses_transfer(monkeypatch):
    text = "我想找真人"
    pipe = _chat_ask(monkeypatch, needs_human=False, text=text)
    reply = pipe._reply([text], KF, USER, "chat-miss-self")
    assert reply == gate_templates.NO_ASSIGNED_ADVISOR
    assert sm.CHAT_OFFTOPIC_REPLY not in reply
    assert "ESCALATE_HANDOFF" not in _handoff_flags()


def test_chat_flagged_advisor_bound_uses_escalation_template(monkeypatch):
    text = "转人工客服"
    pipe = _chat_ask(
        monkeypatch, needs_human=True, text=text, reason="客户要转人工")
    s = db.get_session()
    try:
        ClientRepository(s).bind_advisor(USER, KF, "adv_1")
    finally:
        s.close()
    reply = pipe._reply([text], KF, USER, "chat-flag-bound")
    assert reply == gate_templates.escalate_handoff_reply()
    assert sm.CHAT_OFFTOPIC_REPLY not in reply
    assert reply != qa_hold_ack()
    assert _handoff_flags() == ["ESCALATE_HANDOFF"]
    row = next(item for item in _alerts() if item.flag == "ESCALATE_HANDOFF")
    assert "客户要转人工" in (row.detail or "")


def test_explicit_human_request_ignores_nearby_negation():
    assert sm.explicit_human_request("不用转人工，我自己看看就行") is False
    assert sm.explicit_human_request("不需要人工客服，你帮我看看早餐") is False
    for negated in (
        "不要转人工",
        "别找真人",
        "无需人工接待",
        "没必要转人工",
        "先不找人工",
        "暂时不找真人",
        "不用找个人工",
        "不需要真人客服",
        "别给我转人工",
    ):
        assert sm.explicit_human_request(negated) is False, negated
    for asking in (
        "能帮我转人工吗",
        "能找个人工吗",
        "我要真人客服",
        "我要人工",
        "请转人工接待",
        "先不用早餐。请帮我转人工",
    ):
        assert sm.explicit_human_request(asking) is True, asking


def test_negated_transfer_does_not_fake_a_handoff(monkeypatch):
    """「不用转人工」不是点名要人。已挂顾问也不建单，不说已经通知。"""
    text = "不用转人工，我自己看看就行"
    out = UnderstandingOutput(
        intent="chat",
        extracted_data=ExtractedData(),
        draft_reply="好的，您先自己看。",
        risk_flags=["NONE"],
        needs_human=False,
    )
    pipe = _pipe(monkeypatch, out)
    s = db.get_session()
    try:
        ClientRepository(s).bind_advisor(USER, KF, "adv_1")
    finally:
        s.close()
    reply = pipe._reply([text], KF, USER, "neg-transfer")
    assert "已通知对方" not in reply
    assert reply != gate_templates.escalate_handoff_reply()
    assert "ESCALATE_HANDOFF" not in _handoff_flags()


def test_negated_human_request_keeps_breakfast_answer(monkeypatch):
    """「不需要人工客服」后面的早餐问题仍按问答走，不换成升级模板，不多开一张单。"""
    text = "不需要人工客服，你帮我看看早餐"
    out = UnderstandingOutput(
        intent="qa",
        qa_subtype="lifestyle",
        extracted_data=ExtractedData(),
        draft_reply="早餐可以换粗粮。",
        risk_flags=["NONE"],
        needs_human=False,
    )
    pipe = _pipe(monkeypatch, out)
    s = db.get_session()
    try:
        ClientRepository(s).bind_advisor(USER, KF, "adv_1")
    finally:
        s.close()
    reply = pipe._reply([text], KF, USER, "neg-breakfast")
    assert "粗粮" in reply
    assert reply != qa_hold_ack()
    assert reply != gate_templates.escalate_handoff_reply()
    assert "已通知对方" not in reply
    assert "ESCALATE_HANDOFF" not in _handoff_flags()
    s = db.get_session()
    try:
        drafts = AdviceDraftRepository(s).list_for_client(USER)
    finally:
        s.close()
    assert any("粗粮" in (row.draft_text or "") for row in drafts)


def test_missed_find_a_human_still_opens_one_ticket(monkeypatch):
    text = "能找个人工吗"
    pipe = _chat_ask(monkeypatch, needs_human=False, text=text)
    s = db.get_session()
    try:
        ClientRepository(s).bind_advisor(USER, KF, "adv_1")
    finally:
        s.close()
    reply = pipe._reply([text], KF, USER, "find-human")
    assert reply == gate_templates.escalate_handoff_reply()
    assert _handoff_flags().count("ESCALATE_HANDOFF") == 1


def test_chat_missed_advisor_bound_still_opens_one_ticket(monkeypatch):
    text = "请给我人工服务"
    pipe = _chat_ask(monkeypatch, needs_human=False, text=text)
    s = db.get_session()
    try:
        ClientRepository(s).bind_advisor(USER, KF, "adv_1")
    finally:
        s.close()
    reply = pipe._reply([text], KF, USER, "chat-miss-bound")
    assert reply == gate_templates.escalate_handoff_reply()
    assert sm.CHAT_OFFTOPIC_REPLY not in reply
    assert _handoff_flags().count("ESCALATE_HANDOFF") == 1
    row = next(item for item in _alerts() if item.flag == "ESCALATE_HANDOFF")
    assert "客户明确要求人工" in (row.detail or "")


def test_plan_checkin_and_needs_human_keeps_receipt(monkeypatch):
    """方案打卡窗里的「吃了」仍记依从。needs_human 不换成跑题或升级模板。"""
    from persistence.repositories import PlanRepository, RecordRepository

    out = UnderstandingOutput(
        intent="chat",
        extracted_data=ExtractedData(),
        draft_reply="",
        risk_flags=["NONE"],
        needs_human=True,
        needs_human_reason="打卡时也想让顾问看",
    )
    pipe = _pipe(monkeypatch, out)
    s = db.get_session()
    try:
        profile = ClientRepository(s).get_or_create(USER, KF)
        profile.age = 45
        profile.gender = "男"
        s.commit()
        PlanRepository(s).upsert_active(
            profile.id, title="控糖营",
            items=[{"name": "鱼油", "dose": "1粒", "timing": "早餐后", "note": ""}],
            reminder_script="今天鱼油吃了吗？")
    finally:
        s.close()
    pipe._pending_plan_adherence[(KF, USER)] = {
        "kind": "plan_adherence", "plan_title": "控糖营",
    }
    reply = pipe._reply(["吃了"], KF, USER, "plan-nh-self")
    assert "已记下：今天鱼油已吃" in reply
    assert "好的，已记下今天按时吃了" not in reply
    assert sm.CHAT_OFFTOPIC_REPLY not in reply
    assert reply != gate_templates.escalate_handoff_reply()
    assert "ESCALATE_HANDOFF" not in _handoff_flags()
    s = db.get_session()
    try:
        profile = ClientRepository(s).get_or_create(USER, KF)
        rows = RecordRepository(s).list_for_client(profile.id)
    finally:
        s.close()
    assert [row.adherence for row in rows if row.adherence] == ["yes"]

    bound_out = UnderstandingOutput(
        intent="chat",
        extracted_data=ExtractedData(),
        draft_reply="",
        risk_flags=["NONE"],
        needs_human=True,
        needs_human_reason="打卡时也想让顾问看",
    )
    bound = _pipe(monkeypatch, bound_out)
    s = db.get_session()
    try:
        profile = ClientRepository(s).get_or_create(USER, KF)
        profile.age = 45
        profile.gender = "男"
        s.commit()
        PlanRepository(s).upsert_active(
            profile.id, title="控糖营",
            items=[{"name": "鱼油", "dose": "1粒", "timing": "早餐后", "note": ""}],
            reminder_script="今天鱼油吃了吗？")
        ClientRepository(s).bind_advisor(USER, KF, "adv_1")
    finally:
        s.close()
    bound._pending_plan_adherence[(KF, USER)] = {
        "kind": "plan_adherence", "plan_title": "控糖营",
    }
    bound_reply = bound._reply(["吃了"], KF, USER, "plan-nh-bound")
    assert "已记下" in bound_reply
    assert sm.CHAT_OFFTOPIC_REPLY not in bound_reply
    assert bound_reply != gate_templates.escalate_handoff_reply()
    assert _handoff_flags() == ["ESCALATE_HANDOFF"]
    s = db.get_session()
    try:
        profile = ClientRepository(s).get_or_create(USER, KF)
        rows = RecordRepository(s).list_for_client(profile.id)
    finally:
        s.close()
    assert [row.adherence for row in rows if row.adherence] == ["yes"]


def test_understand_needs_human_defaults_and_string_false():
    from shared.schemas.understanding import UnderstandingOutput as Out
    bare = Out.model_validate({
        "intent": "chat",
        "extracted_data": {},
        "draft_reply": "你好",
        "risk_flags": ["NONE"],
    })
    assert bare.needs_human is False
    assert bare.needs_human_reason == ""
    flagged = Out.model_validate({
        "intent": "qa",
        "qa_subtype": "lifestyle",
        "extracted_data": {},
        "draft_reply": "先这样",
        "risk_flags": ["NONE"],
        "needs_human": "false",
        "needs_human_reason": "null",
    })
    assert flagged.needs_human is False
    assert flagged.needs_human_reason == ""
