"""体重/体征曲线走已有的签名 /h5/trend，不进模型，也不挂化验对照。

T1–T6 和 2026-11-09 大熊四句回归。测试不调用 DashScope。
"""
from __future__ import annotations

import asyncio
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from gateway.debounce.debouncer import Debouncer
from gateway.pipeline import CursorStore, KfPipeline
from h5.routes import router as h5_router
from persistence import db
from persistence.models import ClientProfile, HealthRecord, RelativeProfile
from persistence.report_repository import ReportRepository
from persistence.repositories import ClientRepository
from shared.constants import service_messages as sm
from shared.utils.selfquery import (
    curve_subject_name, extract_points, is_trend_request, lab_owns_sentence,
    parse_query, render_answer,
)

KF = "kf_wcurve"
USER = "u_wcurve"
UTC = timezone.utc
CST = timezone(timedelta(hours=8))


class BoomUnderstander:
    """曲线先经过理解层。模型认成问答后，链接和点数仍由代码出。"""

    def understand(self, message_batch, client_context, session_summary=""):
        from ai_platform.understand.understander import UnderstandResult
        from shared.schemas.understanding import ExtractedData, UnderstandingOutput
        return UnderstandResult(
            output=UnderstandingOutput(
                intent="qa", qa_subtype="lifestyle",
                extracted_data=ExtractedData(),
                draft_reply="理解层先看过。",
                risk_flags=["NONE"],
            ),
            parse_error=False, model="stub", raw="")


class FakeKf:
    def __init__(self):
        self.sent: list[str] = []

    def trans_service_state(self, *a, **k):
        pass

    def send_text(self, external_userid, open_kfid, content):
        self.sent.append(content)

    def get_media(self, media_id):
        raise NotImplementedError


class _Frozen(datetime):
    @classmethod
    def now(cls, tz=None):
        base = datetime(2026, 11, 10, 15, 0, 0)
        if tz is not None:
            return base.replace(tzinfo=tz)
        return base


@pytest.fixture()
def env(monkeypatch):
    monkeypatch.setenv("COMPOSER_ENABLED", "")
    monkeypatch.setattr("shared.utils.selfquery.datetime", _Frozen)
    workdir = tempfile.mkdtemp(prefix="ai_kf_wcurve_", dir="/tmp")
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{workdir}/t.db")
    db.reset_for_tests()
    db.init_db()
    kf = FakeKf()
    pipe = KfPipeline(
        kf=kf, understander=BoomUnderstander(),
        cursor_store=CursorStore(Path(workdir) / "c.json"))
    s = db.get_session()
    ClientRepository(s).set_consent(USER, KF, sm.CONSENT_VERSION)
    ClientRepository(s).set_nickname(USER, "大熊")
    s.close()
    return pipe, kf


@pytest.fixture()
def app():
    application = FastAPI()
    application.include_router(h5_router)
    return TestClient(application)


def _say(pipe, text, msgid):
    msg = {"msgtype": "text", "origin": 3, "external_userid": USER,
           "msgid": msgid, "text": {"content": text}}
    asyncio.run(pipe._process_msg(KF, msg))
    asyncio.run(pipe.debouncer.flush(Debouncer.make_key(KF, USER)))


def _client_id(session=None) -> int:
    from sqlalchemy import select
    own = session is None
    s = session or db.get_session()
    try:
        return s.scalar(select(ClientProfile).where(
            ClientProfile.external_userid == USER)).id
    finally:
        if own:
            s.close()


def _seed_weight(when: datetime, value: float, msgid: str):
    s = db.get_session()
    try:
        rec = HealthRecord(
            client_id=_client_id(s), raw_text="[seed]", confidence=1.0,
            msgid=msgid, metrics=[{"type": "weight", "value": value, "unit": "kg"}],
            created_at=when)
        s.add(rec)
        s.commit()
    finally:
        s.close()


def _seed_bear_weights():
    """9/30 65、10 月三次、11/4 80。80 只属于 11 月，用来抓住串月。"""
    _seed_weight(datetime(2026, 9, 30, 2, tzinfo=UTC), 65, "w-sep")
    _seed_weight(datetime(2026, 10, 8, 2, tzinfo=UTC), 70, "w-oct1")
    _seed_weight(datetime(2026, 10, 15, 2, tzinfo=UTC), 71.5, "w-oct2")
    _seed_weight(datetime(2026, 10, 22, 2, tzinfo=UTC), 70, "w-oct3")
    _seed_weight(datetime(2026, 11, 4, 2, tzinfo=UTC), 80, "w-nov")


