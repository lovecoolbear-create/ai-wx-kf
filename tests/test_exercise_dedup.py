"""2026-10-11：运动重复打卡 guard。

案发：发骑行截图记账后说"燃尽了"，同一条运动被重复提取 → 重复落库 +
"已记下今天的骑行记录"回执又念一遍。
"""
from shared.utils.exercise_dedup import (
    has_new_exercise_evidence,
    is_duplicate_exercise,
    normalize_activity,
    strip_exercise_receipt,
)


def test_no_evidence_for_feeling_only():
    assert not has_new_exercise_evidence([], "燃尽了")
    assert not has_new_exercise_evidence([], "今天运动了")


def test_evidence_with_numbers_or_again():
    assert has_new_exercise_evidence([], "骑了30km")
    assert has_new_exercise_evidence([], "跑了40分钟")
    assert has_new_exercise_evidence([], "晚上又骑了一圈")
    assert has_new_exercise_evidence(["[图片]骑行截图"], "今天的运动")


def test_duplicate_same_activity():
    assert is_duplicate_exercise([{"activity": "骑行"}], ["骑车"])
    assert is_duplicate_exercise([{"activity": "骑车"}], ["骑车", "跑步"])


def test_not_duplicate_different_or_empty():
    assert not is_duplicate_exercise([{"activity": "游泳"}], ["骑车"])
    assert not is_duplicate_exercise([{"activity": "骑行"}], [])
    assert not is_duplicate_exercise([], ["骑车"])


def test_normalize_activity():
    assert normalize_activity("骑行") == "骑车"
    assert normalize_activity("晨跑") == "跑步"
    assert normalize_activity("撸铁") == "力量"


def test_strip_receipt_keeps_chat_part():
    draft = ("已记下今天的骑行记录：距离 90.72km，移动时间 3 小时 5 分 35 秒，"
             "均速 29.3km/h。感觉燃尽了啊，辛苦了！休息一下好好恢复哦。")
    out = strip_exercise_receipt(draft)
    assert "已记下" not in out
    assert "感觉燃尽了啊" in out


def test_strip_receipt_noop_when_no_receipt():
    assert strip_exercise_receipt("感觉燃尽了啊，辛苦了！") == "感觉燃尽了啊，辛苦了！"
    assert strip_exercise_receipt("") == ""
