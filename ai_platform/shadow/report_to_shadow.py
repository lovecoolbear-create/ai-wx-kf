"""体检报告已确认指标 → 影子档案 vitals

客户在 /h5/profile 勾选确认后调用；confidence=1.0（人已确认）。
"""
from __future__ import annotations

from typing import Iterable

from shared.schemas.shadow_extract import VitalExtract
from shared.schemas.understanding import Metric

# Path-KF / 报告类型 → 影子 vitals.type
_TYPE_MAP = {
    "blood_glucose": "blood_sugar",
    "blood_sugar": "blood_sugar",
    "weight": "weight",
    "heart_rate": "heart_rate",
    "body_temperature": "temperature",
    "temperature": "temperature",
    "blood_pressure": "blood_pressure",
}

_NAMED_OTHER = {
    "hba1c": "糖化血红蛋白",
    "uric_acid": "尿酸",
    "blood_lipid_tc": "总胆固醇",
    "blood_lipid_tg": "甘油三酯",
    "blood_lipid_hdl": "HDL",
    "blood_lipid_ldl": "LDL",
}


def _fmt(v: float) -> str:
    if float(v) == int(v):
        return str(int(v))
    return f"{float(v):.2f}".rstrip("0").rstrip(".")


def metrics_to_vitals(metrics: Iterable[Metric]) -> list[VitalExtract]:
    """客户确认的 Metric 列表 → VitalExtract（血压 sys/dia 合并为一条）。"""
    items = list(metrics or [])
    out: list[VitalExtract] = []

    sys_m = next((m for m in items if m.type == "blood_pressure_sys"), None)
    dia_m = next((m for m in items if m.type == "blood_pressure_dia"), None)
    skip_ids: set[int] = set()
    if sys_m is not None and dia_m is not None:
        out.append(VitalExtract(
            type="blood_pressure",
            value=f"{_fmt(sys_m.value)}/{_fmt(dia_m.value)}",
            unit=(sys_m.unit or dia_m.unit or "mmHg"),
            time=sys_m.measured_at or dia_m.measured_at,
            confidence=1.0,
            name="血压",
        ))
        skip_ids.add(id(sys_m))
        skip_ids.add(id(dia_m))

    for m in items:
        if id(m) in skip_ids:
            continue
        ty = (m.type or "other").strip()
        if ty in ("blood_pressure_sys", "blood_pressure_dia"):
            # 单侧有值：仍写入 other，避免丢数
            label = "收缩压" if ty.endswith("sys") else "舒张压"
            out.append(VitalExtract(
                type="other",
                value=_fmt(m.value),
                unit=m.unit or "mmHg",
                time=m.measured_at,
                confidence=1.0,
                name=m.name or label,
            ))
            continue
        mapped = _TYPE_MAP.get(ty)
        if mapped:
            out.append(VitalExtract(
                type=mapped,  # type: ignore[arg-type]
                value=_fmt(m.value),
                unit=m.unit or "",
                time=m.measured_at,
                confidence=1.0,
                name=m.name or None,
            ))
            continue
        name = (m.name or "").strip() or _NAMED_OTHER.get(ty) or ty
        out.append(VitalExtract(
            type="other",
            value=_fmt(m.value),
            unit=m.unit or "",
            time=m.measured_at,
            confidence=1.0,
            name=name,
        ))
    return out
