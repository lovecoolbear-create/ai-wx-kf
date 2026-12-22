"""节气问答的代码事实：term_on 为准，发出前核对正文。

当天属于哪个节气由 calendar.term_on 计算。终审合成可以措辞，但不能把当天
说成另一个节气。本模块不决定贴士是否附带，也不改发送/转交。
"""
from __future__ import annotations

import re
from datetime import date, datetime, timedelta, timezone

from shared.solar.calendar import TERM_NAMES, next_term_date_on_or_after, term_on

_BJ = timezone(timedelta(hours=8))

_TERM_ALT = "|".join(TERM_NAMES)
_TODAY = re.compile(r"今天|今日|当天|现在|当前")
_YESNO = re.compile(r"吗|么|嘛|是不是|是否")
_WHAT_TERM = re.compile(
    r"什么节气|哪个节气|哪一个节气|啥节气|当前节气|今天的节气|今日节气"
)
_DENY = re.compile(
    rf"(不是|并非|还没到|未到|不算|没有到).{{0,6}}({_TERM_ALT})"
)
_AFFIRM = re.compile(
    rf"(确实是|就是|已经是|正是|是).{{0,8}}({_TERM_ALT})"
)
_SENTENCE = re.compile(r"[^。！？\n]+[。！？\n]?")


def solar_fact_now() -> datetime:
    """北京时间。与客服边界层同一时钟，测试可以替换，不靠真实日期。"""
    from shared.utils.reply_boundary import boundary_now
    return boundary_now()


def solar_fact_day(moment: datetime | None = None) -> date:
    current = moment or solar_fact_now()
    if current.tzinfo is None:
        current = current.replace(tzinfo=_BJ)
    return current.astimezone(_BJ).date()


def asked_term_names(text: str) -> list[str]:
    blob = text or ""
    return [name for name in TERM_NAMES if name in blob]


def is_solar_term_question(text: str) -> bool:
    """客户在问今天/当前是不是某个节气，或今天是什么节气。"""
    blob = (text or "").strip()
    if not blob:
        return False
    if _WHAT_TERM.search(blob):
        return True
    names = asked_term_names(blob)
    if not names:
        return "节气" in blob and bool(_TODAY.search(blob) or _YESNO.search(blob))
    # 「清明是哪一天」是节日日期，不是在问当天节气。
    if _TODAY.search(blob):
        return True
    return bool(_YESNO.search(blob))


def solar_facts_for_composer(user_text: str,
                             day: date | None = None) -> dict | None:
    """节气问答交给终审的代码事实。非节气问答返回 None。"""
    if not is_solar_term_question(user_text):
        return None
    when = day or solar_fact_day()
    actual = term_on(when)
    asked = asked_term_names(user_text)
    facts = {
        "as_of": when.isoformat(),
        "term_on": actual,
        "rule": "当天节气以 term_on 为准，不得改写，不得按往年习惯另说。",
    }
    if asked:
        facts["asked_terms"] = asked
        facts["asked_term_dates"] = {
            name: next_term_date_on_or_after(when, name).isoformat()
            for name in asked
        }
    return facts


def _date_cn(day: date) -> str:
    return f"{day.year}年{day.month}月{day.day}日"


def _month_day(day: date) -> str:
    return f"{day.month}月{day.day}日"


def solar_term_fact_reply(user_text: str, day: date | None = None) -> str:
    """按 term_on 写出当天节气。问到的节气若不是当天，写明交节日期。"""
    when = day or solar_fact_day()
    actual = term_on(when)
    asked = asked_term_names(user_text)
    head = f"今天是{_date_cn(when)}"
    if asked and all(name == actual for name in asked):
        return f"{head}，是{actual}。"
    parts = [f"{head}，当前节气是{actual}。"]
    for name in asked:
        if name == actual:
            continue
        start = next_term_date_on_or_after(when, name)
        if start == when:
            parts.append(f"{name}在今天。")
        elif start > when:
            parts.append(f"{name}在{_month_day(start)}。")
        else:
            parts.append(f"{name}已过，下一次在{_month_day(start)}。")
    return "".join(parts)


def _mentions_day(reply: str, day: date) -> bool:
    text = reply or ""
    return (
        _month_day(day) in text
        or f"{day.month}月{day.day}号" in text
        or day.isoformat() in text
        or f"{day.year}年{day.month}月{day.day}日" in text
    )


def _denied_names(reply: str) -> set[str]:
    return {matched.group(2) for matched in _DENY.finditer(reply or "")}


def affirms_term_as_today(reply: str, name: str) -> bool:
    """正文是否把 name 说成当天的节气。交节日期陈述和否定不算。"""
    text = reply or ""
    if name not in text:
        return False
    cleaned = _DENY.sub("", text)
    if name not in cleaned:
        return False
    if re.search(rf"{re.escape(name)}在", cleaned) and not re.search(
            rf"(今天|今日|当天|现在|当前).{{0,16}}{re.escape(name)}(?!在)",
            cleaned):
        if not _AFFIRM.search(cleaned) or name not in {
                m.group(2) for m in _AFFIRM.finditer(cleaned)}:
            return False
    affirmed = {m.group(2) for m in _AFFIRM.finditer(cleaned)}
    if name in affirmed:
        return True
    for sentence in _SENTENCE.findall(cleaned):
        if name not in sentence or not _TODAY.search(sentence):
            continue
        if re.search(rf"{re.escape(name)}在", sentence) and not re.search(
                rf"(今天|今日|当天).{{0,12}}(是|就是|确实是).{{0,8}}"
                rf"{re.escape(name)}",
                sentence):
            continue
        if re.search(
                rf"(今天|今日|当天|现在|当前).{{0,24}}{re.escape(name)}",
                sentence):
            return True
    return False


def _today_claimed_terms(reply: str) -> set[str]:
    claimed = set()
    denied = _denied_names(reply)
    for name in TERM_NAMES:
        if name in denied and not affirms_term_as_today(reply, name):
            continue
        if affirms_term_as_today(reply, name):
            claimed.add(name)
    return claimed


def _qa_reply_matches_facts(user_text: str, reply: str, day: date) -> bool:
    actual = term_on(day)
    text = reply or ""
    if actual not in text:
        return False
    claimed = _today_claimed_terms(text)
    if any(name != actual for name in claimed):
        return False
    for name in asked_term_names(user_text):
        if name == actual:
            continue
        if affirms_term_as_today(text, name):
            return False
        start = next_term_date_on_or_after(day, name)
        if not _mentions_day(text, start):
            return False
    return True


def guard_solar_term_reply(user_text: str, reply: str,
                           day: date | None = None) -> str:
    """发出前核对正文节气判断。不一致或节气问答没说到代码事实时，改成代码答法。

    节日习俗闲聊（如「冬至要吃饺子」）只要没有把当天说成错误节气，原文留下。
    """
    when = day or solar_fact_day()
    text = reply or ""
    actual = term_on(when)
    if is_solar_term_question(user_text):
        if _qa_reply_matches_facts(user_text, text, when):
            return text
        return solar_term_fact_reply(user_text, when)
    claimed = _today_claimed_terms(text)
    if any(name != actual for name in claimed):
        return solar_term_fact_reply(user_text, when)
    return text
