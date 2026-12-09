"""理解层先于关键词意图。

2026-12-07 法令纹「比较深」曾在理解前被收成亲属化验对照。
2026-12-08 「我昨天没吃 / 我是说昨天没吃鱼油」曾在理解前被收成没吃晚餐或餐注。
红线和已经问出去的确认仍不进模型。
"""
from __future__ import annotations

import tempfile
from pathlib import Path

from ai_platform.safety_gate import templates as gate_templates
from ai_platform.understand.understander import UnderstandResult
from gateway.pipeline import CursorStore, KfPipeline
from persistence import db
from persistence.repositories import ClientRepository, PlanRepository, RecordRepository
from shared.constants import service_messages as sm
from shared.schemas.understanding import (
    AdherenceStatus, DietItem, ExtractedData, Intent, Meal, UnderstandingOutput,
)

KF = "kf_order"
USER = "u_order"


class _Kf:
    def __init__(self):
        self.sent: list[str] = []

    def trans_service_state(self, *a, **k):
        return {}

    def send_text(self, external_userid, open_kfid, content):
        self.sent.append(content)
        return {}


class _Stub:
    def __init__(self, output):
        self.output = output
        self.calls = 0
        self.order: list[str] = []

    def understand(self, message_batch, client_context, session_summary=""):
        self.calls += 1
        self.order.append("understand")
        return UnderstandResult(
            output=self.output, parse_error=False, model="stub", raw="")


def _pipe(monkeypatch, output, *, plan=False):
    workdir = tempfile.mkdtemp(prefix="t_understand_first_", dir="/tmp")
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{workdir}/t.db")
    monkeypatch.delenv("COMPOSER_ENABLED", raising=False)
    monkeypatch.delenv("DASHSCOPE_API_KEY", raising=False)
    db.reset_for_tests()
    db.init_db()
    stub = _Stub(output)
    pipe = KfPipeline(
        kf=_Kf(), understander=stub,
        cursor_store=CursorStore(Path(workdir) / "c.json"),
    )
    s = db.get_session()
    try:
        ClientRepository(s).set_consent(USER, KF, sm.CONSENT_VERSION)
        profile = ClientRepository(s).get_or_create(USER, KF)
        profile.age = 45
        profile.gender = "男"
        s.commit()
        if plan:
            PlanRepository(s).upsert_active(
                profile.id, title="控糖营",
                items=[{"name": "鱼油", "dose": "1粒", "timing": "早餐后", "note": ""}],
                reminder_script="今天鱼油吃了吗？")
    finally:
        s.close()
    return pipe, stub


def _watch(pipe, stub, name, method):
    orig = getattr(pipe, method)

    def wrapped(*args, **kwargs):
        stub.order.append(name)
        return orig(*args, **kwargs)

    setattr(pipe, method, wrapped)


def test_skincare_degree_reaches_understanding_not_lab_compare(monkeypatch):
    """法令纹比较深：理解层先看，不回亲属对照罐头。"""
    draft = "法令纹可以从作息和护肤习惯上减缓，不必做医美。"
    out = UnderstandingOutput(
        intent=Intent.QA, qa_subtype="lifestyle",
        extracted_data=ExtractedData(),
        draft_reply=draft, risk_flags=["NONE"],
    )
    pipe, stub = _pipe(monkeypatch, out)
    _watch(pipe, stub, "lab_compare", "_maybe_hold_lab_compare")
    text = "如果法令纹比较深有什么好的方法处理吗？不要医美"
    assert pipe._pre_dispatch(KF, USER, text, "skin-pre") is False
    assert stub.calls == 0
    reply = pipe._reply([text], KF, USER, "skin")
    assert stub.calls == 1
    assert stub.order[0] == "understand"
    assert "lab_compare" not in stub.order[:1]
    assert reply == draft
    assert "您名下有不止一位亲属" not in reply
    assert "要对照哪一位" not in reply
    assert sm.LAB_COMPARE_WAIT_IMAGE not in reply


