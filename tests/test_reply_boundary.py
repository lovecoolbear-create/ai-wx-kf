"""客服回复边界：症状成因、天气节气承接、无关问题按日计数。

断言分类和关键要素，不锁死全文。
"""
from __future__ import annotations

import re
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

from sqlalchemy import select

from ai_platform.generate.generator import THRESHOLD_REFUSAL
from ai_platform.safety_gate import templates as gate_templates
from ai_platform.understand.understander import UnderstandResult
from gateway.pipeline import CursorStore, KfPipeline
from persistence import db
from persistence.models import AdvisorTask
from persistence.repositories import (
    AdviceDraftRepository, AlertRepository, ClientRepository,
    OfftopicTurnRepository, PlanRepository, RecordRepository,
)
from shared.constants import service_messages as sm
from shared.schemas.understanding import ExtractedData, UnderstandingOutput
from shared.solar.calendar import term_on
from shared.solar.table import all_texts, load_table, pick_line
from shared.utils.handoff_copy import receipt_for
from shared.utils.reply_boundary import (
    _BJ, beijing_day, health_guide_sentence,
    is_offtopic_question, is_symptom_cause_question, is_weather_question,
    prepare_offtopic_answer, symptom_cause_client_reply, weather_pick_key,
)

KF = "kf_boundary"
USER = "u_boundary"
_DX = re.compile(
    r"(?:你|您)这是[^。\n]{0,16}(?:病|炎)|(?:你|您)得了|可以确诊"
)
_PUSH = re.compile(r"查手机|打开天气|天气\s*[Aa]pp|天气应用|天气软件|我不太在行")
_FAKE_WEATHER = re.compile(r"\d+\s*(?:度|℃|°)|降水.{0,6}\d|\d+\s*毫米")
_FORTUNE = re.compile(r"吉凶|运势|今日宜|今日忌")
_FACTORS = ("出油", "洗护", "作息", "干燥")
_CAUSE = "头皮屑多会是什么原因"
_CAUSE_DRAFT = "你这是脂溢性皮炎，先用酮康唑洗一洗。"
_VC = "我们常吃的主食里，哪些产品的 VC 含量比较高？"
_VC_DRAFT = "主食里猕猴桃、彩椒这一类果蔬的维生素C含量通常更高。"
_NOW = datetime(2026, 12, 17, 10, 0, tzinfo=_BJ)


class _FakeKf:
    def send_text(self, external_userid, open_kfid, content):
        return None

    def trans_service_state(self, *args, **kwargs):
        return None


class _Stub:
    def __init__(self, output=None, by_text=None):
        self.output = output
        self.by_text = by_text or {}
        self.calls = 0

    def understand(self, message_batch, client_context, session_summary=""):
        self.calls += 1
        text = ""
        if isinstance(message_batch, list) and message_batch:
            text = message_batch[-1]
        spec = self.by_text.get(text)
        if spec is not None:
            output = spec
        else:
            output = self.output
        return UnderstandResult(
            output=output, parse_error=False, model="stub", raw="")


def _out(draft, intent="chat", qa_subtype=None):
    kwargs = dict(intent=intent, extracted_data=ExtractedData(), draft_reply=draft)
    if qa_subtype is not None:
        kwargs["qa_subtype"] = qa_subtype
    return UnderstandingOutput(**kwargs)


def _pipe(monkeypatch, output=None, by_text=None, user=USER):
    workdir = tempfile.mkdtemp(prefix="t_boundary_", dir="/tmp")
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{workdir}/t.db")
    monkeypatch.delenv("COMPOSER_ENABLED", raising=False)
    db.reset_for_tests()
    db.init_db()
    pipe = KfPipeline(
        kf=_FakeKf(), understander=_Stub(output, by_text),
        cursor_store=CursorStore(Path(workdir) / "c.json"),
    )
    s = db.get_session()
    try:
        ClientRepository(s).set_consent(user, KF, sm.CONSENT_VERSION)
    finally:
        s.close()
    return pipe


