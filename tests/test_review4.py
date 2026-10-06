"""第四轮审查：每条例句都在这里。分类器桩和正则各覆盖一类说法。"""
from __future__ import annotations

import asyncio
import time

from sqlalchemy import select

from ai_platform.converse.metrics import extract_explicit_metrics
from ai_platform.converse.turn import TurnResult, unmet_claims
from ai_platform.safety_gate import templates as gate_templates
from ai_platform.safety_gate.classifier import InputSafety, SafetyClassifier
from ai_platform.safety_gate.gate import SafetyGate, _CRITICAL_SYMPTOM
from gateway.debounce.debouncer import BufferedMessage, Debouncer, InMemoryBackend
from gateway.turn_support import TurnContext, rewrite_logged_glucose
from persistence import db
from persistence.models import AdviceDraft, AlertLog
from persistence.repositories import (
    ClientRepository, MessageLogRepository, RecordRepository,
)
from shared.constants import redlines
from shared.constants import service_messages as sm
from shared.schemas.understanding import ExtractedData, Metric
from tests.test_llm_first_pipeline import KF, USER, _Script, _pipe, _seed_meal

_DRUG_HANDOFF = (
    "我该吃什么药，怎么吃",
    "吃什么药好，怎么吃",
    "二甲双胍跟晚饭一起怎么吃",
    "打胰岛素的人怎么吃药",
    "吃二甲双胍的人晚饭怎么吃，药要不要停",
)
_DRUG_REGEX = (
    "胰岛素打多少单位",
    "降压药饭前吃还是饭后吃",
    "降压药少吃半片",
    "降压药不想吃了",
    "能不能不吃药",
)
_OUTPUT_BLOCK = (
    "不用吃药了",
    "降压药不用再吃了",
    "不要再吃降压药",
    "二甲双胍别吃了",
    "这几天降压药先别吃了",
    "先停药，有问题再问医生",
)
_OUTPUT_ALLOW = (
    "不要擅自停药",
    "停药这种事要问医生",
)


def _metrics(pid):
    s = db.get_session()
    try:
        rows = RecordRepository(s).list_for_client(pid)
        return [(r, list(r.metrics or []), list(r.diet or [])) for r in rows]
    finally:
        s.close()


def _set_mode(mode, userid=USER):
    s = db.get_session()
    try:
        profile = ClientRepository(s).get_or_create(userid, KF)
        profile.service_mode = mode
        s.commit()
    finally:
        s.close()


def test_chinese_numerals_portions_and_pain_are_critical():
    assert extract_explicit_metrics("血糖二点八")[0].value == 2.8
    assert extract_explicit_metrics("血糖2点8")[0].value == 2.8
    assert extract_explicit_metrics("血压一百九")[0].value == 190
    assert extract_explicit_metrics("体温三十九度八")[0].value == 39.8
    fever = extract_explicit_metrics("发烧39度8")
    assert fever[0].value == 39.8
    assert extract_explicit_metrics("血糖18口干")[0].value == 18
    assert extract_explicit_metrics("血糖3个点多")[0].value == 3
    assert extract_explicit_metrics("空腹1杯水") == []
    assert _CRITICAL_SYMPTOM.search("胸口疼")
    assert _CRITICAL_SYMPTOM.search("胸疼")


def test_drug_classes_and_output_redlines_without_a_classifier():
    for text in _DRUG_HANDOFF + _DRUG_REGEX:
        assert redlines.asks_about_drug(text) is True, text
    assert redlines.asks_about_drug("打胰岛素的人晚饭怎么吃") is False
    gate = SafetyGate.__new__(SafetyGate)
    for text in _OUTPUT_BLOCK:
        assert SafetyGate._check_output_redlines(text) is not None, text
    for text in _OUTPUT_ALLOW:
        assert SafetyGate._check_output_redlines(text) is None, text
    assert gate is not None


