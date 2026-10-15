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


def client_has_advisor(client) -> bool:
    """有绑定顾问账号才算有人接。只标了顾问模式、账号是空的，不算。

    旧的调用方没带 bound_advisor_userid（字段为 None）时，仍看服务模式。
    管道会显式传入空串，空串就是没有顾问。
    """
    if client is None:
        return False
    userid = getattr(client, "bound_advisor_userid", None)
    if userid is not None:
        return bool(str(userid).strip())
    return is_advisor_bound(getattr(client, "service_mode", None))
