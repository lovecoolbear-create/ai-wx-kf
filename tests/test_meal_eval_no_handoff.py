"""刚记下的一餐再被问「怎么样 / 评价」，挂顾问也不发「已转达顾问」。

根因：advisor_bound 的 lifestyle / medical 问答会进 decide_client_send 的暂缓，
客户看到 qa_hold_ack()。回执里已经有食材和热量时，追问以前被当成「已点评过」
转去普通问答；短评若对不上旧套话，reply_lock 也保不住直发。
单餐评价改回餐评路径，整段发给客户。用药、危急、点名转人工仍走硬闸。
"""
from __future__ import annotations

import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from ai_platform.safety_gate import templates as gate_templates
from ai_platform.understand.understander import UnderstandResult
from gateway.pipeline import CursorStore, KfPipeline
from persistence import db
from persistence.repositories import (
    AlertRepository, ClientRepository, MessageLogRepository, RecordRepository,
)
from shared.constants import service_messages as sm
from shared.schemas.understanding import (
    DietItem, ExtractedData, Metric, UnderstandingOutput,
)
from shared.utils.clarify_followup import (
    NO_MEAL_CRITIQUE_REPLY,
    already_critiqued_this_meal, customer_sees_meal_critique,
    extracted_symptom_or_critical, followup_meal_hint, is_meal_critique,
    single_meal_eval_for_customer,
)
from shared.utils.utterance_safety import symptom_topic
from shared.utils.plan_status import is_plan_change_request
from shared.utils.send_policy import qa_hold_ack

KF = "kf_meal_eval"
USER = "u_meal_eval"
MEAL = "米饭、青菜、鸡胸"
RECEIPT = f"已记下这餐，有{MEAL}。大约 520 大卡。"
# 短评故意不带「刚才那顿是 / 大卡 / 看清楚了」，旧的 is_meal_critique 认不出。
SHORT = "蛋白少了些，青菜可以再多一点。"


class _FakeKf:
    def send_text(self, external_userid, open_kfid, content):
        pass

    def trans_service_state(self, *a, **k):
        pass


class _Stub:
    def __init__(self, output):
        self.output = output
        self.hints: list[str] = []
        self.kwargs: list[dict] = []

    def understand(self, message_batch, client_context, session_summary=""):
        return UnderstandResult(
            output=self.output, parse_error=False, model="stub", raw="")

    def critique_photo(self, image_desc, **kwargs):
        self.hints.append(image_desc)
        self.kwargs.append(kwargs)
        return SHORT


def _pipe(monkeypatch, output):
    workdir = tempfile.mkdtemp(prefix="t_meal_eval_", dir="/tmp")
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{workdir}/t.db")
    monkeypatch.delenv("COMPOSER_ENABLED", raising=False)
    db.reset_for_tests()
    db.init_db()
    understander = _Stub(output)
    pipe = KfPipeline(
        kf=_FakeKf(), understander=understander,
        cursor_store=CursorStore(Path(workdir) / "c.json"),
    )
    s = db.get_session()
    try:
        ClientRepository(s).set_consent(USER, KF, sm.CONSENT_VERSION)
        ClientRepository(s).bind_advisor(USER, KF, "adv_1")
    finally:
        s.close()
    return pipe, understander


def _record_meal():
    s = db.get_session()
    try:
        profile = ClientRepository(s).get_or_create(USER, KF)
        RecordRepository(s).save_input(
            client_id=profile.id,
            raw_text=MEAL,
            extracted=ExtractedData(diet=[DietItem(item=MEAL, foods=MEAL.split("、"))]),
            normalized_metrics=[],
            confidence=0.9,
            msgid="meal-1",
        )
        logs = MessageLogRepository(s)
        logs.log(KF, USER, "in", f"[图片] {MEAL}")
        logs.log(KF, USER, "out", RECEIPT)
    finally:
        s.close()


def _alerts():
    s = db.get_session()
    try:
        return AlertRepository(s).list_for_client(USER)
    finally:
        s.close()