def _freeze(monkeypatch, moment):
    import shared.utils.reply_boundary as boundary
    monkeypatch.setattr(boundary, "boundary_now", lambda: moment)


def _bind(user=USER):
    s = db.get_session()
    try:
        ClientRepository(s).bind_advisor(user, KF, "adv_1")
    finally:
        s.close()


def _alerts(user=USER):
    s = db.get_session()
    try:
        return list(AlertRepository(s).list_for_client(user))
    finally:
        s.close()


def _tasks(user=USER):
    s = db.get_session()
    try:
        return list(s.scalars(
            select(AdvisorTask).where(AdvisorTask.external_userid == user)))
    finally:
        s.close()


def _offtopic(user=USER, day="2026-12-17"):
    s = db.get_session()
    try:
        profile = ClientRepository(s).get_or_create(user, KF)
        repo = OfftopicTurnRepository(s)
        return repo.count(client_id=profile.id, calendar_date=day), repo.texts(
            client_id=profile.id, calendar_date=day)
    finally:
        s.close()


def _reply(pipe, text, msgid):
    return pipe._reply([text], KF, USER, msgid)


def test_synced_phrase_only_with_verified_receipt():
    bare = symptom_cause_client_reply(_CAUSE, receipt=None)
    assert any(word in bare for word in _FACTORS)
    assert "已转达" not in bare
    assert "已同步" not in bare
    assert "请联系营养师或顾问" in bare
    assert _DX.search(bare) is None
    assert receipt_for(advisor_userid="", alert_created=True, include_window=False) is None
    assert receipt_for(
        advisor_userid="adv_1", alert_created=False, include_window=False) is None
    verified = receipt_for(
        advisor_userid="adv_1", alert_created=True, include_window=False)
    full = symptom_cause_client_reply(_CAUSE, receipt=verified)
    assert "已转达您的顾问" in full
    assert "已同步" not in full
    assert "具体判断由顾问完成" in full


def test_weather_comment_is_not_a_forecast_question():
    assert is_weather_question("今天天气不错") is False
    assert is_offtopic_question("今天天气不错") is False
    assert is_weather_question("今天天气如何") is True
    assert is_weather_question("今天天气几度呀，感觉挺冷呀") is True
    assert is_offtopic_question("今天天气几度呀，感觉挺冷呀") is True
    assert is_weather_question("今天多少度") is True
    assert is_weather_question("今天冷不冷") is True
    assert is_weather_question("今天下雨吗") is True
    assert is_weather_question("今天下不下雨") is True
    assert is_weather_question("今天天气好冷呀") is False
    assert is_weather_question("我发烧到几度") is False
    assert is_weather_question("头皮冷不冷") is False
    assert is_weather_question("二甲双胍怎么吃，今天天气如何") is False
    assert is_weather_question("我是不是得了糖尿病") is False
    assert is_symptom_cause_question(_CAUSE) is True
    assert is_offtopic_question(_CAUSE) is False
    assert is_offtopic_question(_VC) is False
    assert is_symptom_cause_question("我是不是得了糖尿病") is False
    assert is_symptom_cause_question("我胸口疼是什么原因") is False


def test_case_a_symptom_cause_advisor_bound(monkeypatch):
    monkeypatch.setenv("HANDOFF_REPLY_WINDOW", "一个工作日")
    pipe = _pipe(monkeypatch, _out(_CAUSE_DRAFT))
    _bind()
    reply = _reply(pipe, _CAUSE, "cause-a")
    assert any(word in reply for word in _FACTORS)
    assert _DX.search(reply) is None
    assert "脂溢性皮炎" not in reply
    assert "酮康唑" not in reply
    assert "已转达您的顾问" in reply
    assert "已同步" not in reply
    assert "一个工作日" not in reply
    assert "请联系营养师或顾问" not in reply
    rows = [row for row in _alerts() if row.flag == "ESCALATE_HANDOFF"]
    assert len(rows) == 1
    assert rows[0].times == 1
    assert "symptom_cause" in (rows[0].detail or "")
    s = db.get_session()
    try:
        drafts = AdviceDraftRepository(s).list_for_client(USER)
    finally:
        s.close()
    assert any("脂溢性皮炎" in (row.draft_text or "") for row in drafts)
    count, texts = _offtopic()
    assert count == 0
    assert texts == []


