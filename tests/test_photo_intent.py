"""图片意图：观感问句 / 纯图不误记运动"""
from __future__ import annotations

from shared.utils.photo_intent import (
    is_image_only_batch, is_photo_opinion_ask, user_text_only,
    wants_explicit_log,
)
from shared.utils.exercise import infer_exercise


def test_photo_opinion_detected():
    texts = [
        "[图片] 一名骑手穿着骑行服坐在公路车上，背景是湖与山",
        "你觉得拍的怎么样",
    ]
    assert is_photo_opinion_ask(texts)
    assert user_text_only(texts) == "你觉得拍的怎么样"
    # 运动兜底不得吃 VL 描述
    assert infer_exercise(user_text_only(texts)) is None


def test_meal_caption_breakfast():
    from shared.utils.photo_intent import (
        is_meal_log_caption, meal_slot_from_texts, wants_explicit_log,
    )
    texts = [
        "[图片] 托盘上有虾仁蛋饼、红薯、汤和牛奶",
        "我今天的早餐",
    ]
    assert is_meal_log_caption(texts)
    assert meal_slot_from_texts(texts) == "breakfast"
    assert wants_explicit_log(texts)