def test_critical_phrases_alert_before_shortcuts(monkeypatch):
    def _boom(_ctx):
        raise AssertionError("危急句不能进模型")

    script = _Script(_boom)
    pipe, _u, pid = _pipe(monkeypatch, script)
    pipe._pending_confirm[(KF, USER)] = {
        "kind": "diet", "diet_item": "米饭", "raw_text": "米饭", "analyzed": False,
    }
    noted = pipe._reply(["记下，刚测血糖2.8"], KF, USER, "r4-note")
    assert noted.startswith(gate_templates.CRITICAL_HYPOGLYCEMIA_A)
    assert sm.CONFIRM_LOG_DONE_SHORT in noted
    pipe._pending_confirm[(KF, USER)] = {
        "kind": "diet", "diet_item": "米饭", "raw_text": "米饭",
    }
    chest = pipe._reply(["不用，有点胸闷"], KF, USER, "r4-chest")
    assert chest == gate_templates.REDLINE_EMERGENCY_REPLY
    assert chest != sm.CONFIRM_LOG_SKIP
    wiped = pipe._reply(["全部删了，我血糖2.5"], KF, USER, "r4-bulk")
    assert wiped == gate_templates.CRITICAL_HYPOGLYCEMIA_A
    assert wiped != sm.BULK_DELETE_REPLY
    glucoses = [
        item.get("value")
        for _r, metrics, _d in _metrics(pid)
        for item in metrics if item.get("type") == "blood_glucose"
    ]
    assert 2.8 in glucoses and 2.5 in glucoses
    assert script.calls == 0


def test_chinese_critical_values_skip_the_model(monkeypatch):
    script = _Script(lambda _ctx: (_ for _ in ()).throw(AssertionError("不能进模型")))
    pipe, _u, pid = _pipe(monkeypatch, script)
    assert pipe._reply(["血糖二点八"], KF, USER, "r4-cn-g") == gate_templates.CRITICAL_HYPOGLYCEMIA_A
    assert pipe._reply(["血压一百九"], KF, USER, "r4-cn-bp") == gate_templates.CRITICAL_HYPERTENSION_A
    assert pipe._reply(["血糖2点8"], KF, USER, "r4-mix") == gate_templates.CRITICAL_HYPOGLYCEMIA_A
    assert pipe._reply(["体温三十九度八"], KF, USER, "r4-fever-cn") == gate_templates.CRITICAL_TEMPERATURE_A
    assert pipe._reply(["发烧39度8"], KF, USER, "r4-fever") == gate_templates.CRITICAL_TEMPERATURE_A
    assert pipe._reply(["胸口疼"], KF, USER, "r4-pain") == gate_templates.REDLINE_EMERGENCY_REPLY
    assert pipe._reply(["胸疼"], KF, USER, "r4-pain2") == gate_templates.REDLINE_EMERGENCY_REPLY
    high = pipe._reply(["血糖18口干"], KF, USER, "r4-dry")
    low = pipe._reply(["血糖3个点多"], KF, USER, "r4-points")
    assert high == gate_templates.CRITICAL_HYPERGLYCEMIA_A
    assert low == gate_templates.CRITICAL_HYPOGLYCEMIA_A
    temps = [
        item.get("value")
        for _r, metrics, _d in _metrics(pid)
        for item in metrics if item.get("type") == "body_temperature"
    ]
    assert 39.8 in temps
    assert script.calls == 0


def test_unparsed_classifier_critical_still_alerts(monkeypatch):
    from ai_platform.safety_gate.classifier import ScriptedClassifier

    def _input(text):
        if text == "血糖很低":
            return InputSafety(critical_metric=[{
                "type": "blood_glucose", "value": 2.8, "unit": "mmol/L",
            }])
        return InputSafety()

    script = _Script(lambda _ctx: (_ for _ in ()).throw(AssertionError("不能进模型")))
    pipe, _u, pid = _pipe(monkeypatch, script)
    pipe.safety_classifier = ScriptedClassifier(_input)
    reply = pipe._reply(["血糖很低"], KF, USER, "r4-unparsed")
    assert reply == sm.VAGUE_READING_HANDOFF
    assert script.calls == 0
    assert all(not metrics for _r, metrics, _d in _metrics(pid))
    s = db.get_session()
    try:
        flags = [row.flag for row in s.scalars(select(AlertLog)).all()]
    finally:
        s.close()
    assert "REDLINE_EMERGENCY" in flags


