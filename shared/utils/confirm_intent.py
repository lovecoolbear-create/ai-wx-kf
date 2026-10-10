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


# 疑问句式：即使带「分析/怎么样」也不视为确认记账（走正常理解链路回答问题）
# 2026-10-11 🔴-2：pending 确认曾把「这个汤怎么样」强制记账，吞掉真问题
_QUESTION_HINT = re.compile(r"(吗|？|\?|怎么样|怎么吃|为什么|多少|如何|是否)")

# 明确确认组合：「分析完记下/直接记下/下次直接分析记下」类
_EXPLICIT_CONFIRM_COMBO = re.compile(
    r"(分析完.{0,8}(记下|记吧|记录)|点评完.{0,8}(记下|记吧|记录)|"
    r"直接(帮我)?(分析|点评)?.{0,8}(记下|记吧|记录)|记下吧|确认(记|记录))"
)


def looks_like_question(text: str) -> bool:
    """疑问句式 → 不视为确认，走正常理解链路。"""
    return bool(_QUESTION_HINT.search(text or ""))


def explicit_confirm_combo(text: str) -> bool:
    """明确确认组合（分析完记下/直接记下类），可视为确认记账。"""
    return bool(_EXPLICIT_CONFIRM_COMBO.search(text or ""))
