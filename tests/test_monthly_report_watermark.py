"""月报缺失率>50% 降级水印（图载特性 v2.1.3）纯函数测试

口径：打卡缺失率 = 1 - 当月打卡天数/当月天数；严格 > 50% 才降级。
"""
from shared.utils.monthly_report import advisor_flags, compute_missing, _trend_text


def test_september_low_checkin_degraded():
    m = compute_missing("2026-09", 1)  # 9月30天，打卡1天
    assert m["days_in_month"] == 30
    assert m["degraded"] is True
    assert m["missing_rate"] > 0.5
    assert "50%" in m["watermark"]


def test_boundary_exactly_50_not_degraded():
    # 9月30天，打卡15天 = 恰好50%，严格 >50% 才降级
    m = compute_missing("2026-09", 15)
    assert m["degraded"] is False
    assert m["watermark"] == ""


def test_above_boundary_not_degraded():
    m = compute_missing("2026-09", 16)
    assert m["degraded"] is False
    assert m["watermark"] == ""


def test_february_boundary():
    # 2月28天：14/28=50% 不降级；10/28≈64% 降级
    assert compute_missing("2026-02", 14)["degraded"] is False
    m = compute_missing("2026-02", 10)
    assert m["degraded"] is True
    assert m["days_in_month"] == 28


def test_monthly_average_high_is_advisor_flag_not_customer_text():
    high = [{"type": "blood_glucose", "avg": 7.0, "min": 6.2, "max": 8.1}]
    low = [{"type": "blood_glucose", "avg": 6.9, "min": 5.4, "max": 6.9}]
    assert advisor_flags(high) == ["monthly_average_high"]
    assert advisor_flags(low) == []
    assert advisor_flags([]) == []
    assert advisor_flags([{"type": "weight", "avg": 70}]) == []
    customer = _trend_text(high)
    assert "7.0" in customer
    for word in ("偏高", "平稳", "复诊", "monthly_average_high"):
        assert word not in customer
    mixed = [
        {"value": 6.2, "context": "fasting"},
        {"value": 11.4, "context": "postprandial"},
    ]
    assert advisor_flags(
        [{"type": "blood_glucose", "avg": 8.8}], mixed,
    ) == []
    fasting_high = [
        {"value": 8.1, "context": "fasting"},
        {"value": 5.4, "context": "postprandial"},
    ]
    assert advisor_flags(
        [{"type": "blood_glucose", "avg": 6.75}], fasting_high,
    ) == ["monthly_average_high"]
    assert advisor_flags(
        [{"type": "blood_glucose", "avg": 11.0}],
        [{"value": 11.0, "context": "postprandial"}],
    ) == []
    assert advisor_flags(
        [{"type": "blood_glucose", "avg": 8.0}],
        [{"value": 8.0, "context": ""}, {"value": 8.0, "context": None}],
    ) == ["monthly_average_high"]


def test_full_checkin_no_watermark():
    m = compute_missing("2026-09", 30)
    assert m["degraded"] is False
    assert m["missing_rate"] == 0.0
    assert m["watermark"] == ""