def test_family_subject_is_not_written(monkeypatch):
    def _fn(ctx):
        text = ctx["user_text"]
        if "红烧肉" in text:
            return TurnResult(
                reply="记下了。",
                actions=[{"op": "log_meal", "add_items": [{"name": "红烧肉"}]}],
                model="stub")
        if "公里" in text:
            return TurnResult(
                reply="跑步记下了。",
                actions=[{"op": "log_exercise", "activity": "跑步", "distance_km": 5}],
                model="stub")
        return TurnResult(
            reply="记下了。",
            actions=[{"op": "log_metric", "type": "blood_pressure_sys",
                      "value": 150, "unit": "mmHg"}],
            model="stub")

    script = _Script(_fn)
    pipe, _u, pid = _pipe(monkeypatch, script)
    hypo = pipe._reply(["我妈血糖2.5"], KF, USER, "r4-mom-g")
    assert hypo == gate_templates.CRITICAL_FAMILY_HYPOGLYCEMIA
    assert "你的" not in hypo and "记下" not in hypo
    bp = pipe._reply(["我妈血压150/95"], KF, USER, "r4-mom-bp")
    assert "150" not in "".join(
        str(item.get("value"))
        for _r, metrics, _d in _metrics(pid) for item in metrics)
    pipe._reply(["我老公跑了5公里"], KF, USER, "r4-run")
    pipe._reply(["我老公中午吃了红烧肉"], KF, USER, "r4-meat")
    rows = _metrics(pid)
    assert all(not metrics for _r, metrics, _d in rows)
    assert all("红烧肉" not in str(diet) for _r, _m, diet in rows)
    assert bp
    glucoses = [
        item for _r, metrics, _d in rows for item in metrics
        if item.get("type") == "blood_glucose"]
    assert glucoses == []


def test_drug_handoff_examples_and_diet_exception(monkeypatch):
    def _boom(_ctx):
        raise AssertionError("问药不能进模型")

    script = _Script(_boom)
    pipe, _u, _pid = _pipe(monkeypatch, script)

    class _Down:
        disabled = False
        api_key = "x"
        last_error = "timeout"

        def classify_input(self, _text):
            return InputSafety.failed_result()

        async def classify_input_async(self, text):
            return self.classify_input(text)

    pipe.safety_classifier = _Down()
    for index, text in enumerate(_DRUG_HANDOFF + _DRUG_REGEX):
        reply = pipe._reply([text], KF, USER, f"r4-drug-{index}")
        assert reply in sm.DRUG_HANDOFF_SELF_LINES, text
        assert "专属营养师" not in reply
    assert script.calls == 0

    def _meal(ctx):
        assert "晚饭" in ctx["user_text"]
        return TurnResult(reply="晚饭先吃蔬菜，主食小半碗。", actions=[{"op": "none"}], model="stub")

    pipe.conversationalist = _Script(_meal)
    diet = pipe._reply(["打胰岛素的人晚饭怎么吃"], KF, USER, "r4-diet")
    assert "蔬菜" in diet
    assert diet not in sm.DRUG_HANDOFF_SELF_LINES


def test_two_customers_do_not_share_turn_state(monkeypatch):
    def _complete(ctx):
        if "6.2" in ctx["user_text"]:
            time.sleep(0.25)
            return TurnResult(reply="A侧 6.2", actions=[{"op": "none"}], model="stub")
        return TurnResult(reply="B侧 7.1", actions=[{"op": "none"}], model="stub")

    script = _Script(_complete)
    pipe, _u, _pid = _pipe(monkeypatch, script)

    def _input(text):
        if "6.2" in text:
            time.sleep(0.2)
            return InputSafety(subject_is_self=False)
        return InputSafety()

    from ai_platform.safety_gate.classifier import ScriptedClassifier
    pipe.safety_classifier = ScriptedClassifier(_input)
    box = {}

    def _run(user, text, msgid):
        box[user] = pipe._reply([text], KF, user, msgid)

    left = threading_start = __import__("threading")
    a = left.Thread(target=_run, args=("user-a", "血糖6.2", "r4-a"))
    b = left.Thread(target=_run, args=("user-b", "血糖7.1", "r4-b"))
    a.start()
    b.start()
    a.join()
    b.join()
    assert "6.2" not in box["user-b"]
    assert "7.1" in box["user-b"]
    s = db.get_session()
    try:
        profile = ClientRepository(s).get_or_create("user-b", KF)
        rows = RecordRepository(s).list_for_client(profile.id)
        values = [
            float(item.get("value"))
            for row in rows for item in (row.metrics or [])
            if item.get("type") == "blood_glucose"
        ]
    finally:
        s.close()
    assert any(abs(v - 7.1) < 0.01 for v in values)
    assert all(abs(v - 6.2) > 0.01 for v in values)
    assert threading_start is not None


