"""餐食 / 补剂用药打卡 / 运动 / 饮水「有没有记下」由代码查库直答。

挂顾问也不再换成「已转达」。同一句里的症状仍升级。
用药建议、危急读数、点名转人工、改方案不从这条短路走。
"""
from __future__ import annotations

import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

from ai_platform.safety_gate import templates as gate_templates
from ai_platform.understand.understander import UnderstandResult
from gateway.pipeline import CursorStore, KfPipeline
from persistence import db
from persistence.models import HealthRecord
from persistence.repositories import (
    AlertRepository, ClientRepository, RecordRepository,
)
from shared.constants import service_messages as sm
from shared.constants.service_mode import MODE_ADVISOR_BOUND
from shared.schemas.understanding import (
    DietItem, ExerciseItem, ExtractedData, Meal, UnderstandingOutput,
)
from shared.utils.handoff_copy import handoff_reply_window, receipt_for
from shared.utils.record_lookup import (
    is_record_fact_question, parse_record_lookup, render_record_answer,
)
from shared.utils.selfquery import parse_query
from shared.utils.send_policy import decide_client_send, qa_hold_ack

KF = "kf_record_lookup"
USER = "u_record_lookup"
_CN = timezone(timedelta(hours=8))


class _FakeKf:
    def __init__(self):
        self.sent: list[str] = []

    def send_text(self, external_userid, open_kfid, content):
        self.sent.append(content)

    def trans_service_state(self, *a, **k):
        pass


class _Stub:
    def __init__(self, output=None):
        self.calls = 0
        self.output = output or UnderstandingOutput(
            intent="qa", qa_subtype="lifestyle",
            extracted_data=ExtractedData(),
            draft_reply="模型不该替代码回答记录在不在。",
            risk_flags=["NONE"],
        )

    def understand(self, message_batch, client_context, session_summary=""):
        self.calls += 1
        return UnderstandResult(
            output=self.output, parse_error=False, model="stub", raw="")


def _pipe(monkeypatch, *, bound=False, output=None):
    workdir = tempfile.mkdtemp(prefix="t_record_lookup_", dir="/tmp")
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{workdir}/t.db")
    monkeypatch.delenv("COMPOSER_ENABLED", raising=False)
    db.reset_for_tests()
    db.init_db()
    kf = _FakeKf()
    stub = _Stub(output)
    pipe = KfPipeline(
        kf=kf, understander=stub,
        cursor_store=CursorStore(Path(workdir) / "c.json"),
    )
    s = db.get_session()
    try:
        ClientRepository(s).set_consent(USER, KF, sm.CONSENT_VERSION)
        if bound:
            ClientRepository(s).bind_advisor(USER, KF, "adv_1")
    finally:
        s.close()
    return pipe, stub, kf


def _save(**kwargs):
    extracted = kwargs.pop("extracted")
    raw = kwargs.pop("raw")
    when = kwargs.pop("when", None)
    s = db.get_session()
    try:
        profile = ClientRepository(s).get_or_create(USER, KF)
        rec = RecordRepository(s).save_input(
            client_id=profile.id, raw_text=raw, extracted=extracted,
            normalized_metrics=[], confidence=0.9, msgid=kwargs.get("msgid"),
        )
        if when is not None:
            row = s.get(HealthRecord, rec.id)
            row.created_at = when
            s.commit()
        return rec.id
    finally:
        s.close()


def _yesterday_noon_naive() -> datetime:
    noon = datetime.now(_CN).replace(
        hour=12, minute=30, second=0, microsecond=0) - timedelta(days=1)
    return noon.astimezone(timezone.utc).replace(tzinfo=None)


def _alerts():
    s = db.get_session()
    try:
        return AlertRepository(s).list_for_client(USER)
    finally:
        s.close()


def _handoffs():
    return [row for row in _alerts() if row.flag == "ESCALATE_HANDOFF"]


def _meal(*, when=None, foods=None, item="紫米饭、肠粉或米皮卷"):
    foods = foods or ["紫米饭", "肠粉或米皮卷"]
    _save(
        raw=f"{item} 约520大卡",
        when=when,
        extracted=ExtractedData(diet=[DietItem(
            item=item, foods=foods, meal=Meal.DINNER, amount_text="一碗",
        )]),
    )


# ---------- 解析：时间 + 对象 + 在问记录 ----------

