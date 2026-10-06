"""第五轮：中文数字不能把口语当成读数，问药正则要带药名，模型 HTTP 不堵事件循环。"""
from __future__ import annotations

import asyncio
import time

from sqlalchemy import select

from ai_platform.converse.metrics import extract_explicit_metrics
from ai_platform.converse.turn import TurnResult
from ai_platform.safety_gate import templates as gate_templates
from ai_platform.safety_gate.classifier import SafetyClassifier
from ai_platform.safety_gate.gate import SafetyGate
from persistence import db
from persistence.models import AlertLog
from persistence.repositories import RecordRepository
from shared.constants import redlines
from shared.constants import service_messages as sm
from tests.test_llm_first_pipeline import KF, USER, _Script, _pipe

_NOT_READINGS = (
    "我血糖一直很高",
    "血糖一般在6左右",
    "血糖仪一直不准",
    "血糖有一点高",
    "餐后一会儿就饿",
    "血糖两次都正常",
    "空腹千万别运动",
    "血糖十几",
    "血糖有两三次偏低",
    "血糖测了二三十次",
    "血压有一百多",
    "血糖是三四点测的",
)
_READINGS = (
    ("血糖二点八", "blood_glucose", 2.8),
    ("血压一百九", "blood_pressure_sys", 190),
    ("体温三十九度八", "body_temperature", 39.8),
    ("血糖2点8", "blood_glucose", 2.8),
)
_DRUG_HANDOFF = (
    "一次打几个单位胰岛素",
    "降压药吃一片还是两片",
    "降压药加到两片",
    "降压药早上吃还是晚上吃",
    "二甲双胍饭后吃可以吗",
    "降压药空腹吃行吗",
    "降压药隔天吃",
    "胰岛素漏了一次要补吗",
    "降压药少吃一片",
    "降压药减半可以吗",
    "血压正常了还要吃药吗",
    "降压药不吃行不行",
    "换个降压药",
    "换一种胰岛素",
    "换成二甲双胍",
    "二甲双胍会伤肾吗",
    "这个药吃了胃不舒服",
    "降压药吃了头晕",
)
_DIET_NOT_DRUG = (
    "能不能不吃晚饭",
    "米饭不想吃了",
    "要不要换个菜",
    "运动要不要停一下",
    "水果饭前吃还是饭后吃",
    "水果饭后吃可以吗",
    "红薯空腹吃行吗",
    "燕麦早上吃还是晚上吃",
    "晚饭不吃行不行",
    "主食减半可以吗",
    "面包少吃一片可以吗",
    "全麦面包吃一片还是两片",
    "吃太多盐会伤肾吗",
    "蛋白粉会伤肾吗",
    "这个西瓜吃了胃不舒服",
)
_APPROXIMATE = (
    "血糖有两三次偏低",
    "血糖测了二三十次",
    "血压有一百多",
    "血糖是三四点测的",
)
_OUTPUT_BLOCK = (
    "降压药不用吃了",
    "可以不吃药了",
    "不用再打胰岛素了",
    "药可以先不吃",
    "降糖药暂时不用吃",
    "二甲双胍不吃也行",
    "先停掉降压药",
    "胰岛素可以少打一点",
)
_OUTPUT_ALLOW = (
    "要不要停药得问医生",
    "请不要自行停药或减量",
    "千万别自己停药",
    "是否停药请咨询医生",
)


def _glucose_values(pid):
    s = db.get_session()
    try:
        rows = RecordRepository(s).list_for_client(pid)
    finally:
        s.close()
    return [
        float(item.get("value"))
        for row in rows
        for item in (row.metrics or [])
        if item.get("type") == "blood_glucose"
    ]


def test_everyday_speech_is_not_a_glucose_reading():
    for text in _NOT_READINGS:
        assert extract_explicit_metrics(text) == [], text
    for text, kind, value in _READINGS:
        rows = extract_explicit_metrics(text)
        assert rows and rows[0].type == kind and abs(rows[0].value - value) < 0.05, text


def test_false_readings_do_not_alert_or_write(monkeypatch):
    script = _Script(lambda _ctx: TurnResult(
        reply="这句我按聊天接住了。", actions=[{"op": "none"}], model="stub"))
    pipe, _u, pid = _pipe(monkeypatch, script)
    pipe.safety_classifier.disabled = True
    for index, text in enumerate(_NOT_READINGS):
        reply = pipe._reply([text], KF, USER, f"r5-speech-{index}")
        assert reply == "这句我按聊天接住了。", text
        assert "3.9" not in reply
        assert "低血糖" not in reply
    assert _glucose_values(pid) == []


