"""单位归一化换算器（纯代码，铁律：数值换算永不交给 LLM）

契约约定：LLM 输出保留原始值 + 原始单位，本模块负责换算为标准单位。
换算失败（未知单位）返回 None，由置信度公式记为归一化失败。
"""
from __future__ import annotations

# 各指标支持单位 → 标准单位的换算函数（乘数或表达式）
# 标准单位：weight=kg, blood_glucose=mmol/L, blood_pressure=mmHg,
#           heart_rate=次/分, blood_lipid_*=mmol/L, sleep_duration=小时, body_temperature=℃

_WEIGHT_FACTORS = {
    "kg": 1.0, "公斤": 1.0, "千克": 1.0,
    "斤": 0.5, "市斤": 0.5,
    "两": 0.05,
    "磅": 0.453592, "lb": 0.453592, "lbs": 0.453592,
    "g": 0.001, "克": 0.001,
}

_GLUCOSE_FACTORS = {
    "mmol/L": 1.0, "mmol/l": 1.0,
    "mg/dL": 1 / 18.0, "mg/dl": 1 / 18.0, "mg": 1 / 18.0, "MG": 1 / 18.0,
}

_LIPID_FACTORS = {
    "mmol/L": 1.0, "mmol/l": 1.0,
    "mg/dL": 1 / 38.67,  # 胆固醇类；TG 精确系数不同，估算场景按通用系数，标低置信
}

_BP_FACTORS = {"mmHg": 1.0, "mmhg": 1.0, "毫米汞柱": 1.0}

_FACTORS_BY_METRIC = {
    "weight": (_WEIGHT_FACTORS, "kg"),
    "blood_glucose": (_GLUCOSE_FACTORS, "mmol/L"),
    "blood_pressure": (_BP_FACTORS, "mmHg"),
    "blood_pressure_sys": (_BP_FACTORS, "mmHg"),
    "blood_pressure_dia": (_BP_FACTORS, "mmHg"),
    "heart_rate": ({"次/分": 1.0, "bpm": 1.0}, "次/分"),
    "blood_lipid_tc": (_LIPID_FACTORS, "mmol/L"),
    "blood_lipid_tg": (_LIPID_FACTORS, "mmol/L"),
    "blood_lipid_hdl": (_LIPID_FACTORS, "mmol/L"),
    "blood_lipid_ldl": (_LIPID_FACTORS, "mmol/L"),
    "sleep_duration": ({"小时": 1.0, "h": 1.0, "分钟": 1 / 60.0, "min": 1 / 60.0}, "小时"),
    "body_temperature": ({"℃": 1.0, "°C": 1.0, "度": 1.0}, "℃"),
}


def normalize(metric_type: str, value: float, unit: str) -> tuple[float, str] | None:
    """归一化单个指标。返回 (标准值, 标准单位)；未知指标或未知单位返回 None。"""
    entry = _FACTORS_BY_METRIC.get(metric_type)
    if entry is None:
        return None
    factors, target_unit = entry
    factor = factors.get(unit.strip()) if unit else None
    if factor is None:
        return None
    normalized = round(value * factor, 4)
    return normalized, target_unit


# 常见口语饮食数量 → 标准克重估算表（粗略估算，按低置信数据处理）
DIET_PORTION_GRAMS = {
    "碗": 200, "小碗": 150, "大碗": 300,
    "盘": 250, "半盘": 125,
    "个": 50,        # 包子/馒头类均值，水果类差异大，均按低置信
    "杯": 250, "瓶": 500, "盒": 250,
    "块": 30, "片": 20, "根": 80, "勺": 15,
}


def estimate_grams(amount_text: str | None) -> tuple[float, bool] | None:
    """饮食数量口语 → 克重估算。返回 (克数, 是否估算)；无法解析返回 None。

    估算值一律按低置信数据处理（契约：VL/估算不做精确值）。
    """
    if not amount_text:
        return None
    text = amount_text.strip()
    num_map = {"半": 0.5, "一": 1, "两": 2, "二": 2, "俩": 2, "三": 3,
               "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9, "十": 10}
    for portion, grams in DIET_PORTION_GRAMS.items():
        if portion in text:
            head = text.replace(portion, "").strip() or "一"
            count = num_map.get(head)
            if count is None:
                try:
                    count = float(head)
                except ValueError:
                    return None
            return grams * count, True
    # 直接给了克数
    if "克" in text or "g" in text.lower():
        digits = "".join(ch for ch in text if ch.isdigit() or ch == ".")
        if digits:
            return float(digits), False
    return None
