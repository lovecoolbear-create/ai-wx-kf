"""说清「吃了什么」的纯文字，不能再问记饮食还是运动。

线上：鱼油「没吃」记下之后，客户写「我今天晚饭又吃了一个苹果和一瓶酸奶」。
理解层没抽出食物，闸门换成饮食/运动/指标澄清。
测试里的替身就复现这个空提取；代码仍要把晚饭记下来。
「再加」不是这句，没有说清吃了什么时仍然澄清。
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
from shared.utils.adherence import PENDING_NAMESPACE, adherence_receipt
from shared.utils.meal_utterance import infer_stated_meal

KF = "kf_stated_meal"
USER = "u_stated_meal"
UTTERANCE = "我今天晚饭又吃了一个苹果和一瓶酸奶"
DINNER = ["紫米饭", "鸡胸肉", "卤牛肉"]


class _FakeKf:
    def send_text(self, external_userid, open_kfid, content):
        pass

    def trans_service_state(self, *a, **k):
        pass


class _EmptyUnderstander:
    """线上事故：模型判了 input，饮食是空的，澄清句也是空的。"""

    def __init__(self, *, parse_error: bool = False):
        self.parse_error = parse_error
        self.calls = 0

    def understand(self, message_batch, client_context, session_summary=""):
        self.calls += 1
        if self.parse_error:
            return UnderstandResult(
                output=None, parse_error=True, model="stub", raw="",
                failure_kind="parse",
            )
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


def _pipe(monkeypatch, *, parse_error: bool = False):
    workdir = tempfile.mkdtemp(prefix="t_stated_meal_", dir="/tmp")
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{workdir}/t.db")
    db.reset_for_tests()
    db.init_db()
    understander = _EmptyUnderstander(parse_error=parse_error)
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


def _seed_history():
    """21:00 的照片澄清还在，但最后一句已经是鱼油未吃回执。"""
    s = db.get_session()
    try:
        profile = ClientRepository(s).get_or_create(USER, KF)
        RecordRepository(s).save_input(
            client_id=profile.id,
            raw_text="没吃",
            extracted=ExtractedData(adherence="no"),
            normalized_metrics=[],
            confidence=0.9,
            msgid="fish-oil-no",
        )
        log = MessageLogRepository(s)
        log.log(KF, USER, "out", CLARIFICATION_WITH_IMAGE)
        log.log(KF, USER, "out", "今天鱼油按时吃了吗？\n已吃\n未吃")
        log.log(KF, USER, "in", "没吃")
        log.log(KF, USER, "out", adherence_receipt(False, "鱼油"))
        return profile.id
    finally:
        s.close()


def _seed_meal(*, meal: str = "dinner", hours_ago: float = 0):
    s = db.get_session()
    try:
        profile = ClientRepository(s).get_or_create(USER, KF)
        rec = RecordRepository(s).save_input(
            client_id=profile.id,
            raw_text="、".join(DINNER),
            extracted=ExtractedData(diet=[DietItem(
                item="、".join(DINNER), foods=list(DINNER), meal=meal)]),
            normalized_metrics=[],
            confidence=0.9,
            msgid=f"meal-{meal}",
        )
        if hours_ago:
            rec.created_at = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(
                hours=hours_ago)
            s.commit()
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


def _names(row) -> list[str]:
    names = []
    for item in row.diet or []:
        for name in [item.get("item") or "", *(item.get("foods") or [])]:
            name = str(name)
            if name and name not in names:
                names.append(name)
        meal = item.get("meal")
        if meal and meal not in names:
            names.append(str(meal))
    return names


def _not_clarify(reply: str):
    assert CLARIFICATION_FALLBACK not in (reply or "")
    assert CLARIFICATION_WITH_IMAGE not in (reply or "")
    assert "记饮食、运动或身体指标" not in (reply or "")
    assert "是要记成饮食或运动" not in (reply or "")


def test_exact_utterance_splits_dinner_apple_and_yogurt():
    stated = infer_stated_meal(UTTERANCE)
    assert stated is not None
    assert stated.meal == "dinner"
    assert stated.additive is True
    assert [(i.item, i.amount_text) for i in stated.items] == [
        ("苹果", "一个"), ("酸奶", "一瓶"),
    ]
    assert stated.merges_into({"meal": "dinner", "foods": DINNER}) is True
    assert stated.merges_into({"meal": "lunch", "foods": ["面条"]}) is False
    assert stated.merges_into(None) is False


def test_similar_clear_meals_and_non_meals():
    lunch = infer_stated_meal("中午吃了牛肉面")
    assert lunch is not None and lunch.meal == "lunch"
    assert [i.item for i in lunch.items] == ["牛肉面"]
    breakfast = infer_stated_meal("早餐吃了燕麦和鸡蛋")
    assert breakfast is not None and breakfast.meal == "breakfast"
    assert [i.item for i in breakfast.items] == ["燕麦", "鸡蛋"]
    again = infer_stated_meal("又吃了一个苹果")
    assert again is not None and again.meal is None and again.additive is True
    assert again.items[0].item == "苹果"
    for text in (
        "再加一个苹果和一瓶酸奶",
        "晚饭吃什么好",
        "我今天没吃晚饭",
        "吃了",
        "没吃",
        "鱼油吃了",
        "吃了鱼油",
        "今天吃了肯德基吗",
        "吃了两三次",
        "吃了就能瘦",
        "我老公晚饭吃了一个苹果",
        "今天天气不错",
    ):
        assert infer_stated_meal(text) is None, text


def test_prompt_treats_clear_meal_as_diet_input():
    prompt = Path("ai_platform/understand/prompt_v1.1.md").read_text(encoding="utf-8")
    assert "v1.1.24" in prompt.splitlines()[0]
    assert UTTERANCE in prompt
    assert "不要问是记饮食、运动还是身体指标" in prompt


def test_after_fish_oil_miss_plain_dinner_is_logged(monkeypatch):
    pipe, understander = _pipe(monkeypatch)
    client_id = _seed_history()
    pipe._pending_confirm[(KF, USER)] = {
        "kind": "diet",
        "raw_text": "[图片] 待确认的图",
        "diet_item": "待确认的图",
    }
    reply = pipe._reply([UTTERANCE], KF, USER, "mid-dinner")
    assert understander.calls == 1
    _not_clarify(reply)
    assert "苹果" in reply and "酸奶" in reply
    assert "鱼油" not in reply
    assert (KF, USER) not in pipe._pending_confirm
    rows = _diet_rows(client_id)
    assert len(rows) == 1
    blob = " ".join(_names(rows[0]))
    assert "苹果" in blob and "酸奶" in blob
    assert "待确认的图" not in blob
    assert rows[0].adherence is None
    assert any(item.get("meal") == "dinner" for item in rows[0].diet)


def test_parse_error_still_logs_the_dinner(monkeypatch):
    pipe, _understander = _pipe(monkeypatch, parse_error=True)
    client_id = _seed_history()
    reply = pipe._reply([UTTERANCE], KF, USER, "mid-parse")
    _not_clarify(reply)
    assert "苹果" in reply
    rows = _diet_rows(client_id)
    assert len(rows) == 1
    assert any("苹果" in name for name in _names(rows[0]))


def test_open_dinner_gets_the_apple_and_yogurt(monkeypatch):
    pipe, _understander = _pipe(monkeypatch)
    client_id = _seed_meal(meal="dinner")
    reply = pipe._reply([UTTERANCE], KF, USER, "mid-append")
    _not_clarify(reply)
    assert "已记下这餐" in reply
    assert "苹果" in reply and "酸奶" in reply
    assert "紫米饭" in reply
    rows = _diet_rows(client_id)
    assert len(rows) == 1
    blob = " ".join(_names(rows[0]))
    for name in DINNER + ["苹果", "酸奶"]:
        assert name in blob


def test_open_lunch_does_not_absorb_dinner(monkeypatch):
    pipe, _understander = _pipe(monkeypatch)
    client_id = _seed_meal(meal="lunch")
    reply = pipe._reply([UTTERANCE], KF, USER, "mid-new")
    _not_clarify(reply)
    assert "紫米饭" not in reply
    rows = _diet_rows(client_id)
    assert len(rows) == 2
    blobs = [" ".join(_names(row)) for row in rows]
    assert any("紫米饭" in blob and "苹果" not in blob for blob in blobs)
    assert any("苹果" in blob and "酸奶" in blob and "dinner" in blob for blob in blobs)


def test_dinner_outside_window_is_a_new_meal(monkeypatch):
    pipe, _understander = _pipe(monkeypatch)
    client_id = _seed_meal(meal="dinner", hours_ago=5)
    reply = pipe._reply([UTTERANCE], KF, USER, "mid-late")
    _not_clarify(reply)
    assert "紫米饭" not in reply
    rows = _diet_rows(client_id)
    assert len(rows) == 2


def test_similar_sentences_log_without_prior_checkin(monkeypatch):
    cases = (
        ("中午吃了牛肉面", "lunch", ["牛肉面"]),
        ("早餐吃了燕麦和鸡蛋", "breakfast", ["燕麦", "鸡蛋"]),
        ("又吃了一个苹果", None, ["苹果"]),
    )
    for text, meal, foods in cases:
        pipe, _understander = _pipe(monkeypatch)
        s = db.get_session()
        try:
            client_id = ClientRepository(s).get_or_create(USER, KF).id
        finally:
            s.close()
        reply = pipe._reply([text], KF, USER, "mid-sim")
        _not_clarify(reply)
        for food in foods:
            assert food in reply
        rows = _diet_rows(client_id)
        assert len(rows) == 1
        blob = " ".join(_names(rows[0]))
        for food in foods:
            assert food in blob
        if meal:
            assert any(item.get("meal") == meal for item in rows[0].diet)


def test_fish_oil_window_still_open_does_not_steal_the_meal(monkeypatch):
    pipe, _understander = _pipe(monkeypatch)
    client_id = _seed_history()
    pipe._pending_plan_adherence[(KF, USER)] = {
        "kind": PENDING_NAMESPACE,
        "plan_title": "鱼油方案",
        "item_names": ["鱼油"],
    }
    reply = pipe._reply([UTTERANCE], KF, USER, "mid-window")
    _not_clarify(reply)
    assert "苹果" in reply
    assert pipe._pending_plan_adherence.get((KF, USER)) is None
    rows = _diet_rows(client_id)
    assert len(rows) == 1
    assert rows[0].adherence is None
    assert any("酸奶" in name for name in _names(rows[0]))


def test_unrelated_text_and_bare_add_still_clarify(monkeypatch):
    pipe, understander = _pipe(monkeypatch)
    client_id = _seed_history()
    weather = pipe._reply(["今天天气不错"], KF, USER, "mid-chat")
    assert CLARIFICATION_FALLBACK in weather
    addon = pipe._reply(["再加一个苹果和一瓶酸奶"], KF, USER, "mid-add")
    assert CLARIFICATION_FALLBACK in addon
    advice = pipe._reply(["晚饭吃什么好"], KF, USER, "mid-ask")
    assert "苹果" not in advice
    other = pipe._reply(["我老公晚饭吃了一个苹果"], KF, USER, "mid-other")
    assert "已记下" not in (other or "")
    assert understander.calls == 4
    assert _diet_rows(client_id) == []
