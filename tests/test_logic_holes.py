"""逻辑审查高优先级与中高优先级回归（R1–R18）。

A1–A4 仍由 test_meal_followup_context / test_health_context / test_clarify_followup 覆盖。
本文件补 A5–A22 中与本次修复对应的用例。
"""
from __future__ import annotations

import asyncio
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

from ai_platform.generate.generator import ReplyGenerator
from ai_platform.safety_gate.gate import ClientContext, GateAction, SafetyGate
from ai_platform.understand.understander import UnderstandResult, Understander
from gateway.debounce.debouncer import Debouncer
from gateway.pipeline import CursorStore, KfPipeline, _find_today_duplicate, _pick_metric_targets
from persistence import db
from persistence.repositories import (
    ClientRepository, MessageLogRepository, RecordRepository,
)
from shared.config.settings import RecordTypeConfig
from shared.constants import service_messages as sm
from shared.constants.redlines import input_redline_kind, is_adherence_reminder
from shared.schemas.understanding import (
    DietItem, ExtractedData, Intent, Metric, QaSubtype, UnderstandingOutput,
)
from shared.utils.clarify_followup import (
    followup_meal_hint, is_fact_correction, meal_slot_correction,
)
from shared.utils.correction import detect_correction
from shared.utils.health_context import build_health_context
from shared.utils.meal_critique import rule_fallback_critique
from shared.utils.selfquery import parse_query
from shared.utils.send_policy import decide_client_send

UTC = timezone.utc
KF = "kf_logic"
USER = "u_logic"


def _gate():
    return SafetyGate(RecordTypeConfig())


def _out(**kwargs):
    body = {
        "intent": kwargs.get("intent", "qa"),
        "qa_subtype": kwargs.get("qa_subtype", "lifestyle"),
        "extracted_data": {
            "metrics": kwargs.get("metrics") or [],
            "diet": [],
            "symptoms": kwargs.get("symptoms") or [],
        },
        "risk_flags": kwargs.get("risk_flags") or ["NONE"],
        "clarification_needed": False,
        "draft_reply": kwargs.get("draft", "收到"),
    }
    if kwargs.get("reply_lock"):
        body["reply_lock"] = kwargs["reply_lock"]
    if body["intent"] != "qa":
        body["qa_subtype"] = None
    return UnderstandingOutput.model_validate(body)


# ---------- A15 / R8 ----------

def test_self_query_does_not_hijack_numeric_checkin():
    assert parse_query("看血糖7.8") is None
    assert parse_query("记录血糖6.5") is None
    assert parse_query("血压130/85看看") is None
    assert parse_query("帮我记录体重70公斤") is None
    # 时段数字不是读数
    assert parse_query("近30天体重变化情况") is not None
    assert parse_query("近7天血糖记录").metric == "blood_glucose"
    assert parse_query("看看我的血压记录").metric == "blood_pressure"
    assert parse_query("看近7天血糖").metric == "blood_glucose"
    # 含糊的「看 / 记录」
    assert parse_query("看见血糖升高了") is None
    assert parse_query("帮我记录血糖") is None


# ---------- A16 / R9 ----------

def test_metric_guard_ignores_time_units():
    from shared.schemas.understanding import ExtractedData as ED

    poisoned = UnderstandingOutput(
        intent="input",
        extracted_data=ED(metrics=[
            Metric(type="blood_glucose", value=6.8, unit="mmol/L"),
        ]),
        draft_reply="已记下血糖 6.8",
    )
    r = Understander._guard_metrics_against_utterance(
        ["血糖控制了3个月，体重也降了2年"],
        UnderstandResult(output=poisoned, parse_error=False, model="stub"),
    )
    # 没有真正的读数，就不能把「3个月 / 2年」收成指标
    assert [m.type for m in r.output.extracted_data.metrics] == ["blood_glucose"]
    # 模型原来的 6.8 还在，但不是从「3」纠出来的
    assert r.output.extracted_data.metrics[0].value == 6.8

    r2 = Understander._guard_metrics_against_utterance(
        ["血糖控制了3个月"],
        UnderstandResult(
            output=UnderstandingOutput(
                intent="chat",
                extracted_data=ED(),
                draft_reply="好的",
            ),
            parse_error=False, model="stub"),
    )
    assert r2.output.extracted_data.metrics == []

    ok = Understander._guard_metrics_against_utterance(
        ["我今天体重是70公斤"],
        UnderstandResult(output=poisoned, parse_error=False, model="stub"),
    )
    assert ok.output.extracted_data.metrics[0].type == "weight"
    assert ok.output.extracted_data.metrics[0].value == 70


