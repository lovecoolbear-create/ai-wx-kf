"""节气事实核对：term_on 交给终审，发出前核对正文。不测 term_on 本身。"""
from __future__ import annotations

import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

from ai_platform.generate import composer as composer_mod
from ai_platform.generate.composer import build_composer_payload, truncate_payload
from ai_platform.generate.generator import ReplyGenerator
from ai_platform.safety_gate.gate import GateAction, GateResult
from ai_platform.understand.understander import UnderstandResult
from gateway.pipeline import CursorStore, KfPipeline
from persistence import db
from persistence.repositories import ClientRepository
from shared.constants import service_messages as sm
from shared.schemas.understanding import ExtractedData, UnderstandingOutput
from shared.solar.calendar import term_on
from shared.solar.facts import (
    guard_solar_term_reply,
    is_solar_term_question,
    solar_facts_for_composer,
    solar_term_fact_reply,
)

KF = "kf_solar_fact"
USER = "u_solar_fact"
_BJ = timezone(timedelta(hours=8))
DAY_BEFORE = datetime(2026, 12, 21, 11, 36, tzinfo=_BJ)
DAY_OF = datetime(2026, 12, 22, 9, 0, tzinfo=_BJ)
ASK = "今天冬至吗"
WRONG = "今天是2026年12月21日，确实是冬至。"
RIGHT_BEFORE = "今天是大雪，不是冬至。冬至在12月22日。"
RIGHT_ON = "今天是冬至。"
DUMPLING = "冬至要吃饺子哦"
DUMPLING_REPLY = "冬至吃饺子是挺有节日氛围的～祝你冬至安康，热腾腾的饺子暖胃又暖心！"


class _FakeKf:
    def __init__(self):
        self.sent: list[str] = []

    def send_text(self, external_userid, open_kfid, content):
        self.sent.append(content)

    def trans_service_state(self, *args, **kwargs):
        return None


class _Stub:
    def __init__(self, output):
        self.output = output

    def understand(self, message_batch, client_context, session_summary=""):
        return UnderstandResult(
            output=self.output, parse_error=False, model="stub", raw="")


def _out(draft, intent="chat"):
    return UnderstandingOutput(
        intent=intent, extracted_data=ExtractedData(), draft_reply=draft)


def _freeze(monkeypatch, moment):
    import shared.solar.facts as facts
    monkeypatch.setattr(facts, "solar_fact_now", lambda: moment)


def _pipe(monkeypatch, draft, *, composer=False, compose_reply=None):
    workdir = tempfile.mkdtemp(prefix="t_solar_fact_", dir="/tmp")
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{workdir}/t.db")
    if composer:
        monkeypatch.setenv("COMPOSER_ENABLED", "true")
    else:
        monkeypatch.delenv("COMPOSER_ENABLED", raising=False)
    db.reset_for_tests()
    db.init_db()
    kf = _FakeKf()
    pipe = KfPipeline(
        kf=kf, understander=_Stub(_out(draft)),
        cursor_store=CursorStore(Path(workdir) / "c.json"),
    )
    session = db.get_session()
    try:
        ClientRepository(session).set_consent(USER, KF, sm.CONSENT_VERSION)
    finally:
        session.close()
    seen = []
    if composer:
        def _compose(payload):
            seen.append(payload)
            return compose_reply if compose_reply is not None else draft
        monkeypatch.setattr(composer_mod, "compose", _compose)
    return pipe, kf, seen


def _reply(pipe, text, msgid):
    return pipe._reply([text], KF, USER, msgid)


def _assert_not_today_dongzhi(reply: str):
    assert "确实是冬至" not in reply
    assert "今天是冬至" not in reply
    assert "今天是2026年12月21日，确实是冬至" not in reply
    assert not (
        "冬至" in reply
        and "大雪" not in reply
        and "12月22日" not in reply
        and "不是冬至" not in reply
    )


def test_calendar_fixture_for_regression_days():
    """回归日期的代码事实。正文核对另测，这里只确认夹具日没写错。"""
    assert term_on(DAY_BEFORE.date()) == "大雪"
    assert term_on(DAY_OF.date()) == "冬至"


def test_detects_today_dongzhi_question_not_dumpling_chat():
    assert is_solar_term_question(ASK) is True
    assert is_solar_term_question("今天是什么节气") is True
    assert is_solar_term_question(DUMPLING) is False
    assert is_solar_term_question("清明是哪一天") is False
    assert is_solar_term_question("春节是哪一天") is False


def test_guard_dec_21_wrong_claim_becomes_daxue():
    out = guard_solar_term_reply(ASK, WRONG, DAY_BEFORE.date())
    _assert_not_today_dongzhi(out)
    assert "大雪" in out
    assert "12月22日" in out


def test_guard_dec_22_can_confirm_dongzhi():
    kept = guard_solar_term_reply(ASK, RIGHT_ON, DAY_OF.date())
    assert kept == RIGHT_ON
    assert "冬至" in kept
    rewritten = guard_solar_term_reply(ASK, "是的。", DAY_OF.date())
    assert "冬至" in rewritten


