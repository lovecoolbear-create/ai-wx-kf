"""转交回执：谁、有没有真的建单、大约何时回复，都由代码填。

没有可靠的回复时效数据。时间用配置 HANDOFF_REPLY_WINDOW，
缺省「一个工作日」，不从对话里现编一个期限。
顾问侧只存了绑定账号，没有可展示的姓名，所以称「您的顾问」，不编人名。
没建单就不声称已经转达。
"""
from __future__ import annotations

import os

_DEFAULT_WINDOW = "一个工作日"


def handoff_reply_window() -> str:
    raw = os.environ.get("HANDOFF_REPLY_WINDOW", "").strip()
    return raw or _DEFAULT_WINDOW


def handoff_target(*, advisor_userid: str | None, alert_created: bool) -> str | None:
    """建了单才有转交对象。有绑定账号是顾问，没有则是人工客服。"""
    if not alert_created:
        return None
    if (advisor_userid or "").strip():
        return "您的顾问"
    return "人工客服"


def hold_ack(*, target: str = "您的顾问", window: str | None = None) -> str:
    when = (window or handoff_reply_window()).strip() or _DEFAULT_WINDOW
    if target == "人工客服":
        return f"收到您的问题，已转达人工客服。对方一般会在{when}内回复。"
    who = target or "您的顾问"
    return (
        f"收到您的问题，已转达{who}。"
        f"对方一般会在{when}内回复。"
        "（记录与提醒由助手协助，判断与关心由顾问本人完成）"
    )


def escalate_reply(*, target: str = "您的顾问", window: str | None = None) -> str:
    when = (window or handoff_reply_window()).strip() or _DEFAULT_WINDOW
    who = target or "您的顾问"
    return f"这个情况需要专人跟进。已转达{who}，对方一般会在{when}内回复。"


def receipt_for(*, advisor_userid: str | None, alert_created: bool,
                kind: str = "hold", window: str | None = None) -> str | None:
    """没建单返回 None，调用方不得改写成已经转达。"""
    target = handoff_target(
        advisor_userid=advisor_userid, alert_created=alert_created)
    if target is None:
        return None
    if kind == "escalate":
        return escalate_reply(target=target, window=window)
    return hold_ack(target=target, window=window)