# ---------- A7 / A9 / R10 / R11 ----------

def test_forgot_medicine_is_not_drug_advice():
    assert is_adherence_reminder("今天忘了吃药")
    assert input_redline_kind("今天忘了吃药") is None
    assert input_redline_kind("这个药怎么吃") == "drug"
    assert input_redline_kind("二甲双胍一次吃几片") == "drug"
    assert input_redline_kind("降压药能换吗") == "drug"
    assert input_redline_kind("能不能把药停了") == "drug"


def test_incomplete_profile_still_hits_output_drug_redline():
    thin = ClientContext(client_id="t", meds=[], profile_completeness=0.2)
    out = _out(draft="建议你把二甲双胍停了再观察")
    r = _gate().run("早餐怎么吃", out, thin)
    assert r.action == GateAction.REPLACE_REPLY
    assert "REDLINE_DRUG_ADVICE" in r.alerts
    assert "PROFILE_INCOMPLETE" not in r.alerts
    assert "二甲双胍" not in r.reply


def test_diagnosis_still_blocked():
    full = ClientContext(client_id="t", meds=[], profile_completeness=1)
    r = _gate().run("我是不是得了糖尿病？", _out(qa_subtype="medical"), full)
    assert "REDLINE_DIAGNOSIS" in r.alerts


# ---------- A11 / R12 ----------

def test_drug_in_dialog_escalates_without_profile_meds():
    full = ClientContext(client_id="t", meds=[], profile_completeness=1)
    out = _out(draft="铬可以补一点")
    r = _gate().run(
        "能补铬吗", out, full, dialog_text="我在吃二甲双胍")
    assert r.action == GateAction.TRANSFER_HUMAN
    assert "DRUG_CONFLICT_TRANSFER" in r.alerts


# ---------- A12 / R14 ----------

def test_escalate_and_symptom_still_alert():
    full = ClientContext(client_id="t", meds=[], profile_completeness=1)
    r = _gate().run(
        "我有点不舒服",
        _out(intent="escalate", draft="", risk_flags=["NONE"]),
        full,
    )
    assert r.action == GateAction.ALERT
    assert r.alerts
    assert (r.reply or "").strip()

    r2 = _gate().run(
        "我胸口闷得慌",
        _out(intent="input", symptoms=["胸口闷"], draft="先记下"),
        full,
    )
    assert r2.action == GateAction.ALERT
    assert "REDLINE_EMERGENCY" in r2.alerts
    assert "先记下" not in r2.reply


# ---------- A13 / R18 ----------

def test_meal_critique_keeps_seven_sections_and_is_not_mangled():
    text = rule_fallback_critique("白米饭、凉拌猪耳、炒菜花", logged=False)
    for part in ("看清楚了", "整体评价", "热量", "蛋白质", "几个实在的点", "想改进", "？"):
        assert part in text
    long = text if len(text) > 280 else text + ("。" * 80)
    d = decide_client_send(
        gate_action="allow", intent="qa", qa_subtype="lifestyle",
        alerts=[], reply=long, preserve_full=True,
        service_mode="advisor_bound",
    )
    assert d.client_reply == long.strip()
    assert "若需要更细" not in d.client_reply

    class _Hit:
        title = "无关知识"
        content = "不要整段换掉餐评"
        category = "faq"

    g = ReplyGenerator()
    locked = UnderstandingOutput(
        intent=Intent.QA, qa_subtype=QaSubtype.LIFESTYLE,
        draft_reply=text, reply_lock="meal_critique",
    )
    from ai_platform.safety_gate.gate import GateResult
    kept = g.generate(
        user_text="总结营养素",
        gate_result=GateResult(action=GateAction.ALLOW, reply=text),
        understanding_output=locked,
        knowledge_search=lambda q: [(_Hit(), 0.9)],
    )
    assert kept == text
    assert "无关知识" not in kept

    thin = ClientContext(client_id="t", meds=[], profile_completeness=0.2)
    r = _gate().run("总结营养素", locked, thin)
    assert r.action == GateAction.ALLOW
    assert "PROFILE_INCOMPLETE" not in r.alerts
    assert "看清楚了" in r.reply


# ---------- A18 / R2 ----------