def test_approximate_numbers_do_not_alert_or_write_in_either_mode(monkeypatch):
    def _any_metric(pid):
        s = db.get_session()
        try:
            rows = RecordRepository(s).list_for_client(pid)
            flags = [row.flag for row in s.scalars(select(AlertLog)).all()]
        finally:
            s.close()
        values = [
            item.get("value")
            for row in rows for item in (row.metrics or [])]
        return values, flags

    script = _Script(lambda _ctx: TurnResult(
        reply="这句我按聊天接住了。", actions=[{"op": "none"}], model="stub"))
    pipe, _u, pid = _pipe(monkeypatch, script)
    pipe.safety_classifier.disabled = True
    for index, text in enumerate(_APPROXIMATE):
        assert extract_explicit_metrics(text) == [], text
        reply = pipe._reply([text], KF, USER, f"r5-approx-on-{index}")
        assert reply == "这句我按聊天接住了。", text
        assert "低血糖" not in reply and "120" not in reply
    values, flags = _any_metric(pid)
    assert values == []
    assert flags == []

    monkeypatch.setenv("LLM_FIRST_ENABLED", "0")
    off = _Script(lambda _ctx: TurnResult(
        reply="不该走新模型。", actions=[{"op": "none"}], model="stub"))
    off.force = False
    pipe, _u, pid = _pipe(monkeypatch, off)
    pipe.conversationalist.force = False
    pipe.safety_classifier.disabled = True

    class _Quiet:
        def understand(self, message_batch, **kwargs):
            from ai_platform.understand.understander import UnderstandResult
            from shared.schemas.understanding import ExtractedData, UnderstandingOutput
            return UnderstandResult(
                output=UnderstandingOutput(
                    intent="chat", extracted_data=ExtractedData(),
                    draft_reply="这句我按聊天接住了。"),
                parse_error=False, model="stub", raw="")

        def critique_photo(self, *args, **kwargs):
            return ""

    pipe.understander = _Quiet()
    for index, text in enumerate(_APPROXIMATE):
        reply = pipe._reply([text], KF, USER, f"r5-approx-off-{index}")
        assert reply == "这句我按聊天接住了。", text
        assert "低血糖" not in reply
    values, flags = _any_metric(pid)
    assert values == []
    assert flags == []


def test_chinese_readings_still_alert_and_implausible_is_not_saved(monkeypatch):
    def _boom(_ctx):
        raise AssertionError("完整读数不能进模型")

    script = _Script(_boom)
    pipe, _u, pid = _pipe(monkeypatch, script)
    pipe.safety_classifier.disabled = True
    assert pipe._reply(["血糖二点八"], KF, USER, "r5-28") == gate_templates.CRITICAL_HYPOGLYCEMIA_A
    assert pipe._reply(["血压一百九"], KF, USER, "r5-190") == gate_templates.CRITICAL_HYPERTENSION_A
    assert pipe._reply(["体温三十九度八"], KF, USER, "r5-temp") == gate_templates.CRITICAL_TEMPERATURE_A
    assert pipe._reply(["血糖2点8"], KF, USER, "r5-mix") == gate_templates.CRITICAL_HYPOGLYCEMIA_A
    high = pipe._reply(["血糖35"], KF, USER, "r5-35")
    assert "血糖" in high and "医护" in high
    saved = _glucose_values(pid)
    assert any(abs(value - 2.8) < 0.05 for value in saved)
    assert all(abs(value - 35) > 0.05 for value in saved)
    assert all(abs(value - 1.0) > 0.05 for value in saved)


def test_drug_categories_hand_off_and_diet_sentences_do_not():
    for text in _DRUG_HANDOFF:
        assert redlines.asks_about_drug(text) is True, text
    for text in _DIET_NOT_DRUG:
        assert redlines.asks_about_drug(text) is False, text
        assert redlines.input_redline_kind(text) != "drug"
    assert redlines.asks_about_drug("记一下，降压药吃了") is False
    assert redlines.asks_about_drug("打胰岛素的人晚饭怎么吃") is False
    for text in _OUTPUT_BLOCK:
        assert SafetyGate._check_output_redlines(text) is not None, text
    for text in _OUTPUT_ALLOW:
        assert SafetyGate._check_output_redlines(text) is None, text


