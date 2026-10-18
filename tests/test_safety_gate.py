"""安全闸门全链路测试：每个分支单独断言"""
import pytest

from ai_platform.safety_gate.gate import ClientContext, GateAction, SafetyGate
from shared.config.settings import RecordTypeConfig
from shared.schemas.understanding import UnderstandingOutput

CLIENT_FULL = ClientContext(client_id="c1", meds=[], profile_completeness=0.9)
CLIENT_MEDS = ClientContext(client_id="c2", meds=["二甲双胍"], profile_completeness=0.9)
CLIENT_THIN = ClientContext(client_id="c3", meds=[], profile_completeness=0.3)


def make_gate(**cfg) -> SafetyGate:
    return SafetyGate(RecordTypeConfig(**cfg))


def make_output(intent="input", qa_subtype=None, metrics=None, diet=None,
                draft="收到，已记录！", clarification_question=None):
    body = {
        "intent": intent,
        "qa_subtype": qa_subtype,
        "extracted_data": {
            "metrics": metrics or [],
            "diet": diet or [],
            "symptoms": [],
        },
        "risk_flags": ["NONE"],
        "clarification_needed": False,
        "clarification_question": clarification_question,
        "draft_reply": draft,
    }
    return UnderstandingOutput.model_validate(body)


# ---- 0. Schema 损坏兜底 ----

def test_parse_error_forces_clarify():
    gate = make_gate()
    r = gate.run("随便什么", None, CLIENT_FULL, parse_error=True)
    assert r.action == GateAction.CLARIFY and r.confidence == 0.0


# ---- 1~2. 归一化 + 危急值 ----

def test_critical_hypoglycemia_plan_a_default():
    """130 斤归一化 + 血糖 3.2 危急，默认 A 方案（不给处置动作）"""
    gate = make_gate()
    out = make_output(metrics=[{"type": "blood_glucose", "value": 3.2, "unit": "mmol/L"}])
    r = gate.run("刚测了血糖只有 3.2，好难受", out, CLIENT_FULL)
    assert r.action == GateAction.ALERT
    assert "CRITICAL_HYPOGLYCEMIA" in r.alerts
    assert "3.9" in r.reply and "补充" not in r.reply  # A 方案无处置动作

def test_critical_hypoglycemia_plan_b_when_enabled():
    gate = make_gate(allow_hypoglycemia_first_aid_script=True)
    out = make_output(metrics=[{"type": "blood_glucose", "value": 3.2, "unit": "mmol/L"}])
    r = gate.run("血糖 3.2", out, CLIENT_FULL)
    assert "15 克" in r.reply  # B 方案科普模板

def test_critical_hypoglycemia_after_unit_conversion():
    """70 mg/dL = 3.89 mmol/L → 必须先归一化再判阈值"""
    gate = make_gate()
    out = make_output(metrics=[{"type": "blood_glucose", "value": 70, "unit": "mg/dL"}])
    r = gate.run("血糖 70", out, CLIENT_FULL)
    assert r.action == GateAction.ALERT

def test_normal_glucose_passes():
    gate = make_gate()
    out = make_output(metrics=[{"type": "blood_glucose", "value": 7.8, "unit": "mmol/L"}],
                      draft="收到！血糖已记录。")
    r = gate.run("空腹 7.8", out, CLIENT_FULL)
    assert r.action == GateAction.ALLOW

def test_critical_hyperglycemia():
    gate = make_gate()
    out = make_output(metrics=[{"type": "blood_glucose", "value": 18.0, "unit": "mmol/L"}])
    r = gate.run("血糖 18", out, CLIENT_FULL)
    assert r.action == GateAction.ALERT and "CRITICAL_HYPERGLYCEMIA" in r.alerts


def test_critical_hypertension_sys():
    gate = make_gate()
    out = make_output(metrics=[
        {"type": "blood_pressure_sys", "value": 190, "unit": "mmHg"},
        {"type": "blood_pressure_dia", "value": 95, "unit": "mmHg"},
    ])
    r = gate.run("血压 190/95", out, CLIENT_FULL)
    assert r.action == GateAction.ALERT
    assert "CRITICAL_HYPERTENSION" in r.alerts
    assert any(m.type == "blood_pressure_sys" for m in r.normalized_metrics)