def test_newer_text_meal_beats_older_session_image():
    old = datetime.now(UTC) - timedelta(hours=3)
    new = datetime.now(UTC) - timedelta(minutes=5)
    history = [SimpleNamespace(
        direction="in",
        content="[图片] 虾仁蛋饼配红薯",
        created_at=old,
    )]
    hint = followup_meal_hint(history, {
        "recent_diet": ["白米饭、炒菜花"],
        "recent_diet_at": new.isoformat(),
    })
    assert hint.startswith("白米饭")
    assert "虾仁" not in hint


def test_newer_text_meal_beats_old_critique():
    old = datetime.now(UTC) - timedelta(hours=5)
    new = datetime.now(UTC) - timedelta(minutes=10)
    critique = "这顿我看清楚了：虾仁蛋饼。\n\n整体评价：可以。\n\n热量估算：约 400"
    history = [SimpleNamespace(direction="out", content=critique, created_at=old)]
    hint = followup_meal_hint(history, {
        "recent_diet": ["白米饭、炒菜花"],
        "recent_diet_at": new.isoformat(),
    })
    assert hint.startswith("白米饭")
    assert "虾仁" not in hint


def test_stale_recent_diet_is_not_a_followup_target():
    old = datetime.now(UTC) - timedelta(days=10)
    hint = followup_meal_hint([], {
        "recent_diet": ["虾仁蛋饼+红薯"],
        "recent_diet_at": old.isoformat(),
    })
    assert "虾仁" not in hint


# ---------- A1 companion / R1 ----------

def test_recent_timeline_keeps_newest():
    def rec(days_ago, item):
        return SimpleNamespace(
            created_at=datetime.now(UTC) - timedelta(days=days_ago),
            metrics=[], diet=[{"item": item}], adherence=None,
            exercise=[], raw_text=item,
        )
    records = [rec(i, f"餐{i:02d}") for i in range(30)]
    h = build_health_context(SimpleNamespace(), records)
    assert len(h["recent_timeline"]) == 18
    assert h["recent_timeline"][0].endswith("餐00")
    assert "餐29" not in " ".join(h["recent_timeline"])
    assert h["recent_diet"][0] == "餐00"


# ---------- A19 / R3 ----------

def test_revoked_diet_and_exercise_dropped_from_context():
    now = datetime.now(UTC)
    records = [
        SimpleNamespace(
            created_at=now - timedelta(days=1),
            metrics=[], diet=[{"item": "燕麦"}], adherence=None,
            exercise=[{"activity": "走路"}], raw_text="燕麦",
        ),
        SimpleNamespace(
            created_at=now,
            metrics=[], diet=[{"item": "已撤销的火锅"}], adherence=None,
            exercise=[{"activity": "跑步"}], raw_text="[已撤销] 火锅",
        ),
    ]
    h = build_health_context(SimpleNamespace(), records)
    assert h["recent_diet"] == ["燕麦"]
    assert all("火锅" not in line and "跑步" not in line for line in h["recent_timeline"])


# ---------- A5 / R4 ----------

def test_today_duplicate_matches_newest():
    class _Repo:
        def list_since(self, client_id, since):
            return [
                SimpleNamespace(raw_text="早", metrics=[{"type": "weight", "value": 70, "context": None}]),
                SimpleNamespace(raw_text="晚", metrics=[{"type": "weight", "value": 72, "context": None}]),
                SimpleNamespace(raw_text="[已撤销] 中", metrics=[{"type": "weight", "value": 99, "context": None}]),
            ]
    new_m = SimpleNamespace(type="weight", value=71, context=None)
    rec, old, _nm = _find_today_duplicate(_Repo(), 1, [new_m])
    assert old["value"] == 72
    assert "撤销" not in rec.raw_text


# ---------- A20–A22 / R15 R16 R17 ----------

def test_nutrition_powder_is_a_correction_not_a_nutrient_question():
    assert is_fact_correction("营养粉不是奶粉")
    assert is_fact_correction("那盘其实是鸡胸")
    # 「的是」过宽，会把「没认出的是牛奶」整句判成更正，已从提示里拿掉。
    assert not is_fact_correction("表面橙色的是肉松")
    assert not is_fact_correction("最靠下是一大碗粥，这个你没说。然后那个你没认出的是牛奶")
    assert not is_fact_correction("我今天好累")
    assert not is_fact_correction("有点困")
    assert not is_fact_correction("血糖 6.5")
    assert not is_fact_correction("空腹血糖6.2")
    assert not is_fact_correction("总结营养素")
    assert not is_fact_correction("总结下这顿饭有哪些营养素")
    assert meal_slot_correction("我的晚餐") == "dinner"
    assert meal_slot_correction("不是早餐是晚餐") == "dinner"
    assert not is_fact_correction("我的晚餐")