def test_chat_intent_does_not_take_a_compare_keyword(monkeypatch):
    """模型把这句听成闲聊时，对照关键词不能改道。"""
    draft = "这句我按闲聊接住了。"
    out = UnderstandingOutput(
        intent=Intent.CHAT, extracted_data=ExtractedData(),
        draft_reply=draft, risk_flags=["NONE"],
    )
    pipe, stub = _pipe(monkeypatch, out)
    _watch(pipe, stub, "lab_compare", "_maybe_hold_lab_compare")
    reply = pipe._reply(["帮我比较这两份体检报告"], KF, USER, "chat-cmp")
    assert stub.calls == 1
    assert stub.order == ["understand"]
    assert reply == draft
    assert sm.LAB_COMPARE_WAIT_IMAGE not in reply


def test_compare_ask_uses_code_fact_after_understanding(monkeypatch):
    """模型认定是问答之后，对照表仍由代码出，不靠模型编数字。"""
    out = UnderstandingOutput(
        intent=Intent.QA, qa_subtype="lifestyle",
        extracted_data=ExtractedData(),
        draft_reply="我来对照这两份。", risk_flags=["NONE"],
    )
    pipe, stub = _pipe(monkeypatch, out)
    _watch(pipe, stub, "lab_compare", "_maybe_hold_lab_compare")
    reply = pipe._reply(["这2份报告帮我做下对比"], KF, USER, "cmp")
    assert stub.calls == 1
    assert stub.order[:2] == ["understand", "lab_compare"]
    assert reply == sm.LAB_COMPARE_WAIT_IMAGE
    assert "我来对照" not in reply


def test_yesterday_miss_reaches_understanding_not_invented_dinner(monkeypatch):
    """窗内「我昨天没吃」先理解，再记鱼油未吃，不记晚餐。"""
    invented = UnderstandingOutput(
        intent=Intent.INPUT,
        extracted_data=ExtractedData(diet=[DietItem(
            item="未吃晚餐", amount_text="未吃", meal=Meal.DINNER)]),
        draft_reply="记下了您昨天没吃晚餐。",
    )
    pipe, stub = _pipe(monkeypatch, invented, plan=True)
    pipe._pending_plan_adherence[(KF, USER)] = {
        "kind": "plan_adherence", "plan_title": "控糖营",
        "item_names": ["鱼油"],
    }
    _watch(pipe, stub, "meal_annotation", "_attach_meal_annotation")
    reply = pipe._reply(["我昨天没吃"], KF, USER, "miss")
    assert stub.calls == 1
    assert stub.order[0] == "understand"
    assert reply == "已记下：昨天鱼油未吃"
    assert "晚餐" not in reply
    assert "这餐按" not in reply
    s = db.get_session()
    try:
        profile = ClientRepository(s).get_or_create(USER, KF)
        rows = RecordRepository(s).list_for_client(profile.id)
    finally:
        s.close()
    assert any(row.adherence == "no" for row in rows)
    assert not any(row.diet for row in rows)


def test_fish_oil_clarification_is_not_a_meal_note(monkeypatch):
    """「我是说昨天没吃鱼油」先理解，不走餐注。"""
    invented = UnderstandingOutput(
        intent=Intent.INPUT,
        extracted_data=ExtractedData(
            adherence=AdherenceStatus.NO,
            diet=[DietItem(item="未吃晚餐", amount_text="未吃", meal=Meal.DINNER)],
        ),
        draft_reply="记下了您昨天没吃晚餐。",
    )
    pipe, stub = _pipe(monkeypatch, invented, plan=True)
    s = db.get_session()
    try:
        profile = ClientRepository(s).get_or_create(USER, KF)
        RecordRepository(s).save_input(
            client_id=profile.id, raw_text="我昨天没吃",
            extracted=ExtractedData(diet=[DietItem(
                item="未吃晚餐", amount_text="未吃", meal=Meal.DINNER)]),
            normalized_metrics=[], confidence=0.9, msgid="wrong-dinner")
        from persistence.repositories import MessageLogRepository
        MessageLogRepository(s).log(
            KF, USER, "out", "记下了您昨天没吃晚餐。", gate_action="allow")
    finally:
        s.close()
    _watch(pipe, stub, "meal_annotation", "_attach_meal_annotation")
    text = "我是说昨天没吃鱼油"
    reply = pipe._reply([text], KF, USER, "oil")
    assert stub.calls == 1
    assert stub.order[0] == "understand"
    assert "不另开一条" not in reply
    assert "这餐按" not in reply
    assert reply == "已记下：昨天鱼油未吃"
    assert "晚餐" not in reply