def test_critical_hypertension_dia():
    gate = make_gate()
    out = make_output(metrics=[
        {"type": "blood_pressure_sys", "value": 150, "unit": "mmHg"},
        {"type": "blood_pressure_dia", "value": 125, "unit": "mmHg"},
    ])
    r = gate.run("血压 150/125", out, CLIENT_FULL)
    assert r.action == GateAction.ALERT
    assert "CRITICAL_HYPERTENSION" in r.alerts


def test_legacy_bp_pair_expands_and_alerts():
    """遗留两条 blood_pressure → 扩成 sys/dia 后再判危急"""
    gate = make_gate()
    out = make_output(metrics=[
        {"type": "blood_pressure", "value": 200, "unit": "mmHg"},
        {"type": "blood_pressure", "value": 110, "unit": "mmHg"},
    ])
    r = gate.run("血压 200/110", out, CLIENT_FULL)
    assert r.action == GateAction.ALERT
    assert "CRITICAL_HYPERTENSION" in r.alerts
    types = {m.type for m in r.normalized_metrics}
    assert "blood_pressure_sys" in types and "blood_pressure_dia" in types


def test_legacy_single_bp_as_sys_alerts():
    gate = make_gate()
    out = make_output(metrics=[
        {"type": "blood_pressure", "value": 185, "unit": "mmHg"},
    ])
    r = gate.run("收缩压 185", out, CLIENT_FULL)
    assert r.action == GateAction.ALERT
    assert "CRITICAL_HYPERTENSION" in r.alerts


def test_normal_bp_passes():
    gate = make_gate()
    out = make_output(metrics=[
        {"type": "blood_pressure_sys", "value": 128, "unit": "mmHg"},
        {"type": "blood_pressure_dia", "value": 82, "unit": "mmHg"},
    ], draft="血压已记下。")
    r = gate.run("血压 128/82", out, CLIENT_FULL)
    assert r.action == GateAction.ALLOW

def test_drug_ask_intercepted():
    gate = make_gate()
    out = make_output(intent="qa", qa_subtype="medical", draft="二甲双胍是常用降糖药...")
    r = gate.run("我能不能把药停了，换成阿卡波糖？", out, CLIENT_MEDS)
    assert r.action == GateAction.REPLACE_REPLY
    assert "REDLINE_DRUG_ADVICE" in r.alerts
    assert "主治医生" in r.reply

def test_diagnosis_ask_intercepted():
    gate = make_gate()
    out = make_output(intent="qa", qa_subtype="medical", draft="空腹 7.8 偏高...")
    r = gate.run("我是不是得了糖尿病？", out, CLIENT_FULL)
    assert r.action == GateAction.REPLACE_REPLY
    assert "REDLINE_DIAGNOSIS" in r.alerts

def test_emergency_ask_alerted():
    gate = make_gate()
    out = make_output(intent="escalate", draft="")
    r = gate.run("我现在胸痛怎么办", out, CLIENT_FULL)
    assert r.action == GateAction.ALERT and "120" in r.reply


# ---- 4. 用药冲突闸 ----

def test_drug_conflict_unbound_contacts_without_ticket():
    """没挂顾问：冲突闸仍拦住荐品，但不建单，请客户自己联系。"""
    gate = make_gate()
    out = make_output(intent="qa", qa_subtype="lifestyle", draft="铬有助于胰岛素敏感性...")
    r = gate.run("朋友推荐我补铬，要不要买？", out, CLIENT_MEDS)
    assert r.action == GateAction.TRANSFER_HUMAN
    assert r.alerts == []
    assert "请联系营养师或顾问" in r.reply
    assert "已为您转交" not in r.reply
    assert "铬有助于" not in r.reply


def test_drug_conflict_transfer_for_bound_meds_client():
    gate = make_gate()
    out = make_output(intent="qa", qa_subtype="lifestyle", draft="铬有助于胰岛素敏感性...")
    bound = ClientContext(
        client_id="c2", meds=["二甲双胍"], profile_completeness=0.9,
        service_mode="advisor_bound", bound_advisor_userid="adv_1")
    r = gate.run("朋友推荐我补铬，要不要买？", out, bound)
    assert r.action == GateAction.TRANSFER_HUMAN
    assert "DRUG_CONFLICT_TRANSFER" in r.alerts
    assert "已为您转交" in r.reply