def test_bp_correction_maps_to_sys_dia():
    spec = detect_correction("血压记错了，其实是128/82")
    assert spec.metric_hint == "blood_pressure"
    assert spec.value == 128 and spec.value_dia == 82
    sys_m = {"type": "blood_pressure_sys", "value": 140, "unit": "mmHg"}
    dia_m = {"type": "blood_pressure_dia", "value": 90, "unit": "mmHg"}
    primary, dia = _pick_metric_targets([sys_m, dia_m], spec.metric_hint)
    assert primary is sys_m and dia is dia_m
    # 不能把 hint 当成一条不存在的 blood_pressure 记录
    assert primary["type"] == "blood_pressure_sys"


# ---------- 管道：早退不吞用药、分量不双计、更正短回执 ----------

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
        self.hints = []

    def understand(self, message_batch, client_context, session_summary=""):
        self.calls += 1
        return UnderstandResult(
            output=self.output, parse_error=False, model="stub", raw="")

    def critique_photo(self, image_desc, **kwargs):
        self.hints.append(image_desc)
        return "这顿我看清楚了：" + image_desc


def _pipe(monkeypatch, output):
    workdir = tempfile.mkdtemp(prefix="t_logic_", dir="/tmp")
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{workdir}/t.db")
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
    finally:
        s.close()
    return pipe, stub


class _Script:
    """测试用对话层：force=True 时管道走 LLM-first，不碰理解层。"""

    def __init__(self, fn):
        from ai_platform.converse.turn import TurnResult
        self._TurnResult = TurnResult
        self.fn = fn
        self.calls = 0
        self.force = True
        self.available = True

    def complete(self, ctx):
        self.calls += 1
        result = self.fn(ctx)
        if isinstance(result, self._TurnResult):
            return result
        reply, actions = result
        return self._TurnResult(reply=reply, actions=actions, model="stub")


def _say(pipe, text, msgid):
    msg = {"msgtype": "text", "origin": 3, "external_userid": USER,
           "msgid": msgid, "text": {"content": text}}
    asyncio.run(pipe._process_msg(KF, msg))
    asyncio.run(pipe.debouncer.flush(Debouncer.make_key(KF, USER)))


def test_early_exit_does_not_swallow_drug_ask(monkeypatch):
    chat = UnderstandingOutput(intent="chat", extracted_data=ExtractedData(),
                               draft_reply="成长曲线在这里")
    pipe, stub = _pipe(monkeypatch, chat)
    _say(pipe, "看看我的成长曲线，能不能把药停了", "m-drug")
    # 用药在模型之前被拦住，理解层不应被叫来出建议。
    assert stub.calls == 0
    # 自用客户：拦住用药，但不说「专属营养师会亲自回复」。
    assert any(m == sm.DRUG_HANDOFF_SELF for m in pipe.kf.sent)
    assert any("主治医生" in m for m in pipe.kf.sent)
    assert not any("专属营养师会亲自回复" in m for m in pipe.kf.sent)
    assert not any("成长曲线" in m and "http" in m for m in pipe.kf.sent)


def test_meal_followup_does_not_override_metrics_or_diagnosis(monkeypatch):
    out = UnderstandingOutput(
        intent="input",
        extracted_data=ExtractedData(metrics=[
            Metric(type="blood_glucose", value=7.8, unit="mmol/L"),
        ]),
        draft_reply="已记下血糖 7.8。",
    )
    pipe, stub = _pipe(monkeypatch, out)
    s = db.get_session()
    try:
        profile = ClientRepository(s).get_or_create(USER, KF)
        RecordRepository(s).save_input(
            client_id=profile.id, raw_text="白米饭",
            extracted=ExtractedData(diet=[DietItem(item="白米饭")]),
            normalized_metrics=[], confidence=0.9, msgid="meal",
        )
    finally:
        s.close()
    _say(pipe, "这顿怎么样，血糖7.8", "m-metric")
    assert stub.hints == []
    assert not any("看清楚了" in m for m in pipe.kf.sent)