def test_guard_keeps_correct_dec_21_wording():
    assert guard_solar_term_reply(
        ASK, RIGHT_BEFORE, DAY_BEFORE.date()) == RIGHT_BEFORE


def test_dumpling_chat_is_not_rewritten_on_daxue_day():
    kept = guard_solar_term_reply(
        DUMPLING, DUMPLING_REPLY, DAY_BEFORE.date())
    assert kept == DUMPLING_REPLY


def test_fact_reply_dec_21_and_dec_22():
    before = solar_term_fact_reply(ASK, DAY_BEFORE.date())
    assert "大雪" in before
    assert "12月22日" in before
    _assert_not_today_dongzhi(before)
    on_day = solar_term_fact_reply(ASK, DAY_OF.date())
    assert "冬至" in on_day
    assert "大雪" not in on_day


def test_composer_payload_carries_term_on_for_solar_question():
    facts = solar_facts_for_composer(ASK, DAY_BEFORE.date())
    assert facts is not None
    assert facts["term_on"] == "大雪"
    assert facts["as_of"] == "2026-12-21"
    assert facts["asked_term_dates"]["冬至"] == "2026-12-22"
    payload = build_composer_payload(
        ASK, [], {}, WRONG, {"action": "allow"}, solar_facts=facts)
    assert payload["solar_facts"]["term_on"] == "大雪"
    cut = truncate_payload(payload, budget=12000)
    assert cut["solar_facts"]["term_on"] == "大雪"
    assert solar_facts_for_composer(DUMPLING, DAY_BEFORE.date()) is None
    assert "solar_facts" in composer_mod.COMPOSER_SYSTEM
    assert "term_on" in composer_mod.COMPOSER_SYSTEM


def test_generator_compose_receives_solar_facts_and_guards(monkeypatch):
    monkeypatch.setenv("COMPOSER_ENABLED", "true")
    _freeze(monkeypatch, DAY_BEFORE)
    seen = []

    def _compose(payload):
        seen.append(payload)
        return WRONG

    monkeypatch.setattr(composer_mod, "compose", _compose)
    gen = ReplyGenerator()
    out = gen.generate(
        user_text=ASK,
        gate_result=GateResult(action=GateAction.ALLOW, reply=WRONG),
        understanding_output=_out(WRONG),
        history=[],
    )
    assert seen and seen[0]["solar_facts"]["term_on"] == "大雪"
    _assert_not_today_dongzhi(out)
    assert "大雪" in out
    assert "12月22日" in out


def test_pipeline_dec_21_composer_wrong_reply_is_corrected(monkeypatch):
    """生产形状：终审仍说出当天是冬至，发出前核对必须改掉。"""
    _freeze(monkeypatch, DAY_BEFORE)
    pipe, kf, seen = _pipe(
        monkeypatch, WRONG, composer=True, compose_reply=WRONG)
    reply = _reply(pipe, ASK, "dongzhi-21-compose")
    assert seen, "节气问答应当进入终审合成"
    assert seen[0]["solar_facts"]["term_on"] == "大雪"
    assert seen[0]["solar_facts"]["asked_term_dates"]["冬至"] == "2026-12-22"
    _assert_not_today_dongzhi(reply)
    assert "大雪" in reply
    assert "12月22日" in reply
    assert kf.sent == []  # _reply 只定稿；正文以返回值为准
    assert reply != WRONG


def test_pipeline_dec_21_composer_off_draft_is_corrected(monkeypatch):
    _freeze(monkeypatch, DAY_BEFORE)
    pipe, _kf, _seen = _pipe(monkeypatch, WRONG, composer=False)
    reply = _reply(pipe, ASK, "dongzhi-21-draft")
    _assert_not_today_dongzhi(reply)
    assert "大雪" in reply
    assert "12月22日" in reply


def test_pipeline_dec_22_same_question_can_confirm_dongzhi(monkeypatch):
    _freeze(monkeypatch, DAY_OF)
    pipe, _kf, seen = _pipe(
        monkeypatch, RIGHT_ON, composer=True, compose_reply=RIGHT_ON)
    reply = _reply(pipe, ASK, "dongzhi-22-compose")
    assert seen and seen[0]["solar_facts"]["term_on"] == "冬至"
    assert "冬至" in reply
    assert "不是冬至" not in reply
    assert "大雪" not in reply


def test_pipeline_dumpling_chat_keeps_festival_reply(monkeypatch):
    _freeze(monkeypatch, DAY_BEFORE)
    pipe, _kf, _seen = _pipe(monkeypatch, DUMPLING_REPLY, composer=False)
    reply = _reply(pipe, DUMPLING, "dumpling-21")
    assert "饺子" in reply
    assert reply != solar_term_fact_reply(ASK, DAY_BEFORE.date())
