"""档案 + 打卡快照：数字只来自记录，不过 LLM"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from shared.utils.health_context import build_health_context

UTC = timezone.utc


def rec(days_ago: float, metrics=None, diet=None, adherence=None):
    return SimpleNamespace(
        created_at=datetime.now(UTC) - timedelta(days=days_ago),
        metrics=metrics or [],
        diet=diet or [],
        adherence=adherence,
    )


def test_metrics_and_timeline():
    profile = SimpleNamespace(age=45, gender="女", tags=["血脂异常"],
                              meds=[], profile_completeness=1.0)
    records = [
        rec(5, [{"type": "blood_glucose", "value": 6.0, "context": "fasting"}]),
        rec(1, [{"type": "blood_glucose", "value": 7.2, "context": "fasting"}],
            diet=[{"item": "燕麦"}], adherence="yes"),
    ]
    plan = SimpleNamespace(
        title="降血脂", starts_on="2026-09-01", ends_on=None,
        items=[{"name": "鱼油", "dose": "2", "timing": "晚"}])
    h = build_health_context(profile, records, plan=plan, today_adh="yes")
    g = h["metrics"]["blood_glucose"]
    assert g["count"] == 2
    assert g["latest"] == "7.2"
    assert g["avg"] == "6.6"
    assert h["record_count"] == 2
    assert "燕麦" in h["recent_diet"]
    assert any("客户更正：表面橙色的是肉松" in x for x in build_health_context(
        profile,
        [rec(0, diet=[{"item": "菠萝炒饭", "note": "客户更正：表面橙色的是肉松"}])],
    )["recent_diet"])
    assert h["plan"]["items"][0]["name"] == "鱼油"
    assert h["today_adherence"] == "yes"
    assert any("血糖" in line for line in h["recent_timeline"])
    assert "禁止编造" in h["note"]


def test_blood_pressure_pairs():
    profile = SimpleNamespace()
    records = [
        rec(2, [{"type": "blood_pressure_sys", "value": 130},
                {"type": "blood_pressure_dia", "value": 80}]),
        rec(1, [{"type": "blood_pressure_sys", "value": 150},
                {"type": "blood_pressure_dia", "value": 90}]),
    ]
    h = build_health_context(profile, records)
    bp = h["metrics"]["blood_pressure"]
    assert bp["count"] == 2
    assert bp["latest"] == "150/90"
    assert "140" in bp["avg"]


def test_empty_records_no_invented_metrics():
    h = build_health_context(SimpleNamespace(), [])
    assert h["record_count"] == 0
    assert h["metrics"] == {}
    assert h["recent_timeline"] == []
    assert h["plan"] is None


def test_does_not_invent_missing_metric():
    records = [rec(1, [{"type": "weight", "value": 70}])]
    h = build_health_context(SimpleNamespace(), records)
    assert "blood_glucose" not in h["metrics"]
    assert "weight" in h["metrics"]
