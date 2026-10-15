"""客户发送策略：哪些回复可以系统直出，哪些只进顾问草稿

对齐 ADR-005 + 顾问确认分级 v0.2：
- service_mode=self：打卡/通识/红线可直出（普通人自记）
- service_mode=advisor_bound：lifestyle 建议 hold，由顾问发；打卡与红线仍直出
"""
from __future__ import annotations

from dataclasses import dataclass

from ai_platform.safety_gate.gate import GateAction
from shared.constants.service_mode import MODE_ADVISOR_BOUND, normalize_service_mode

# medical / 仍须顾问接的短承接
QA_HOLD_ACK = (
    "收到您的问题，已转达顾问，请稍候～"
    "（记录与提醒由助手协助，判断与关心由顾问本人完成）"
)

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
                       symptom_topic: bool = False) -> SendDecision:
    """根据闸门动作、意图与服务模式决定是否对客户直出。"""
    alerts = alerts or []
    reply = reply or ""
    bound = normalize_service_mode(service_mode) == MODE_ADVISOR_BOUND

    # 危急 / 转人工 → 必须直出
    if gate_action in (GateAction.ALERT.value, GateAction.TRANSFER_HUMAN.value):
        return SendDecision("send", reply, False)
    if gate_action == GateAction.REPLACE_REPLY.value:
        # 档案不完备科普：自用可直发；已挂顾问 → 建议类 hold（补档链仍可进草稿）
        if "PROFILE_INCOMPLETE" in alerts:
            if bound:
                return SendDecision(
                    "hold", QA_HOLD_ACK, True, draft_text=reply)
            return SendDecision(
                "send", _shorten(reply), True, draft_text=reply)
        # 其余 REPLACE 为红线话术 → 直出
        return SendDecision("send", reply, False)

    # 澄清追问：仍直出（保证打卡链路能补全）
    if gate_action == GateAction.CLARIFY.value:
        return SendDecision("send", reply, False)

    # 单餐评价整段直发（含已挂顾问）。短评不必带旧套话。
    # lifestyle / medical 都不因此换成「已转达顾问」。
    if preserve_full and gate_action == GateAction.ALLOW.value and (reply or "").strip():
        return SendDecision("send", reply.strip(), True, draft_text=reply)

    # 挂顾问：症状叙述也进草稿，不只看 qa_subtype。
    if (bound and symptom_topic and gate_action == GateAction.ALLOW.value):
        return SendDecision("hold", QA_HOLD_ACK, True, draft_text=reply)

    # 放行：按意图
    if intent == "qa":
        if qa_subtype == "medical":
            if bound:
                return SendDecision("hold", QA_HOLD_ACK, True, draft_text=reply)
            return SendDecision("send", reply, True, draft_text=reply)
        # lifestyle / 通识
        if bound:
            return SendDecision("hold", QA_HOLD_ACK, True, draft_text=reply)
        return SendDecision(
            "send", _shorten(reply), True, draft_text=reply)
    # input / chat / escalate（未走告警的）→ 直出
    return SendDecision("send", reply, False)