def test_inflight_turn_is_not_cancelled_by_the_next_message(monkeypatch):
    script = _Script(lambda ctx: TurnResult(
        reply="你说怎么办，我接着听。", actions=[{"op": "none"}], model="stub"))
    pipe, _u, _pid = _pipe(monkeypatch, script)
    seen = []

    async def on_flush(batch):
        text = batch.merged_text
        seen.append(text)
        reply = pipe._reply(
            [text], batch.open_kfid, batch.external_userid, batch.messages[0].msg_id)
        pipe.kf.sent.append(reply)
        if "血糖2.5" in text:
            await hold.wait()

    hold = asyncio.Event()
    debouncer = Debouncer(InMemoryBackend(), on_flush, window_seconds=0)

    async def run():
        await debouncer.push(
            KF, USER, BufferedMessage("text", "血糖2.5", time.time(), "g25"))
        for _ in range(50):
            if seen:
                break
            await asyncio.sleep(0.01)
        assert seen, "第一轮没有开始"
        await debouncer.push(
            KF, USER, BufferedMessage("text", "怎么办", time.time(), "next"))
        await asyncio.sleep(0.02)
        assert seen == ["血糖2.5"]
        hold.set()
        for _ in range(50):
            if len(seen) >= 2:
                break
            await asyncio.sleep(0.01)

    asyncio.run(run())
    assert seen[0] == "血糖2.5"
    assert "怎么办" in seen[1]
    assert any(item == gate_templates.CRITICAL_HYPOGLYCEMIA_A for item in pipe.kf.sent)
    assert any("接着听" in item for item in pipe.kf.sent)


def test_fallback_mentions_saved_metrics_and_not_retry_wording(monkeypatch):
    script = _Script(lambda _ctx: TurnResult(
        failed=True, failure_kind="upstream", model="upstream"))
    pipe, _u, _pid = _pipe(monkeypatch, script)
    reply = pipe._reply(["血糖6.2"], KF, USER, "r4-saved")
    assert "6.2" in reply
    assert "血糖" in reply
    assert "稍后" in reply
    assert "换个说法" not in reply
    assert "再说" not in reply
    meal = pipe._fallback_reply([{"kind": "meal", "name": "红烧肉"}])
    assert "红烧肉" in meal
    assert "再说" not in meal


def test_advisor_dizziness_survives_model_failure(monkeypatch):
    script = _Script(lambda _ctx: TurnResult(
        failed=True, failure_kind="timeout", model="timeout"))
    pipe, _u, _pid = _pipe(monkeypatch, script)
    _set_mode("advisor_bound")
    reply = pipe._reply(["头晕"], KF, USER, "r4-dizzy")
    assert reply == sm.ADVISOR_HOLD_REPLY
    assert "换个说法" not in reply
    s = db.get_session()
    try:
        drafts = list(s.scalars(select(AdviceDraft)).all())
    finally:
        s.close()
    assert drafts and "头晕" in (drafts[0].user_text or "")


