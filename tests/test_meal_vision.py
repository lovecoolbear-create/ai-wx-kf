"""餐图视觉：细描述提示词、分诊、点评吃到完整描述。不调用 DashScope。"""
from __future__ import annotations

import asyncio
import tempfile
from pathlib import Path

from ai_platform.understand.report_ocr import ReportExtraction
from ai_platform.understand.understander import (
    UnderstandResult, Understander, _clean_critique_text,
)
from gateway.pipeline import CursorStore, KfPipeline
from persistence import db
from persistence.repositories import ClientRepository, MessageLogRepository
from shared.constants import service_messages as sm
from shared.schemas.understanding import (
    DietItem, ExtractedData, Intent, UnderstandingOutput,
)
from shared.utils.meal_critique import (
    PHOTO_CRITIQUE_SYSTEM, build_critique_user_payload,
)
from shared.utils.photo_intent import (
    critique_image_text, description_looks_like_meal, meal_vl_preferred,
)

USER = "u_meal_vision"
KF = "kf_meal"


def test_meal_vl_prompt_asks_for_everyday_names():
    """餐图只要日常叫法。外观长文和馆子默认菜名不再写进提示词。"""
    meal = Understander.MEAL_VL_PROMPT
    short = Understander.VL_PROMPT
    assert meal != short
    assert "日常" in meal
    assert "叫法" in meal or "菜名" in meal
    assert "不是饭菜" in meal
    assert "常见" in meal
    assert "没有的不要写" in meal or "不要编" in meal
    assert "不要按固定" in meal
    assert "不要写成外观长句" in meal
    for banned in ("150", "250", "红烧肉", "膳食纤维", "均衡餐食", "增加一些蔬菜"):
        assert banned not in meal
    assert "60" in short
    assert "饭菜：" in short
    assert "不要起菜名" in short
    assert "有没有汤或主食" not in short
    for field in ("items", "overall", "kcal", "tip"):
        assert field in PHOTO_CRITIQUE_SYSTEM
    assert "默认空" in PHOTO_CRITIQUE_SYSTEM or "留空" in PHOTO_CRITIQUE_SYSTEM
    for banned in (
        "红烧肉", "膳食纤维", "均衡餐食", "增加一些蔬菜", "吸油", "油脂", "主食",
    ):
        assert banned not in PHOTO_CRITIQUE_SYSTEM
    for heading in ("这顿我看清楚了", "整体评价", "热量估算"):
        assert heading not in PHOTO_CRITIQUE_SYSTEM


def test_meal_mode_selects_prompt_and_disables_thinking(monkeypatch):
    u = Understander(api_key="test-key")
    seen: list[dict] = []

    def fake_post(payload, retries=1):
        seen.append(payload)
        return "饭菜：深色酱汁裹着五花肉片。"

    monkeypatch.setattr(u, "_post_content", fake_post)
    text = u.describe_image(b"\xff\xd8\xff", meal_mode=True)
    assert "五花" in text
    assert len(seen) == 1
    body = seen[0]
    prompt = body["messages"][0]["content"][1]["text"]
    assert prompt == Understander.MEAL_VL_PROMPT
    assert body["enable_thinking"] is False
    assert "extra_body" not in body
    assert body["model"]

    seen.clear()
    u.describe_image(b"\xff\xd8\xff", meal_mode=False)
    prompt = seen[0]["messages"][0]["content"][1]["text"]
    assert prompt == Understander.VL_PROMPT
    assert "60" in prompt


def test_meal_context_and_description_routing():
    assert meal_vl_preferred("这是我的晚餐") is True
    assert meal_vl_preferred("刚跑完步，拍了张运动照") is False
    assert meal_vl_preferred("") is None
    assert meal_vl_preferred("帮我看看") is None
    assert description_looks_like_meal("饭菜：大约七盘，有汤和主食")
    assert description_looks_like_meal("深色酱汁，整条鱼，旁边有菌菇和辣椒")
    assert not description_looks_like_meal("不是饭菜，这是健身房哑铃")
    assert not description_looks_like_meal("一名骑手穿着骑行服坐在公路车上")
    assert not description_looks_like_meal("体检单，空腹血糖 6.8")


