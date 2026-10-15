"""客户发送策略：lifestyle 短答直发；medical 进草稿；打卡与红线直出"""
from __future__ import annotations

from shared.utils.send_policy import QA_HOLD_ACK, decide_client_send


def test_lifestyle_qa_sends_short_and_saves_draft():
    d = decide_client_send(
        gate_action="allow", intent="qa", qa_subtype="lifestyle", alerts=[],
        reply="维生素C有助于抗氧化，随餐服用吸收更好。具体用量以顾问方案为准。")
    assert d.mode == "send"
    assert d.save_draft is True
    assert "维生素C" in d.client_reply
    assert "维生素C" in d.draft_text
    assert d.client_reply != QA_HOLD_ACK


def test_lifestyle_held_when_advisor_bound():
    d = decide_client_send(
        gate_action="allow", intent="qa", qa_subtype="lifestyle", alerts=[],
        reply="维生素C有助于抗氧化。",
        service_mode="advisor_bound")
    assert d.mode == "hold"
    assert d.client_reply == QA_HOLD_ACK
    assert d.save_draft is True
    assert "维生素C" in d.draft_text


def test_input_still_sends_when_advisor_bound():
    d = decide_client_send(
        gate_action="allow", intent="input", alerts=[],
        reply="已记下空腹血糖 6.2 mmol/L",
        service_mode="advisor_bound")
    assert d.mode == "send"
    assert "6.2" in d.client_reply


def test_medical_qa_holds():
    d = decide_client_send(
        gate_action="allow", intent="qa", qa_subtype="medical", alerts=[],
        reply="是否确诊需要医院检查，由医生判断。",
        service_mode="advisor_bound")
    assert d.mode == "hold"
    assert d.save_draft is True
    assert d.client_reply == QA_HOLD_ACK
    assert "确诊" in d.draft_text


def test_bound_meal_critique_sends_even_when_marked_medical():
    """单餐短评整段直发。模型标成 medical 也不换成顾问承接。"""
    critique = "蛋白少了些，青菜可以再多一点。"
    d = decide_client_send(
        gate_action="allow", intent="qa", qa_subtype="medical", alerts=[],
        reply=critique, service_mode="advisor_bound", preserve_full=True)
    assert d.mode == "send"
    assert d.client_reply == critique
    assert d.client_reply != QA_HOLD_ACK
    assert "已转达顾问" not in d.client_reply


def test_medical_qa_sends_for_self_use():
    d = decide_client_send(
        gate_action="allow", intent="qa", qa_subtype="medical", alerts=[],
        reply="是否确诊需要医院检查，由医生判断。")
    assert d.mode == "send"
    assert "医院检查" in d.client_reply


def test_qa_without_subtype_sends_as_general():
    """未标 subtype 的通识默认按可直发短答"""
    d = decide_client_send(
        gate_action="allow", intent="qa", qa_subtype=None, alerts=[],
        reply="鱼油常见用途是辅助血脂管理，随餐服用。")
    assert d.mode == "send"
    assert "鱼油" in d.client_reply


def test_lifestyle_truncates_long_reply():
    long = "甲" * 400
    d = decide_client_send(
        gate_action="allow", intent="qa", qa_subtype="lifestyle",
        alerts=[], reply=long)
    assert d.mode == "send"
    assert len(d.client_reply) < 320
    assert "顾问" in d.client_reply
    assert len(d.draft_text) == 400


def test_input_sends_ack():
    d = decide_client_send(
        gate_action="allow", intent="input", alerts=[],
        reply="已记下空腹血糖 6.2 mmol/L")
    assert d.mode == "send"
    assert d.save_draft is False
    assert "6.2" in d.client_reply


def test_profile_incomplete_sends_degraded_edu():
    d = decide_client_send(
        gate_action="replace_reply", intent="qa",
        alerts=["PROFILE_INCOMPLETE"],
        reply="一般人群可先注意清淡饮食……")
    assert d.mode == "send"
    assert d.save_draft is True
    assert "清淡饮食" in d.client_reply


def test_redline_replace_sends():
    d = decide_client_send(
        gate_action="replace_reply", intent="qa",
        alerts=["REDLINE_DRUG_ADVICE"],
        reply="用药问题请咨询主治医生，我无法给出用药建议。")
    assert d.mode == "send"
    assert d.save_draft is False
    assert "主治医生" in d.client_reply


def test_alert_and_transfer_send():
    for action in ("alert", "transfer_human"):
        d = decide_client_send(
            gate_action=action, intent="escalate", alerts=["CRITICAL_HYPOGLYCEMIA"],
            reply="请立即就医")
        assert d.mode == "send"
        assert d.save_draft is False


def test_clarify_sends():
    d = decide_client_send(
        gate_action="clarify", intent="input", alerts=[],
        reply="请问是空腹还是餐后？")
    assert d.mode == "send"
    assert d.save_draft is False