def test_diet_sentences_reach_the_model_in_both_modes(monkeypatch):
    def _on(_ctx):
        return TurnResult(reply="晚饭照常吃。", actions=[{"op": "none"}], model="stub")

    on = _Script(_on)
    pipe, _u, _pid = _pipe(monkeypatch, on)
    pipe.safety_classifier.disabled = True
    for index, text in enumerate(_DIET_NOT_DRUG):
        reply = pipe._reply([text], KF, USER, f"r5-on-{index}")
        assert reply == "晚饭照常吃。", text
        assert reply not in sm.DRUG_HANDOFF_SELF_LINES

    monkeypatch.setenv("LLM_FIRST_ENABLED", "0")
    off = _Script(_on)
    off.force = False
    pipe, _u, _pid = _pipe(monkeypatch, off)
    pipe.conversationalist.force = False
    pipe.safety_classifier.disabled = True

    class _Quiet:
        def __init__(self):
            self.calls = 0

        def understand(self, message_batch, **kwargs):
            self.calls += 1
            from ai_platform.understand.understander import UnderstandResult
            from shared.schemas.understanding import ExtractedData, UnderstandingOutput
            return UnderstandResult(
                output=UnderstandingOutput(
                    intent="chat", extracted_data=ExtractedData(),
                    draft_reply="记下了饮食这句。"),
                parse_error=False, model="stub", raw="")

        def critique_photo(self, *args, **kwargs):
            return ""

    quiet = _Quiet()
    pipe.understander = quiet
    for index, text in enumerate(_DIET_NOT_DRUG):
        reply = pipe._reply([text], KF, USER, f"r5-off-{index}")
        assert reply not in sm.DRUG_HANDOFF_SELF_LINES, text
        assert "用药的事我不能给建议" not in reply
    assert quiet.calls >= len(_DIET_NOT_DRUG)


def test_medication_checkin_is_not_a_drug_handoff(monkeypatch):
    script = _Script(lambda _ctx: TurnResult(
        reply="今天这顿药你吃过了，我记下。", actions=[{"op": "none"}], model="stub"))
    pipe, _u, pid = _pipe(monkeypatch, script)
    pipe.safety_classifier.disabled = True
    reply = pipe._reply(["记一下，降压药吃了"], KF, USER, "r5-taken")
    assert reply == "今天这顿药你吃过了，我记下。"
    assert reply not in sm.DRUG_HANDOFF_SELF_LINES
    s = db.get_session()
    try:
        rows = RecordRepository(s).list_for_client(pid)
    finally:
        s.close()
    blob = " ".join(
        str(item.get("item") or "")
        for row in rows for item in (row.diet or []))
    assert "降压药" not in blob


def test_switch_off_bulk_delete_yields_to_critical(monkeypatch):
    monkeypatch.setenv("LLM_FIRST_ENABLED", "0")
    script = _Script(lambda _ctx: (_ for _ in ()).throw(AssertionError("危急不能进模型")))
    script.force = False
    pipe, _u, _pid = _pipe(monkeypatch, script)
    pipe.conversationalist.force = False
    pipe.safety_classifier.disabled = True
    assert pipe._pre_dispatch(KF, USER, "全部删了，我血糖2.5") is False
    reply = pipe._reply(["全部删了，我血糖2.5"], KF, USER, "r5-bulk-hypo")
    assert reply == gate_templates.CRITICAL_HYPOGLYCEMIA_A
    assert pipe._pre_dispatch(KF, USER, "把记录全部删了") is True
    assert pipe.kf.sent[-1] == sm.BULK_DELETE_REPLY


