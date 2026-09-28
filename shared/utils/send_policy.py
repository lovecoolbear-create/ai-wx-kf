"""客户发送策略：哪些回复可以系统直出，哪些只进顾问草稿

对齐 docs/prd/顾问确认分级_v0.1.md + 通识营养短答直发：
- 打卡回执 / 红线危急固定话术 → 直出
- 通识营养 / lifestyle 问答 → **短答直发**（理解层已注入档案；草稿备份备查）
- medical 域试探 → 不直出，草稿备查 + 短承接
- 档案不完备时的通用科普（闸门已降级）→ 可直发短答
"""
from __future__ import annotations

from dataclasses import dataclass

from ai_platform.safety_gate.gate import GateAction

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
                       qa_subtype: str | None = None) -> SendDecision:
    """根据闸门动作与意图决定是否对客户直出。"""
    alerts = alerts or []
    reply = reply or ""

    # 危急 / 红线固定话术 / 转人工提示 → 必须直出
    if gate_action in (GateAction.ALERT.value, GateAction.TRANSFER_HUMAN.value):
        return SendDecision("send", reply, False)
    if gate_action == GateAction.REPLACE_REPLY.value:
        # 档案不完备：闸门已降级为通用科普 → 短答可直发，草稿备份
        if "PROFILE_INCOMPLETE" in alerts:
            return SendDecision(
                "send", _shorten(reply), True, draft_text=reply)
        # 其余 REPLACE 为红线话术 → 直出
        return SendDecision("send", reply, False)

    # 澄清追问：仍直出（保证打卡链路能补全）
    if gate_action == GateAction.CLARIFY.value:
        return SendDecision("send", reply, False)

    # 放行：按意图
    if intent == "qa":
        # medical：个性化医疗试探 → 转顾问
        if qa_subtype == "medical":
            return SendDecision("hold", QA_HOLD_ACK, True, draft_text=reply)
        # lifestyle / 未标 subtype 的通识营养 → 短答直发，草稿备份
        return SendDecision(
            "send", _shorten(reply), True, draft_text=reply)
    # input / chat / escalate（未走告警的）→ 直出
    return SendDecision("send", reply, False)
