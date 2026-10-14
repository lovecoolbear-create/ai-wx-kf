"""跳餐叙述不得走无方案依从罐头；短「没吃」在有方案时仍可依从。"""
from __future__ import annotations

import tempfile
from pathlib import Path

from ai_platform.understand.understander import UnderstandResult
from gateway.pipeline import CursorStore, KfPipeline
from persistence import db
from persistence.repositories import (
    ClientRepository, PlanRepository, RecordRepository,
)
from shared.constants import service_messages as sm
from shared.schemas.understanding import (
    AdherenceStatus, ExtractedData, Intent, Meal, UnderstandingOutput,
)
from shared.utils.adherence import (
    infer_adherence, infer_skipped_meal, is_meal_history,
    is_meal_history_question, is_meal_skip_report,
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


# ---------- 饮食史是非问：不是方案依从 ----------

def test_meal_history_question_not_adherence():
    """有没有吃过X / 吃过X吗 不得因「没有吃」子串或「吃了/今天吃过」判成打卡。"""
    for text in (
        "有没有吃过X",
        "有没有吃过肯德基",
        "我这周有没有吃过肯德基",
        "我这周有没有吃过肯德基？",
        "有没有吃过麦当劳",
        "我这周有没有吃过麦当劳",
        "这周有没有吃肯德基",
        "最近有没有吃过麦当劳",
        "有没有吃",
        "有没有吃过",
        "有没有吃了",
        "有无吃过肯德基",
        "有无吃过麦当劳",
        "有没吃过肯德基",
        "有没有好好吃过",
        "有没有在这周吃过肯德基",
        "这周吃过肯德基吗",
        "这周吃过麦当劳吗",
        "本周吃过肯德基吗",
        "今天吃过肯德基吗",
        "今天吃过麦当劳吗",
        "吃过肯德基没有",
        "麦当劳吃过没有",
        "肯德基吃了吗",
        "麦当劳吃了吗",
        "今天吃了肯德基吗",
        "这周吃了麦当劳吗",
        "有没有吃过粥",
    ):
        assert is_meal_history_question(text), text
        assert infer_adherence(text) is None, text
        assert not is_meal_skip_report(text), text
        assert infer_skipped_meal(text) is None, text


def test_history_question_does_not_swallow_real_checkins():
    assert not is_meal_history_question("没吃")
    assert not is_meal_history_question("今天没吃")
    assert not is_meal_history_question("吃了")
    assert not is_meal_history_question("今天吃了")
    assert not is_meal_history_question("忘记吃了")
    assert infer_adherence("没吃") == AdherenceStatus.NO
    assert infer_adherence("今天没吃") == AdherenceStatus.NO
    assert infer_adherence("吃了") == AdherenceStatus.YES
    assert infer_adherence("今天吃了") == AdherenceStatus.YES
    assert infer_adherence("忘记吃了") == AdherenceStatus.NO
    # 没有宾语的「没有吃 / 还没吃 / 今天吃过」仍是短确认
    assert infer_adherence("我没有吃") == AdherenceStatus.NO
    assert infer_adherence("还没有吃") == AdherenceStatus.NO
    assert infer_adherence("还没吃") == AdherenceStatus.NO
    assert infer_adherence("没吃过") == AdherenceStatus.NO
    assert infer_adherence("没有吃过") == AdherenceStatus.NO
    assert infer_adherence("今天吃过") == AdherenceStatus.YES
    assert infer_adherence("今天吃过了") == AdherenceStatus.YES
    assert infer_adherence("吃了吗") == AdherenceStatus.YES
    assert infer_adherence("今天吃了吗") == AdherenceStatus.YES
    assert infer_adherence("鱼油吃了吗") == AdherenceStatus.YES
    assert infer_adherence("方案吃了吗") == AdherenceStatus.YES
    assert infer_adherence("鱼油吃了") == AdherenceStatus.YES
    assert infer_adherence("今天鱼油吃了吗？") == AdherenceStatus.YES
    # 吃过后面是补剂，仍是方案打卡，不是饮食史
    assert not is_meal_history("没吃过鱼油")
    assert infer_adherence("没吃过鱼油") == AdherenceStatus.NO
    assert infer_adherence("今天吃过鱼油") == AdherenceStatus.YES
    # 先问别的事，再报打卡：不是饮食史提问
    assert not is_meal_history_question("有没有事，鱼油吃了")
    assert infer_adherence("有没有事，鱼油吃了") == AdherenceStatus.YES
    # 问「有没有吃过晚饭」不是跳餐打卡
    assert is_meal_history_question("有没有吃过晚饭")
    assert not is_meal_skip_report("有没有吃过晚饭")
    assert infer_skipped_meal("有没有吃过晚饭") is None
    assert infer_adherence("有没有吃过晚饭") is None


def test_meal_history_statement_not_adherence():
    """「吃过 + 宾语」是饮食史陈述，不是方案未打卡。不依赖品牌词表。"""
    for text in (
        "没吃过肯德基",
        "没有吃过肯德基",
        "没吃过X",
        "没有吃过X",
        "这周没吃过麦当劳",
        "我这周没有吃过麦当劳",
        "这周没吃过炸鸡",
        "没有吃过奶茶",
        "从来没吃过汉堡",
        "今天吃过肯德基",
        "吃过麦当劳",
        "这周吃过炸鸡",
        "肯德基没吃过",
        "麦当劳没吃过",
        "这周肯德基没吃过",
    ):
        assert is_meal_history(text), text
        assert infer_adherence(text) is None, text
        assert not is_meal_skip_report(text), text
        assert infer_skipped_meal(text) is None, text
    assert is_meal_skip_report("我今天没吃晚饭")
    assert infer_adherence("我今天没吃晚饭") is None
    assert not is_meal_history("我今天没吃晚饭")
    # 餐次在前仍是跳餐，不是「某物没吃过」
    assert is_meal_skip_report("晚饭没吃过")
    assert infer_adherence("晚饭没吃过") is None
    assert infer_adherence("我今天没吃过") == AdherenceStatus.NO
    assert infer_adherence("还没吃过") == AdherenceStatus.NO


def test_plural_pronoun_is_not_a_fake_food_object():
    """「我们」要整词匹配。没有食物宾语时与「没吃过」一样，不是一道叫「们」的菜。"""
    assert not is_meal_history("我们没吃过")
    assert infer_adherence("我们没吃过") == AdherenceStatus.NO
    assert not is_meal_history("咱们没吃过")
    assert infer_adherence("咱们没吃过") == AdherenceStatus.NO
    # 人称后面真有食物，仍是饮食史
    for text in ("咱们没吃过火锅", "我们没吃过火锅"):
        assert is_meal_history(text), text
        assert infer_adherence(text) is None, text
        assert not is_meal_skip_report(text), text
    # 短确认、跳餐、补剂不跟着变
    assert infer_adherence("没吃") == AdherenceStatus.NO
    assert infer_adherence("今天没吃") == AdherenceStatus.NO
    assert infer_adherence("吃了") == AdherenceStatus.YES
    assert infer_adherence("今天吃了") == AdherenceStatus.YES
    assert infer_adherence("忘记吃了") == AdherenceStatus.NO
    assert infer_adherence("鱼油吃了吗") == AdherenceStatus.YES
    assert infer_adherence("没吃过鱼油") == AdherenceStatus.NO
    assert is_meal_skip_report("我今天没吃晚饭")
    assert infer_adherence("我今天没吃晚饭") is None


def test_meal_history_statement_does_not_emit_no_plan_guide(monkeypatch):
    """陈述「没吃过某物」时，规则不得短路成 NO_PLAN。"""
    draft = "这周的饮食记录里没有看到这一项。如果当时吃过但没记上，告诉我大概是哪一餐，我帮你补记。"
    out = UnderstandingOutput(
        intent=Intent.QA,
        qa_subtype="lifestyle",
        extracted_data=ExtractedData(),
        draft_reply=draft,
    )
    for text, msgid in (
        ("没吃过肯德基", "stmt-kfc"),
        ("没有吃过X", "stmt-x"),
        ("这周没吃过麦当劳", "stmt-mcd"),
        ("肯德基没吃过", "stmt-kfc-front"),
    ):
        pipe, stub = _pipe(monkeypatch, out)
        reply = pipe._reply([text], KF, USER, msgid)
        assert sm.NO_PLAN_GUIDE not in reply, text
        assert "没有启用中的专属健康计划" not in reply, text
        assert "暂不记方案打卡" not in reply, text
        assert "没有看到这一项" in reply, text
        assert stub.calls == 1, text
        rows = _records()
        assert all(r.adherence is None for r in rows), text
        assert all(not (r.diet or []) for r in rows), text


def test_meal_history_statement_model_adherence_still_not_no_plan(monkeypatch):
    """模型把「没吃过某物」误标成 adherence=no 时，仍不回 NO_PLAN，也不落打卡。"""
    draft = "这周的饮食记录里没有看到这一项。如果当时吃过但没记上，告诉我大概是哪一餐，我帮你补记。"
    out = UnderstandingOutput(
        intent=Intent.INPUT,
        extracted_data=ExtractedData(adherence=AdherenceStatus.NO),
        draft_reply=draft,
    )
    pipe, stub = _pipe(monkeypatch, out)
    reply = pipe._reply(["这周没吃过麦当劳"], KF, USER, "stmt-wrong-adh")
    assert sm.NO_PLAN_GUIDE not in reply
    assert "没有启用中的专属健康计划" not in reply
    assert "暂不记方案打卡" not in reply
    assert stub.calls == 1
    assert all(r.adherence is None for r in _records())


def test_kfc_history_question_does_not_emit_no_plan_guide(monkeypatch):
    """线上句：模型按饮食史作答、未标依从时，规则不得短路成 NO_PLAN。"""
    draft = "这周的饮食记录里没有看到这一项。如果当时吃过但没记上，告诉我大概是哪一餐，我帮你补记。"
    out = UnderstandingOutput(
        intent=Intent.QA,
        qa_subtype="lifestyle",
        extracted_data=ExtractedData(),
        draft_reply=draft,
    )
    pipe, stub = _pipe(monkeypatch, out)
    reply = pipe._reply(["我这周有没有吃过肯德基"], KF, USER, "kfc-hist-1")
    assert reply != sm.NO_PLAN_GUIDE
    assert sm.NO_PLAN_GUIDE not in reply
    assert "没有启用中的专属健康计划" not in reply
    assert "暂不记方案打卡" not in reply
    assert "没有看到这一项" in reply
    assert stub.calls == 1
    rows = _records()
    assert all(r.adherence is None for r in rows)
    assert all(not (r.diet or []) for r in rows)


def test_mcdonalds_history_question_does_not_emit_no_plan_guide(monkeypatch):
    draft = "这周的饮食记录里没有看到这一项。如果当时吃过但没记上，告诉我大概是哪一餐，我帮你补记。"
    out = UnderstandingOutput(
        intent=Intent.QA,
        qa_subtype="lifestyle",
        extracted_data=ExtractedData(),
        draft_reply=draft,
    )
    pipe, stub = _pipe(monkeypatch, out)
    reply = pipe._reply(["我这周有没有吃过麦当劳"], KF, USER, "mcd-hist-1")
    assert sm.NO_PLAN_GUIDE not in reply
    assert "没有启用中的专属健康计划" not in reply
    assert "暂不记方案打卡" not in reply
    assert "没有看到这一项" in reply
    assert stub.calls == 1
    assert all(r.adherence is None for r in _records())


def test_kfc_history_model_adherence_still_not_no_plan(monkeypatch):
    """模型把饮食史误标成 adherence=no 时，仍不回 NO_PLAN，也不落方案打卡。"""
    draft = "这周的饮食记录里没有看到肯德基。如果当时吃过但没记上，告诉我大概是哪一餐，我帮你补记。"
    out = UnderstandingOutput(
        intent=Intent.INPUT,
        extracted_data=ExtractedData(adherence=AdherenceStatus.NO),
        draft_reply=draft,
    )
    pipe, stub = _pipe(monkeypatch, out)
    reply = pipe._reply(["我这周有没有吃过肯德基"], KF, USER, "kfc-wrong-adh")
    assert sm.NO_PLAN_GUIDE not in reply
    assert "没有启用中的专属健康计划" not in reply
    assert "暂不记方案打卡" not in reply
    assert stub.calls == 1
    rows = _records()
    assert all(r.adherence is None for r in rows)


def test_kfc_history_with_active_plan_does_not_log_adherence(monkeypatch):
    """有启用方案时，饮食史提问也不记成方案打卡。"""
    draft = "这周的饮食记录里没有看到肯德基。如果当时吃过但没记上，告诉我大概是哪一餐，我帮你补记。"
    out = UnderstandingOutput(
        intent=Intent.INPUT,
        extracted_data=ExtractedData(adherence=AdherenceStatus.NO),
        draft_reply=draft,
    )
    pipe, _stub = _pipe(monkeypatch, out)
    s = db.get_session()
    try:
        profile = ClientRepository(s).get_or_create(USER, KF)
        PlanRepository(s).upsert_active(
            profile.id, title="补充",
            items=[{"name": "鱼油", "dose": "1粒", "timing": "早餐后", "note": ""}],
            reminder_script="今天鱼油吃了吗？")
    finally:
        s.close()
    reply = pipe._reply(["我这周有没有吃过肯德基"], KF, USER, "kfc-with-plan")
    assert sm.NO_PLAN_GUIDE not in reply
    assert "没有启用中的专属健康计划" not in reply
    rows = _records()
    assert all(r.adherence is None for r in rows)