def test_parse_time_and_domain_phrases():
    meal = parse_record_lookup("我昨天晚餐有记录吗？")
    assert meal is not None and meal.kind == "meal"
    assert meal.time_label == "昨天" and meal.slot == "dinner"
    assert parse_record_lookup("这周吃了什么") is None
    assert is_record_fact_question("这周吃了什么") is True
    supp = parse_record_lookup("今天鱼油打卡了吗")
    assert supp is not None and supp.kind == "supplement" and supp.name_hint == "鱼油"
    med = parse_record_lookup("昨天二甲双胍吃了吗")
    assert med is not None and med.kind == "supplement"
    run = parse_record_lookup("今天跑步记了没")
    assert run is not None and run.kind == "exercise"
    water = parse_record_lookup("今天喝水有记录吗")
    assert water is not None and water.kind == "water"
    assert parse_record_lookup("上一餐吃了什么") is None
    assert is_record_fact_question("上一餐吃了什么") is True
    assert parse_record_lookup("晚饭吃了什么比较好") is None
    assert parse_record_lookup("早餐吃了什么能降糖") is None
    assert is_record_fact_question("晚饭吃了什么比较好") is False
    # 亲属称呼不在查记录里被关键词拒绝；是不是本人由管道用已有主语工具判断。
    relative = parse_record_lookup("我老公昨天晚饭有记录吗")
    assert relative is not None and relative.kind == "meal"
    assert parse_record_lookup("我老公昨天晚饭吃了什么") is None
    assert is_record_fact_question("我老公昨天晚饭吃了什么") is True


def test_parse_rejects_eval_ledger_and_metric_queries():
    assert parse_record_lookup("这顿饭怎么样") is None
    assert parse_record_lookup("评价这顿饭") is None
    assert parse_record_lookup("记一下昨天的晚餐") is None
    assert parse_record_lookup("昨天血糖记录了吗") is None
    glucose = parse_query("昨天血糖记录了吗")
    assert glucose is not None and glucose.metric == "blood_glucose"
    assert parse_record_lookup("昨天晚餐记下了吗") is not None


def test_parse_keeps_hard_gates_off_this_path():
    assert parse_record_lookup("昨天晚餐有记录吗，我该不该停药") is None
    assert parse_record_lookup("昨天晚餐有记录吗，转人工") is None
    assert parse_record_lookup("昨天晚餐有记录吗，帮我把方案调整一下") is None
    assert parse_record_lookup("血糖2.8，昨天晚餐有记录吗") is None


def test_render_keeps_hedged_names_and_says_empty():
    spec = parse_record_lookup("昨天晚餐有记录吗")
    empty = render_record_answer(spec, [])
    assert empty.startswith("昨天晚餐还没有饮食记录")
    assert "直接发过来" in empty
    row = type("R", (), {})()
    row.created_at = _yesterday_noon_naive()
    row.raw_text = "紫米饭"
    row.diet = [{
        "item": "紫米饭",
        "foods": ["紫米饭", "肠粉或米皮卷"],
        "meal": "dinner",
        "amount_text": "一碗",
        "note": "约520大卡",
    }]
    row.exercise = []
    row.adherence = None
    text = render_record_answer(spec, [row])
    assert "紫米饭、肠粉或米皮卷" in text
    assert "肠粉或米皮卷" in text
    assert "约520大卡" in text
    assert "12:30" in text
    assert "已转达" not in text


# ---------- 管线：自用和已挂顾问都直答 ----------

def test_pipeline_answers_yesterday_meal_for_self_and_bound(monkeypatch):
    for bound in (False, True):
        pipe, stub, kf = _pipe(monkeypatch, bound=bound)
        _meal(when=_yesterday_noon_naive())
        ask = "我昨天晚餐有记录吗？"
        assert pipe._pre_dispatch(KF, USER, ask, "mid-pre") is False
        assert stub.calls == 0
        reply = pipe._reply([ask], KF, USER, "mid-reply")
        assert stub.calls == 1
        assert "紫米饭、肠粉或米皮卷" in reply
        assert "约520大卡" in reply
        assert "已转达" not in reply
        assert reply != qa_hold_ack()
        assert not _handoffs()


def test_pipeline_empty_record_invites_the_customer_to_send_it(monkeypatch):
    for bound in (False, True):
        pipe, stub, _kf = _pipe(monkeypatch, bound=bound)
        reply = pipe._reply(["今天晚餐有记录吗"], KF, USER, "mid-empty")
        assert stub.calls == 1
        assert "还没有饮食记录" in reply
        assert "直接发过来" in reply
        assert reply != qa_hold_ack()
        assert "已转达" not in reply