def test_portion_note_does_not_open_second_diet_record(monkeypatch):
    chat = UnderstandingOutput(intent="chat", extracted_data=ExtractedData(),
                               draft_reply="好")
    pipe, _stub = _pipe(monkeypatch, chat)
    s = db.get_session()
    try:
        profile = ClientRepository(s).get_or_create(USER, KF)
        RecordRepository(s).save_input(
            client_id=profile.id, raw_text="白米饭和青菜",
            extracted=ExtractedData(diet=[DietItem(item="白米饭和青菜")]),
            normalized_metrics=[], confidence=0.9, msgid="meal",
        )
        MessageLogRepository(s).log(
            KF, USER, "out", "已记下这餐。白米饭和青菜。")
        pid = profile.id
    finally:
        s.close()
    from ai_platform.converse.turn import TurnResult

    def _portion(ctx):
        return TurnResult(
            reply="分量记在这餐上了，不另开一条。",
            actions=[{"op": "update_meal_record", "amount_text": ctx["user_text"]}],
            model="stub",
        )

    pipe.conversationalist = _Script(_portion)
    _say(pipe, "一家三口的量", "m-portion")
    _say(pipe, "加了蛋白粉", "m-supp")
    s = db.get_session()
    try:
        rows = RecordRepository(s).list_for_client(pid)
        diets = [r for r in rows if r.diet]
        assert len(diets) == 1
        assert diets[0].diet[0].get("amount_text") in ("一家三口的量", "加了蛋白粉")
    finally:
        s.close()


def test_fact_correction_short_ack_and_meal_slot(monkeypatch):
    chat = UnderstandingOutput(intent="chat", extracted_data=ExtractedData(),
                               draft_reply="模型不该再点评")
    pipe, stub = _pipe(monkeypatch, chat)
    s = db.get_session()
    try:
        profile = ClientRepository(s).get_or_create(USER, KF)
        RecordRepository(s).save_input(
            client_id=profile.id, raw_text="菠萝炒饭",
            extracted=ExtractedData(diet=[DietItem(item="菠萝炒饭", meal="lunch")]),
            normalized_metrics=[], confidence=0.9, msgid="meal",
        )
        MessageLogRepository(s).log(
            KF, USER, "out",
            "已记下这餐。\n这顿我看清楚了：菠萝炒饭。\n整体评价：蛋白少。\n热量估算：约 400",
        )
        pid = profile.id
    finally:
        s.close()
    from ai_platform.converse.turn import TurnResult

    def _fix(ctx):
        text = ctx["user_text"]
        if "晚餐" in text:
            return TurnResult(
                reply="这餐我改到晚餐了。",
                actions=[{"op": "update_meal_record", "meal": "dinner"}],
                model="stub",
            )
        return TurnResult(
            reply="营养粉我改过来了，不当成奶粉。",
            actions=[{"op": "update_meal_record", "note": text}],
            model="stub",
        )

    script = _Script(_fix)
    pipe.conversationalist = script
    _say(pipe, "营养粉不是奶粉", "m-fix")
    assert stub.calls == 0
    assert script.calls >= 1
    assert not any("更正记下" in m for m in pipe.kf.sent)
    assert not any("营养粉不是奶粉" in m for m in pipe.kf.sent)
    _say(pipe, "改成晚餐", "m-slot")
    s = db.get_session()
    try:
        rec = RecordRepository(s).latest_with_diet(pid)
        assert "营养粉不是奶粉" in (rec.diet[0].get("note") or "")
        assert rec.diet[0].get("meal") == "dinner"
        rows = [r for r in RecordRepository(s).list_for_client(pid) if r.diet]
        assert len(rows) == 1
    finally:
        s.close()


def _seed_acked_meal():
    s = db.get_session()
    try:
        profile = ClientRepository(s).get_or_create(USER, KF)
        RecordRepository(s).save_input(
            client_id=profile.id, raw_text="菠萝炒饭",
            extracted=ExtractedData(diet=[DietItem(item="菠萝炒饭", meal="lunch")]),
            normalized_metrics=[], confidence=0.9, msgid="meal",
        )
        MessageLogRepository(s).log(
            KF, USER, "out",
            "已记下这餐。\n这顿我看清楚了：菠萝炒饭。\n整体评价：蛋白少。\n热量估算：约 400",
        )
        return profile.id
    finally:
        s.close()


