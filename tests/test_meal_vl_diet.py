"""餐食细描述算饮食：菜名不靠饭/面/菜/肉，原文（含「像」）进健康本和回执。

不调用 DashScope。
"""
from __future__ import annotations

import json
import tempfile
from pathlib import Path

from ai_platform.understand.understander import UnderstandResult, Understander
from gateway.pipeline import CursorStore, KfPipeline
from persistence import db
from persistence.repositories import ClientRepository, RecordRepository
from shared.constants import service_messages as sm
from shared.schemas.understanding import (
    ExtractedData, Intent, UnderstandingOutput,
)
from shared.utils.meal_critique import (
    build_critique_user_payload, critique_text_from_model, meal_record_from_texts,
)
from shared.utils.photo_intent import MEAL_VL_MARK, desc_suggests_diet

# 这些叫法都不含饭/面/菜/肉，旧字表认不出。
_DISHES = (
    "宫保鸡丁", "饺子", "包子豆浆", "汉堡", "火锅", "苹果", "薯条", "寿司",
    "玉米", "酸奶", "三明治", "麻辣烫", "小笼包", "烤串", "披萨",
)


def test_meal_vl_image_counts_as_diet_without_food_characters():
    for dish in _DISHES:
        plain = [f"[图片] {dish}"]
        marked = [f"[图片] {MEAL_VL_MARK}{dish}"]
        assert desc_suggests_diet(plain) is False, dish
        assert desc_suggests_diet(marked) is True, dish
    denied = [f"[图片] {MEAL_VL_MARK}不是饭菜：一张风景"]
    assert desc_suggests_diet(denied) is False


def test_hedged_vl_name_is_stored_and_shown_exactly():
    """「像红烧肉」不能收成确定的「红烧肉」，模型 items 也不能覆盖。"""
    line = f"[图片] {MEAL_VL_MARK}像红烧肉"
    label, names = meal_record_from_texts([line])
    assert label == "像红烧肉"
    assert names == ["像红烧肉"]
    raw = json.dumps({
        "items": ["红烧肉"],
        "overall": "整体偏油偏咸",
        "kcal": "",
        "tip": "下顿清淡一点",
    }, ensure_ascii=False)
    meal_desc = f"{MEAL_VL_MARK}像红烧肉"
    text = critique_text_from_model(
        raw, logged=True, scene="meal", meal_desc=meal_desc)
    assert "像红烧肉" in text
    assert "有红烧肉" not in text
    assert "整体偏油偏咸" in text
    assert "下顿清淡一点" in text
    payload = build_critique_user_payload(meal_desc, scene="meal")
    assert MEAL_VL_MARK not in payload["image_description"]
    assert payload["image_description"] == "像红烧肉"


def test_ungrounded_overall_and_tip_still_pass_through():
    """高血压客户吃宫保鸡丁：整体和提醒句只由提示词约束，代码不删。"""
    raw = json.dumps({
        "items": ["红烧肉"],
        "overall": "整体偏油偏咸",
        "kcal": "大约 600–800 大卡",
        "tip": "下顿清淡一点",
    }, ensure_ascii=False)
    text = critique_text_from_model(
        raw, logged=True, scene="meal",
        meal_desc=f"{MEAL_VL_MARK}宫保鸡丁")
    assert "宫保鸡丁" in text
    assert "红烧肉" not in text
    assert "整体偏油偏咸" in text
    assert "下顿清淡一点" in text


def test_short_triage_is_not_a_dish_list():
    assert meal_record_from_texts(["[图片] 饭菜：大约两盘"]) == (None, None)
    text = critique_text_from_model(
        '{"items":["青菜"],"overall":"","kcal":"","tip":""}',
        logged=True, scene="meal", meal_desc="饭菜：大约两盘")
    assert "青菜" in text
    assert "大约两盘" not in text


class _Kf:
    def send_text(self, *a, **k):
        pass

    def trans_service_state(self, *a, **k):
        pass


def _pipe(monkeypatch):
    workdir = tempfile.mkdtemp(prefix="t_meal_vl_diet_", dir="/tmp")
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{workdir}/t.db")
    monkeypatch.delenv("DASHSCOPE_API_KEY", raising=False)
    monkeypatch.delenv("COMPOSER_ENABLED", raising=False)
    db.reset_for_tests()
    db.init_db()
    pipe = KfPipeline(
        kf=_Kf(), understander=Understander(api_key="test-key"),
        cursor_store=CursorStore(Path(workdir) / "c.json"))
    return pipe


def _consent(user, kf, tags=None):
    s = db.get_session()
    try:
        clients = ClientRepository(s)
        clients.set_consent(user, kf, sm.CONSENT_VERSION)
        if tags:
            clients.update_profile(user, kf, tags=tags, tags_confirmed=True)
    finally:
        s.close()


def _records(user, kf):
    s = db.get_session()
    try:
        profile = ClientRepository(s).get_or_create(user, kf)
        return RecordRepository(s).list_for_client(profile.id)
    finally:
        s.close()


def _stub_empty(monkeypatch, pipe, payload: dict):
    def fake_understand(message_batch, client_context, session_summary=""):
        return UnderstandResult(
            output=UnderstandingOutput(
                intent=Intent.CHAT,
                extracted_data=ExtractedData(),
                draft_reply="好",
                risk_flags=["NONE"],
            ),
            parse_error=False, model="stub")

    def fake_post(body, retries=1):
        return json.dumps(payload, ensure_ascii=False)

    monkeypatch.setattr(pipe.understander, "understand", fake_understand)
    monkeypatch.setattr(pipe.understander, "_post_content", fake_post)


def test_own_meal_keeps_hedge_in_record_and_receipt(monkeypatch):
    user, kf = "u_hedge", "kf_meal"
    pipe = _pipe(monkeypatch)
    _consent(user, kf, tags=["高血压"])
    _stub_empty(monkeypatch, pipe, {
        "items": ["红烧肉"],
        "overall": "整体偏油偏咸",
        "kcal": "",
        "tip": "下顿清淡一点",
    })
    reply = pipe._reply(
        [f"[图片] {MEAL_VL_MARK}像红烧肉", "我今天的午饭"],
        kf, user, "hedge-lunch")
    assert "像红烧肉" in reply
    assert "有红烧肉" not in reply
    assert "整体偏油偏咸" in reply
    assert "下顿清淡一点" in reply
    recs = _records(user, kf)
    assert len(recs) == 1
    row = recs[0].diet[0]
    assert row["item"] == "像红烧肉"
    assert row["foods"] == ["像红烧肉"]


def test_friend_meal_of_unmarked_dish_still_gates_on_meal_vl(monkeypatch):
    user, kf = "u_friend_dish", "kf_meal"
    pipe = _pipe(monkeypatch)
    _consent(user, kf)
    _stub_empty(monkeypatch, pipe, {
        "items": ["宫保鸡丁"],
        "overall": "",
        "kcal": "",
        "tip": "",
    })
    reply = pipe._reply(
        [f"[图片] {MEAL_VL_MARK}宫保鸡丁", "下面这张这是我朋友的"],
        kf, user, "friend-gongbao")
    assert "宫保鸡丁" in reply
    assert "不会记进你的健康本" in reply
    assert "已记下" not in reply
    assert _records(user, kf) == []

    missed = pipe._reply(
        ["[图片] 宫保鸡丁", "下面这张这是我朋友的"],
        kf, user, "friend-plain")
    assert "不会记进你的健康本" not in (missed or "")
    assert _records(user, kf) == []
