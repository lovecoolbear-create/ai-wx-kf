"""客户回复落点快照。

回复已经由代码定稿之后，在出站前记一条结构化记录。
这里不改文案、不建告警、也不给工作台查询。
"""
from __future__ import annotations

import json
import logging

logger = logging.getLogger("gateway.landing")

LANDING_DIRECT = "direct"
LANDING_ADVISOR_DRAFT = "advisor_draft"
LANDING_ESCALATE = "escalate_alert"
LANDING_HARD_GATE = "hard_gate_template"

_HARD_ACTIONS = ("alert", "transfer_human", "replace_reply", "code_hard_gate")


def first_hard_gate_id(alerts) -> str | None:
    """硬闸名。非硬闸返回 None。多条时取第一条危急或红线。"""
    for flag in alerts or []:
        name = str(flag or "").strip()
        if not name:
            continue
        if name.startswith(("CRITICAL_", "REDLINE_")) or name == "DRUG_CONFLICT_TRANSFER":
            return name
    return None


def classify_landing(
    *,
    gate_action: str | None,
    alerts,
    mode: str | None = None,
    draft_saved: bool = False,
    symptom_hold: bool = False,
    escalated_reply: bool = False,
) -> tuple[str, str | None, str | None]:
    """主落点、可并存的次落点、硬闸名。

    客户看到的那条正文决定主落点。顾问草稿同时留下时记在次落点。
    """
    hard = first_hard_gate_id(alerts)
    action = gate_action or ""
    if hard and action in _HARD_ACTIONS:
        return LANDING_HARD_GATE, None, hard
    names = [str(flag) for flag in (alerts or []) if str(flag or "").strip()]
    escalate = "ESCALATE_HANDOFF" in names
    if escalate and (mode == "hold" or escalated_reply):
        secondary = LANDING_ADVISOR_DRAFT if draft_saved else None
        gate_id = "symptom_hold" if symptom_hold else None
        return LANDING_ESCALATE, secondary, gate_id
    if mode == "hold" and draft_saved:
        return LANDING_ADVISOR_DRAFT, None, None
    if escalate:
        return LANDING_DIRECT, LANDING_ESCALATE, None
    return LANDING_DIRECT, None, None


def alert_type_for(*, alerts, landing: str, gate_id: str | None) -> str | None:
    """本轮用来对照回执的那条告警。没有告警就是 None。"""
    names = [str(flag) for flag in (alerts or []) if str(flag or "").strip()]
    if landing == LANDING_HARD_GATE and gate_id:
        return gate_id
    if "ESCALATE_HANDOFF" in names:
        return "ESCALATE_HANDOFF"
    if not names:
        return None
    return names[0]


def build_landing_snapshot(
    *,
    message_id: str | None,
    customer_id: str,
    has_advisor: bool,
    intent: str | None,
    gate_action: str | None,
    alerts,
    needs_human: bool | None,
    claims_stripped: bool,
    decision_mode: str | None = None,
    draft_saved: bool = False,
    symptom_hold: bool = False,
    escalated_reply: bool = False,
    composer_enabled: bool = False,
) -> dict:
    landing, secondary, gate_id = classify_landing(
        gate_action=gate_action,
        alerts=alerts,
        mode=decision_mode,
        draft_saved=draft_saved,
        symptom_hold=symptom_hold,
        escalated_reply=escalated_reply,
    )
    return {
        "message_id": message_id or None,
        "customer_id": customer_id,
        "has_advisor": bool(has_advisor),
        "intent": intent,
        "landing": landing,
        "landing_secondary": secondary,
        "gate_id": gate_id,
        "alert_type": alert_type_for(
            alerts=alerts, landing=landing, gate_id=gate_id),
        "needs_human": needs_human,
        "claims_stripped": bool(claims_stripped),
        "composer_enabled": bool(composer_enabled),
    }


def log_landing_snapshot(snapshot: dict) -> None:
    """一条 JSON，给离线复盘。不写回复正文。"""
    logger.info(
        "outbound_landing %s",
        json.dumps(snapshot, ensure_ascii=False, sort_keys=True),
    )