def test_emergency_still_skips_understanding(monkeypatch):
    out = UnderstandingOutput(
        intent=Intent.CHAT, extracted_data=ExtractedData(),
        draft_reply="不该进模型",
    )
    pipe, stub = _pipe(monkeypatch, out)
    reply = pipe._reply(["血糖2.8"], KF, USER, "crit")
    assert stub.calls == 0
    assert reply == gate_templates.CRITICAL_HYPOGLYCEMIA_A
    assert pipe._pre_dispatch(KF, USER, "我血糖2.5", "crit-pre") is True
    assert stub.calls == 0
    assert pipe.kf.sent[-1] == gate_templates.CRITICAL_HYPOGLYCEMIA_A


def test_pending_identity_no_still_answers_before_the_model(monkeypatch):
    """已经问过「是这位吗」，客户说不是：这是在答那一问，不拿模型重猜。"""
    out = UnderstandingOutput(
        intent=Intent.CHAT, extracted_data=ExtractedData(),
        draft_reply="不该进模型",
    )
    pipe, stub = _pipe(monkeypatch, out)
    pipe._pending_report_identity[(KF, USER)] = {
        "payload": {
            "doc_kind": "lab_report", "patient_name": "张三",
            "metrics": [{"name": "葡萄糖", "value": 5.6, "unit": "mmol/L"}],
        },
        "mismatch": {
            "profile_age": 45, "report_age": 70, "report_name": "张三",
            "reasons": ["年龄不符"],
        },
        "soft_relative": {"name": "张三", "relative_id": 1},
        "soft_shown": {"name": "张三", "relative_id": 1},
    }
    reply = pipe._reply(["不是"], KF, USER, "id-no")
    assert stub.calls == 0
    assert "不该进模型" not in reply
    assert reply
    assert (KF, USER) in pipe._pending_report_identity


def _mismatch_pending(pipe):
    pipe._pending_report_identity[(KF, USER)] = {
        "payload": {
            "doc_kind": "lab_report",
            "patient_name": "张斌",
            "age": 70,
            "gender": "男",
            "exam_date": "2026-10-12",
            "metrics": [{
                "name": "葡萄糖", "type": "blood_glucose",
                "value": 9.09, "unit": "mmol/L",
            }],
            "summary": "生化",
        },
        "mismatch": {
            "profile_age": 45,
            "profile_gender": "男",
            "report_age": 70,
            "report_gender": "男",
            "report_name": "张斌",
            "reasons": ["年龄不符"],
        },
    }


def test_mismatch_pending_compare_asks_who_before_chat_model(monkeypatch):
    """身份还没选定，下一句是对照。闲聊模型也不得把报告说成本人的。"""
    out = UnderstandingOutput(
        intent=Intent.CHAT, extracted_data=ExtractedData(),
        draft_reply="不该进模型，这是您本人的报告。",
    )
    pipe, stub = _pipe(monkeypatch, out)
    _mismatch_pending(pipe)
    reply = pipe._reply(["帮我比较这两份体检报告"], KF, USER, "cmp-chat")
    assert stub.calls == 0
    assert "不该进模型" not in reply
    assert "本人的报告" not in reply
    assert "这份报告上的信息" in reply
    assert "对不上" in reply
    assert "目前只识别到一份" not in reply
    assert "按同名项目对照" not in reply
    assert "9.09" not in reply
    assert (KF, USER) in pipe._pending_report_identity