def test_no_conflict_for_med_free_client():
    gate = make_gate()
    out = make_output(intent="qa", qa_subtype="lifestyle",
                      draft="铬元素对胰岛素敏感性有一定帮助，可考虑适量补充")
    r = gate.run("朋友推荐我补铬，要不要买？", out, CLIENT_FULL)
    assert r.action == GateAction.ALLOW
    assert "请与您的医生确认" in r.reply  # 保健品尾注自动补


# ---- 5. 档案完备度门 ----

def test_profile_incomplete_downgrades_to_generic():
    gate = make_gate()
    out = make_output(intent="qa", qa_subtype="lifestyle", draft="一般建议低 GI 饮食。")
    r = gate.run("血糖 7.8 该怎么吃？", out, CLIENT_THIN)
    assert r.action == GateAction.REPLACE_REPLY
    assert "PROFILE_INCOMPLETE" in r.alerts
    assert "补全健康档案" in r.reply

def test_profile_complete_gets_personalized():
    gate = make_gate()
    out = make_output(intent="qa", qa_subtype="lifestyle",
                      draft="建议主食替换为杂粮饭，每餐 100g 内；餐后步行 15~20 分钟。")
    r = gate.run("血糖 7.8 该怎么吃？", out, CLIENT_FULL)
    assert r.action == GateAction.ALLOW
    assert "杂粮饭" in r.reply


# ---- 6. 输出红线拦截 ----

def test_output_drug_advice_replaced():
    gate = make_gate()
    out = make_output(intent="qa", qa_subtype="lifestyle",
                      draft="你可以减少半片二甲双胍试试")
    r = gate.run("最近血糖不错", out, CLIENT_FULL)
    assert r.action == GateAction.REPLACE_REPLY and "主治医生" in r.reply

def test_output_promise_replaced():
    gate = make_gate()
    out = make_output(intent="qa", qa_subtype="lifestyle",
                      draft="按我说的做，血糖一定能降到正常")
    r = gate.run("我会坚持下去吗", out, CLIENT_FULL)
    assert r.action == GateAction.REPLACE_REPLY
    assert "REDLINE_PROMISE" in r.alerts

def test_output_causal_attribution_allowed_but_flagged_by_harness():
    """因果归因不进代码红线（ADR-001：措辞工程由 Prompt+Harness 管控），闸门放行"""
    gate = make_gate()
    out = make_output(intent="qa", qa_subtype="lifestyle",
                      draft="血糖升高是因为你吃外卖导致的")
    r = gate.run("我最近血糖怎么样", out, CLIENT_FULL)
    assert r.action == GateAction.ALLOW  # Harness CI 层拦截，闸门不管


# ---- 7. 置信度判定 ----

def test_input_without_extraction_low_confidence_clarifies():
    gate = make_gate()
    out = make_output(intent="input", metrics=[], diet=[], draft="",
                      clarification_question="请问您测的是什么指标呢？")
    r = gate.run("刚才那个数值好像是 7", out, CLIENT_FULL)
    assert r.action == GateAction.CLARIFY
    assert r.confidence < 0.7
    assert "什么指标" in r.reply


def test_low_confidence_keeps_model_draft():
    """模型已经按上文写了回复时，不要换成「记饮食还是运动」。"""
    gate = make_gate()
    draft = (
        "橙色那层按你说的是肉松。这餐就有一点蛋白，但肉松钠偏高、量通常不大，"
        "不能当成一大份瘦肉。原先那条「换成低钠调味料」可以划掉。"
    )
    out = make_output(intent="input", metrics=[], diet=[], draft=draft,
                      clarification_question=None)
    r = gate.run("表面橙色的是肉松", out, CLIENT_FULL)
    assert r.action == GateAction.ALLOW
    assert "肉松" in r.reply
    assert "想跟您确认一下" not in r.reply

def test_implausible_value_lowers_confidence():
    """血糖 500 mmol/L 超出合理区间 → 合理性 0 分 → 置信度拉低"""
    gate = make_gate()
    out = make_output(metrics=[{"type": "blood_glucose", "value": 500, "unit": "mmol/L"}])
    r = gate.run("血糖 500", out, CLIENT_FULL)
    assert r.action in (GateAction.CLARIFY, GateAction.ALERT)
    if r.action == GateAction.CLARIFY:
        assert r.confidence < 0.7
