"""360 档案页指标趋势的回归测试：

- 旧格式血压（一条打卡里 sys/dia 各一条，type 均为 blood_pressure）需正确拆成
  blood_pressure_sys / blood_pressure_dia 两个系列（契约见 prompt_report_v1.1.md:57）
- 无语义兜底类型 other 不进趋势（含脏数据，趋势图无意义）
- _fmt_num 对非整数浮点做整洁化（消除 5.166666666666667 这类长串）
"""
from types import SimpleNamespace
from datetime import datetime, timezone

from workbench.routes import _build_trend_series, _fmt_num


def _rec(metrics, ts=None):
    return SimpleNamespace(
        created_at=ts or datetime(2026, 9, 25, 8, 0, tzinfo=timezone.utc),
        metrics=metrics,
    )


def test_old_blood_pressure_split_into_sys_dia():
    rec = _rec([
        {"type": "blood_pressure", "value": 150.0, "unit": "mmHg"},
        {"type": "blood_pressure", "value": 95.0, "unit": "mmHg"},
        {"type": "blood_glucose", "value": 7.8},
        {"type": "other", "value": 59.02},
    ])
    series = _build_trend_series([rec])
    assert series["blood_pressure_sys"] == [(rec.created_at, 150.0)]
    assert series["blood_pressure_dia"] == [(rec.created_at, 95.0)]
    assert series["blood_glucose"] == [(rec.created_at, 7.8)]
    # 兜底类型不进趋势
    assert "other" not in series


def test_new_blood_pressure_sys_dia_passthrough():
    rec = _rec([
        {"type": "blood_pressure_sys", "value": 128.0},
        {"type": "blood_pressure_dia", "value": 82.0},
    ])
    series = _build_trend_series([rec])
    assert series["blood_pressure_sys"] == [(rec.created_at, 128.0)]
    assert series["blood_pressure_dia"] == [(rec.created_at, 82.0)]


def test_fmt_num_clean():
    assert _fmt_num(5.166666666666667) == "5.17"
    assert _fmt_num(59.02720000000001) == "59.03"
    assert _fmt_num(13.835714285714285) == "13.84"
    assert _fmt_num(150.0) == "150"
    assert _fmt_num(107.5) == "107.5"
    assert _fmt_num(None) == ""