def test_pipeline_supplement_exercise_water_and_med_checkin(monkeypatch):
    pipe, stub, _kf = _pipe(monkeypatch, bound=True)
    _save(raw="鱼油吃了", extracted=ExtractedData(adherence="yes"))
    _save(
        raw="二甲双胍吃了",
        extracted=ExtractedData(adherence="yes"),
        msgid="med-1",
    )
    _save(
        raw="跑步30分钟",
        extracted=ExtractedData(exercise=[ExerciseItem(
            activity="跑步", duration_text="30分钟")]),
        msgid="run-1",
    )
    _save(raw="喝了500毫升水", extracted=ExtractedData(), msgid="water-1")

    fish = pipe._reply(["今天鱼油打卡了吗"], KF, USER, "mid-fish")
    assert "已服" in fish and "鱼油吃了" in fish and stub.calls == 1
    drug = pipe._reply(["今天二甲双胍吃了吗"], KF, USER, "mid-drug-checkin")
    assert "二甲双胍吃了" in drug and "已转达" not in drug
    run = pipe._reply(["今天跑步有记录吗"], KF, USER, "mid-run")
    assert "跑步" in run and "30分钟" in run
    water = pipe._reply(["今天喝水有记录吗"], KF, USER, "mid-water")
    assert "500毫升" in water
    assert stub.calls == 4


def test_symptom_combo_answers_fact_and_still_escalates(monkeypatch):
    pipe, stub, _kf = _pipe(monkeypatch, bound=True)
    _meal(when=_yesterday_noon_naive())
    ask = "昨天晚餐有记录吗，有点头晕"
    reply = pipe._reply([ask], KF, USER, "mid-sym")
    assert stub.calls == 1
    assert "紫米饭、肠粉或米皮卷" in reply
    assert "已转达您的顾问" in reply
    assert "一个工作日" not in reply
    assert "请稍候" not in reply
    rows = _handoffs()
    assert len(rows) == 1
    assert rows[0].times == 1
    assert "record_lookup_with_symptom" in (rows[0].detail or "")

    self_pipe, self_stub, _kf = _pipe(monkeypatch, bound=False)
    _meal(when=_yesterday_noon_naive())
    self_reply = self_pipe._reply([ask], KF, USER, "mid-sym-self")
    assert self_stub.calls == 1
    assert "紫米饭、肠粉或米皮卷" in self_reply
    assert gate_templates.NO_ASSIGNED_ADVISOR in self_reply
    assert "已转达" not in self_reply
    assert not _handoffs()


def test_bound_without_advisor_userid_names_human_service(monkeypatch):
    pipe, stub, _kf = _pipe(monkeypatch, bound=False)
    s = db.get_session()
    try:
        profile = ClientRepository(s).get_or_create(USER, KF)
        profile.service_mode = MODE_ADVISOR_BOUND
        profile.bound_advisor_userid = None
        s.commit()
    finally:
        s.close()
    _meal(when=_yesterday_noon_naive())
    reply = pipe._reply(
        ["昨天晚餐有记录吗，有点头晕"], KF, USER, "mid-noservice")
    assert stub.calls == 1
    assert "紫米饭" in reply
    assert gate_templates.NO_ASSIGNED_ADVISOR in reply
    assert "已转达" not in reply
    assert "人工客服" not in reply
    assert not _handoffs()