def test_critique_keeps_long_image_description():
    desc = "深色酱汁裹着五花肉片，叶子垫着五色饭。" * 30
    assert len(desc) > 400
    payload = build_critique_user_payload(desc, scene="meal")
    assert payload["image_description"] == desc
    assert len(payload["image_description"]) > 400
    texts = [f"[图片] {desc}", "我今天的晚餐"]
    assert critique_image_text(texts) == desc
    assert len(critique_image_text(texts)) > 40
    tail = "你最近是在控制饮食，还是想增肌？"
    cleaned = _clean_critique_text(("这顿我看清楚了。\n" * 30) + tail)
    assert tail in cleaned


class _OtherReport:
    def extract(self, image_bytes):
        return ReportExtraction(doc_kind="other")


class _FakeKf:
    def __init__(self):
        self.sent = []

    def trans_service_state(self, *a, **k):
        pass

    def send_text(self, u, k, c):
        self.sent.append(c)

    def get_media(self, media_id):
        return b"fake-jpeg"


def _pipeline():
    workdir = tempfile.mkdtemp(prefix="t_meal_vision_", dir="/tmp")
    db.reset_for_tests()
    db.init_db()
    kf = _FakeKf()
    understander = Understander(api_key="test-key")
    pipe = KfPipeline(
        kf=kf, understander=understander,
        report_extractor=_OtherReport(),
        cursor_store=CursorStore(Path(workdir) / "c.json"),
    )
    s = db.get_session()
    ClientRepository(s).set_consent(USER, KF, sm.CONSENT_VERSION)
    s.close()
    return pipe


async def _cancel_debounce(pipe: KfPipeline) -> None:
    tasks = list(pipe.debouncer._tasks.values())
    for task in tasks:
        task.cancel()
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)
    pipe.debouncer._tasks.clear()


def test_food_photo_uses_meal_vl_and_non_meal_stays_short(monkeypatch):
    workdir = tempfile.mkdtemp(prefix="t_meal_vision_", dir="/tmp")
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{workdir}/t.db")
    pipe = _pipeline()
    calls: list[bool] = []

    def fake_describe(image_bytes, meal_mode=False):
        calls.append(meal_mode)
        if meal_mode:
            return "细描述：深色酱汁裹着五花肉片，叶子垫底。"
        return "饭菜：大约七盘，有汤和主食"

    monkeypatch.setattr(pipe.understander, "describe_image", fake_describe)

    async def _run_unknown():
        pipe.debouncer._tasks.clear()
        await pipe._process_msg(KF, {
            "msgtype": "image", "origin": 3, "external_userid": USER,
            "msgid": "img-unknown", "image": {"media_id": "m1"},
        })
        await _cancel_debounce(pipe)

    asyncio.run(_run_unknown())
    assert calls == [False, True]

    calls.clear()
    s = db.get_session()
    MessageLogRepository(s).log(KF, USER, "in", "这是我的晚餐")
    s.close()

    def fake_describe_direct(image_bytes, meal_mode=False):
        calls.append(meal_mode)
        return "细描述：整条鱼和蒸蛋。"

    monkeypatch.setattr(pipe.understander, "describe_image", fake_describe_direct)

    async def _run_caption():
        pipe.debouncer._tasks.clear()
        await pipe._process_msg(KF, {
            "msgtype": "image", "origin": 3, "external_userid": USER,
            "msgid": "img-dinner", "image": {"media_id": "m2"},
        })
        await _cancel_debounce(pipe)

    asyncio.run(_run_caption())
    assert calls == [True]

    # 另一位客户、没有餐次原文：运动图只走短描述
    calls.clear()
    gym_user = USER + "_gym"
    s = db.get_session()
    ClientRepository(s).set_consent(gym_user, KF, sm.CONSENT_VERSION)
    s.close()

    def fake_gym(image_bytes, meal_mode=False):
        calls.append(bool(meal_mode))
        return "健身房里有人做哑铃弯举，不是饭菜"

    monkeypatch.setattr(pipe.understander, "describe_image", fake_gym)

    async def _run_gym():
        pipe.debouncer._tasks.clear()
        await pipe._process_msg(KF, {
            "msgtype": "image", "origin": 3, "external_userid": gym_user,
            "msgid": "img-gym", "image": {"media_id": "m3"},
        })
        await _cancel_debounce(pipe)

    asyncio.run(_run_gym())
    assert calls == [False]