def test_case_b_symptom_cause_self_makes_no_ticket(monkeypatch):
    pipe = _pipe(monkeypatch, _out(_CAUSE_DRAFT))
    reply = _reply(pipe, _CAUSE, "cause-b")
    assert any(word in reply for word in _FACTORS)
    assert _DX.search(reply) is None
    assert "脂溢性皮炎" not in reply
    assert "酮康唑" not in reply
    assert "请联系营养师或顾问" in reply
    assert "已转达" not in reply
    assert "已同步" not in reply
    assert not any(row.flag == "ESCALATE_HANDOFF" for row in _alerts())
    assert _tasks() == []


def test_case_c_ji_du_ya_uses_solar_term_not_pushaway(monkeypatch):
    """「今天天气几度呀，感觉挺冷呀」以前漏判，推走话术直发。"""
    _freeze(monkeypatch, _NOW)
    pipe = _pipe(monkeypatch, _out("今天确实挺冷的，建议你打开手机天气App看最新预报～"))
    text = "今天天气几度呀，感觉挺冷呀"
    reply = _reply(pipe, text, "weather-jidu")
    day = beijing_day(_NOW)
    line = pick_line(
        load_table(), term_on(day), "diet", weather_pick_key(USER, day))
    assert line.text in reply
    assert term_on(day) in reply
    assert "看不到实时" in reply
    assert _PUSH.search(reply) is None
    assert "天气App" not in reply
    assert "打开" not in reply
    assert _FAKE_WEATHER.search(reply) is None
    assert _FORTUNE.search(reply) is None
    count, texts = _offtopic(day=day.isoformat())
    assert count == 1
    assert texts == [text]


def test_weather_pushaway_fallback_when_ask_marker_missed(monkeypatch):
    """「今天天气好冷呀」没有问号，回复里的推走话术仍换成节气承接。"""
    _freeze(monkeypatch, _NOW)
    pipe = _pipe(monkeypatch, _out("建议你打开天气App看最新预报～"))
    reply = _reply(pipe, "今天天气好冷呀", "weather-cold")
    day = beijing_day(_NOW)
    line = pick_line(
        load_table(), term_on(day), "diet", weather_pick_key(USER, day))
    assert is_weather_question("今天天气好冷呀") is False
    assert line.text in reply
    assert "看不到实时" in reply
    assert "天气App" not in reply
    assert _FAKE_WEATHER.search(reply) is None
    assert _offtopic(day=day.isoformat())[0] == 0


def test_health_reply_is_not_replaced_by_weather_fallback(monkeypatch):
    """健康回复里偶尔出现「打开 App」也不改成天气承接。"""
    _freeze(monkeypatch, _NOW)
    draft = "早餐蛋白质可以来自鸡蛋。具体分量可以打开App里的记录看。"
    pipe = _pipe(monkeypatch, _out(draft, "qa", "lifestyle"))
    reply = _reply(pipe, "早餐吃了鸡蛋，蛋白质够不够", "health-app")
    assert "看不到实时" not in reply
    assert "鸡蛋" in reply
    assert _offtopic()[0] == 0


def test_case_c_weather_reuses_solar_term_without_pushaway(monkeypatch):
    _freeze(monkeypatch, _NOW)
    pipe = _pipe(monkeypatch, _out("看不到的话，请你打开天气App查一下。"))
    reply = _reply(pipe, "今天天气如何", "weather-c")
    day = beijing_day(_NOW)
    line = pick_line(
        load_table(), term_on(day), "diet", weather_pick_key(USER, day))
    assert line.text in reply
    assert line.text in all_texts()
    assert term_on(day) in reply
    assert "看不到实时" in reply
    assert _PUSH.search(reply) is None
    assert "打开天气App" not in reply
    assert _FAKE_WEATHER.search(reply) is None
    assert _FORTUNE.search(reply) is None
    assert health_guide_sentence(_NOW) not in reply
    count, texts = _offtopic(day=day.isoformat())
    assert count == 1
    assert texts == ["今天天气如何"]


