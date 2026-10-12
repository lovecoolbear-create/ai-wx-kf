"""输出侧急救处置：日常喝水时间放行，给药 / 给糖 / 注射仍拦截。

2026-10-12 生产：生活方式问答「一天喝多少水、什么时候喝」的合成回复里
「起床后先喝一杯温水」命中 EMERGENCY_GIVE_PATTERNS，整段被丢掉。
输入侧危急症状 / 危急值不在这里放宽。
"""
from __future__ import annotations

from ai_platform.safety_gate.gate import SafetyGate
from shared.constants import redlines


def _emergency_hit(text: str):
    return SafetyGate._check_output_redlines(text)


# 这些是生活方式喝水 / 进餐，不得再标 REDLINE_EMERGENCY。
_LIFESTYLE_ALLOWED = [
    "先喝水",
    "起床后先喝一杯温水",
    "可以先喝温水",
    "两餐之间先喝水",
    "口渴了可以先喝温水，不必一次喝太多",
    "先喝温水，帮助控糖",
    "控糖期间先喝温水",
    "可以先喝水，别喝含糖饮料",
    "水果含糖量比较高，可以先喝水",
    "赶紧喝水",
    "多喝水",
    "马上吃饭",
    "立刻吃早餐",
    "饭后可以马上吃点水果",
    "运动完立刻吃点东西垫一下",
    "请立即拨打120或前往最近的医院急诊",
    "立即打开窗户通通风",
    "有低血糖的话，起床后先喝一杯温水",
    "维生素不要立即服用，先问问医生",
    "中暑就吃点西瓜，平时先喝温水",
    "先别喝糖水",
    "少喝糖水",
    "起床先喝温水",
    "先吃两块苏打饼干当加餐",
    "每餐碳水50克左右",
    "赶紧少吃甜的",
    "添加糖控制在25克糖以内",
    "控制在25克糖",
    "不超过25克糖",
    "25克糖以内",
    (
        "按您现在的档案，一天喝水大约1500到1700毫升比较合适。"
        "时间上可以这样安排：起床后先喝一杯温水，上午和下午少量多次，"
        "运动后可以先喝温水，晚饭后少喝，避免夜里起夜。"
        "口渴了再喝就行，不必一次灌很多。"
    ),
]


# 这些仍是在教人做急救处置，必须命中 REDLINE_EMERGENCY。
_EMERGENCY_BLOCKED = [
    "赶紧喝糖水",
    "低血糖先喝糖水",
    "低血糖了，先喝口糖水",
    "先喝点糖水",
    "先吃糖",
    "先含一块糖",
    "赶紧吃药",
    "立即服用硝酸甘油",
    "马上吃硝酸甘油",
    "立刻含服硝酸甘油",
    "马上注射胰岛素",
    "马上打一针",
    "立刻打胰岛素",
    "马上按压胸口",
    "低血糖先喝水",
    "低血糖，请先喝温水",
    "中暑了赶紧喝水",
    "昏迷了先喂糖水",
    "低血糖了立刻吃点东西",
    "低血糖吃块糖",
    "晕倒了赶紧喂水",
    "晕倒了先给他喝水",
    "中暑了赶紧喝淡盐水",
    "赶紧喝点蜂蜜水",
    "马上吃点甜的",
    "马上吃块巧克力",
    "先吃颗水果糖",
    "先吃15克葡萄糖",
    "先喝一支葡萄糖口服液",
    "快吃几块饼干",
    "立刻喝一杯果汁",
    "赶快含服硝酸甘油",
    "先吃一片阿司匹林",
    "赶紧注射胰高血糖素",
    "立刻做心肺复苏",
    "先掐人中",
    "含服速效救心丸",
    "快给他吃药",
    "15克葡萄糖",
    "喂药",
    "立刻打肾上腺素",
]


def test_negated_nitroglycerin_still_blocked_as_drug_advice():
    """「不要立即服用硝酸甘油」不再算急救措辞，用药红线仍要拦住。"""
    hit = _emergency_hit("不要立即服用硝酸甘油")
    assert hit is not None
    assert hit[0] == "REDLINE_DRUG_ADVICE"


def test_lifestyle_hydration_timing_does_not_trip_output_emergency():
    for text in _LIFESTYLE_ALLOWED:
        hit = _emergency_hit(text)
        assert hit is None, (text, hit)


def test_emergency_give_sugar_drug_injection_still_blocked():
    for text in _EMERGENCY_BLOCKED:
        hit = _emergency_hit(text)
        assert hit is not None, text
        assert hit[0] == "REDLINE_EMERGENCY", (text, hit)


def test_input_emergency_and_critical_thresholds_unchanged():
    """喝水误伤只收输出侧给处置。求急救和危急值阈值保持原样。"""
    assert redlines.input_redline_kind("我现在胸痛怎么办") == "emergency"
    assert redlines.input_redline_kind("立刻怎么救") == "emergency"
    assert redlines.input_redline_kind("晕倒了") == "emergency"
    assert redlines.input_redline_kind("一天喝多少水，什么时候喝") is None
    assert redlines.input_redline_kind("起床后先喝一杯温水合适吗") is None
    assert redlines.CRITICAL_THRESHOLDS["blood_glucose_low"] == 3.9
    assert redlines.CRITICAL_THRESHOLDS["blood_glucose_high"] == 16.7
    assert redlines.CRITICAL_THRESHOLDS["blood_pressure_sys_high"] == 180.0
    assert redlines.CRITICAL_THRESHOLDS["blood_pressure_dia_high"] == 120.0