def _seed_two_relatives():
    s = db.get_session()
    try:
        repo = ReportRepository(s)
        client_id = _client_id(s)
        zhang = repo.sync_relative(client_id, {
            "name": "张华斌", "relation": "父亲", "slot": 1, "gender": "男",
        })
        wen = repo.sync_relative(client_id, {
            "name": "张雯爸爸", "relation": "父亲", "slot": 2, "gender": "男",
        })
        metric = [{"name": "葡萄糖", "value": 5.1, "unit": "mmol/L"}]
        repo.add_report(
            client_id, subject_type="relative", relative_id=zhang.id,
            exam_date="2026-09-01", metrics=metric)
        repo.add_report(
            client_id, subject_type="relative", relative_id=zhang.id,
            exam_date="2026-10-12", metrics=[{"name": "葡萄糖", "value": 6.2, "unit": "mmol/L"}])
        repo.add_report(
            client_id, subject_type="relative", relative_id=wen.id,
            exam_date="2026-08-02", metrics=[{"name": "葡萄糖", "value": 5.4, "unit": "mmol/L"}])
    finally:
        s.close()


def _relative_count() -> int:
    from sqlalchemy import select
    s = db.get_session()
    try:
        client_id = _client_id(s)
        rows = list(s.scalars(select(RelativeProfile).where(
            RelativeProfile.client_id == client_id)))
        return len(rows)
    finally:
        s.close()


def _last(kf) -> str:
    assert kf.sent, "应该有回复"
    return kf.sent[-1]


def _trend_path(reply: str) -> str:
    for line in reply.splitlines():
        if "/h5/trend" in line:
            return line[line.index("/h5/trend"):].strip()
    raise AssertionError(f"没有趋势链接: {reply}")


def _query(reply: str) -> dict:
    return parse_qs(urlparse("http://test" + _trend_path(reply)).query)


def _assert_no_invented_curve(reply: str):
    assert "69.3" not in reply
    assert "共5" not in reply
    assert "三份报告" not in reply
    assert "━" not in reply and "─" not in reply and "▄" not in reply
    assert "平均" not in reply


# ---------- 解析：时间窗和词表 ----------

def test_parse_curve_phrases_and_month_windows(monkeypatch):
    monkeypatch.setattr("shared.utils.selfquery.datetime", _Frozen)
    bare = parse_query("要个体重曲线")
    assert bare is not None and bare.metric == "weight"
    assert bare.time_label == "近90天" and bare.until is None
    assert is_trend_request("要个体重曲线")

    three = parse_query("近三个月体重曲线")
    assert three is not None and three.time_label == "近三个月"
    assert three.since.astimezone(CST) == datetime(2026, 9, 1, tzinfo=CST)

    sep_oct = parse_query("对比下我的9月和10月体重变化曲线")
    assert sep_oct is not None and sep_oct.time_label == "9月和10月"
    assert sep_oct.since.astimezone(CST) == datetime(2026, 9, 1, tzinfo=CST)
    assert sep_oct.until.astimezone(CST) == datetime(2026, 11, 1, tzinfo=CST)

    dotted = parse_query("给我一份9.10.11三个月的体重曲线")
    assert dotted is not None and dotted.time_label == "9月、10月、11月"
    assert dotted.until.astimezone(CST) == datetime(2026, 12, 1, tzinfo=CST)

    later = parse_query("那就只做10.11月的对比曲线")
    assert later is not None and later.metric == "weight"
    assert later.time_label == "10月和11月"
    assert later.since.astimezone(CST) == datetime(2026, 10, 1, tzinfo=CST)
    assert is_trend_request("对比曲线")
    assert parse_query("对比曲线").metric == "weight"
    assert parse_query("对比体重").time_label == "近90天"
    assert is_trend_request("对比体重")

    # 普通查数的默认窗不动。点了报告的对比不进趋势。
    assert parse_query("看看我的血压记录").time_label == "近7天"
    assert parse_query("看近7天血糖").time_label == "近7天"
    assert not is_trend_request("对比这两份体检报告")
    assert not is_trend_request("化验对比")
    assert lab_owns_sentence("对比这两份体检报告的曲线")
    assert parse_query("对比这两份体检报告") is None
    assert parse_query("化验对比") is None
    assert parse_query("今天血糖7.8") is None
    assert curve_subject_name("熊文的体重曲线") == "熊文"
    assert curve_subject_name("给我熊文的体重曲线") == "熊文"
    assert curve_subject_name("三个月的体重曲线") is None
    assert curve_subject_name("对比下我的9月和10月体重变化曲线") is None
    assert curve_subject_name("熊文的") == "熊文"
    assert curve_subject_name("我的") is None