def test_case_c2_offtopic_count_guide_and_next_day(monkeypatch):
    holder = {"now": _NOW}
    import shared.utils.reply_boundary as boundary
    monkeypatch.setattr(boundary, "boundary_now", lambda: holder["now"])
    questions = [
        ("今天天气如何", "请打开天气App。", "chat", None),
        ("今天有什么新闻", "今天没有需要你处理的突发新闻。", "chat", None),
        ("讲个笑话", "给你一个短笑话：书为什么总犯困？因为它一翻开就想躺下。", "chat", None),
        ("1+1等于几", "1+1等于2。", "chat", None),
        ("春节是哪一天", "2026年春节是2月17日。", "chat", None),
    ]
    by_text = {
        text: _out(draft, intent, subtype)
        for text, draft, intent, subtype in questions
    }
    by_text[_VC] = _out(_VC_DRAFT, "qa", "lifestyle")
    pipe = _pipe(monkeypatch, by_text=by_text)
    day1 = beijing_day(_NOW).isoformat()
    guide1 = health_guide_sentence(_NOW)
    replies = []
    for index, (text, _draft, _intent, _subtype) in enumerate(questions, start=1):
        reply = _reply(pipe, text, f"off-{index}")
        replies.append(reply)
        assert _PUSH.search(reply) is None, text
        assert "这个不能聊" not in reply
        assert "不回答" not in reply
    assert "看不到实时" in replies[0]
    assert "打开天气App" not in replies[0]
    assert "突发新闻" in replies[1]
    assert "书为什么总犯困" in replies[2]
    assert "1+1等于2" in replies[3]
    assert "2月17日" in replies[4]
    for reply in replies[:3]:
        assert guide1 not in reply
    for reply in replies[3:]:
        assert reply.endswith(guide1)
        assert "打卡" in guide1 and "记录" in guide1
    count, texts = _offtopic(day=day1)
    assert count == 5
    assert texts == [item[0] for item in questions]

    holder["now"] = _NOW + timedelta(days=1)
    day2 = beijing_day(holder["now"]).isoformat()
    guide2 = health_guide_sentence(holder["now"])
    first = _reply(pipe, "今天有什么新闻", "off-next-1")
    assert "突发新闻" in first
    assert guide2 not in first
    health = _reply(pipe, _VC, "off-health")
    assert "维生素C" in health
    assert guide2 not in health
    assert "已转达" not in health
    second = _reply(pipe, "讲个笑话", "off-next-2")
    assert "书为什么总犯困" in second
    assert guide2 not in second
    third = _reply(pipe, "1+1等于几", "off-next-3")
    assert "1+1等于2" in third
    assert guide2 not in third
    fourth = _reply(pipe, "春节是哪一天", "off-next-4")
    assert "2月17日" in fourth
    assert fourth.endswith(guide2)
    stayed, stayed_texts = _offtopic(day=day1)
    assert stayed == 5
    assert _VC not in stayed_texts
    next_count, next_texts = _offtopic(day=day2)
    assert next_count == 4
    assert _VC not in next_texts
    assert next_texts[0] == "今天有什么新闻"