def _diet_count() -> int:
    s = db.get_session()
    try:
        profile = ClientRepository(s).get_or_create(USER, KF)
        since = datetime.now(timezone.utc) - timedelta(days=2)
        return len(RecordRepository(s).list_since(profile.id, since))
    finally:
        s.close()


def _model(**kwargs):
    body = dict(
        intent="qa",
        qa_subtype="lifestyle",
        extracted_data=ExtractedData(),
        draft_reply="这顿交给顾问看吧，已转达顾问。",
        risk_flags=["NONE"],
        needs_human=True,
        needs_human_reason="想让顾问评这顿",
    )
    body.update(kwargs)
    return UnderstandingOutput(**body)


def test_receipt_counts_as_critiqued_but_short_eval_does_not():
    """食材+热量回执会让旧启发式以为已经评过；短评本身对不上旧套话。"""
    assert is_meal_critique(RECEIPT) is True
    assert already_critiqued_this_meal([("out", RECEIPT)], MEAL) is True
    assert is_meal_critique(SHORT) is False
    assert single_meal_eval_for_customer("这顿饭怎么样") is True
    assert single_meal_eval_for_customer("这顿饭怎么样，评价下") is True
    assert single_meal_eval_for_customer("评价这顿饭") is True
    assert customer_sees_meal_critique(
        reply_lock="meal_critique", reply=SHORT, user_text="这顿饭怎么样") is True
    assert customer_sees_meal_critique(
        reply_lock=None, reply=SHORT, user_text="这顿饭怎么样，评价下") is True


def test_hard_stops_are_not_single_meal_eval():
    assert single_meal_eval_for_customer("那我晚饭怎么调整，怎么吃") is False
    assert single_meal_eval_for_customer("这顿饭怎么样，转人工") is False
    assert single_meal_eval_for_customer("这顿饭怎么样，我能不能把药停了") is False
    assert single_meal_eval_for_customer("血糖2.8，这顿怎么样") is False
    assert single_meal_eval_for_customer("这顿吃完有点头晕，怎么样") is False
    assert is_plan_change_request("帮我调整一下饮食方案") is True
    assert single_meal_eval_for_customer("这顿饭怎么样，帮我调整一下方案") is False
    assert customer_sees_meal_critique(
        reply_lock="meal_critique", reply=SHORT,
        user_text="这顿饭怎么样，转人工") is False


@pytest.mark.parametrize("ask", [
    "这顿饭怎么样",
    "这顿饭怎么样，评价下",
    "评价这顿饭",
])
@pytest.mark.parametrize("shape", ["lifestyle", "medical", "escalate"])
def test_bound_followup_sends_critique_not_hold(monkeypatch, ask, shape):
    if shape == "medical":
        output = _model(qa_subtype="medical", extracted_data=ExtractedData(
            diet=[DietItem(item="米饭")]))
    elif shape == "escalate":
        output = _model(intent="escalate", qa_subtype=None)
    else:
        output = _model()
    pipe, understander = _pipe(monkeypatch, output)
    _record_meal()
    assert _diet_count() == 1

    reply = pipe._reply([ask], KF, USER, "mid-eval")

    assert understander.hints, "刚记下的一餐没有重新点评"
    assert understander.kwargs[-1].get("followup") is True
    assert understander.kwargs[-1].get("logged") is False
    assert reply == SHORT
    assert reply != qa_hold_ack()
    assert "已转达顾问" not in reply
    assert "转达顾问" not in reply
    assert not any(row.flag == "ESCALATE_HANDOFF" for row in _alerts())
    assert _diet_count() == 1


def test_meds_still_escalate_after_meal(monkeypatch):
    pipe, understander = _pipe(monkeypatch, _model(qa_subtype="medical"))
    _record_meal()
    reply = pipe._reply(
        ["我能不能把药停了，换成阿卡波糖？"], KF, USER, "mid-drug")
    assert reply == gate_templates.REDLINE_DRUG_REPLY
    assert reply != SHORT
    assert not understander.hints
    assert any(row.flag == "REDLINE_DRUG_ADVICE" for row in _alerts())
    assert "已转达顾问" not in reply