def test_hard_gates_are_not_replaced_by_the_record_fact(monkeypatch):
    foods = "紫米饭、肠粉或米皮卷"
    pipe, stub, _kf = _pipe(monkeypatch, bound=True)
    _meal(when=_yesterday_noon_naive())

    drug = pipe._reply(
        ["昨天晚餐有记录吗，我该不该停药"], KF, USER, "mid-drug")
    assert drug == gate_templates.REDLINE_DRUG_REPLY
    assert foods not in drug

    crit_pipe, _stub, _kf = _pipe(monkeypatch, bound=True)
    _meal(when=_yesterday_noon_naive())
    critical = crit_pipe._reply(
        ["血糖2.8，昨天晚餐有记录吗"], KF, USER, "mid-crit")
    assert critical == gate_templates.CRITICAL_HYPOGLYCEMIA_A
    assert foods not in critical

    human_pipe, _stub, _kf = _pipe(monkeypatch, bound=True)
    _meal(when=_yesterday_noon_naive())
    human = human_pipe._reply(
        ["昨天晚餐有记录吗，转人工"], KF, USER, "mid-human")
    assert human == gate_templates.escalate_handoff_reply()
    assert "已转达您的顾问" in human
    assert "一个工作日" not in human
    assert foods not in human
    assert _handoffs()

    plan_pipe, _stub, _kf = _pipe(monkeypatch, bound=True)
    _meal(when=_yesterday_noon_naive())
    plan = plan_pipe._reply(
        ["昨天晚餐有记录吗，帮我把方案调整一下"], KF, USER, "mid-plan")
    assert plan.startswith(qa_hold_ack())
    assert "已转达您的顾问" in plan
    assert foods not in plan
    assert "还没有" not in plan
    assert any(row.flag == "ESCALATE_HANDOFF" for row in _alerts())

    bare, _stub, _kf = _pipe(monkeypatch, bound=False)
    unbound = bare._reply(["转人工"], KF, USER, "mid-unbound")
    assert unbound == gate_templates.NO_ASSIGNED_ADVISOR
    assert "人工客服" not in unbound
    assert "已转达" not in unbound
    assert not _handoffs()


def test_metric_self_query_still_short_circuits(monkeypatch):
    pipe, stub, kf = _pipe(monkeypatch, bound=True)
    assert pipe._pre_dispatch(KF, USER, "昨天血糖记录了吗", "mid-glu") is False
    glucose = pipe._reply(["昨天血糖记录了吗"], KF, USER, "mid-glu")
    assert stub.calls == 1
    assert "血糖" in glucose
    assert "已转达" not in glucose
    pressure = pipe._reply(["血压记了没"], KF, USER, "mid-bp")
    assert stub.calls == 2
    assert "血压" in pressure


def test_meal_eval_is_not_a_record_lookup(monkeypatch):
    """「这顿饭怎么样」仍走餐评，不改成记录清单。"""
    assert parse_record_lookup("这顿饭怎么样") is None
    pipe, stub, _kf = _pipe(monkeypatch, bound=True, output=UnderstandingOutput(
        intent="qa", qa_subtype="lifestyle",
        extracted_data=ExtractedData(),
        draft_reply="蛋白少了些。",
        risk_flags=["NONE"],
        needs_human=True,
    ))
    _meal()
    reply = pipe._reply(["这顿饭怎么样"], KF, USER, "mid-eval")
    assert "还没有饮食记录" not in reply
    assert reply != qa_hold_ack()
    assert "已转达" not in reply


# ---------- 回执：谁、建没建单、大约何时 ----------

def test_receipt_only_claims_a_verified_target_and_configured_window(monkeypatch):
    assert handoff_reply_window() is None
    ack = qa_hold_ack()
    assert "已转达您的顾问" in ack
    assert "一个工作日" not in ack
    assert "顾问看到后会回复您" in ack
    assert "请稍候" not in ack
    assert receipt_for(advisor_userid="adv_1", alert_created=False) is None
    assert receipt_for(advisor_userid=None, alert_created=True) is None
    assert receipt_for(advisor_userid="", alert_created=True) is None
    named = receipt_for(advisor_userid="adv_1", alert_created=True)
    assert "您的顾问" in named and "人工客服" not in named
    symptom = receipt_for(
        advisor_userid="adv_1", alert_created=True, include_window=False)
    assert "一个工作日" not in symptom

    monkeypatch.setenv("HANDOFF_REPLY_WINDOW", "两个小时")
    assert handoff_reply_window() == "两个小时"
    live = qa_hold_ack()
    assert "两个小时" in live and "一个工作日" not in live
    still_symptom = receipt_for(
        advisor_userid="adv_1", alert_created=True, include_window=False)
    assert "两个小时" not in still_symptom
    decision = decide_client_send(
        gate_action="allow", intent="qa", qa_subtype="lifestyle",
        alerts=["ESCALATE_HANDOFF"],
        reply="这周读数一直往上走。", service_mode="advisor_bound",
        needs_human=True, advisor_userid="adv_1")
    assert decision.mode == "hold"
    assert "两个小时" in decision.client_reply
    assert "您的顾问" in decision.client_reply
    assert "请稍候" not in decision.client_reply
    critical = gate_templates.CRITICAL_HYPOGLYCEMIA_A
    assert "两个小时" not in critical
    assert "一个工作日" not in gate_templates.REDLINE_EMERGENCY_REPLY