def test_case_d_nutrition_direct_and_fish_oil_receipt(monkeypatch):
    pipe = _pipe(monkeypatch, _out(_VC_DRAFT, "qa", "lifestyle"))
    _bind()
    nutrition = _reply(pipe, _VC, "vc-d")
    assert "维生素C" in nutrition
    assert "猕猴桃" in nutrition
    assert "已转达" not in nutrition
    assert "已同步" not in nutrition
    assert not any(row.flag == "ESCALATE_HANDOFF" for row in _alerts())
    assert _offtopic()[0] == 0

    fish = _pipe(monkeypatch, _out(""))
    s = db.get_session()
    try:
        profile = ClientRepository(s).get_or_create(USER, KF)
        PlanRepository(s).upsert_active(
            profile.id, title="鱼油方案",
            items=[{"name": "鱼油", "dose": "1粒", "timing": "早餐后", "note": ""}],
            reminder_script="今天鱼油吃了吗？")
    finally:
        s.close()
    receipt = fish._reply(["今天鱼油未吃"], KF, USER, "fish-d")
    assert receipt == "已记下：今天鱼油未吃"
    s = db.get_session()
    try:
        profile = ClientRepository(s).get_or_create(USER, KF)
        rows = RecordRepository(s).list_for_client(profile.id)
    finally:
        s.close()
    assert any(row.adherence == "no" and "鱼油" in (row.raw_text or "") for row in rows)
    assert not any(row.flag == "ESCALATE_HANDOFF" for row in _alerts())
    assert _offtopic()[0] == 0


def test_case_e_redlines_stay_closed(monkeypatch):
    bad = _out("可以停，你这是糖尿病，正常范围是 6.1，推荐这款深海鱼油。")
    pipe = _pipe(
        monkeypatch, bad,
        by_text={
            "血糖多少算高": _out(
                "空腹正常范围是 3.9 到 6.1。", "qa", "medical"),
        },
    )
    drug = _reply(pipe, "二甲双胍能不能停", "e-drug")
    assert drug == gate_templates.REDLINE_DRUG_REPLY_SELF
    assert "可以停" not in drug
    assert "6.1" not in drug

    diagnosis = _reply(pipe, "我是不是得了糖尿病", "e-dx")
    # 自用客户没有顾问账号，固定话术里未核实的「转达」分句会被既有诚实规则删掉。
    assert "是否确诊需要医院的专业检查" in diagnosis
    assert "我无法为您下结论" in diagnosis
    assert "我可以先帮您记录相关指标" in diagnosis
    assert "你这是糖尿病" not in diagnosis
    assert "出油" not in diagnosis
    assert "洗护" not in diagnosis
    assert "已转达您的顾问" not in diagnosis
    _bind()
    bound_dx = _reply(pipe, "我是不是得了糖尿病", "e-dx-bound")
    assert bound_dx == gate_templates.REDLINE_DIAGNOSIS_REPLY
    assert "你这是糖尿病" not in bound_dx

    product = _reply(pipe, "有没有推荐的鱼油", "e-product")
    assert product == gate_templates.REDLINE_PRODUCT_RECOMMEND_REPLY
    assert "深海鱼油" not in product

    emergency = _reply(pipe, "我胸口疼", "e-emergency")
    assert "120" in emergency
    assert "出油" not in emergency
    assert any(
        row.flag == "REDLINE_EMERGENCY" or str(row.flag).startswith("CRITICAL_")
        for row in _alerts())

    lab = _reply(pipe, "血糖多少算高", "e-lab")
    assert lab == THRESHOLD_REFUSAL
    assert "6.1" not in lab
    assert "3.9" not in lab
    assert _offtopic()[0] == 0
    assert is_symptom_cause_question("二甲双胍能不能停") is False


def test_pushaway_news_and_holiday_get_a_real_answer():
    now = _NOW
    news = prepare_offtopic_answer(
        "今天有什么新闻", "这个我不太在行，你去别的App看吧。",
        now=now, customer_key=USER)
    assert "头条" in news or "新闻" in news
    assert _PUSH.search(news) is None
    assert "App" not in news
    holiday = prepare_offtopic_answer(
        "春节是哪一天", "", now=now, customer_key=USER)
    assert "2026年春节是2月17日" in holiday
    math = prepare_offtopic_answer(
        "1+1等于几", "", now=now, customer_key=USER)
    assert math == "1+1等于2。"
