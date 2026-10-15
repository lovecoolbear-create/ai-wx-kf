"""客户发送策略：哪些回复可以系统直出，哪些只进顾问草稿

转人工只由三件事决定：代码红线/硬闸、模型的 needs_human、客户原文点名转人工。
挂了顾问不再因为 qa_subtype 是 lifestyle 或 medical 就整段改成「已转达」。
记录在不在由代码查库，即使模型标成问答也不暂缓。
"""
from __future__ import annotations

from dataclasses import dataclass

from ai_platform.safety_gate.gate import GateAction
from shared.constants.service_mode import MODE_ADVISOR_BOUND, normalize_service_mode
from shared.utils.handoff_copy import hold_ack

# 已挂顾问且这一轮真的建了转交（needs_human / 点名转人工）时发给客户。
# 谁和大约何时回复由 handoff_copy 按代码核实的事实来写。
QA_HOLD_ACK = hold_ack()

# 通识短答直发字数上限（超出截断并提示可再问）
_LIFESTYLE_MAX_CHARS = 280


@dataclass
class SendDecision:
    mode: str  # send | hold | silent
    client_reply: str  # 实际发给客户的文本（hold 时用承接话术）
    save_draft: bool  # 是否把原草稿存顾问库
    draft_text: str = ""


def _shorten(text: str, limit: int = _LIFESTYLE_MAX_CHARS) -> str:
    text = (text or "").strip()
    if len(text) <= limit:
        return text
    cut = text[: limit - 1].rstrip("，,。.；;、 ")
    return cut + "…若需要更细的个性化安排，可再问顾问。"


def decide_client_send(*, gate_action: str, intent: str | None,
                       alerts: list[str] | None, reply: str,
                       qa_subtype: str | None = None,
                       service_mode: str | None = None,
                       preserve_full: bool = False,
                       symptom_topic: bool = False,
                       needs_human: bool = False,
                       record_lookup: bool = False) -> SendDecision:
    """根据闸门动作、意图与服务模式决定是否对客户直出。

    symptom_topic 仍由调用方传入，但不再单独暂缓。
    顾问接手只看 needs_human（以及更早的红线/点名转人工）。
    """
    alerts = alerts or []
    reply = reply or ""
    bound = normalize_service_mode(service_mode) == MODE_ADVISOR_BOUND
    _ = symptom_topic

    # 危急 / 转人工 → 必须直出
    if gate_action in (GateAction.ALERT.value, GateAction.TRANSFER_HUMAN.value):
        return SendDecision("send", reply, False)
    if gate_action == GateAction.REPLACE_REPLY.value:
        # 档案不完备科普：自用可直发；已挂顾问 → 建议类 hold（补档链仍可进草稿）
        if "PROFILE_INCOMPLETE" in alerts and not record_lookup:
            if bound:
                return SendDecision(
                    "hold", hold_ack(), True, draft_text=reply)
            return SendDecision(
                "send", _shorten(reply), True, draft_text=reply)
        # 其余 REPLACE 为红线话术 → 直出
        return SendDecision("send", reply, False)

    # 澄清追问：仍直出（保证打卡链路能补全）
    if gate_action == GateAction.CLARIFY.value:
        return SendDecision("send", reply, False)

    # 单餐评价整段直发（含已挂顾问）。短评不必带旧套话。
    if preserve_full and gate_action == GateAction.ALLOW.value and (reply or "").strip():
        return SendDecision("send", reply.strip(), True, draft_text=reply)

    # 记录在不在是代码事实。模型标成问答也不能改成「已转达」。
    if record_lookup and gate_action == GateAction.ALLOW.value and reply.strip():
        return SendDecision("send", reply.strip(), False)

    # 模型要求顾问接手，且已经挂了顾问：问答/闲聊改成转交回执，草稿留给顾问。
    # 打卡回执（input）仍直出，告警另外落，不把「已记下」换成这句。
    if (needs_human and bound and gate_action == GateAction.ALLOW.value
            and intent in ("qa", "chat", "escalate")):
        return SendDecision("hold", hold_ack(), True, draft_text=reply)

    # 放行：lifestyle / medical 都直出，不再按服务模式整段暂缓
    if intent == "qa":
        if qa_subtype == "medical":
            return SendDecision("send", reply, True, draft_text=reply)
        return SendDecision(
            "send", _shorten(reply), True, draft_text=reply)
    # input / chat / escalate（未走告警的）→ 直出
    return SendDecision("send", reply, False)
