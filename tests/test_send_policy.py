"""客户发送策略：lifestyle 短答直发；medical 进草稿；打卡与红线直出"""
from __future__ import annotations

from shared.utils.send_policy import decide_client_send, qa_hold_ack


def test_lifestyle_qa_sends_short_and_saves_draft():
    d = decide_client_send(
        gate_action="allow", intent="qa", qa_subtype="lifestyle", alerts=[],
        reply="维生素C有助于抗氧化，随餐服用吸收更好。具体用量以顾问方案为准。")
    assert d.mode == "send"
    assert d.save_draft is True
    assert "维生素C" in d.client_reply
    assert "维生素C" in d.draft_text
    assert d.client_reply != qa_hold_ack()


def test_lifestyle_sends_when_advisor_bound_without_needs_human():
    d = decide_client_send(
        gate_action="allow", intent="qa", qa_subtype="lifestyle", alerts=[],
        reply="维生素C有助于抗氧化。",
        service_mode="advisor_bound")
    assert d.mode == "send"
    assert "维生素C" in d.client_reply
    assert d.client_reply != qa_hold_ack()
    assert "已转达" not in d.client_reply


def test_input_still_sends_when_advisor_bound():
    d = decide_client_send(
        gate_action="allow", intent="input", alerts=[],
        reply="已记下空腹血糖 6.2 mmol/L",
        service_mode="advisor_bound")
    assert d.mode == "send"
    assert "6.2" in d.client_reply


def test_medical_qa_sends_until_needs_human():
    """挂顾问的 medical 不再整段暂缓。只有 needs_human 才换成转交回执。"""
    plain = decide_client_send(
        gate_action="allow", intent="qa", qa_subtype="medical", alerts=[],
        reply="是否确诊需要医院检查，由医生判断。",
        service_mode="advisor_bound")
    assert plain.mode == "send"
    assert "医院检查" in plain.client_reply
    assert plain.client_reply != qa_hold_ack()

    held = decide_client_send(
        gate_action="allow", intent="qa", qa_subtype="medical",
        alerts=["ESCALATE_HANDOFF"],
        reply="是否确诊需要医院检查，由医生判断。",
        service_mode="advisor_bound", needs_human=True,
        advisor_userid="adv_1")
    assert held.mode == "hold"
    assert held.save_draft is True
    assert held.client_reply == qa_hold_ack()
    assert "您的顾问" in held.client_reply
    assert "请稍候" not in held.client_reply
    assert "一个工作日" not in held.client_reply
    assert "确诊" in held.draft_text
    # 没建单、或没有顾问账号：不说已转达
    open_claim = decide_client_send(
        gate_action="allow", intent="qa", qa_subtype="medical", alerts=[],
        reply="是否确诊需要医院检查，由医生判断。",
        service_mode="advisor_bound", needs_human=True,
        advisor_userid="adv_1")
    assert open_claim.mode == "send"
    assert "已转达" not in open_claim.client_reply


def test_bound_meal_critique_sends_even_when_marked_medical():
    """单餐短评整段直发。模型标成 medical 也不换成顾问承接。"""
    critique = "蛋白少了些，青菜可以再多一点。"
    d = decide_client_send(
        gate_action="allow", intent="qa", qa_subtype="medical", alerts=[],
        reply=critique, service_mode="advisor_bound", preserve_full=True)
    assert d.mode == "send"
    assert d.client_reply == critique
    assert d.client_reply != qa_hold_ack()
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


def test_lifestyle_keeps_reply_past_old_280_cap():
    """旧的 280 字口吻上限不再截断。草稿仍整段留下。"""
    text = "晚饭可以先把主食换成粗粮，蛋白质和蔬菜分开看。" * 16
    assert len(text) > 280
    assert len(text.encode("utf-8")) < 2048
    d = decide_client_send(
        gate_action="allow", intent="qa", qa_subtype="lifestyle",
        alerts=[], reply=text)
    assert d.mode == "send"
    assert d.client_reply == text
    assert "想细聊可以接着问我" not in d.client_reply
    assert d.draft_text == text


def test_lifestyle_truncates_only_past_wecom_bytes():
    """自用截短只为企微 2048 字节。不能把客户指向一个不存在的顾问。"""
    long = "甲" * 800
    assert len(long.encode("utf-8")) > 2048
    d = decide_client_send(
        gate_action="allow", intent="qa", qa_subtype="lifestyle",
        alerts=[], reply=long)
    assert d.mode == "send"
    assert len(d.client_reply.encode("utf-8")) <= 2048
    assert "想细聊可以接着问我" in d.client_reply
    assert "顾问" not in d.client_reply
    assert "可再问顾问" not in d.client_reply
    assert len(d.draft_text) == 800


def test_lifestyle_truncates_long_reply_for_bound_advisor():
    long = "甲" * 800
    d = decide_client_send(
        gate_action="allow", intent="qa", qa_subtype="lifestyle",
        alerts=[], reply=long, service_mode="advisor_bound",
        advisor_userid="adv_1")
    assert d.mode == "send"
    assert len(d.client_reply.encode("utf-8")) <= 2048
    assert "可再问顾问" in d.client_reply
    assert "想细聊可以接着问我" not in d.client_reply
    assert len(d.draft_text) == 800


def test_input_sends_ack():
    d = decide_client_send(
        gate_action="allow", intent="input", alerts=[],
        reply="已记下空腹血糖 6.2 mmol/L")
    assert d.mode == "send"
    assert d.save_draft is False
    assert "6.2" in d.client_reply


def test_profile_incomplete_bound_does_not_claim_handoff():
    d = decide_client_send(
        gate_action="replace_reply", intent="qa",
        alerts=["PROFILE_INCOMPLETE"],
        reply="一般人群可先注意清淡饮食……",
        service_mode="advisor_bound", advisor_userid="adv_1")
    assert d.mode == "send"
    assert "清淡饮食" in d.client_reply
    assert "已转达" not in d.client_reply


def test_symptom_hold_has_no_reply_window(monkeypatch):
    monkeypatch.setenv("HANDOFF_REPLY_WINDOW", "两个小时")
    symptom = decide_client_send(
        gate_action="allow", intent="chat", alerts=["ESCALATE_HANDOFF"],
        reply="先观察。", advisor_userid="adv_1", symptom_topic=True)
    assert symptom.mode == "hold"
    assert "两个小时" not in symptom.client_reply
    assert "已转达您的顾问" in symptom.client_reply
    needs = decide_client_send(
        gate_action="allow", intent="qa", qa_subtype="lifestyle",
        alerts=["ESCALATE_HANDOFF"], reply="这周读数一直往上走。",
        needs_human=True, advisor_userid="adv_1")
    assert "两个小时" in needs.client_reply


def test_profile_incomplete_sends_degraded_edu():
    d = decide_client_send(
        gate_action="replace_reply", intent="qa",
        alerts=["PROFILE_INCOMPLETE"],
        reply="一般人群可先注意清淡饮食……")
    assert d.mode == "send"
    assert d.save_draft is True
    assert "清淡饮食" in d.client_reply


def test_record_lookup_is_not_held_for_bound_qa():
    fact = "昨天晚餐有记录：19:44 紫米饭、肠粉或米皮卷"
    d = decide_client_send(
        gate_action="allow", intent="qa", qa_subtype="lifestyle", alerts=[],
        reply=fact, service_mode="advisor_bound", record_lookup=True,
        needs_human=True)
    assert d.mode == "send"
    assert d.client_reply == fact
    assert "已转达" not in d.client_reply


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
