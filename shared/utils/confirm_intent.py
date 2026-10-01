"""短确认决策：拿不准先问 → 客户一句话 yes/no 再落库。"""
from __future__ import annotations

import re

_YES = re.compile(
    r"^\s*(是|对|要|好|好的|行|嗯|可以|确认|需要|记|记下|记一下|记吧|"
    r"帮我记|打卡|记上|记成|要记)[。!！~～吧呀啊]*\s*$"
    r"|^\s*记下.+"
)
_NO = re.compile(
    r"^\s*(不|否|不用|不要|别|不是|算了|不用了|别记|不要记|"
    r"只是看看|看看就好|不用记)[。!！~～吧呀啊]*\s*$"
)


def confirm_decision(text: str) -> str | None:
    """yes / no / None（接了别的话茬，取消挂起、走正常链路）。"""
    t = (text or "").strip()
    if not t:
        return None
    if _YES.search(t):
        return "yes"
    if _NO.search(t):
        return "no"
    # 「记下骑车」类
    if re.search(r"(记下|记一下|打卡|帮我记)", t):
        return "yes"
    if re.search(r"(不用|不要|别记|不记)", t):
        return "no"
    return None