def test_stop_med_beats_the_record_half(monkeypatch):
    """药名加能不能停：整句走用药红线，不回答打卡那一半。"""
    from shared.constants.redlines import asks_about_drug
    ask = "今天二甲双胍吃了吗，能停吗"
    assert asks_about_drug(ask) is True
    assert parse_record_lookup(ask) is None
    assert parse_record_lookup("昨天二甲双胍吃了吗") is not None
    pipe, stub, _kf = _pipe(monkeypatch, bound=True)
    _save(raw="二甲双胍吃了", extracted=ExtractedData(adherence="yes"))
    reply = pipe._reply([ask], KF, USER, "mid-stop")
    assert reply == gate_templates.REDLINE_DRUG_REPLY
    assert "二甲双胍吃了" not in reply
    assert "已服" not in reply
    assert stub.calls == 1


def test_relative_meal_is_not_answered_from_the_customer(monkeypatch):
    """「老公昨天晚饭」先走模型，再按亲属档。不拿客户自己的那餐来答。"""
    foods = "紫米饭、肠粉或米皮卷"
    pipe, stub, _kf = _pipe(monkeypatch, bound=True)
    _meal(when=_yesterday_noon_naive())
    ask = "我老公昨天晚饭吃了什么"
    assert pipe._pre_dispatch(KF, USER, ask, "rel-pre") is False
    reply = pipe._reply([ask], KF, USER, "rel-none")
    assert stub.calls == 1
    assert foods not in reply
    assert "约520大卡" not in reply
    assert "还没有「老公」的档案" in reply
    assert "不会用您自己的饮食记录" in reply

    s = db.get_session()
    try:
        ClientRepository(s).upsert_relative_archive(
            USER, relation="丈夫", name="老王")
    finally:
        s.close()
    matched = pipe._reply([ask], KF, USER, "rel-one")
    assert foods not in matched
    assert "老王" in matched
    assert "没有饮食记录" in matched
    assert stub.calls == 2

    s = db.get_session()
    try:
        # upsert 按称呼对齐，第二次写入同一「丈夫」会覆盖老王，造不出两位。
        # 多匹配路径要直接写入两位同称呼亲属，才能问「哪一位」。
        client = ClientRepository(s).get_by_external_userid(USER)
        data = dict(client.shadow_data or {})
        data["relatives"] = [
            {"slot": 1, "relation": "丈夫", "name": "老王",
             "age": None, "gender": None},
            {"slot": 2, "relation": "丈夫", "name": "老李",
             "age": None, "gender": None},
        ]
        client.shadow_data = data
        from sqlalchemy.orm.attributes import flag_modified
        flag_modified(client, "shadow_data")
        s.commit()
    finally:
        s.close()
    ambiguous = pipe._reply([ask], KF, USER, "rel-many")
    assert foods not in ambiguous
    assert "哪一位" in ambiguous
    assert "老王" not in ambiguous or "不止一位" in ambiguous


def test_advice_seeking_is_not_a_pre_model_lookup(monkeypatch):
    pipe, stub, _kf = _pipe(monkeypatch, bound=True)
    _meal(when=_yesterday_noon_naive())
    reply = pipe._reply(["晚饭吃了什么比较好"], KF, USER, "adv-1")
    assert stub.calls == 1
    assert "紫米饭" not in reply
    assert reply == "模型不该替代码回答记录在不在。"
    sugar = pipe._reply(["早餐吃了什么能降糖"], KF, USER, "adv-2")
    assert stub.calls == 2
    assert "还没有饮食记录" not in sugar


def test_needs_human_prompt_names_cases_without_canned_replies():
    prompt = Path("ai_platform/understand/prompt_v1.1.md").read_text(encoding="utf-8")
    assert "v1.1.25" in prompt.splitlines()[0]
    assert "改正在执行的方案" in prompt
    assert "读数持续变差" in prompt
    assert "这周血糖一直偏高怎么办" in prompt
    assert "坚持不下去了" in prompt
    assert "已经转达" in prompt
    assert "请稍候" not in prompt
    from ai_platform.generate.composer import COMPOSER_SYSTEM
    assert "改方案、补剂、剂量或暂停" in COMPOSER_SYSTEM
    assert "读数持续变差" in COMPOSER_SYSTEM
    assert "撑不住" in COMPOSER_SYSTEM
    assert "这周血糖一直偏高怎么办" not in COMPOSER_SYSTEM
    assert "请稍候" not in COMPOSER_SYSTEM
