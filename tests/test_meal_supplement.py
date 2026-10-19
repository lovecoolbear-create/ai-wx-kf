"""刚记下的一餐还开着时，图文「再加」应并进这一餐，而不是改问饮食还是运动。

理解由模型做：测试里的替身只在代码给出 open_meal 时才标 meal_action=append。
没有这条事实时，它复现线上的空提取，闸门才会问「记成饮食还是运动」。
代码不靠「再加」这个词决定意图。
"""
from __future__ import annotations

import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

from ai_platform.safety_gate.templates import (
    CLARIFICATION_FALLBACK, CLARIFICATION_WITH_IMAGE,
)
from ai_platform.understand.understander import UnderstandResult
from gateway.pipeline import CursorStore, KfPipeline
from persistence import db
from persistence.repositories import (
    ClientRepository, MessageLogRepository, RecordRepository,
)
from shared.constants import service_messages as sm
from shared.schemas.understanding import DietItem, ExtractedData, UnderstandingOutput

KF = "kf_meal_add"
USER = "u_meal_add"

FOODS = ["紫米饭", "鸡胸肉", "卤牛肉", "水煮蛋", "西兰花", "上海青", "南瓜", "海苔碎"]
RECEIPT = "已记下这餐，有" + "、".join(FOODS) + "。约500–600大卡。"
IMAGE = "[图片] 一个红苹果，旁边一盒安慕希酸奶，垫着蓝色毛巾"
ADD = "再加一个苹果和一瓶酸奶"


class _FakeKf:
    def send_text(self, external_userid, open_kfid, content):
        pass

    def trans_service_state(self, *a, **k):
        pass


class _StubUnderstander:
    """替身模型：看见 open_meal 才把这轮当成往这餐加食物。"""

    def __init__(self, *, force_append: bool = False):
        self.force_append = force_append
        self.seen: list[dict] = []

    def understand(self, message_batch, client_context, session_summary=""):
        health = (client_context or {}).get("health") or {}
        self.seen.append({
            "batch": list(message_batch),
            "open_meal": health.get("open_meal"),
            "summary": session_summary,
        })
        blob = "\n".join(message_batch or [])
        supplement = "[图片]" in blob and "再加" in blob
        open_meal = health.get("open_meal")
        if supplement and (open_meal or self.force_append):
            return UnderstandResult(
                output=UnderstandingOutput(
                    intent="input",
                    extracted_data=ExtractedData(diet=[
                        DietItem(item="苹果", amount_text="一个"),
                        DietItem(item="酸奶", amount_text="一瓶"),
                    ]),
                    meal_action="append",
                    clarification_needed=False,
                    draft_reply="加上了。",
                    risk_flags=["NONE"],
                ),
                parse_error=False,
                model="stub",
                raw="",
            )
        if supplement:
            # 线上事故：图文到了，但模型没抽出食物，澄清句是空的。
            return UnderstandResult(
                output=UnderstandingOutput(
                    intent="input",
                    extracted_data=ExtractedData(),
                    clarification_needed=True,
                    clarification_question=None,
                    draft_reply="",
                    risk_flags=["NONE"],
                ),
                parse_error=False,
                model="stub",
                raw="",
            )
        return UnderstandResult(
            output=UnderstandingOutput(
                intent="chat",
                extracted_data=ExtractedData(),
                draft_reply="在的。",
                risk_flags=["NONE"],
            ),
            parse_error=False,
            model="stub",
            raw="",
        )

    def critique_photo(self, *a, **k):
        raise AssertionError("补进上一餐不应再开一条新餐点评")


def _pipe(monkeypatch, *, force_append: bool = False):
    workdir = tempfile.mkdtemp(prefix="t_meal_add_", dir="/tmp")
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{workdir}/t.db")
    db.reset_for_tests()
    db.init_db()
    understander = _StubUnderstander(force_append=force_append)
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


def _seed_meal(*, hours_ago: float = 0):
    s = db.get_session()
    try:
        profile = ClientRepository(s).get_or_create(USER, KF)
        rec = RecordRepository(s).save_input(
            client_id=profile.id,
            raw_text="紫米饭、鸡胸肉、卤牛肉、水煮蛋、西兰花、上海青、南瓜、海苔碎",
            extracted=ExtractedData(diet=[DietItem(
                item="、".join(FOODS), foods=list(FOODS), meal="dinner")]),
            normalized_metrics=[],
            confidence=0.9,
            msgid="meal-1",
        )
        if hours_ago:
            rec.created_at = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(
                hours=hours_ago)
            s.commit()
        MessageLogRepository(s).log(KF, USER, "out", RECEIPT)
        return profile.id
    finally:
        s.close()


def _diet_rows(client_id: int):
    s = db.get_session()
    try:
        rows = RecordRepository(s).list_since(
            client_id, datetime.now(timezone.utc) - timedelta(days=2))
        return [r for r in rows if r.diet]
    finally:
        s.close()


def _foods_of(row) -> list[str]:
    foods = []
    for item in row.diet or []:
        for name in [item.get("item") or "", *(item.get("foods") or [])]:
            name = str(name)
            if name and name not in foods:
                foods.append(name)
    return foods


def _not_diet_exercise_clarify(reply: str):
    assert "是要记成饮食或运动" not in reply
    assert "照片收到了。想确认一下" not in reply
    assert CLARIFICATION_WITH_IMAGE not in reply
    assert CLARIFICATION_FALLBACK not in reply


def test_text_and_image_add_on_updates_the_open_meal(monkeypatch):
    pipe, understander = _pipe(monkeypatch)
    client_id = _seed_meal()
    reply = pipe._reply([IMAGE, ADD], KF, USER, "mid-add")
    assert understander.seen, "没有把这轮交给理解层"
    seen = understander.seen[-1]
    assert seen["open_meal"] is not None
    assert seen["open_meal"]["foods"] == FOODS
    assert "已记下这餐" in seen["summary"]
    _not_diet_exercise_clarify(reply)
    assert "已记下这餐" in reply
    assert "紫米饭" in reply
    assert "苹果" in reply
    assert "酸奶" in reply
    rows = _diet_rows(client_id)
    assert len(rows) == 1
    foods = _foods_of(rows[0])
    for name in FOODS + ["苹果", "酸奶"]:
        assert any(name in food for food in foods)
    assert "客户补充" in (rows[0].raw_text or "")


def test_same_photo_and_words_without_open_meal_still_clarify(monkeypatch):
    """没有刚记下的一餐时，模型拿不准就仍然问。代码不因「再加」硬改成记账。"""
    pipe, _understander = _pipe(monkeypatch)
    reply = pipe._reply([IMAGE, ADD], KF, USER, "mid-no-meal")
    assert reply.strip() == CLARIFICATION_WITH_IMAGE.strip()


def test_append_outside_window_logs_a_new_meal(monkeypatch):
    """模型仍说并进上一餐，但那餐已过窗口：不改旧记录，按新的一餐记下。"""
    pipe, _understander = _pipe(monkeypatch, force_append=True)
    client_id = _seed_meal(hours_ago=5)
    reply = pipe._reply([IMAGE, ADD], KF, USER, "mid-stale")
    _not_diet_exercise_clarify(reply)
    assert "紫米饭" not in reply
    rows = _diet_rows(client_id)
    assert len(rows) == 2
    old = [r for r in rows if "紫米饭" in " ".join(_foods_of(r))]
    new = [r for r in rows if any("苹果" in n for n in _foods_of(r))]
    assert len(old) == 1 and len(new) == 1
    assert all("苹果" not in n for n in _foods_of(old[0]))
    assert "酸奶" in " ".join(_foods_of(new[0]))