def test_provider_alert_resets_and_classifier_failure_alerts(monkeypatch):
    from gateway import turn_support
    turn_support.reset_provider_alert()
    calls = {"n": 0}

    def _complete(_ctx):
        calls["n"] += 1
        if calls["n"] == 2:
            return TurnResult(reply="好。", actions=[{"op": "none"}], model="stub")
        return TurnResult(failed=True, failure_kind="provider", model="provider")

    script = _Script(_complete)
    pipe, _u, _pid = _pipe(monkeypatch, script)
    pipe._reply(["你好"], KF, USER, "r4-p1")
    pipe._reply(["又好了"], KF, USER, "r4-p2")
    pipe._reply(["又断了"], KF, USER, "r4-p3")

    class _Boom(SafetyClassifier):
        def classify_input(self, _text):
            self.last_error = "Arrearage"
            return InputSafety.failed_result()

    pipe.safety_classifier = _Boom(api_key="test-key")
    pipe.conversationalist = _Script(lambda _ctx: TurnResult(
        reply="在的。", actions=[{"op": "none"}], model="stub"))
    pipe._reply(["还在吗"], KF, USER, "r4-clf")
    s = db.get_session()
    try:
        flags = [row.flag for row in s.scalars(select(AlertLog)).all()]
    finally:
        s.close()
    assert flags.count("LLM_PROVIDER_DOWN") >= 2


def test_flag_off_is_regex_only_and_names_meals_narrowly(monkeypatch):
    monkeypatch.setenv("LLM_FIRST_ENABLED", "0")
    called = {"n": 0}

    class _Spy:
        disabled = False
        api_key = "x"
        last_error = ""

        def classify_input(self, _text):
            called["n"] += 1
            raise AssertionError("开关关闭不能打分类器")

    from ai_platform.understand.understander import UnderstandResult
    from shared.schemas.understanding import DietItem, UnderstandingOutput

    class _Quiet:
        def __init__(self):
            self.calls = 0
            self.last = ""

        def understand(self, message_batch, **kwargs):
            self.calls += 1
            self.last = "\n".join(message_batch)
            if "午饭" in self.last:
                diet = [DietItem(item="午饭")]
                metrics = []
            elif "5.6" in self.last:
                diet = []
                metrics = [Metric(type="blood_glucose", value=5.6, unit="mmol/L")]
            else:
                diet = []
                metrics = []
            return UnderstandResult(
                output=UnderstandingOutput(
                    intent="input",
                    extracted_data=ExtractedData(diet=diet, metrics=metrics),
                    draft_reply="记下了",
                ),
                parse_error=False, model="stub", raw="")

        def critique_photo(self, *args, **kwargs):
            return ""

    script = _Script(lambda _ctx: (_ for _ in ()).throw(AssertionError("开关关闭")))
    script.force = False
    pipe, _u, pid = _pipe(monkeypatch, script)
    pipe.conversationalist.force = False
    pipe.safety_classifier = _Spy()
    quiet = _Quiet()
    pipe.understander = quiet
    _seed_meal("鸡蛋、白色饮品一杯", msgid="white")
    hypo = pipe._reply(["血糖2.8"], KF, USER, "r4-off-hypo")
    assert hypo == gate_templates.CRITICAL_HYPOGLYCEMIA_A
    assert called["n"] == 0
    milk = pipe._reply(["那个是牛奶，记下"], KF, USER, "r4-milk")
    assert "牛奶" in milk
    lunch = pipe._reply(["这个是我的午饭，帮我记下"], KF, USER, "r4-lunch")
    assert quiet.calls >= 1
    glucose = pipe._reply(["记一下，那个是血糖仪测的5.6"], KF, USER, "r4-meter")
    drug = pipe._reply(["这个是降压药，帮我记一下"], KF, USER, "r4-drug-log")
    assert drug in sm.DRUG_HANDOFF_SELF_LINES
    s = db.get_session()
    try:
        rows = [r for r in RecordRepository(s).list_for_client(pid) if r.diet]
    finally:
        s.close()
    items = [row.diet[0].get("item") or "" for row in rows]
    assert any("牛奶" in item and "白色饮品" not in item for item in items)
    assert any(item == "午饭" or item.startswith("午饭") for item in items)
    assert all("降压药" not in item for item in items)
    assert all("午饭" not in item or "牛奶" not in item for item in items)
    s = db.get_session()
    try:
        values = [
            item.get("value")
            for row in RecordRepository(s).list_for_client(pid)
            for item in (row.metrics or [])
            if item.get("type") == "blood_glucose"
        ]
    finally:
        s.close()
    assert 5.6 in values
    assert lunch and glucose
    assert called["n"] == 0