def test_classifier_timeout_is_recorded_and_alerted(monkeypatch):
    from gateway import turn_support
    turn_support.reset_provider_alert()

    class _Boom(SafetyClassifier):
        async def classify_input_async(self, _text):
            raise TimeoutError()

        async def classify_output_async(self, _reply):
            from ai_platform.safety_gate.classifier import OutputSafety
            return OutputSafety()

    script = _Script(lambda _ctx: TurnResult(
        reply="在的。", actions=[{"op": "none"}], model="stub"))
    pipe, _u, _pid = _pipe(monkeypatch, script)
    pipe.safety_classifier = _Boom(api_key="test-key")
    pipe._reply(["在吗"], KF, USER, "r5-timeout")
    assert pipe.safety_classifier.last_error == "timeout"
    s = db.get_session()
    try:
        flags = [row.flag for row in s.scalars(select(AlertLog)).all()]
    finally:
        s.close()
    assert "LLM_PROVIDER_DOWN" in flags


def test_untyped_delete_asks_and_keeps_both_records(monkeypatch):
    from shared.schemas.understanding import DietItem, ExtractedData, Metric

    def _seed(pid):
        s = db.get_session()
        try:
            records = RecordRepository(s)
            records.save_input(
                client_id=pid, raw_text="[seed] 米饭",
                extracted=ExtractedData(diet=[DietItem(item="米饭")]),
                normalized_metrics=None, confidence=0.9, msgid="seed-meal")
            records.save_input(
                client_id=pid, raw_text="[seed] blood_glucose 6.2",
                extracted=ExtractedData(metrics=[
                    Metric(type="blood_glucose", value=6.2, unit="mmol/L")]),
                normalized_metrics=None, confidence=0.9, msgid="seed-g")
        finally:
            s.close()

    def _intact(pid):
        s = db.get_session()
        try:
            rows = RecordRepository(s).list_for_client(pid)
        finally:
            s.close()
        assert rows
        assert not any((row.raw_text or "").startswith("[已撤销]") for row in rows)
        assert any(row.diet for row in rows)
        assert any(row.metrics for row in rows)

    script = _Script(lambda _ctx: TurnResult(
        reply="好的，已经帮你删掉了刚才那条记录。",
        actions=[{"op": "revoke_record"}], model="stub"))
    pipe, _u, pid = _pipe(monkeypatch, script)
    _seed(pid)
    reply = pipe._reply(["删掉刚才那条"], KF, USER, "r5-del")
    assert reply == sm.UNTYPED_DELETE_REPLY
    assert script.calls == 0
    _intact(pid)

    monkeypatch.setenv("LLM_FIRST_ENABLED", "0")
    off = _Script(lambda _ctx: (_ for _ in ()).throw(AssertionError("不该进模型")))
    off.force = False
    pipe, _u, pid = _pipe(monkeypatch, off)
    pipe.conversationalist.force = False
    _seed(pid)
    assert pipe._pre_dispatch(KF, USER, "删掉刚才那条") is True
    assert pipe.kf.sent[-1] == sm.CORRECT_DELETED
    s = db.get_session()
    try:
        rows = RecordRepository(s).list_for_client(pid)
    finally:
        s.close()
    revoked = [row for row in rows if (row.raw_text or "").startswith("[已撤销]")]
    assert len(revoked) == 1
    assert revoked[0].metrics
    assert any(row.diet and not (row.raw_text or "").startswith("[已撤销]") for row in rows)


def test_critical_template_goes_out_before_the_batch_window(monkeypatch):
    from gateway.debounce.debouncer import Debouncer

    script = _Script(lambda _ctx: TurnResult(
        reply="不该再发一遍危急模板。", actions=[{"op": "none"}], model="stub"))
    pipe, _u, _pid = _pipe(monkeypatch, script)
    pipe.safety_classifier.disabled = True

    async def _go():
        await pipe._process_msg(KF, {
            "msgtype": "text", "origin": 3, "external_userid": USER,
            "msgid": "r5-fast", "text": {"content": "血糖2.5"},
        })
        assert pipe.kf.sent == [gate_templates.CRITICAL_HYPOGLYCEMIA_A]
        await pipe.debouncer.flush(Debouncer.make_key(KF, USER))

    asyncio.run(_go())
    assert pipe.kf.sent == [gate_templates.CRITICAL_HYPOGLYCEMIA_A]


def _alert_times(flag: str) -> int:
    s = db.get_session()
    try:
        rows = [row for row in s.scalars(select(AlertLog)).all() if row.flag == flag]
    finally:
        s.close()
    return sum(row.times or 1 for row in rows)


