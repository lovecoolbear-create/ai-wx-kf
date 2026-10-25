"""出站落点快照：定稿之后的一条 JSON，不改回复本身。"""
from __future__ import annotations

import json
import logging

from shared.utils.landing import (
    build_landing_snapshot, classify_landing, log_landing_snapshot,
)


def test_hard_gate_landing_carries_gate_id():
    landing, secondary, gate_id = classify_landing(
        gate_action="code_hard_gate",
        alerts=["CRITICAL_HYPOGLYCEMIA"],
        mode="send",
    )
    assert landing == "hard_gate_template"
    assert secondary is None
    assert gate_id == "CRITICAL_HYPOGLYCEMIA"

    landing, _, gate_id = classify_landing(
        gate_action="replace_reply",
        alerts=["REDLINE_DRUG_ADVICE"],
        mode="send",
    )
    assert landing == "hard_gate_template"
    assert gate_id == "REDLINE_DRUG_ADVICE"


def test_escalate_with_draft_is_primary_and_secondary():
    landing, secondary, gate_id = classify_landing(
        gate_action="allow",
        alerts=["ESCALATE_HANDOFF"],
        mode="hold",
        draft_saved=True,
        symptom_hold=True,
    )
    assert landing == "escalate_alert"
    assert secondary == "advisor_draft"
    assert gate_id == "symptom_hold"


def test_unbacked_strip_snapshot_marks_claims_stripped():
    snap = build_landing_snapshot(
        message_id="plain-1",
        customer_id="u_handoff",
        has_advisor=False,
        intent="qa",
        gate_action="allow",
        alerts=["PROFILE_INCOMPLETE"],
        needs_human=False,
        claims_stripped=True,
        decision_mode="send",
        composer_enabled=False,
    )
    assert snap["landing"] == "direct"
    assert snap["claims_stripped"] is True
    assert snap["needs_human"] is False
    assert snap["gate_id"] is None
    assert snap["composer_enabled"] is False


def test_snapshot_log_is_one_json_object(caplog):
    snap = build_landing_snapshot(
        message_id="m1",
        customer_id="u1",
        has_advisor=True,
        intent="qa",
        gate_action="alert",
        alerts=["CRITICAL_HYPOGLYCEMIA"],
        needs_human=None,
        claims_stripped=False,
        decision_mode="send",
    )
    with caplog.at_level(logging.INFO, logger="gateway.landing"):
        log_landing_snapshot(snap)
    lines = [r.message for r in caplog.records if r.message.startswith("outbound_landing ")]
    assert len(lines) == 1
    payload = json.loads(lines[0].split(" ", 1)[1])
    assert payload["landing"] == "hard_gate_template"
    assert payload["gate_id"] == "CRITICAL_HYPOGLYCEMIA"
    assert payload["needs_human"] is None
    assert payload["claims_stripped"] is False
    assert "reply" not in payload
