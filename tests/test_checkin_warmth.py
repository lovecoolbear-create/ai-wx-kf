"""打卡回执情绪增强：基于档案事实"""
from __future__ import annotations

from shared.schemas.understanding import Metric
from shared.utils.checkin_warmth import enrich_checkin_reply


def test_weight_drop_with_celebrate():
    reply = enrich_checkin_reply(
        base="已记下体重 65kg。",
        user_text="我今天体重65，恭喜我",
        metrics=[Metric(type="weight", value=65, unit="kg")],
        health={"metrics": {"weight": {"latest": "70", "count": 3}},
                "checkin_days_7": 2},
    )
    assert "已记下体重" in reply
    assert "轻了" in reply and "恭喜" in reply
    assert "5" in reply


def test_first_weight_celebrate():
    reply = enrich_checkin_reply(
        base="已记下体重 65公斤。",
        user_text="体重65，恭喜我",
        metrics=[Metric(type="weight", value=65, unit="kg")],
        health={"metrics": {}, "checkin_days_7": 1},
    )
    assert "恭喜" in reply or "迈出" in reply


def test_weight_up_no_shame():
    reply = enrich_checkin_reply(
        base="已记下体重 72kg。",
        user_text="今天体重72",
        metrics=[Metric(type="weight", value=72, unit="kg")],
        health={"metrics": {"weight": {"latest": "70", "count": 2}},
                "checkin_days_7": 1},
    )
    assert "波动" in reply
    assert "胖" not in reply and "超标" not in reply


def test_no_invent_when_plain_glucose():
    reply = enrich_checkin_reply(
        base="已记下空腹血糖 6.2mmol/L。",
        user_text="空腹血糖 6.2",
        metrics=[Metric(type="blood_glucose", value=6.2, unit="mmol/L")],
        health={"metrics": {}, "checkin_days_7": 1},
    )
    assert reply == "已记下空腹血糖 6.2mmol/L。"
    assert "正常" not in reply and "偏高" not in reply


def test_advice_reply_not_appended_exercise_tip():
    from shared.schemas.understanding import ExerciseItem
    advice = (
        "减重建议控制热量摄入，多吃蔬菜和全谷物，"
        "每周做150分钟有氧运动，循序渐进。"
    )
    reply = enrich_checkin_reply(
        base=advice,
        user_text="我想减重，有什么饮食和运动建议",
        metrics=[],
        exercise=[ExerciseItem(activity="运动")],
        health={"checkin_days_7": 2},
    )
    assert reply == advice
    assert "记下这次" not in reply
