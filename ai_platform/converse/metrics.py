"""从客户原句抽出指标。数值换算和危急判断仍由代码做，不交给模型。"""
from __future__ import annotations

import re
from dataclasses import dataclass

_TIME_UNIT_TAIL = re.compile(r"\s*(?:个)?(?:月|年|天|日|周|小时|分钟|分)")
_DELTA_BEFORE = re.compile(r"(?:瘦了|减了|降了|胖了|轻了|重了|掉了)\s*$")
_NOW_BEFORE = re.compile(r"(?:现在|目前|如今)\s*$")
_GLUCOSE_TOPIC = re.compile(r"血糖|空腹|餐后|空臹")
_UNIT = r"(mmol/?L|mg/?dL|mg/dl|mg)"


def _number_is_duration(text: str, match: re.Match, group: int = 1) -> bool:
    end = match.end(group)
    return bool(_TIME_UNIT_TAIL.match(text[end:end + 6]))


def _number_is_quantity(text: str, match: re.Match, group: int = 1) -> bool:
    """「1杯水」是份量，不是血糖读数。"""
    end = match.end(group)
    return bool(re.match(r"\s*(?:杯|碗|片|个|颗|口)", text[end:end + 3]))


@dataclass
class ExplicitMetric:
    type: str
    value: float
    unit: str
    context: str | None = None


def _glucose_context_at(text: str, start: int) -> str | None:
    window = text[max(0, start - 8):start + 2]
    if "空腹" in window or "空臹" in window:
        return "fasting"
    if "餐后" in window:
        return "postprandial"
    if "随机" in window:
        return "random"
    return None


def _weight_unit(raw: str | None) -> str:
    unit = (raw or "kg").strip().lower()
    if unit in ("公斤", "千克"):
        return "kg"
    return unit or "kg"


def _glucose_unit(raw: str | None) -> str:
    unit = (raw or "").strip()
    if not unit:
        return "mmol/L"
    low = unit.lower().replace(" ", "")
    if "mg" in low:
        return "mg/dL"
    return "mmol/L"


def _add_span(found: list, spans: list[tuple[int, int]], start: int, end: int,
              metric: ExplicitMetric) -> None:
    for left, right in spans:
        if not (end <= left or start >= right):
            return
    spans.append((start, end))
    found.append(metric)


def extract_explicit_metrics(text: str) -> list[ExplicitMetric]:
    """抽出本句里的每一个读数。时间单位（3个月）不是读数。危急判断在过滤之前。"""
    text = text or ""
    if not text.strip():
        return []
    found: list[ExplicitMetric] = []
    spans: list[tuple[int, int]] = []

    weights: list[tuple[bool, re.Match]] = []
    for match in re.finditer(
            r"(\d+(?:\.\d+)?)\s*(公斤|千克|kg|斤|市斤)(?![A-Za-z0-9])",
            text, re.IGNORECASE):
        if _number_is_duration(text, match, 1):
            continue
        prefix = text[max(0, match.start(1) - 4):match.start(1)]
        if _DELTA_BEFORE.search(prefix):
            continue
        weights.append((bool(_NOW_BEFORE.search(prefix)), match))
    if weights:
        current = [item for item in weights if item[0]]
        chosen = current or weights
        # 「瘦了50斤，现在140斤」只留现在的体重。
        match = chosen[-1][1]
        _add_span(found, spans, match.start(1), match.end(), ExplicitMetric(
            "weight", float(match.group(1)), _weight_unit(match.group(2))))

    glucose_hit = bool(_GLUCOSE_TOPIC.search(text))
    glucose_pats = [
        rf"(?:空腹|餐后|随机|空臹)?血糖[^0-9]{{0,6}}(\d+(?:\.\d+)?)\s*(?:{_UNIT})?",
        rf"(?:空腹|餐后|随机|空臹)\s*(\d+(?:\.\d+)?)\s*(?:{_UNIT})?",
    ]
    if glucose_hit:
        glucose_pats.append(
            rf"(?:又测|再测)\s*(\d+(?:\.\d+)?)\s*(?:{_UNIT})?")
    for pattern in glucose_pats:
        for match in re.finditer(pattern, text, re.IGNORECASE):
            if _number_is_duration(text, match, 1) or _number_is_quantity(text, match, 1):
                continue
            unit = _glucose_unit(match.group(2) if match.lastindex and match.lastindex >= 2 else None)
            _add_span(
                found, spans, match.start(1), match.end(1),
                ExplicitMetric(
                    "blood_glucose", float(match.group(1)), unit,
                    _glucose_context_at(text, match.start(1))))

    for match in re.finditer(r"(\d{2,3})\s*[/／]\s*(\d{2,3})", text):
        if _number_is_duration(text, match, 1):
            continue
        _add_span(found, spans, match.start(1), match.end(1), ExplicitMetric(
            "blood_pressure_sys", float(match.group(1)), "mmHg"))
        _add_span(found, spans, match.start(2), match.end(2), ExplicitMetric(
            "blood_pressure_dia", float(match.group(2)), "mmHg"))
    for match in re.finditer(r"(?:血压|高压|收缩压)\s*(\d{2,3})(?!\s*[/／])", text):
        _add_span(found, spans, match.start(1), match.end(1), ExplicitMetric(
            "blood_pressure_sys", float(match.group(1)), "mmHg"))
    for match in re.finditer(r"(?:低压|舒张压)\s*(\d{2,3})", text):
        _add_span(found, spans, match.start(1), match.end(1), ExplicitMetric(
            "blood_pressure_dia", float(match.group(1)), "mmHg"))

    for match in re.finditer(
            r"(?:体温|发烧|发热|烧到|烧至)\s*(\d+(?:\.\d+)?)\s*(℃|°C|度)?",
            text):
        if _number_is_duration(text, match, 1):
            continue
        _add_span(found, spans, match.start(1), match.end(1), ExplicitMetric(
            "body_temperature", float(match.group(1)), "℃"))
    for match in re.finditer(r"(?<![0-9.])(\d{2}(?:\.\d+)?)\s*(?:℃|°C)", text):
        prefix = text[max(0, match.start(1) - 2):match.start(1)]
        if prefix in ("外面", "气温", "天气"):
            continue
        _add_span(found, spans, match.start(1), match.end(1), ExplicitMetric(
            "body_temperature", float(match.group(1)), "℃"))
    return found