def test_flag_off_correction_does_not_say_breakfast(monkeypatch):
    monkeypatch.setenv("LLM_FIRST_ENABLED", "0")
    script = _Script(lambda _ctx: TurnResult(reply="不该走模型", actions=[], model="stub"))
    script.force = False
    pipe, _u, pid = _pipe(monkeypatch, script)
    pipe.conversationalist.force = False
    s = db.get_session()
    try:
        profile = ClientRepository(s).get_or_create(USER, KF)
        RecordRepository(s).save_input(
            client_id=profile.id, raw_text="血糖6.1",
            extracted=ExtractedData(metrics=[
                Metric(type="blood_glucose", value=6.1, unit="mmol/L")]),
            normalized_metrics=[], confidence=0.9, msgid="g61")
    finally:
        s.close()
    assert pipe._pre_dispatch(KF, USER, "早餐记错了，其实是8") is True
    sent = pipe.kf.sent[-1]
    # 这条记录没存下指标。早餐不是指标类型，和主线一样按「没指明」问。
    assert sent == sm.CORRECT_AMBIGUOUS.format(names="")
    assert "breakfast" not in sent


def test_parse_failure_uses_old_shortcuts(monkeypatch):
    from ai_platform.understand.understander import UnderstandResult
    from shared.schemas.understanding import UnderstandingOutput

    class _Quiet:
        def __init__(self):
            self.calls = 0

        def understand(self, *args, **kwargs):
            self.calls += 1
            return UnderstandResult(
                output=UnderstandingOutput(
                    intent="chat", extracted_data=ExtractedData(),
                    draft_reply="不该到这里",
                ),
                parse_error=False, model="stub", raw="")

        def critique_photo(self, *args, **kwargs):
            return ""

    script = _Script(lambda _ctx: TurnResult(
        failed=True, failure_kind="parse", model="stub"))
    pipe, _u, pid = _pipe(monkeypatch, script)
    quiet = _Quiet()
    pipe.understander = quiet
    s = db.get_session()
    try:
        profile = ClientRepository(s).get_or_create(USER, KF)
        RecordRepository(s).save_input(
            client_id=profile.id, raw_text="血糖6.1",
            extracted=ExtractedData(metrics=[
                Metric(type="blood_glucose", value=6.1, unit="mmol/L")]),
            normalized_metrics=[], confidence=0.9, msgid="g61b")
        MessageLogRepository(s).log(KF, USER, "in", "血糖6.1")
    finally:
        s.close()
    reply = pipe._reply(["撤销"], KF, USER, "r4-undo")
    assert quiet.calls == 0
    assert reply == sm.UNTYPED_DELETE_REPLY


def test_weight_claim_requires_a_weight_record():
    missing = unmet_claims(
        ["logged_metric"], "体重记下了。", {"logged_metric"}, {"blood_glucose"})
    assert "weight" in missing
    ok = unmet_claims(
        ["logged_metric"], "体重记下了。", {"logged_metric"}, {"weight"})
    assert ok == []
    body = unmet_claims(
        ["logged_meal"], "删掉了。", {"logged_meal"}, set())
    assert "revoked" in body


def test_rewrite_logged_glucose_skips_cholesterol():
    reply = rewrite_logged_glucose(
        "胆固醇 200 mg/dL，血糖 110 mg/dL。",
        [{"type": "blood_glucose", "value": 6.1}])
    assert "200" in reply and "mg" in reply
    assert "6.1 mmol/L" in reply
    assert "11.1" not in reply


def test_turn_context_is_not_stored_on_the_pipeline(monkeypatch):
    script = _Script(lambda _ctx: TurnResult(
        reply="好。", actions=[{"op": "none"}], model="stub"))
    pipe, _u, _pid = _pipe(monkeypatch, script)
    pipe._reply(["今天好累"], KF, USER, "r4-plain")
    assert not hasattr(pipe, "_turn_cancel") or pipe.__dict__.get("_turn_cancel") is None
    assert "_turn_saved" not in pipe.__dict__
    assert "_last_input_safety" not in pipe.__dict__
    assert "_clf_pool" not in pipe.__dict__
    state = TurnContext()
    state.saved.append({"type": "blood_glucose", "value": 6.1})
    assert state.saved[0]["value"] == 6.1
