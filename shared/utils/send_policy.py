"""客户发送策略：哪些回复可以系统直出，哪些只进顾问草稿

转人工只由三件事决定：代码红线/硬闸、模型的 needs_human、客户原文点名转人工。
挂了顾问不再因为 qa_subtype 是 lifestyle 或 medical 就整段改成「已转达」。
记录在不在由代码查库，即使模型标成问答也不暂缓。
症状是代码硬闸：已经建了转交告警、并且有绑定顾问时，才换成无时效回执。
没建单就不说已经转达。回复时限在调用时读取，默认不承诺。
服务模式不决定暂缓。只有超出企微客服文本字节上限才截短：
自用说接着问我，已挂顾问可以说再问顾问。
"""
from __future__ import annotations

from dataclasses import dataclass

from ai_platform.safety_gate.gate import GateAction
from shared.constants.service_mode import is_advisor_bound
from shared.utils.handoff_copy import receipt_for

# 企微客服 send_msg 的 text.content 上限是 2048 字节。
# 这是通道长度，不是生活方式问答的口吻字数。
_WECOM_TEXT_BYTES = 2048
_TRUNC_SELF = "…想细聊可以接着问我。"
_TRUNC_BOUND = "…若需要更细的个性化安排，可再问顾问。"


def qa_hold_ack(*, include_window: bool = True) -> str:
    """普通转交回执。调用时读回复时限。没有建单的路径不要用这句。"""
    text = receipt_for(
        advisor_userid="bound", alert_created=True, include_window=include_window)
    return text or ""


@dataclass
class SendDecision:
    mode: str  # send | hold | silent
    client_reply: str  # 实际发给客户的文本（hold 时用承接话术）
    save_draft: bool  # 是否把原草稿存顾问库
    draft_text: str = ""


def _advisor_known(service_mode: str | None, advisor_userid: str | None) -> bool:
    """截短后缀用。有顾问账号，或模式已是 advisor_bound，才提顾问。"""
    if (advisor_userid or "").strip():
        return True
    return is_advisor_bound(service_mode)


def _utf8_len(text: str) -> int:
    return len((text or "").encode("utf-8"))


def _cut_utf8(text: str, budget: int) -> str:
    """按字节裁切，不把一个汉字切成半个。"""
    raw = (text or "").encode("utf-8")
    if len(raw) <= budget:
        return text or ""
    clipped = raw[:budget].decode("utf-8", errors="ignore")
    return clipped.rstrip("，,。.；;、 \n")


def _shorten(text: str, limit: int = _WECOM_TEXT_BYTES, *,
             bound: bool = False) -> str:
    text = (text or "").strip()
    if _utf8_len(text) <= limit:
        return text
    suffix = _TRUNC_BOUND if bound else _TRUNC_SELF
    room = limit - _utf8_len(suffix)
    if room < 1:
        return suffix
    return _cut_utf8(text, room) + suffix


def _handoff_receipt(alerts: list[str], advisor_userid: str | None, *,
                     include_window: bool) -> str | None:
    """这一轮告警里已经有转交、并且账号非空，才给出可以发给客户的回执。"""
    if "ESCALATE_HANDOFF" not in (alerts or []):
        return None
    return receipt_for(
        advisor_userid=advisor_userid, alert_created=True,
        include_window=include_window)


def decide_client_send(*, gate_action: str, intent: str | None,
                       alerts: list[str] | None, reply: str,
                       qa_subtype: str | None = None,
                       service_mode: str | None = None,
                       preserve_full: bool = False,
                       symptom_topic: bool = False,
                       symptom_cause: bool = False,
                       user_text: str = "",
                       needs_human: bool = False,
                       record_lookup: bool = False,
                       advisor_userid: str | None = None) -> SendDecision:
    """根据闸门动作、意图与是否真的建单决定是否对客户直出。

    symptom_topic 由调用方算好（症状词、胃疼，或模型抽出的症状）。
    服务模式本身不决定暂缓；没有顾问账号、或这一轮没落下转交告警，就不说已转达。
    """
    alerts = alerts or []
    reply = reply or ""
    bound = _advisor_known(service_mode, advisor_userid)

    # 危急 / 转人工 → 必须直出。这些模板不附回复时限。
    if gate_action in (GateAction.ALERT.value, GateAction.TRANSFER_HUMAN.value):
        return SendDecision("send", reply, False)
    if gate_action == GateAction.REPLACE_REPLY.value:
        # 档案不完备：科普直出。只有这一轮另外真的建了转交，才换成回执。
        if "PROFILE_INCOMPLETE" in alerts and not record_lookup:
            handed = _handoff_receipt(alerts, advisor_userid, include_window=True)
            if handed:
                return SendDecision("hold", handed, True, draft_text=reply)
            return SendDecision(
                "send", _shorten(reply, bound=bound), True, draft_text=reply)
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

    # 症状成因：先把生活方式层直出。有转交告警和顾问账号才接回执，不带时限。
    # 没有核实过的回执，就不写已转达，改请客户自己联系营养师或顾问。
    if symptom_cause and gate_action == GateAction.ALLOW.value:
        from shared.utils.reply_boundary import symptom_cause_client_reply
        handed = _handoff_receipt(alerts, advisor_userid, include_window=False)
        text = symptom_cause_client_reply(user_text, receipt=handed)
        return SendDecision("send", text, True, draft_text=reply)

    # 症状硬闸：回执不带回复时限。没建单就照常把模型的话发出去。
    if (symptom_topic and gate_action == GateAction.ALLOW.value
            and intent in ("qa", "chat", "escalate")):
        handed = _handoff_receipt(alerts, advisor_userid, include_window=False)
        if handed:
            return SendDecision("hold", handed, True, draft_text=reply)

    # 模型要求顾问接手，且这一轮已经落下转交告警：问答/闲聊改成回执。
    # 打卡回执（input）仍直出，告警另外落，不把「已记下」换成这句。
    if (needs_human and gate_action == GateAction.ALLOW.value
            and intent in ("qa", "chat", "escalate")):
        handed = _handoff_receipt(alerts, advisor_userid, include_window=True)
        if handed:
            return SendDecision("hold", handed, True, draft_text=reply)

    # 放行：lifestyle / medical 都直出，不再按服务模式整段暂缓
    if intent == "qa":
        if qa_subtype == "medical":
            return SendDecision("send", reply, True, draft_text=reply)
        return SendDecision(
            "send", _shorten(reply, bound=bound), True, draft_text=reply)
    # input / chat / escalate（未走告警的）→ 直出
    return SendDecision("send", reply, False)


def decide_solar_attach(**kwargs):
    """节气贴士附带或抑制。正文选择在静态表里完成，这里只转交判定。"""
    from shared.solar.policy import decide_tip
    return decide_tip(**kwargs)
