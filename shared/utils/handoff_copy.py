"""转交回执：谁、这一轮有没有真的建单，都由代码填。

没建单、或没有绑定的顾问账号，就不说已经转达。
没有人工客服队列在消费这类告警，空账号不改口说已转达人工客服。

回复时间默认不承诺。只有环境变量 HANDOFF_REPLY_WINDOW 被显式配上时才附上。
危急值和症状升级不用这句带时间的回执，仍走原来的就医模板或无时效承接。
顾问侧只存了绑定账号，没有可展示的姓名，所以称「您的顾问」。
"""
from __future__ import annotations

import os


def handoff_reply_window() -> str | None:
    """未配置就返回 None。调用方不得自己填一个期限。"""
    raw = os.environ.get("HANDOFF_REPLY_WINDOW", "").strip()
    return raw or None


def receipt_for(*, advisor_userid: str | None, alert_created: bool,
                include_window: bool = True) -> str | None:
    """这一轮确已落了告警、并且有绑定顾问，才可以说已转达。

    include_window 只对普通转交开放。症状升级传 False，不附回复时限。
    """
    if not alert_created or not (advisor_userid or "").strip():
        return None
    text = (
        "收到您的问题，已转达您的顾问。顾问看到后会回复您。"
        "（记录与提醒由助手协助，判断与关心由顾问本人完成）"
    )
    window = handoff_reply_window() if include_window else None
    if window:
        text = (
            "收到您的问题，已转达您的顾问。"
            f"对方一般会在{window}内回复。顾问看到后会回复您。"
            "（记录与提醒由助手协助，判断与关心由顾问本人完成）"
        )
    return text


def escalate_text() -> str:
    """点名转人工、且这一轮会建单时的升级句。读配置发生在调用时。"""
    text = "这个情况需要专人跟进。已转达您的顾问。顾问看到后会回复您。"
    window = handoff_reply_window()
    if window:
        text = (
            "这个情况需要专人跟进。已转达您的顾问，"
            f"对方一般会在{window}内回复。"
        )
    return text
