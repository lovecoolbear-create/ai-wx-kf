"""无关闲聊上的「刚完成…目标」收尾。

方案标题进了画像之后，模型会把它当成刚完成的目标，接到堵车、加班这类话后面。
这一轮没在问方案、补剂或打卡时，把这种进度钩子拿掉。怎么接这件事对身体的影响，仍由模型写。
整段只剩钩子时保留原文，避免回复被删空。
"""
from __future__ import annotations

import re


_RELATES = re.compile(
    r"方案|补剂|营养素|保健品|补充剂|打卡|依从|漏服|"
    r"目标|(?:我的|目前的|当前|营养|补充)计划|"
    r"吃了没|吃没吃|按时吃|忘记吃|漏吃"
)

# 「你刚完成 E2E 补剂测试目标」以及「刚刚完成今天的方案」。
_PROGRESS_HOOK = re.compile(
    r"(?:你|您).{0,8}(?:刚|刚刚|才|已经)?完成[^，,。！？!?\n]{0,48}(?:目标|方案|计划)"
    r"|(?:刚|刚刚)完成[^，,。！？!?\n]{0,48}(?:目标|方案|计划)"
    r"|(?:你|您)的?(?:方案|计划|目标)[^，,。！？!?\n]{0,16}(?:刚|刚刚|已经)?完成"
)

# 紧跟钩子的空夸。路上别急这类和原话有关的话不在这里。
_PRAISE_ONLY = re.compile(
    r"^(?:不过|但是|但|而且|同时|另外|对了|顺便)?"
    r"(?:你|您)?(?:现在|目前)?"
    r"(?:节奏(?:稳着|不错|很好|稳住了?)|继续保持|继续这样|稳住就好)"
    r"[呢呀啊哦哈～~吧]*$"
)

_SPLIT = re.compile(r"(——|—+|--+|。|！|？|!|\?|；|;|\n)")
_DASH = {"——", "—", "--", "---"}
_COMMA = re.compile(r"[，,]")


def _flat(text: str) -> str:
    return re.sub(r"\s+", "", text or "")


def _names(plan_title: str = "", plan_items: list[str] | None = None) -> list[str]:
    found: list[str] = []
    title = _flat(plan_title)
    if len(title) >= 2:
        found.append(title)
    for raw in plan_items or []:
        name = _flat(str(raw or ""))
        if len(name) >= 2 and name not in found:
            found.append(name)
    return found


def turn_relates_to_plan(
    user_text: str,
    *,
    plan_title: str = "",
    plan_items: list[str] | None = None,
) -> bool:
    """这一轮是在问方案、补剂、打卡，或点了方案名。"""
    blob = user_text or ""
    if _RELATES.search(blob):
        return True
    flat = _flat(blob)
    return any(name in flat for name in _names(plan_title, plan_items))


def _is_hook(clause: str, plan_title: str) -> bool:
    text = (clause or "").strip()
    if not text:
        return False
    if _PROGRESS_HOOK.search(text):
        return True
    title = _flat(plan_title)
    if len(title) >= 2 and title in _flat(text) and re.search(r"完成|达成", text):
        return True
    return False


def _filter_body(body: str, plan_title: str) -> str:
    kept: list[str] = []
    skip_praise = False
    for part in _COMMA.split(body or ""):
        clause = part.strip()
        if not clause:
            continue
        if _is_hook(clause, plan_title):
            skip_praise = True
            continue
        if skip_praise and _PRAISE_ONLY.match(clause):
            continue
        skip_praise = False
        kept.append(clause)
    return "，".join(kept)


def _tidy(text: str) -> str:
    out = re.sub(r"[ \t]+\n", "\n", text or "")
    out = re.sub(r"\n{3,}", "\n\n", out)
    out = re.sub(r"(?:——|—)+(?=[。！？!?；;]|$)", "", out)
    out = re.sub(r"。{2,}", "。", out)
    out = re.sub(r"，{2,}", "，", out)
    out = re.sub(r"^[，,、。！？!?；;\s]+", "", out)
    out = re.sub(r"[，,、]+([。！？!?；;])", r"\1", out)
    return out.strip()


def strip_unrelated_plan_progress(
    reply: str,
    user_text: str = "",
    *,
    plan_title: str = "",
    plan_items: list[str] | None = None,
) -> str:
    """这一轮无关方案时，去掉「刚完成…目标」和紧跟着的空夸。

    堵车、加班本身的话留下。客户在问方案、补剂、打卡，或点了方案名时，整段不动。
    删空则返回原文。
    """
    text = reply or ""
    if not text.strip():
        return text
    if turn_relates_to_plan(
            user_text, plan_title=plan_title, plan_items=plan_items):
        return text

    parts = _SPLIT.split(text)
    chunks: list[str] = []
    index = 0
    while index < len(parts):
        body = parts[index]
        delim = parts[index + 1] if index + 1 < len(parts) else ""
        # 「。\\n」之间是空段。换行要留下，不能把分段收成一段。
        if not body.strip():
            if delim:
                chunks.append(delim)
            index += 2
            continue
        filtered = _filter_body(body, plan_title)
        if not filtered.strip():
            if chunks and chunks[-1] in _DASH:
                chunks[-1] = "。"
            index += 2
            continue
        if filtered != body.strip() and chunks and chunks[-1] in _DASH:
            chunks[-1] = "。"
        chunks.append(filtered)
        if delim:
            chunks.append(delim)
        index += 2
    cleaned = _tidy("".join(chunks))
    return cleaned if cleaned.strip() else text