def test_chatter_after_meal_is_not_a_correction(monkeypatch):
    chat = UnderstandingOutput(intent="chat", extracted_data=ExtractedData(),
                               draft_reply="先休息一下")
    pipe, stub = _pipe(monkeypatch, chat)
    pid = _seed_acked_meal()
    _say(pipe, "我今天好累", "m-tired")
    assert stub.calls >= 1
    assert not any("更正记下" in m for m in pipe.kf.sent)
    s = db.get_session()
    try:
        rec = RecordRepository(s).latest_with_diet(pid)
        assert "好累" not in (rec.diet[0].get("note") or "")
        assert "客户更正" not in (rec.diet[0].get("note") or "")
    finally:
        s.close()


def test_glucose_checkin_after_meal_is_not_a_correction(monkeypatch):
    out = UnderstandingOutput(
        intent="input",
        extracted_data=ExtractedData(metrics=[
            Metric(type="blood_glucose", value=6.5, unit="mmol/L"),
        ]),
        draft_reply="已记下血糖 6.5。",
    )
    pipe, stub = _pipe(monkeypatch, out)
    pid = _seed_acked_meal()
    _say(pipe, "血糖 6.5", "m-glu")
    assert stub.calls >= 1
    assert not any("更正记下" in m for m in pipe.kf.sent)
    s = db.get_session()
    try:
        rec = RecordRepository(s).latest_with_diet(pid)
        assert "客户更正" not in (rec.diet[0].get("note") or "")
        rows = RecordRepository(s).list_for_client(pid)
        glucoses = [
            m for r in rows for m in (r.metrics or [])
            if m.get("type") == "blood_glucose" and m.get("value") == 6.5
        ]
        assert glucoses
    finally:
        s.close()


def test_real_corrections_still_rewrite_the_meal(monkeypatch):
    chat = UnderstandingOutput(intent="chat", extracted_data=ExtractedData(),
                               draft_reply="模型不该再点评")
    pipe, stub = _pipe(monkeypatch, chat)
    pid = _seed_acked_meal()
    from ai_platform.converse.turn import TurnResult

    def _fix(ctx):
        return TurnResult(
            reply="食材我按刚说的改好了。",
            actions=[{"op": "update_meal_record", "note": ctx["user_text"]}],
            model="stub",
        )

    script = _Script(_fix)
    pipe.conversationalist = script
    _say(pipe, "那盘其实是鸡胸", "m-chicken")
    _say(pipe, "营养粉不是奶粉", "m-powder")
    assert stub.calls == 0
    assert script.calls == 2
    assert not any("更正记下" in m for m in pipe.kf.sent)
    assert not any("那盘其实是鸡胸" in m for m in pipe.kf.sent)
    s = db.get_session()
    try:
        rec = RecordRepository(s).latest_with_diet(pid)
        note = rec.diet[0].get("note") or ""
        assert "那盘其实是鸡胸" in note
        assert "营养粉不是奶粉" in note
        diets = [r for r in RecordRepository(s).list_for_client(pid) if r.diet]
        assert len(diets) == 1
    finally:
        s.close()


def test_bp_correction_updates_sys_and_dia(monkeypatch):
    chat = UnderstandingOutput(intent="chat", extracted_data=ExtractedData(),
                               draft_reply="不该走模型")
    pipe, stub = _pipe(monkeypatch, chat)
    s = db.get_session()
    try:
        profile = ClientRepository(s).get_or_create(USER, KF)
        RecordRepository(s).save_input(
            client_id=profile.id, raw_text="血压 150/95",
            extracted=ExtractedData(metrics=[
                Metric(type="blood_pressure_sys", value=150, unit="mmHg"),
                Metric(type="blood_pressure_dia", value=95, unit="mmHg"),
            ]),
            normalized_metrics=None, confidence=0.9, msgid="bp",
        )
    finally:
        s.close()
    from ai_platform.converse.turn import TurnResult

    def _bp(_ctx):
        return TurnResult(
            reply="血压改成 128/82 了。",
            actions=[{
                "op": "correct_metric", "type": "blood_pressure",
                "value": 128, "value_dia": 82,
            }],
            model="stub",
        )

    pipe.conversationalist = _Script(_bp)
    _say(pipe, "血压记错了，其实是128/82", "m-bp")
    assert stub.calls == 0
    assert any("128/82" in m for m in pipe.kf.sent)
    assert not any("血压记错了，其实是128/82" in m for m in pipe.kf.sent)
    s = db.get_session()
    try:
        profile = ClientRepository(s).get_or_create(USER, KF)
        rec = RecordRepository(s).latest(profile.id)
        vals = {m["type"]: m["value"] for m in rec.metrics}
        assert vals["blood_pressure_sys"] == 128
        assert vals["blood_pressure_dia"] == 82
    finally:
        s.close()