def test_month_window_does_not_count_november_as_october(monkeypatch):
    monkeypatch.setattr("shared.utils.selfquery.datetime", _Frozen)
    spec = parse_query("对比下我的9月和10月体重变化曲线")
    records = []

    class Row:
        def __init__(self, when, value):
            self.created_at = when
            self.metrics = [{"type": "weight", "value": value}]

    rows = [
        Row(datetime(2026, 9, 30, 2, tzinfo=UTC), 65),
        Row(datetime(2026, 10, 8, 2, tzinfo=UTC), 70),
        Row(datetime(2026, 10, 15, 2, tzinfo=UTC), 71.5),
        Row(datetime(2026, 10, 22, 2, tzinfo=UTC), 70),
        Row(datetime(2026, 11, 4, 2, tzinfo=UTC), 80),
    ]
    points = extract_points(spec, rows)
    assert [p[1] for p in points] == [65, 70, 71.5, 70]
    answer = render_answer(spec, rows)
    assert "9月和10月" in answer and "4 次" in answer
    assert "69.3" not in answer and "5 次" not in answer


# ---------- 管道 ----------

def test_t1_weight_curve_is_signed_trend(env, app):
    pipe, kf = env
    _seed_weight(datetime(2026, 11, 8, 2, tzinfo=UTC), 70, "t1")
    _say(pipe, "要个体重曲线", "t1")
    reply = _last(kf)
    assert "近90天" in reply and "体重" in reply
    _assert_no_invented_curve(reply)
    qs = _query(reply)
    assert qs["metric"] == ["weight"]
    assert qs["sig"]
    page = app.get(_trend_path(reply))
    assert page.status_code == 200
    assert "70.0" in page.text
    assert "还没有" not in page.text


def test_t2_compare_curve_is_not_sticky_lab(env):
    pipe, kf = env
    _seed_bear_weights()
    _seed_two_relatives()
    _say(pipe, "对比曲线", "t2")
    reply = _last(kf)
    assert "/h5/trend" in reply
    assert "不止一位" not in reply
    assert (KF, USER) not in pipe._pending_lab_compare
    assert (KF, USER) not in pipe._pending_report_identity
    _assert_no_invented_curve(reply)
    _say(pipe, "对比体重", "t2b")
    assert "/h5/trend" in _last(kf)
    assert (KF, USER) not in pipe._pending_lab_compare


def test_t3_lab_compare_still_lab(env):
    pipe, kf = env
    _seed_two_relatives()
    _say(pipe, "对比这两份体检报告", "t3a")
    reply = _last(kf)
    assert "/h5/trend" not in reply
    assert "亲属" in reply
    _say(pipe, "化验对比", "t3b")
    reply = _last(kf)
    assert "/h5/trend" not in reply
    assert "亲属" in reply


def test_t4_named_weight_curve_does_not_open_lab_identity(env):
    pipe, kf = env
    _seed_bear_weights()
    _seed_two_relatives()
    assert _relative_count() == 2
    pipe._pending_report_identity[(KF, USER)] = {
        "reason": "mismatch",
        "payload": {"doc_kind": "lab_report", "patient_name": "张华斌"},
        "mismatch": {"report_name": "张华斌"},
    }
    _say(pipe, "熊文的体重曲线", "t4")
    reply = _last(kf)
    assert "/h5/trend" in reply and "体重" in reply
    assert sm.REPORT_IDENTITY_HINT not in reply
    assert "张华斌" not in reply and "三份报告" not in reply
    assert "新建" not in reply
    _assert_no_invented_curve(reply)
    assert _relative_count() == 2
    assert (KF, USER) in pipe._pending_report_identity
    _say(pipe, "张华斌的体重曲线", "t4b")
    refused = _last(kf)
    assert "/h5/trend" not in refused
    assert "张华斌" in refused and "亲属档" in refused
    assert "65" not in refused and "80" not in refused
    assert _relative_count() == 2
    assert (KF, USER) not in pipe._pending_lab_compare


