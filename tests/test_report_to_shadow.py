"""体检报告指标 → 影子 vitals 映射"""
from __future__ import annotations

from ai_platform.shadow.report_to_shadow import metrics_to_vitals
from shared.schemas.understanding import Metric


def test_map_glucose_and_uric():
    vitals = metrics_to_vitals([
        Metric(type="blood_glucose", value=6.9, unit="mmol/L", name="空腹血糖"),
        Metric(type="uric_acid", value=480, unit="μmol/L", name="尿酸"),
    ])
    assert len(vitals) == 2
    g = next(v for v in vitals if v.type == "blood_sugar")
    assert g.value == "6.9" and g.confidence == 1.0 and g.name == "空腹血糖"
    u = next(v for v in vitals if v.type == "other")
    assert u.value == "480" and u.name == "尿酸"


def test_map_bp_sys_dia_merge():
    vitals = metrics_to_vitals([
        Metric(type="blood_pressure_sys", value=128, unit="mmHg"),
        Metric(type="blood_pressure_dia", value=82, unit="mmHg"),
        Metric(type="weight", value=70.5, unit="kg"),
    ])
    bp = next(v for v in vitals if v.type == "blood_pressure")
    assert bp.value == "128/82"
    assert any(v.type == "weight" and v.value == "70.5" for v in vitals)