def test_meal_upgrade_keeps_short_text_when_detail_says_not_food(monkeypatch):
    workdir = tempfile.mkdtemp(prefix="t_meal_vision_", dir="/tmp")
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{workdir}/t.db")
    pipe = _pipeline()

    def fake_describe(image_bytes, meal_mode=False):
        if meal_mode:
            return "不是饭菜：健身房哑铃架"
        return "饭菜：好像有盘子"

    monkeypatch.setattr(pipe.understander, "describe_image", fake_describe)
    out = pipe._describe_customer_image(KF, "u_not_food", b"jpeg")
    assert out == "饭菜：好像有盘子"


def test_food_critique_receives_full_description(monkeypatch):
    workdir = tempfile.mkdtemp(prefix="t_meal_vision_", dir="/tmp")
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{workdir}/t.db")
    pipe = _pipeline()
    desc = "深色酱汁裹着五花肉片，叶子垫着几色饭，旁边是菌菇和辣椒。" * 20
    assert len(desc) > 400
    seen: list[str] = []

    def fake_understand(message_batch, client_context, session_summary=""):
        return UnderstandResult(
            output=UnderstandingOutput(
                intent=Intent.CHAT,
                extracted_data=ExtractedData(diet=[DietItem(item="酸汤鱼")]),
                draft_reply="好的",
                risk_flags=["NONE"],
            ),
            parse_error=False,
            model="stub",
        )

    def fake_critique(image_desc, **kwargs):
        seen.append(image_desc)
        assert kwargs.get("scene") == "meal"
        return "已记下这餐，有五花肉片和菌菇。\n大约 700–1000 大卡。"

    monkeypatch.setattr(pipe.understander, "understand", fake_understand)
    monkeypatch.setattr(pipe.understander, "critique_photo", fake_critique)
    reply = pipe._reply(
        [f"[图片] {desc}", "我今天的晚餐"], KF, USER, "mid-critique")
    assert seen, "餐图点评没有吃到识图文本"
    assert desc in seen[0]
    assert "酸汤鱼" not in seen[0]
    assert "五花肉片和菌菇" in reply
    assert "大约 700–1000 大卡" in reply
    assert "这顿我看清楚了" not in reply


def test_long_meal_draft_does_not_skip_critique(monkeypatch):
    """理解层写出的长分段不能绕过点评层直达客户。"""
    workdir = tempfile.mkdtemp(prefix="t_meal_vision_", dir="/tmp")
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{workdir}/t.db")
    pipe = _pipeline()
    desc = "深色酱汁裹着五花肉片，旁边是菌菇和米饭。"
    long_draft = (
        "这顿我看清楚了：五花肉。\n\n整体评价：油很多。\n\n"
        "热量估算：约 700 大卡。\n主食先减半。"
    )
    assert len(long_draft) < 80
    long_draft = long_draft + ("补充一句。" * 12)
    assert len(long_draft) >= 80

    def fake_understand(message_batch, client_context, session_summary=""):
        return UnderstandResult(
            output=UnderstandingOutput(
                intent=Intent.INPUT,
                extracted_data=ExtractedData(diet=[DietItem(item="五花肉")]),
                draft_reply=long_draft,
                risk_flags=["NONE"],
            ),
            parse_error=False,
            model="stub",
        )

    def fake_critique(image_desc, **kwargs):
        assert kwargs.get("scene") == "meal"
        return "已记下这餐，有五花肉和菌菇。\n大约 700–1000 大卡。"

    monkeypatch.setattr(pipe.understander, "understand", fake_understand)
    monkeypatch.setattr(pipe.understander, "critique_photo", fake_critique)
    reply = pipe._reply(
        [f"[图片] {desc}", "记下就行"], KF, USER, "mid-long-draft")
    assert "五花肉和菌菇" in reply
    assert "大约 700–1000 大卡" in reply
    assert "油很多" not in reply
    assert "这顿我看清楚了" not in reply
    assert "主食先减半" not in reply