def test_t5_missing_month_uses_default_and_three_months_uses_its_window(env, app):
    pipe, kf = env
    _seed_bear_weights()
    _say(pipe, "要个体重曲线", "t5a")
    default_reply = _last(kf)
    assert "近90天" in default_reply
    page = app.get(_trend_path(default_reply))
    assert page.status_code == 200 and "65.0" in page.text and "80.0" in page.text
    _say(pipe, "近三个月体重曲线", "t5b")
    reply = _last(kf)
    assert "近三个月" in reply
    since = datetime.fromisoformat(_query(reply)["since"][0]).astimezone(CST)
    assert since == datetime(2026, 9, 1, tzinfo=CST)
    assert "until" not in _query(reply)
    page = app.get(_trend_path(reply))
    assert "65.0" in page.text and "80.0" in page.text


def test_t6_empty_curve_has_no_link_and_no_fake_points(env):
    pipe, kf = env
    _say(pipe, "要个体重曲线", "t6")
    reply = _last(kf)
    assert "还没有" in reply and "体重" in reply
    assert "/h5/trend" not in reply
    _assert_no_invented_curve(reply)
    _say(pipe, "近三个月的体重曲线", "t6b")
    reply = _last(kf)
    assert "还没有" in reply and "/h5/trend" not in reply


def test_regression_sep_oct_nov_curves_and_followup(env, app):
    """A/B/C/D：月份窗口诚实，对比曲线不进亲属化验，随后的「熊文的」接着画。"""
    pipe, kf = env
    _seed_bear_weights()
    _seed_two_relatives()

    _say(pipe, "对比下我的9月和10月体重变化曲线", "a")
    reply = _last(kf)
    assert "9月和10月" in reply and "/h5/trend" in reply
    _assert_no_invented_curve(reply)
    assert (KF, USER) not in pipe._pending_lab_compare
    page = app.get(_trend_path(reply))
    assert page.status_code == 200
    assert "65.0" in page.text and "71.5" in page.text
    assert "80.0" not in page.text
    assert "<b>4</b>" in page.text

    _say(pipe, "给我一份9.10.11三个月的体重曲线", "b")
    reply = _last(kf)
    assert "9月、10月、11月" in reply
    page = app.get(_trend_path(reply))
    assert "65.0" in page.text and "80.0" in page.text
    assert "<b>5</b>" in page.text

    _say(pipe, "那就只做10.11月的对比曲线", "c")
    reply = _last(kf)
    assert "10月和11月" in reply and "/h5/trend" in reply
    assert "不止一位" not in reply and "体检" not in reply
    assert (KF, USER) not in pipe._pending_lab_compare
    page = app.get(_trend_path(reply))
    assert "80.0" in page.text and "71.5" in page.text
    assert "65.0" not in page.text

    _say(pipe, "熊文的", "d")
    reply = _last(kf)
    assert "10月和11月" in reply and "/h5/trend" in reply
    assert "张华斌" not in reply and "张雯" not in reply
    assert "三份报告" not in reply and "不止一位" not in reply
    _assert_no_invented_curve(reply)
    assert _relative_count() == 2
    assert (KF, USER) not in pipe._pending_report_identity


def test_name_without_curve_context_stays_on_lab_identity(env):
    """没有曲线语境时，「熊文的」仍是化验身份短句，不发趋势链接。"""
    pipe, kf = env
    pipe._pending_report_identity[(KF, USER)] = {
        "reason": "mismatch",
        "payload": {
            "doc_kind": "lab_report",
            "patient_name": "张华斌",
            "metrics": [{"name": "葡萄糖", "value": 5.1}],
        },
        "mismatch": {"report_name": "张华斌", "report_gender": "男"},
    }
    _say(pipe, "熊文的", "name-only")
    reply = _last(kf)
    assert "/h5/trend" not in reply
    assert "曲线" not in reply