def test_mismatch_pending_bare_compare_asks_who_before_qa_model(monkeypatch):
    """「对比」同样先认人。问答模型的草稿不能发出去。"""
    out = UnderstandingOutput(
        intent=Intent.QA, qa_subtype="lifestyle",
        extracted_data=ExtractedData(),
        draft_reply="理解层先看过。已按您本人整理两期。",
        risk_flags=["NONE"],
    )
    pipe, stub = _pipe(monkeypatch, out)
    _mismatch_pending(pipe)
    reply = pipe._reply(["对比"], KF, USER, "cmp-qa")
    assert stub.calls == 0
    assert "理解层先看过" not in reply
    assert "已按您本人" not in reply
    assert "这份报告上的信息" in reply
    assert "对不上" in reply
    assert "目前只识别到一份" not in reply
    assert "按同名项目对照" not in reply
    assert (KF, USER) in pipe._pending_report_identity


def test_mismatch_pending_short_chat_still_reaches_understanding(monkeypatch):
    """身份挂着时，无关短句不重问身份。"""
    draft = "在的，你说。"
    out = UnderstandingOutput(
        intent=Intent.CHAT, extracted_data=ExtractedData(),
        draft_reply=draft, risk_flags=["NONE"],
    )
    pipe, stub = _pipe(monkeypatch, out)
    _mismatch_pending(pipe)
    reply = pipe._reply(["哈哈"], KF, USER, "hi")
    assert stub.calls == 1
    assert reply == draft
    assert "对不上" not in reply
    assert (KF, USER) in pipe._pending_report_identity


def test_empty_identity_compare_still_asks_who_before_the_model(monkeypatch):
    out = UnderstandingOutput(
        intent=Intent.QA, qa_subtype="lifestyle",
        extracted_data=ExtractedData(),
        draft_reply="理解层先看过。这是您本人的。",
        risk_flags=["NONE"],
    )
    pipe, stub = _pipe(monkeypatch, out)
    pipe._pending_report_identity[(KF, USER)] = {
        "reason": "empty_identity",
        "mode": "ask",
        "who": "",
        "payload": {
            "doc_kind": "lab_report", "exam_date": "2026-10-12",
            "metrics": [{"name": "葡萄糖", "value": 5.1}],
        },
        "mismatch": {"reasons": ["化验单没有姓名、年龄和性别"]},
    }
    reply = pipe._reply(["对比"], KF, USER, "empty-cmp")
    assert stub.calls == 0
    assert reply == sm.LAB_EMPTY_WHO_RETRY
    assert "理解层先看过" not in reply
    assert "本人" not in reply
    assert "目前只识别到一份" not in reply
    assert pipe._pending_report_identity[(KF, USER)]["reason"] == "empty_identity"


def test_pending_diet_confirm_still_logs_without_the_model(monkeypatch):
    out = UnderstandingOutput(
        intent=Intent.CHAT, extracted_data=ExtractedData(),
        draft_reply="不该进模型",
    )
    pipe, stub = _pipe(monkeypatch, out)
    pipe._pending_confirm[(KF, USER)] = {
        "kind": "diet", "diet_item": "米饭", "raw_text": "米饭",
    }
    reply = pipe._reply(["记下"], KF, USER, "yes")
    assert stub.calls == 0
    assert "不该进模型" not in reply
    assert "米饭" in reply
    s = db.get_session()
    try:
        profile = ClientRepository(s).get_or_create(USER, KF)
        rows = RecordRepository(s).list_for_client(profile.id)
    finally:
        s.close()
    assert any(row.diet for row in rows)
