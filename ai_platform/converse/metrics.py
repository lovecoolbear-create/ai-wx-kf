"""从客户原句抽出指标。数值换算和危急判断仍由代码做，不交给模型。"""
from __future__ import annotations

import re
from dataclasses import dataclass

_TIME_UNIT_TAIL = re.compile(r"\s*(?:个)?(?:月|年|天|日|周|小时|分钟|分)")


def _number_is_duration(text: str, match: re.Match, group: int = 1) -> bool:
    end = match.end(group)
    return bool(_TIME_UNIT_TAIL.match(text[end:end + 6]))


def _metric_number_match(text: str, *patterns: str) -> re.Match | None:
    for pat in patterns:
        for m in re.finditer(pat, text, re.IGNORECASE):
            if _number_is_duration(text, m, 1):
                continue
            return m
    return None


@dataclass
class ExplicitMetric:
    type: str
    value: float
    unit: str
    context: str | None = None


def _glucose_context(text: str) -> str | None:
    if "空腹" in text:
        return "fasting"
    if "餐后" in text:
        return "postprandial"
    if "随机" in text:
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
    if low in ("mg/dl", "mg/dl"):
        return "mg/dL"
    if "mg" in low:
        return "mg/dL"
    return "mmol/L"


def extract_explicit_metrics(text: str) -> list[ExplicitMetric]:
    """只认本句原文里挨着指标名的数字。时间单位（3个月）不是读数。"""
    text = text or ""
    if not text.strip():
        return []
    found: list[ExplicitMetric] = []

    weight_m = _metric_number_match(
        text,
        r"体重[^0-9]{0,4}(\d+(?:\.\d+)?)\s*(公斤|千克|kg|斤|市斤)?",
        r"(\d+(?:\.\d+)?)\s*(公斤|千克|kg|斤|市斤)[^。\n]{0,4}体重",
        # 「140斤」没写「体重」也是体重。时间单位（3个月）走时长判断，不是读数。
        r"(\d+(?:\.\d+)?)\s*(斤|市斤|公斤|千克|kg)(?![A-Za-z0-9])",
    )
    if weight_m:
        found.append(ExplicitMetric(
            "weight", float(weight_m.group(1)), _weight_unit(weight_m.group(2))))

    glu_m = _metric_number_match(
        text,
        r"(?:空腹|餐后|随机)?血糖[^0-9]{0,6}(\d+(?:\.\d+)?)\s*(mmol/?L|mg/?dL|mg/dl)?",
        r"(\d+(?:\.\d+)?)\s*(mmol/?L|mg/?dL|mg/dl)?[^。\n]{0,6}(?:空腹|餐后|随机)?血糖",
    )
    if glu_m:
        found.append(ExplicitMetric(
            "blood_glucose", float(glu_m.group(1)),
            _glucose_unit(glu_m.group(2)), _glucose_context(text)))

    bp_m = _metric_number_match(
        text, r"血压[^0-9]{0,4}(\d{2,3})\s*[/／]\s*(\d{2,3})")
    if bp_m:
        found.append(ExplicitMetric(
            "blood_pressure_sys", float(bp_m.group(1)), "mmHg"))
        found.append(ExplicitMetric(
            "blood_pressure_dia", float(bp_m.group(2)), "mmHg"))
    else:
        sys_m = _metric_number_match(
            text,
            r"(?:血压|收缩压|高压)[^0-9]{0,4}(\d{2,3})(?!\s*[/／])",
        )
        if sys_m:
            found.append(ExplicitMetric(
                "blood_pressure_sys", float(sys_m.group(1)), "mmHg"))

    temp_m = _metric_number_match(
        text,
        r"(?:体温|发烧|发热)[^0-9]{0,4}(\d+(?:\.\d+)?)\s*(℃|°C|度)?",
        r"(\d+(?:\.\d+)?)\s*(℃|°C|度)[^。\n]{0,4}(?:体温|发烧)",
    )
    if temp_m:
        unit = temp_m.group(2) or "℃"
        if unit in ("度", "°C"):
            unit = "℃"
        found.append(ExplicitMetric("body_temperature", float(temp_m.group(1)), unit))
    return found
