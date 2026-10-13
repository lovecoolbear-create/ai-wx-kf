"""打卡回执：确认记下了什么。体重相对上次的差值可以带上，其余不追加套话。

位置：闸门放行后的 input 回执；不改危急/红线话术。
"""
from __future__ import annotations

import re
from typing import Any, Optional


# 客户主动要情绪反馈 / 庆祝
_CELEBRATE_CUES = re.compile(
    r"(恭喜|庆祝|开心|高兴|终于|达标|瘦了|降下来|破纪录|棒不棒|厉不厉害|夸夸)"
)


def _num(v) -> Optional[float]:
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _fmt(v: float) -> str:
    return str(int(v)) if v == int(v) else f"{v:.1f}"


def _metric_type(m) -> str:
    return getattr(m, "type", None) or (m.get("type") if isinstance(m, dict) else "") or ""


def _metric_value(m) -> Optional[float]:
    return _num(getattr(m, "value", None) if not isinstance(m, dict) else m.get("value"))


def enrich_checkin_reply(
    *,
    base: str,
    user_text: str,
    metrics: list | None = None,
    exercise: list | None = None,
    health: dict | None = None,
) -> str:
    """在「已记下…」后，只在有上次体重对照时补差值。运动、血糖和不点名的庆祝不追加套话。

    - 只引用 health / 本条 metrics 里已有数字
    - 不评判「正常/异常」、不开饮食运动处方
    - 咨询/建议类长答不追加「记下运动」（避免答非所问）
    """
    base = (base or "").strip()
    if not base:
        return base
    # 已带情绪句的不叠床架屋
    if any(x in base for x in ("恭喜", "值得", "继续保持", "点赞", "节奏不错")):
        return base
    # Lifestyle 建议长答：绝不以「记下这次运动」收尾
    if _looks_like_advice_reply(base) or _looks_like_advice_ask(user_text or ""):
        return base

    text = user_text or ""
    wants = bool(_CELEBRATE_CUES.search(text))
    health = health or {}
    hist = (health.get("metrics") or {}) if isinstance(health, dict) else {}
    tip = _pick_tip(metrics or [], hist, wants)
    if not tip:
        return base
    joined = f"{base.rstrip('。.!！')}。{tip}"
    if len(joined) > 90:
        return f"{base.rstrip('。.!！')}。{tip[:40]}"
    return joined


def _looks_like_advice_ask(text: str) -> bool:
    return bool(re.search(
        r"(建议|怎么|如何|有什么|怎样|该不该|计划|方案)", text))


def _looks_like_advice_reply(base: str) -> bool:
    if len(base) >= 40:
        return True
    return any(k in base for k in ("建议", "可以尝试", "控制热量", "有氧", "饮食"))


def _pick_tip(metrics: list, hist: dict, wants_celebrate: bool) -> str:
    # 1) 体重：相对上次变化（health 是落库前快照，latest=上一次）
    for m in metrics:
        if _metric_type(m) != "weight":
            continue
        cur = _metric_value(m)
        if cur is None:
            continue
        prev = hist.get("weight") or {}
        prev_v = _num(prev.get("latest"))
        if prev_v is not None and prev.get("count", 0) >= 1:
            delta = cur - prev_v
            if abs(delta) < 0.05:
                if wants_celebrate:
                    return "体重稳住了，这份坚持值得夸一夸～"
                return "和上次差不多，稳住就很好。"
            if delta < 0:
                lost = _fmt(abs(delta))
                if wants_celebrate:
                    return f"比上次轻了 {lost} 公斤，恭喜你！"
                return f"比上次轻了 {lost} 公斤，继续这样记就很好。"
            # 上升：不羞辱
            if wants_celebrate:
                return "记下了就好，波动很正常，我们一起看趋势～"
            return "波动很正常，持续记着看趋势就好。"
        if wants_celebrate:
            return "恭喜迈出记录这一步，之后对照会更有感觉～"
        return "第一条体重已落档，之后对照会更有感觉。"

    # 运动、血糖、不点名的庆祝：回执只确认记下了什么。
    return ""
