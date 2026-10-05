"""澄清追问的下一句：接回刚才那餐/那次运动，避免同一句确认打转。

低置信闸门会把「记录」「前一个」当成空的 input，再问一遍「饮食还是运动」。
这里在进模型前用近期对话消解。
"""
from __future__ import annotations

import re

_CLARIFY_MARKERS = (
    "想跟您确认一下",
    "请问是记录饮食",
    "是要记成饮食或运动",
    "照片收到了。想确认一下",
)

_DIET_FOLLOW = re.compile(
    r"(记录|记下|餐饮|饮食|这餐|上一餐|前一个|上一个|刚才|帮我记|餐食)"
)
_EXERCISE_FOLLOW = re.compile(r"(运动|锻炼|健身|跑步|骑车)")
_MEAL_NOTE = re.compile(
    r"(一家|两人|三口|几口|分量|的量|份量|一半|没吃完|吃完了|口味)"
)


def is_clarify_prompt(text: str) -> bool:
    t = text or ""
    return any(m in t for m in _CLARIFY_MARKERS)


def followup_kind(user_text: str) -> str | None:
    """diet / exercise / None。只认在回答「要记什么」，不认新的长问题。"""
    t = (user_text or "").strip()
    if not t or len(t) > 40:
        if not re.search(r"(餐饮|饮食|这餐).{0,8}(记|记录)", t):
            return None
    if _EXERCISE_FOLLOW.search(t) and not re.search(r"餐|饮食|吃", t):
        return "exercise"
    if _DIET_FOLLOW.search(t):
        return "diet"
    return None


def dialog_excerpt(content: str, *, direction: str = "") -> str:
    """近期对话整段交给模型。单条最多 800 字，餐评后半段的改法还在。"""
    return (content or "")[:800]


def is_meal_critique(text: str) -> bool:
    t = text or ""
    return "看清楚了" in t or ("热量估算" in t and "整体评价" in t)


def last_logged_kind(history: list) -> str | None:
    """最近一条实质助手回复刚记下的是饮食、运动还是指标。"""
    for m in reversed(history or []):
        direction = getattr(m, "direction", None) or (m[0] if isinstance(m, tuple) else "")
        content = getattr(m, "content", None) or (m[1] if isinstance(m, tuple) else "")
        content = (content or "").strip()
        if direction != "out" or not content:
            continue
        if is_clarify_prompt(content):
            continue
        if is_meal_critique(content) or ("已记下" in content and re.search(r"这餐|饮食", content)):
            return "diet"
        if re.search(r"已记下这次运动|从照片看", content) and "建议" in content:
            return "exercise"
        if "已记下" in content:
            if re.search(r"骑|跑|游|走|练|健身|运动", content):
                return "exercise"
            return "metric"
        return None
    return None


def is_fact_correction(user_text: str) -> bool:
    """刚记账之后，客户在补充或改事实。问法、道谢不算。"""
    t = (user_text or "").strip()
    if not t or len(t) > 80:
        return False
    if t in {"好的", "谢谢", "嗯", "哦", "收到", "知道了", "是的", "不是"}:
        return False
    if re.search(r"(怎么样|为什么|怎么办|多少|分析|有帮助吗)", t):
        return False
    if t.endswith(("吗", "？", "?")):
        return False
    return True


def is_meal_fact_followup(user_text: str) -> bool:
    return is_fact_correction(user_text)


def preceding_meal_critique(history: list) -> bool:
    return last_logged_kind(history) == "diet"


def is_meal_portion_note(user_text: str) -> bool:
    t = (user_text or "").strip()
    if not t or len(t) > 24:
        return False
    if re.search(r"(怎么样|为什么|怎么办|分析)", t):
        return False
    return bool(_MEAL_NOTE.search(t))


def last_assistant_text(history: list) -> str:
    for m in reversed(history or []):
        direction = getattr(m, "direction", None) or (m[0] if isinstance(m, tuple) else "")
        content = getattr(m, "content", None) or (m[1] if isinstance(m, tuple) else "")
        if direction == "out" and (content or "").strip():
            return content
    return ""


def latest_meal_desc(history: list) -> str:
    """最近一条餐图描述（去掉 [图片] 前缀）。"""
    for m in reversed(history or []):
        content = getattr(m, "content", None) or (m[1] if isinstance(m, tuple) else "")
        content = (content or "").strip()
        if content.startswith("[图片]") and re.search(r"菜|饭|汤|肉|餐", content):
            desc = content.replace("[图片]", "", 1).strip()
            return desc[:80] + ("…" if len(desc) > 80 else "")
    return ""


def meal_already_acked(history: list) -> bool:
    """澄清之前助手是否已经说过记下这餐。"""
    for m in reversed(history or []):
        direction = getattr(m, "direction", None) or (m[0] if isinstance(m, tuple) else "")
        content = getattr(m, "content", None) or (m[1] if isinstance(m, tuple) else "")
        if direction != "out":
            continue
        if is_clarify_prompt(content or ""):
            continue
        return "已记下" in (content or "") and (
            "这餐" in content or "饮食" in content or "[图片]" in content
            or "从照片看" in content
        )
    return False


def recent_portion_note(history: list, current: str = "") -> str:
    if is_meal_portion_note(current):
        return current.strip()
    for m in reversed(history or []):
        direction = getattr(m, "direction", None) or (m[0] if isinstance(m, tuple) else "")
        content = (getattr(m, "content", None) or (m[1] if isinstance(m, tuple) else "") or "").strip()
        if direction == "in" and is_meal_portion_note(content):
            return content
    return ""