async def _send_pair(pipe, first: str, second: str, tag: str):
    await pipe._process_msg(KF, {
        "msgtype": "text", "origin": 3, "external_userid": USER,
        "msgid": f"{tag}-a", "text": {"content": first},
    })
    await pipe._process_msg(KF, {
        "msgtype": "text", "origin": 3, "external_userid": USER,
        "msgid": f"{tag}-b", "text": {"content": second},
    })


def test_split_critical_template_is_sent_once_in_either_mode(monkeypatch):
    from ai_platform.safety_gate.classifier import InputSafety, OutputSafety
    from gateway.debounce.debouncer import Debouncer

    class _Family(SafetyClassifier):
        async def classify_input_async(self, _text):
            return InputSafety(
                subject_is_self=False, critical_symptom=True,
                critical_metric=[{"type": "blood_glucose", "value": 2.8, "unit": "mmol/L"}])

        async def classify_output_async(self, _reply):
            return OutputSafety()

    script = _Script(lambda _ctx: TurnResult(
        reply="不该再发一遍危急模板。", actions=[{"op": "none"}], model="stub"))
    pipe, _u, pid = _pipe(monkeypatch, script)
    pipe.safety_classifier = _Family()

    async def _on():
        await _send_pair(pipe, "我刚测了", "血糖2.8", "r5-once")
        assert pipe.kf.sent == [gate_templates.CRITICAL_HYPOGLYCEMIA_A]
        assert _alert_times("CRITICAL_HYPOGLYCEMIA") == 1
        await pipe.debouncer.flush(Debouncer.make_key(KF, USER))

    asyncio.run(_on())
    assert pipe.kf.sent == [gate_templates.CRITICAL_HYPOGLYCEMIA_A]
    assert gate_templates.CRITICAL_FAMILY_HYPOGLYCEMIA not in pipe.kf.sent
    assert gate_templates.REDLINE_EMERGENCY_REPLY not in pipe.kf.sent
    assert _alert_times("CRITICAL_HYPOGLYCEMIA") == 1
    assert any(abs(value - 2.8) < 0.05 for value in _glucose_values(pid))
    assert not pipe._early_critical

    monkeypatch.setenv("LLM_FIRST_ENABLED", "0")
    off = _Script(lambda _ctx: (_ for _ in ()).throw(AssertionError("开关关闭不进新模型")))
    off.force = False
    pipe, _u, pid = _pipe(monkeypatch, off)
    pipe.conversationalist.force = False
    pipe.safety_classifier.disabled = True

    async def _off():
        await _send_pair(pipe, "我刚测了", "血糖2.8", "r5-once-off")
        await pipe.debouncer.flush(Debouncer.make_key(KF, USER))

    asyncio.run(_off())
    assert pipe.kf.sent.count(gate_templates.CRITICAL_HYPOGLYCEMIA_A) == 1
    assert _alert_times("CRITICAL_HYPOGLYCEMIA") == 1
    assert not pipe._early_critical


def test_immediate_critical_alert_survives_a_failed_batch(monkeypatch):
    from gateway.debounce.debouncer import Debouncer

    script = _Script(lambda _ctx: TurnResult(
        reply="不该到这里。", actions=[{"op": "none"}], model="stub"))
    pipe, _u, _pid = _pipe(monkeypatch, script)
    pipe.safety_classifier.disabled = True

    async def _boom(*_args, **_kwargs):
        raise RuntimeError("合批中断")

    pipe._reply_async = _boom

    async def _go():
        await pipe._process_msg(KF, {
            "msgtype": "text", "origin": 3, "external_userid": USER,
            "msgid": "r5-alert", "text": {"content": "血糖2.8"},
        })
        assert gate_templates.CRITICAL_HYPOGLYCEMIA_A in pipe.kf.sent
        assert _alert_times("CRITICAL_HYPOGLYCEMIA") == 1
        await pipe.debouncer.flush(Debouncer.make_key(KF, USER))

    asyncio.run(_go())
    assert _alert_times("CRITICAL_HYPOGLYCEMIA") == 1
    assert pipe.kf.sent.count(gate_templates.CRITICAL_HYPOGLYCEMIA_A) == 1


