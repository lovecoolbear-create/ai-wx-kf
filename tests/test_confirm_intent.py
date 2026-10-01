"""短确认：记下 / 不用"""
from __future__ import annotations

from shared.utils.confirm_intent import confirm_decision
from shared.utils.photo_intent import guess_activity_from_texts


def test_confirm_yes_no():
    assert confirm_decision("记下") == "yes"
    assert confirm_decision("好的") == "yes"
    assert confirm_decision("记下骑车") == "yes"
    assert confirm_decision("不用") == "no"
    assert confirm_decision("只是看看") == "no"
    assert confirm_decision("今天血糖 6.8") is None


def test_guess_activity_from_bike_photo():
    assert guess_activity_from_texts(
        ["[图片] 骑手穿着骑行服坐在公路车上"]
    ) == "骑车"