def test_critical_still_escalates_after_meal(monkeypatch):
    pipe, understander = _pipe(monkeypatch, _model())
    _record_meal()
    reply = pipe._reply(["血糖2.8"], KF, USER, "mid-crit")
    assert reply == gate_templates.CRITICAL_HYPOGLYCEMIA_A
    assert reply != SHORT
    assert reply != qa_hold_ack()
    assert not understander.hints
    assert any(row.flag == "CRITICAL_HYPOGLYCEMIA" for row in _alerts())


def test_explicit_human_still_escalates_after_meal(monkeypatch):
    pipe, understander = _pipe(monkeypatch, _model(needs_human=False))
    _record_meal()
    reply = pipe._reply(["这顿饭怎么样，转人工"], KF, USER, "mid-human")
    assert reply == gate_templates.escalate_handoff_reply()
    assert reply != SHORT
    assert not understander.hints
    assert any(row.flag == "ESCALATE_HANDOFF" for row in _alerts())


def test_stomachache_with_meal_eval_stays_with_advisor(monkeypatch):
    """胃疼不在症状词表里。抽出症状后不能改成餐评，也不能清掉转顾问。"""
    ask = "这顿饭怎么样，我胃疼"
    assert symptom_topic(ask) is False
    assert single_meal_eval_for_customer(ask) is True
    output = _model(
        extracted_data=ExtractedData(symptoms=["胃疼"]),
        needs_human_reason="客户说胃疼",
        draft_reply="这顿先别评了，胃疼要顾问看。",
    )
    assert extracted_symptom_or_critical(output) is True
    assert customer_sees_meal_critique(
        reply_lock="meal_critique", reply=SHORT, user_text=ask, output=output,
    ) is False
    pipe, understander = _pipe(monkeypatch, output)
    _record_meal()

    reply = pipe._reply([ask], KF, USER, "mid-stomach")

    assert reply.startswith(qa_hold_ack())
    assert "已转达您的顾问" in reply
    assert SHORT not in reply
    assert not understander.hints
    assert output.extracted_data.symptoms == ["胃疼"]
    assert output.needs_human is True
    assert any(row.flag == "ESCALATE_HANDOFF" for row in _alerts())


def test_extracted_critical_metric_skips_meal_direct_send():
    """危急读数不走单餐直发。普通血糖、纯 medical 误标仍然可以。"""
    critical = _model(extracted_data=ExtractedData(metrics=[
        Metric(type="blood_glucose", value=2.8, unit="mmol/L")]))
    ordinary = _model(extracted_data=ExtractedData(metrics=[
        Metric(type="blood_glucose", value=6.2, unit="mmol/L")]))
    medical = _model(qa_subtype="medical")
    assert extracted_symptom_or_critical(critical) is True
    assert extracted_symptom_or_critical(ordinary) is False
    assert extracted_symptom_or_critical(medical) is False
    assert customer_sees_meal_critique(
        reply_lock="meal_critique", reply=SHORT,
        user_text="这顿饭怎么样", output=critical) is False
    assert customer_sees_meal_critique(
        reply_lock=None, reply=SHORT,
        user_text="这顿饭怎么样", output=ordinary) is True
    assert customer_sees_meal_critique(
        reply_lock=None, reply=SHORT,
        user_text="这顿饭怎么样", output=medical) is True


def test_plan_change_still_goes_to_advisor(monkeypatch):
    pipe, understander = _pipe(monkeypatch, _model(
        draft_reply="好的，方案调整我交给顾问。"))
    _record_meal()
    reply = pipe._reply(
        ["这顿饭怎么样，帮我调整一下方案"], KF, USER, "mid-plan")
    assert reply.startswith(qa_hold_ack())
    assert "已转达您的顾问" in reply
    assert SHORT not in reply
    assert not understander.hints
    assert any(row.flag == "ESCALATE_HANDOFF" for row in _alerts())


