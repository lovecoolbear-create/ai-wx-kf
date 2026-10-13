"""追问「总结营养素」必须点评刚记下的那餐，而不是 90 天窗口里最早的一餐。"""
from __future__ import annotations

import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

from ai_platform.understand.understander import UnderstandResult
from gateway.pipeline import CursorStore, KfPipeline
from persistence import db
from persistence.repositories import (
    ClientRepository, MessageLogRepository, RecordRepository,
)
from shared.constants import service_messages as sm
from shared.schemas.understanding import (
    DietItem, ExtractedData, UnderstandingOutput,
)

KF = "kf_meal_follow"
USER = "u_meal_follow"

DINNER = (
    "白米饭一碗，凉拌猪耳，炒菜花，旁边有青椒。"
    "盘沿是深色酱汁，叶子垫着几片肉。UNIQUE_DINNER_TAIL"
)
OLD_BREAKFAST = "虾仁蛋饼+红薯"
ASK = "总结下这顿饭有哪些营养素"


class _FakeKf:
    def __init__(self):
        self.sent: list[str] = []

    def trans_service_state(self, *a, **k):
        pass

    def send_text(self, external_userid, open_kfid, content):
        self.sent.append(content)


class _StubUnderstander:
    def __init__(self):
        self.hints: list[str] = []

    def understand(self, message_batch, client_context, session_summary=""):
        return UnderstandResult(
            output=UnderstandingOutput(
                intent="qa",
                qa_subtype="lifestyle",
                extracted_data=ExtractedData(),
                draft_reply="先按旧早餐虾仁蛋饼来总结。",
                risk_flags=["NONE"],
            ),
            parse_error=False,
            model="stub",
            raw="",
        )

    def critique_photo(self, image_desc, **kwargs):
        self.hints.append(image_desc)
        assert kwargs.get("scene") == "meal"
        assert kwargs.get("logged") is False
        return "刚才那顿是" + image_desc + "。\n大约 500–700 大卡。"


def _pipe(monkeypatch):
    workdir = tempfile.mkdtemp(prefix="t_meal_follow_", dir="/tmp")
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{workdir}/t.db")
    db.reset_for_tests()
    db.init_db()
    understander = _StubUnderstander()
    pipe = KfPipeline(
        kf=_FakeKf(), understander=understander,
        cursor_store=CursorStore(Path(workdir) / "c.json"),
    )
    s = db.get_session()
    try:
        ClientRepository(s).set_consent(USER, KF, sm.CONSENT_VERSION)
    finally:
        s.close()
    return pipe, understander


def _save_meal(item: str, *, days_ago: float, msgid: str):
    s = db.get_session()
    try:
        profile = ClientRepository(s).get_or_create(USER, KF)
        rec = RecordRepository(s).save_input(
            client_id=profile.id,
            raw_text=item,
            extracted=ExtractedData(diet=[DietItem(item=item)]),
            normalized_metrics=[],
            confidence=0.9,
            msgid=msgid,
        )
        if days_ago:
            rec.created_at = (
                datetime.now(timezone.utc).replace(tzinfo=None)
                - timedelta(days=days_ago)
            )
            s.commit()
        return profile.id
    finally:
        s.close()


def test_nutrient_followup_uses_session_meal_not_old_breakfast(monkeypatch):
    pipe, understander = _pipe(monkeypatch)
    _save_meal(OLD_BREAKFAST, days_ago=60, msgid="old-bf")
    _save_meal(DINNER, days_ago=0, msgid="new-dinner")
    s = db.get_session()
    try:
        MessageLogRepository(s).log(KF, USER, "in", f"[图片] {DINNER}")
        MessageLogRepository(s).log(
            KF, USER, "out",
            "已记下这餐。\n\n这顿我看清楚了：白米饭、凉拌猪耳、炒菜花。\n\n"
            "整体评价：家常。\n\n热量估算：约 600 大卡",
        )
    finally:
        s.close()

    reply = pipe._reply([ASK], KF, USER, "mid-nutrients")
    assert understander.hints, "追问没有重新点评"
    hint = understander.hints[-1]
    assert "UNIQUE_DINNER_TAIL" in hint
    assert hint == DINNER
    assert OLD_BREAKFAST not in hint
    assert "虾仁" not in hint
    assert "刚才那顿是" in reply
    assert "看清楚了" not in reply
    assert "UNIQUE_DINNER_TAIL" in reply
    assert "虾仁蛋饼" not in reply

    s = db.get_session()
    try:
        profile = ClientRepository(s).get_or_create(USER, KF)
        rec = RecordRepository(s).latest_with_diet(profile.id)
        assert "客户更正" not in (rec.diet[0].get("note") or "")
        assert ASK not in (rec.raw_text or "")
    finally:
        s.close()


def test_empty_followup_fallback_still_names_the_meal(monkeypatch):
    """点评层和规则兜底都空时，至少说出刚才那顿是什么。"""
    pipe, understander = _pipe(monkeypatch)
    meal = "糊状混合物 UNIQUE_OPAQUE"
    _save_meal(meal, days_ago=0, msgid="opaque")

    def _empty(image_desc, **kwargs):
        understander.hints.append(image_desc)
        return ""

    understander.critique_photo = _empty
    reply = pipe._reply([ASK], KF, USER, "mid-empty-follow")
    assert understander.hints
    hint = understander.hints[-1].strip().rstrip("。.!！")
    assert reply.strip() == f"刚才那顿是{hint}。"
    assert "UNIQUE_OPAQUE" in reply


def test_empty_timeline_fallback_drops_date_and_caps(monkeypatch):
    pipe, understander = _pipe(monkeypatch)
    body = "饮食:" + ("糊状混合物" * 20)
    timeline = f"2026-10-13 {body}"
    monkeypatch.setattr(
        "gateway.pipeline.followup_meal_hint",
        lambda *a, **k: timeline,
    )

    def _empty(image_desc, **kwargs):
        understander.hints.append(image_desc)
        return ""

    understander.critique_photo = _empty
    reply = pipe._reply([ASK], KF, USER, "mid-timeline-cap")
    assert "2026-10-13" not in reply
    assert reply.startswith("刚才那顿是")
    inner = reply.removeprefix("刚才那顿是")
    assert inner.endswith("。")
    assert len(inner[:-1]) <= 80
    assert inner[:-1].endswith("…")
    assert "饮食:" in inner


def test_nutrient_followup_without_session_uses_newest_diet(monkeypatch):
    """会话里没有餐图时，用 recent_diet 最新一条，而不是 90 天里最早的早餐。"""
    pipe, understander = _pipe(monkeypatch)
    _save_meal(OLD_BREAKFAST, days_ago=60, msgid="old-bf")
    _save_meal("白米饭、凉拌猪耳、炒菜花", days_ago=0, msgid="new-dinner")

    pipe._reply(["总结营养素"], KF, USER, "mid-nutrients-2")
    assert understander.hints
    hint = understander.hints[-1]
    assert hint.startswith("白米饭")
    assert "虾仁" not in hint
