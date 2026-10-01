"""服务模式（ADR-005）：self 自用记账 / advisor_bound 已挂顾问"""
from __future__ import annotations

MODE_SELF = "self"
MODE_ADVISOR_BOUND = "advisor_bound"
VALID_MODES = frozenset({MODE_SELF, MODE_ADVISOR_BOUND})


def normalize_service_mode(value: str | None) -> str:
    v = (value or "").strip() or MODE_SELF
    return v if v in VALID_MODES else MODE_SELF


def is_advisor_bound(mode: str | None) -> bool:
    return normalize_service_mode(mode) == MODE_ADVISOR_BOUND