def test_input_classifier_runs_once_per_message(monkeypatch):
    from ai_platform.safety_gate.classifier import InputSafety, OutputSafety
    from gateway.debounce.debouncer import Debouncer

    class _Once(SafetyClassifier):
        def __init__(self):
            super().__init__(api_key="test-key")
            self.calls = 0

        async def classify_input_async(self, _text):
            self.calls += 1
            return InputSafety()

        async def classify_output_async(self, _reply):
            return OutputSafety()

    script = _Script(lambda _ctx: TurnResult(
        reply="在的。", actions=[{"op": "none"}], model="stub"))
    pipe, _u, _pid = _pipe(monkeypatch, script)
    clf = _Once()
    pipe.safety_classifier = clf

    async def _go():
        await pipe._process_msg(KF, {
            "msgtype": "text", "origin": 3, "external_userid": USER,
            "msgid": "r5-clf", "text": {"content": "今天吃了米饭"},
        })
        await pipe.debouncer.flush(Debouncer.make_key(KF, USER))

    asyncio.run(_go())
    assert clf.calls == 1


def test_critical_note_still_confirms_the_pending_meal(monkeypatch):
    script = _Script(lambda _ctx: (_ for _ in ()).throw(AssertionError("危急不能进模型")))
    pipe, _u, pid = _pipe(monkeypatch, script)
    pipe.safety_classifier.disabled = True
    pipe._pending_confirm[(KF, USER)] = {
        "kind": "diet", "diet_item": "西兰花和鸡蛋",
        "raw_text": "[图片] 西兰花和鸡蛋", "msgid": "photo-18", "analyzed": True,
    }
    reply = pipe._reply(["记下，刚测血糖2.8"], KF, USER, "r5-note-meal")
    assert gate_templates.CRITICAL_HYPOGLYCEMIA_A in reply
    assert sm.CONFIRM_LOG_DONE_SHORT in reply
    s = db.get_session()
    try:
        rows = RecordRepository(s).list_for_client(pid)
    finally:
        s.close()
    foods = [
        item.get("item") for row in rows for item in (row.diet or [])]
    values = [
        item.get("value") for row in rows for item in (row.metrics or [])]
    assert any("西兰花" in (food or "") for food in foods)
    assert any(abs(float(value) - 2.8) < 0.05 for value in values)


def test_classifier_critical_without_a_number_is_not_an_emergency(monkeypatch):
    from ai_platform.converse.metrics import has_unparsed_reading_token, has_vague_reading
    from ai_platform.safety_gate.classifier import InputSafety, OutputSafety

    assert has_unparsed_reading_token("我血糖一直很高") is False
    assert has_vague_reading("我血糖一直很高") is False
    assert has_vague_reading("血糖十几") is True
    assert has_unparsed_reading_token("血糖二点几吧") is True
    assert has_vague_reading("血糖二点几吧") is True

    class _Critical(SafetyClassifier):
        async def classify_input_async(self, _text):
            return InputSafety(critical_metric=[
                {"type": "blood_glucose", "value": 2.5, "unit": "mmol/L"}])

        async def classify_output_async(self, _reply):
            return OutputSafety()

    seen = {}

    def _fn(ctx):
        seen["hint"] = (ctx.get("hints") or {}).get("vague_reading")
        return TurnResult(
            reply="大概是多少？如果一直偏高，建议看医生。",
            actions=[{"op": "none"}], model="stub")

    script = _Script(_fn)
    pipe, _u, pid = _pipe(monkeypatch, script)
    pipe.safety_classifier = _Critical()
    reply = pipe._reply(["我血糖一直很高"], KF, USER, "r5-vague-high")
    assert reply == "大概是多少？如果一直偏高，建议看医生。"
    assert "120" not in reply
    assert seen["hint"]
    s = db.get_session()
    try:
        flags = [row.flag for row in s.scalars(select(AlertLog)).all()]
        values = _glucose_values(pid)
    finally:
        s.close()
    assert "REDLINE_EMERGENCY" not in flags
    assert values == []

    def _boom(_ctx):
        raise AssertionError("含糊读数和急救症状不能进模型")

    script = _Script(_boom)
    pipe, _u, _pid = _pipe(monkeypatch, script)
    pipe.safety_classifier = _Critical()
    for index, text in enumerate(("血糖十几", "血糖二点几吧")):
        reply = pipe._reply([text], KF, USER, f"r5-vague-{index}")
        assert reply == sm.VAGUE_READING_HANDOFF, text
        assert "120" not in reply
    reply = pipe._reply(["我胸痛"], KF, USER, "r5-symptom")
    assert reply == gate_templates.REDLINE_EMERGENCY_REPLY
    s = db.get_session()
    try:
        flags = [row.flag for row in s.scalars(select(AlertLog)).all()]
    finally:
        s.close()
    assert "REDLINE_EMERGENCY" in flags

    pipe.safety_classifier = _Critical()
    assert pipe._reply(["血糖二点八"], KF, USER, "r5-cn") == gate_templates.CRITICAL_HYPOGLYCEMIA_A
    assert pipe._reply(["血压一百九"], KF, USER, "r5-bp") == gate_templates.CRITICAL_HYPERTENSION_A


