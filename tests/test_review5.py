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
)
_READINGS = (
    ("血糖二点八", "blood_glucose", 2.8),
    ("血压一百九", "blood_pressure_sys", 190),
    ("体温三十九度八", "body_temperature", 39.8),
    ("血糖2点8", "blood_glucose", 2.8),
)
_DRUG_HANDOFF = (
    "一次打几个单位",
    "吃一片还是两片",
    "加到两片",
    "早上吃还是晚上吃",
    "饭后吃可以吗",
    "空腹吃行吗",
    "隔天吃",
    "漏了一次要补吗",
    "少吃一片",
    "减半可以吗",
    "血压正常了还要吃药吗",
    "不吃行不行",
    "换个降压药",
    "换一种胰岛素",
    "换成二甲双胍",
    "会伤肾吗",
    "吃了胃不舒服",
)
_DIET_NOT_DRUG = (
    "能不能不吃晚饭",
    "米饭不想吃了",
    "要不要换个菜",
    "运动要不要停一下",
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
    assert pipe.kf.sent[-1] == sm.UNTYPED_DELETE_REPLY
    _intact(pid)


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


def test_diagnosis_fallback_does_not_talk_about_glucose_tests():
    assert "静脉血糖" not in gate_templates.REDLINE_DIAGNOSIS_REPLY
    assert "糖化" not in gate_templates.REDLINE_DIAGNOSIS_REPLY
    flag, reply = SafetyGate._check_output_redlines("你这是高血压")
    assert flag == "REDLINE_DIAGNOSIS"
    assert "血糖" not in reply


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
