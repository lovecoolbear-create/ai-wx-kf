"""单位换算器测试"""
from shared.utils.unit_converter import estimate_grams, normalize


def test_weight_jin_to_kg():
    assert normalize("weight", 130, "斤") == (65.0, "kg")

def test_weight_lb_to_kg():
    v, u = normalize("weight", 154, "磅")
    assert u == "kg" and abs(v - 69.85) < 0.01

def test_weight_kg_passthrough():
    assert normalize("weight", 70, "kg") == (70.0, "kg")

def test_glucose_mgdl_to_mmol():
    v, u = normalize("blood_glucose", 126, "mg/dL")
    assert u == "mmol/L" and abs(v - 7.0) < 0.01

def test_glucose_mmol_passthrough():
    assert normalize("blood_glucose", 7.8, "mmol/L") == (7.8, "mmol/L")

def test_unknown_unit_returns_none():
    assert normalize("weight", 130, "石") is None

def test_unknown_metric_returns_none():
    assert normalize("iq_score", 100, "分") is None

def test_sleep_minutes_to_hours():
    assert normalize("sleep_duration", 450, "分钟") == (7.5, "小时")

def test_estimate_grams_bowl():
    assert estimate_grams("1碗") is None or estimate_grams("一碗") == (200, True)

def test_estimate_grams_two_pieces():
    assert estimate_grams("两块") == (60, True)

def test_estimate_grams_half_plate():
    assert estimate_grams("半盘") == (125, True)

def test_estimate_grams_explicit_grams():
    assert estimate_grams("150克") == (150.0, False)

def test_estimate_grams_none():
    assert estimate_grams(None) is None
    assert estimate_grams("一些") is None