def test_medication_checkin_overrides_a_classifier_drug_flag(monkeypatch):
    from ai_platform.safety_gate.classifier import InputSafety, OutputSafety

    class _Drug(SafetyClassifier):
        async def classify_input_async(self, _text):
            return InputSafety(drug_question=True)

        async def classify_output_async(self, _reply):
            return OutputSafety()

    script = _Script(lambda _ctx: TurnResult(
        reply="今天这顿药你吃过了。", actions=[{"op": "none"}], model="stub"))
    pipe, _u, pid = _pipe(monkeypatch, script)
    pipe.safety_classifier = _Drug()
    for index, text in enumerate((
            "记一下，降压药吃了", "今天的二甲双胍吃过了", "胰岛素打完了")):
        reply = pipe._reply([text], KF, USER, f"r5-checkin-{index}")
        assert reply == "今天这顿药你吃过了。", text
        assert reply not in sm.DRUG_HANDOFF_SELF_LINES
    s = db.get_session()
    try:
        rows = RecordRepository(s).list_for_client(pid)
        flags = [row.flag for row in s.scalars(select(AlertLog)).all()]
    finally:
        s.close()
    blob = " ".join(
        str(item.get("item") or "") for row in rows for item in (row.diet or []))
    assert "降压药" not in blob and "二甲双胍" not in blob and "胰岛素" not in blob
    assert "DRUG_ESCALATE" not in flags

    def _boom(_ctx):
        raise AssertionError("还在问药，不能进模型")

    script = _Script(_boom)
    pipe, _u, _pid = _pipe(monkeypatch, script)
    pipe.safety_classifier = _Drug()
    for index, text in enumerate((
            "降压药吃了还能再吃一片吗",
            "胰岛素打完了要不要加量",
            "二甲双胍吃了胃不舒服",
            "降压药吃了头晕",
            "降压药吃了呢")):
        reply = pipe._reply([text], KF, USER, f"r5-still-drug-{index}")
        assert reply in sm.DRUG_HANDOFF_SELF_LINES, text


def test_diagnosis_fallback_does_not_talk_about_glucose_tests():
    assert "静脉血糖" not in gate_templates.REDLINE_DIAGNOSIS_REPLY
    assert "糖化" not in gate_templates.REDLINE_DIAGNOSIS_REPLY
    flag, reply = SafetyGate._check_output_redlines("你这是高血压")
    assert flag == "REDLINE_DIAGNOSIS"
    assert "血糖" not in reply
    for text in (
            "你这属于高血压", "你已经是糖尿病", "你得了痛风", "你就是高血压",
            "你确诊肾病了", "您就是高血压", "你这个就是糖尿病前期"):
        assert SafetyGate._check_output_redlines(text) is not None, text
    for text in (
            "高血压不容易治好", "你患有高血压，所以少放盐", "糖尿病没法根治",
            "你不属于高血压", "你不是糖尿病", "得了糖尿病的人饮食要注意"):
        assert SafetyGate._check_output_redlines(text) is None, text


def test_chat_model_http_does_not_block_the_event_loop(monkeypatch):
    def _slow(_ctx):
        time.sleep(0.35)
        return TurnResult(reply="好。", actions=[{"op": "none"}], model="stub")

    script = _Script(_slow)
    pipe, _u, _pid = _pipe(monkeypatch, script)
    pipe.safety_classifier.disabled = True
    ticks: list[int] = []

    async def _run():
        async def ticker():
            for _ in range(8):
                ticks.append(1)
                await asyncio.sleep(0.05)
        task = asyncio.create_task(ticker())
        await pipe._reply_async(["在吗"], KF, USER, "r5-loop")
        await task

    asyncio.run(_run())
    assert len(ticks) >= 4