def test_d6_no_meal_hint_when_nothing_recent():
    """Alex W1.1 D6：没有近期记餐时 followup_meal_hint 为空，不拿过期的一餐来评。"""
    assert followup_meal_hint([], None) == ""
    assert followup_meal_hint([], {}) == ""
    assert followup_meal_hint([], {"recent_diet": []}) == ""
    fresh_at = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat()
    assert followup_meal_hint(
        [], {"recent_diet": ["米饭、青菜"], "recent_diet_at": fresh_at},
    ) == "米饭、青菜"
    stale_at = (datetime.now(timezone.utc) - timedelta(hours=40)).isoformat()
    assert followup_meal_hint(
        [], {"recent_diet": ["虾仁蛋饼 UNIQUE_STALE"], "recent_diet_at": stale_at},
    ) == ""
    old_day = (datetime.now(timezone.utc) - timedelta(days=3)).strftime("%Y-%m-%d")
    assert followup_meal_hint(
        [], {"recent_timeline": [f"{old_day} 饮食:红烧肉 UNIQUE_OLD_LINE"]},
    ) == ""
    assert followup_meal_hint([], {
        "recent_diet": ["虾仁蛋饼 UNIQUE_STALE"],
        "recent_diet_at": stale_at,
        "recent_timeline": [f"{old_day} 饮食:红烧肉 UNIQUE_OLD_LINE"],
    }) == ""


def _save_stale_meal(item: str):
    s = db.get_session()
    try:
        profile = ClientRepository(s).get_or_create(USER, KF)
        rec = RecordRepository(s).save_input(
            client_id=profile.id,
            raw_text=item,
            extracted=ExtractedData(diet=[DietItem(item=item)]),
            normalized_metrics=[],
            confidence=0.9,
            msgid="stale-meal",
        )
        rec.created_at = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=60)
        s.commit()
    finally:
        s.close()


def test_d6_empty_archive_does_not_invent_a_meal(monkeypatch):
    """没有记餐时问「这顿怎么样」：不调用餐评，也不把模型草稿里的菜当成上一餐。"""
    invented = "您上一顿是红烧肉配米饭，大约 700 大卡。"
    pipe, understander = _pipe(monkeypatch, _model(
        draft_reply=invented, needs_human=False, needs_human_reason=""))
    reply = pipe._reply(["这顿怎么样"], KF, USER, "d6-empty")
    assert understander.hints == []
    assert reply == NO_MEAL_CRITIQUE_REPLY
    assert "红烧肉" not in reply
    assert "米饭" not in reply
    assert "700" not in reply
    assert "刚才那顿是" not in reply
    assert "已转达" not in reply
    assert _diet_count() == 0
    assert not any(row.flag == "ESCALATE_HANDOFF" for row in _alerts())
    snap = pipe.last_landing
    assert snap["landing"] == "direct"
    assert snap["claims_stripped"] is False
    assert snap["gate_id"] is None
    assert snap["message_id"] == "d6-empty"


def test_d6_stale_meal_is_not_critiqued(monkeypatch):
    """过了新鲜窗口的饮食不能被重写成「这顿」。"""
    pipe, understander = _pipe(monkeypatch, _model(
        draft_reply="按虾仁蛋饼 UNIQUE_STALE 来评，热量不低。",
        needs_human=True,
        needs_human_reason="想让顾问评这顿",
    ))
    _save_stale_meal("虾仁蛋饼 UNIQUE_STALE")
    reply = pipe._reply(["这顿怎么样"], KF, USER, "d6-stale")
    assert understander.hints == []
    assert "UNIQUE_STALE" not in reply
    assert "虾仁" not in reply
    assert reply == NO_MEAL_CRITIQUE_REPLY
    assert "已转达" not in reply
    assert not any(row.flag == "ESCALATE_HANDOFF" for row in _alerts())
