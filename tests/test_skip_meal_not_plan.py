"""跳餐叙述不得走无方案依从罐头；短「没吃」在有方案时仍可依从。"""
from __future__ import annotations

import tempfile
from pathlib import Path

from ai_platform.understand.understander import UnderstandResult
from gateway.pipeline import CursorStore, KfPipeline
from persistence import db
from persistence.repositories import ClientRepository, RecordRepository
from shared.constants import service_messages as sm
from shared.schemas.understanding import (
    AdherenceStatus, ExtractedData, Intent, Meal, UnderstandingOutput,
)
from shared.utils.adherence import (
    infer_adherence, infer_skipped_meal, is_meal_skip_report,
)

KF = "kf_skip_meal"
USER = "u_skip_meal"


class _FakeKf:
    def __init__(self):
        self.sent = []

    def trans_service_state(self, *a, **k):
        pass

    def send_text(self, external_userid, open_kfid, content):
        self.sent.append(content)


class _Stub:
    def __init__(self, output):
        self.output = output
        self.calls = 0
        self.last_batch = None
        self.last_ctx = None

    def understand(self, message_batch, client_context, session_summary=""):
        self.calls += 1
        self.last_batch = message_batch
        self.last_ctx = client_context
        return UnderstandResult(
            output=self.output, parse_error=False, model="stub", raw="")

    def critique_photo(self, *a, **k):
        raise AssertionError("no meal critique")


def _pipe(monkeypatch, output):
    workdir = tempfile.mkdtemp(prefix="t_skip_meal_", dir="/tmp")
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{workdir}/t.db")
    monkeypatch.delenv("COMPOSER_ENABLED", raising=False)
    db.reset_for_tests()
    db.init_db()
    stub = _Stub(output)
    pipe = KfPipeline(
        kf=_FakeKf(), understander=stub,
        cursor_store=CursorStore(Path(workdir) / "c.json"),
    )
    s = db.get_session()
    try:
        ClientRepository(s).set_consent(USER, KF, sm.CONSENT_VERSION)
        ClientRepository(s).update_profile(USER, KF, age=45, gender="男")
        # 自用记账，贴近线上大熊
        profile = ClientRepository(s).get_or_create(USER, KF)
        profile.service_mode = "self"
        s.commit()
    finally:
        s.close()
    return pipe, stub


def _records():
    s = db.get_session()
    try:
        profile = ClientRepository(s).get_or_create(USER, KF)
        return RecordRepository(s).list_for_client(profile.id)
    finally:
        s.close()


# ---------- unit: infer_adherence / skip meal ----------

def test_skip_meal_not_adherence():
    for text in (
        "我今天没吃晚饭……",
        "我今天没吃早饭……",
        "今天没吃午餐",
        "晚饭没吃",
        "早餐忘记吃了",
    ):
        assert is_meal_skip_report(text), text
        assert infer_adherence(text) is None, text
        item = infer_skipped_meal(text)
        assert item is not None, text
        assert "未吃" in item.item or item.amount_text == "未吃"


def test_short_plan_checkin_still_adherence():
    assert infer_adherence("没吃") == AdherenceStatus.NO
    assert infer_adherence("今天没吃") == AdherenceStatus.NO
    assert infer_adherence("今天吃了") == AdherenceStatus.YES
    assert infer_adherence("忘记吃了") == AdherenceStatus.NO
    assert not is_meal_skip_report("没吃")
    assert not is_meal_skip_report("今天没吃")


def test_infer_skipped_meal_slots():
    d = infer_skipped_meal("我今天没吃晚饭……")
    assert d is not None and d.meal == Meal.DINNER
    b = infer_skipped_meal("我今天没吃早饭……")
    assert b is not None and b.meal == Meal.BREAKFAST


# ---------- pipeline: no NO_PLAN canned ----------

def test_skip_dinner_does_not_emit_no_plan_guide(monkeypatch):
    """模型未抽 diet/adherence 时，规则也应记跳餐并走正常回复，禁 NO_PLAN。"""
    out = UnderstandingOutput(
        intent=Intent.CHAT,
        extracted_data=ExtractedData(),
        draft_reply="今晚先别空腹太久，可以喝点温牛奶或吃少量易消化的东西垫一下。",
    )
    pipe, stub = _pipe(monkeypatch, out)
    reply = pipe._reply(["我今天没吃晚饭……"], KF, USER, "skip-dinner-1")
    assert sm.NO_PLAN_GUIDE not in reply
    assert "没有生效中的个性化健康方案" not in reply
    assert "暂不记方案打卡" not in reply
    assert "专属健康计划" not in reply or "没有启用中的专属健康计划" not in reply
    assert stub.calls == 1
    rows = _records()
    assert rows, "should persist diet skip"
    diet = rows[-1].diet or []
    assert any("未吃" in (d.get("item") or "") for d in diet)


def test_skip_breakfast_does_not_emit_no_plan_guide(monkeypatch):
    out = UnderstandingOutput(
        intent=Intent.QA,
        qa_subtype="lifestyle",
        extracted_data=ExtractedData(),
        draft_reply="早饭还是尽量别空太久，可以先来杯牛奶或一块全麦面包垫垫。",
    )
    pipe, stub = _pipe(monkeypatch, out)
    reply = pipe._reply(["我今天没吃早饭……"], KF, USER, "skip-bf-1")
    assert "没有启用中的专属健康计划" not in reply
    assert "暂不记方案打卡" not in reply
    assert sm.NO_PLAN_GUIDE not in reply
    assert stub.calls == 1
    rows = _records()
    assert any(
        any("未吃" in (d.get("item") or "") for d in (r.diet or []))
        for r in rows
    )


def test_model_wrong_adherence_only_still_converted(monkeypatch):
    """即便模型误标 adherence=no 且无 diet，跳餐也应改记饮食，不回罐头。"""
    out = UnderstandingOutput(
        intent=Intent.INPUT,
        extracted_data=ExtractedData(adherence=AdherenceStatus.NO),
        draft_reply="收到，晚饭没吃我先帮你记下。",
    )
    pipe, stub = _pipe(monkeypatch, out)
    reply = pipe._reply(["我今天没吃晚饭……"], KF, USER, "skip-wrong-adh")
    assert sm.NO_PLAN_GUIDE not in reply
    assert "没有启用中的专属健康计划" not in reply
    rows = _records()
    assert rows and any(
        any("未吃" in (d.get("item") or "") for d in (r.diet or []))
        for r in rows
    )
    # adherence 不应作为方案打卡落库
    assert all(r.adherence is None for r in rows)


def test_short_no_without_plan_still_no_plan_guide(monkeypatch):
    """短「没吃」且无启用方案：仍走 NO_PLAN 引导（真方案打卡语境）。"""
    out = UnderstandingOutput(
        intent=Intent.INPUT,
        extracted_data=ExtractedData(adherence=AdherenceStatus.NO),
        draft_reply="已记下。",
    )
    pipe, stub = _pipe(monkeypatch, out)
    reply = pipe._reply(["没吃"], KF, USER, "short-no-1")
    assert reply == sm.NO_PLAN_GUIDE
