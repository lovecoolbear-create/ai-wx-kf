"""营养师工作台 / Bot 客户可见范围

规则：
- 已绑定 bound_advisor_userid → 仅该营养师可见
- 未绑定（空）→ 所有营养师可见（普通企微客服用户）
- advisor_userid 为空 → 不做隔离（未配置 ADVISOR_USERIDS 时的开发/旧行为）
"""
from __future__ import annotations

from typing import Any, Iterable, Optional


def bound_advisor_of(client: Any) -> str:
    return (getattr(client, "bound_advisor_userid", None) or "").strip()


def client_in_advisor_scope(client: Any, advisor_userid: Optional[str]) -> bool:
    adv = (advisor_userid or "").strip()
    if not adv:
        return True
    bound = bound_advisor_of(client)
    if not bound:
        return True
    return bound == adv


def filter_clients(clients: Iterable[Any],
                   advisor_userid: Optional[str]) -> list[Any]:
    return [c for c in clients if client_in_advisor_scope(c, advisor_userid)]


def uid_in_advisor_scope(
    external_userid: str,
    clients_by_uid: dict[str, Any],
    advisor_userid: Optional[str],
) -> bool:
    adv = (advisor_userid or "").strip()
    if not adv:
        return True
    c = clients_by_uid.get(external_userid)
    if c is None:
        return True
    return client_in_advisor_scope(c, advisor_userid)


def filter_by_external_userid(
    items: Iterable[Any],
    clients_by_uid: dict[str, Any],
    advisor_userid: Optional[str],
    *,
    attr: str = "external_userid",
) -> list[Any]:
    return [
        x for x in items
        if uid_in_advisor_scope(
            getattr(x, attr, "") or "", clients_by_uid, advisor_userid)
    ]


def filter_by_client_id(
    items: Iterable[Any],
    clients_by_id: dict[int, Any],
    advisor_userid: Optional[str],
    *,
    attr: str = "client_id",
) -> list[Any]:
    """按 client_id 过滤；找不到客户档案的条目在隔离开启时隐藏。"""
    adv = (advisor_userid or "").strip()
    if not adv:
        return list(items)
    out = []
    for x in items:
        c = clients_by_id.get(getattr(x, attr, None))
        if c is not None and client_in_advisor_scope(c, adv):
            out.append(x)
    return out
