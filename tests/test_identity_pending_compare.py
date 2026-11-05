"""身份挂起时不拿库里旧行冒充对照；唯一亲属先问一句再落档。

对应 Alex 口径 T-id-* / T-empty / T-compare / T-flatten-mixed 的链接侧。
不调用 DashScope，也不改 OCR 超时。
"""
from __future__ import annotations

import asyncio
import logging
import tempfile
from pathlib import Path
from types import SimpleNamespace

from sqlalchemy import select

from ai_platform.understand.report_ocr import (
    DEFAULT_REPORT_OCR_TIMEOUT_S, ReportExtraction, ReportMetric, ReportPeriod,
)
from shared.utils.report_identity import (
    resolve_report_subject, soft_relative_candidate, soft_relative_confirm_answer,
)
from shared.utils.report_text import lab_compare_link_periods, mentions_two_lab_dates


def test_timeout_constant_stays_60():
    assert DEFAULT_REPORT_OCR_TIMEOUT_S == 60.0


def test_two_date_utterance_and_soft_answer_parsing():
    assert mentions_two_lab_dates("刚才那张图片里有2个日期的报告")
    assert mentions_two_lab_dates("两个日期")
    assert mentions_two_lab_dates("两期")
    assert not mentions_two_lab_dates("两期饮食怎么吃")
    assert soft_relative_confirm_answer("是") == "yes"
    assert soft_relative_confirm_answer("是的") == "yes"
    assert soft_relative_confirm_answer("不是") == "no"
    assert soft_relative_confirm_answer("是吗") is None
    assert soft_relative_confirm_answer("只解读") is None
    assert soft_relative_confirm_answer("新建") is None


def test_soft_candidate_only_for_one_gender_match():
    profile = SimpleNamespace(nickname="大熊", age=45, gender="男")
    dad = SimpleNamespace(
        id=3, slot=1, name="张华斌", age=68, gender="男", relation="爸爸")
    report = {"patient_name": "张雯爸爸", "gender": "男"}
    one = resolve_report_subject(profile, [dad], report)
    assert one.action == "ask" and one.ask_kind == "name_mismatch"
    assert one.soft_relative_id == 3 and one.soft_relative_name == "张华斌"
    assert one.soft_relative_relation == "爸爸"

    mom = SimpleNamespace(
        id=4, slot=2, name="李梅", age=66, gender="女", relation="妈妈")
    multi = resolve_report_subject(profile, [dad, mom], report)
    assert multi.action == "ask" and multi.soft_relative_name is None
    assert soft_relative_candidate([dad, mom], "张雯爸爸", "男") is None

    female = SimpleNamespace(
        id=3, slot=1, name="张华斌", gender="女", relation="爸爸")
    mismatch = resolve_report_subject(profile, [female], report)
    assert mismatch.ask_kind == "name_mismatch"
    assert mismatch.soft_relative_name is None

    no_gender = SimpleNamespace(id=3, slot=1, name="张华斌", gender=None, relation="爸爸")
    assert soft_relative_candidate([no_gender], "张雯爸爸", "男") is None
    assert soft_relative_candidate([], "张雯爸爸", "男") is None

    exact = resolve_report_subject(
        profile, [dad], {"patient_name": "张华斌", "gender": "男", "age": 68})
    assert exact.action == "relative" and exact.relative_id == 3
    assert exact.soft_relative_name is None


def test_link_ignores_dated_period_without_metrics():
    periods = [
        {
            "exam_date": "2026-10-12", "report_id": 8, "subject_type": "relative",
            "relative_id": 3, "patient_name": "张华斌",
            "metrics": [{"name": "葡萄糖", "value": 6.1, "unit": "mmol/L"}],
        },
        {
            "exam_date": "2026-10-29", "report_id": 9, "subject_type": "relative",
            "relative_id": 3, "patient_name": "张华斌", "metrics": [],
        },
    ]
    assert lab_compare_link_periods(periods) == []
    both = [
        dict(periods[0]),
        {
            "exam_date": "2026-10-29", "report_id": 9, "subject_type": "relative",
            "relative_id": 3, "patient_name": "张华斌",
            "metrics": [{"name": "葡萄糖", "value": 7.2, "unit": "mmol/L"}],
        },
    ]
    linked = lab_compare_link_periods(both)
    assert [item["exam_date"] for item in linked] == ["2026-10-12", "2026-10-29"]


class _Kf:
    def __init__(self):
        self.sent = []

    def trans_service_state(self, *args, **kwargs):
        return {"errcode": 0}

    def send_text(self, external_userid, open_kfid, content):
        self.sent.append(content)
        return {"errcode": 0}

    def get_media(self, media_id):
        return f"img-{media_id}".encode()


class _Seq:
    def __init__(self, items):
        self._items = list(items)

    def extract(self, image_bytes):
        return self._items.pop(0)


def _metric(name, value):
    return ReportMetric(
        type="blood_glucose", name=name, value=value, unit="mmol/L", flag="H")


def _page(*, name="张雯爸爸", gender="男", age=None, periods):
    return ReportExtraction(
        doc_kind="lab_report",
        patient_name=name,
        gender=gender,
        age=age,
        summary="具体数值因图片模糊无法准确提取" if not any(
            p.metrics for p in periods) else "两期",
        periods=periods,
    )


def _setup(monkeypatch, prefix):
    from persistence import db

    workdir = tempfile.mkdtemp(prefix=prefix, dir="/tmp")
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{workdir}/t.db")
    monkeypatch.delenv("DASHSCOPE_API_KEY", raising=False)
    monkeypatch.delenv("COMPOSER_ENABLED", raising=False)
    db.reset_for_tests()
    db.init_db()
    return workdir


def _pipe(monkeypatch, workdir, pages):
    from ai_platform.understand.understander import Understander
    from gateway.pipeline import CursorStore, KfPipeline

    kf = _Kf()
    pipe = KfPipeline(
        kf=kf, understander=Understander(api_key=""),
        report_extractor=_Seq(pages),
        cursor_store=CursorStore(Path(workdir) / "c.json"))

    async def _noop(*args, **kwargs):
        return None

    monkeypatch.setattr(pipe, "_assess_and_settle_report_link", _noop)
    return pipe, kf


def _consent(user, kf_id, *, nickname="大熊", age=45, gender="男"):
    from persistence import db
    from persistence.repositories import ClientRepository
    from shared.constants import service_messages as sm

    session = db.get_session()
    try:
        repo = ClientRepository(session)
        repo.set_consent(user, kf_id, sm.CONSENT_VERSION)
        repo.update_profile(user, kf_id, age=age, gender=gender)
        repo.set_nickname(user, nickname)
        return repo.get_or_create(user, kf_id).id
    finally:
        session.close()


def _seed_relative(user, client_id, *, name, gender, relation, age=68, exam_date=None,
                   metrics=None):
    from persistence import db
    from persistence.report_repository import ReportRepository
    from persistence.repositories import ClientRepository

    session = db.get_session()
    try:
        entry = ClientRepository(session).upsert_relative_archive(
            user, name=name, gender=gender, relation=relation, age=age)
        rel = ReportRepository(session).sync_relative(client_id, entry)
        report_id = None
        if exam_date:
            filed = ReportRepository(session).add_report(
                client_id, subject_type="relative", relative_id=rel.id,
                doc_kind="lab_report", exam_date=exam_date,
                summary="旧档", metrics=metrics or [])
            report_id = filed.id
        else:
            session.commit()
        return rel.id, report_id
    finally:
        session.close()


def _image(user, kf_id, msgid="img1"):
    return {
        "msgtype": "image", "origin": 3, "external_userid": user,
        "msgid": msgid, "image": {"media_id": msgid},
    }


def _run_image(pipe, kf_id, user):
    async def _go():
        await pipe._process_msg(kf_id, _image(user, kf_id))

    asyncio.run(_go())


def _say(pipe, kf_id, user, text, msgid):
    async def _go():
        return pipe._reply([text], kf_id, user, msgid)

    return asyncio.run(_go())


def _snap(user, kf_id):
    from persistence import db
    from persistence.models import ClientProfile, HealthReport, RelativeProfile
    from persistence.repositories import ClientRepository

    session = db.get_session()
    try:
        profile = ClientRepository(session).get_or_create(user, kf_id)
        rels = list(session.scalars(select(RelativeProfile).where(
            RelativeProfile.client_id == profile.id)))
        reports = list(session.scalars(select(HealthReport)))
        people = list(session.scalars(select(ClientProfile)))
        return {
            "profile": (profile.nickname, profile.age, profile.gender),
            "relatives": sorted(
                (r.id, r.name, r.gender, r.relation) for r in rels),
            "reports": sorted(
                (r.exam_date, r.subject_type, r.relative_id, r.client_id, tuple(
                    (ind.raw_name or ind.name or "") for ind in (r.indicators or [])
                ))
                for r in reports
            ),
            "people": sorted((p.external_userid, p.nickname, p.age, p.gender) for p in people),
        }
    finally:
        session.close()


def _empty_periods():
    return [
        ReportPeriod(exam_date="2026-10-12", metrics=[], summary="2026-10-12"),
        ReportPeriod(exam_date="2026-10-29", metrics=[], summary="2026-10-29"),
    ]


def _metric_periods():
    return [
        ReportPeriod(
            exam_date="2026-10-12",
            metrics=[_metric("葡萄糖", 6.1)], summary="10月12日"),
        ReportPeriod(
            exam_date="2026-10-29",
            metrics=[_metric("葡萄糖", 7.2)], summary="10月29日"),
    ]


def test_pending_compare_does_not_use_old_db_row(monkeypatch, caplog):
    """T-id-compare-block / T-id-two-dates：挂起时对比不得读出张华斌旧行。"""
    workdir = _setup(monkeypatch, "t_id_cmp_")
    user, kf_id = "u_id_cmp", "kf1"
    client_id = _consent(user, kf_id)
    rel_id, _old = _seed_relative(
        user, client_id, name="张华斌", gender="男", relation="爸爸",
        exam_date="2026-10-12",
        metrics=[{"name": "葡萄糖", "type": "blood_glucose", "value": 5.6, "unit": "mmol/L"}],
    )
    pipe, kf = _pipe(monkeypatch, workdir, [_page(periods=_empty_periods())])
    with caplog.at_level(logging.INFO, logger="pipeline"):
        _run_image(pipe, kf_id, user)
    assert any("同图体检按日期拆成 2 期" in rec.getMessage() for rec in caplog.records)
    assert "是张华斌（爸爸）吗" in kf.sent[0]
    assert "目前只识别到一份（张华斌" not in kf.sent[0]
    pending = pipe._pending_report_identity[(kf_id, user)]
    assert pending["ask_kind"] == "name_mismatch"
    assert pending["soft_relative"]["relative_id"] == rel_id
    assert [item["exam_date"] for item in pending["period_payloads"]] == [
        "2026-10-12", "2026-10-29"]
    assert all(item["metrics"] == [] for item in pending["period_payloads"])
    before = _snap(user, kf_id)
    assert len(before["reports"]) == 1
    assert before["profile"] == ("大熊", 45, "男")

    original = pipe._collect_lab_compare_periods

    def _boom(*args, **kwargs):
        raise AssertionError("身份未确认不得读库凑对照")

    pipe._collect_lab_compare_periods = _boom
    reply = _say(pipe, kf_id, user, "对比", "cmp")
    pipe._collect_lab_compare_periods = original
    assert "图里已看出两个体检日" in reply
    assert "是挂到张华斌（爸爸）吗" in reply
    assert "目前只识别到一份（张华斌" not in reply
    assert "按同名项目对照" not in reply
    assert (kf_id, user) in pipe._pending_report_identity

    uttered = _say(pipe, kf_id, user, "刚才那张图片里有2个日期的报告", "dates")
    assert "图里已看出两个体检日" in uttered
    assert "目前只识别到一份（张华斌" not in uttered
    assert (kf_id, user) in pipe._pending_report_identity

    filed = _say(pipe, kf_id, user, "亲属", "rel")
    assert "目前只识别到一份（张华斌" not in filed
    assert (kf_id, user) not in pipe._pending_report_identity
    after = _snap(user, kf_id)
    assert after["profile"] == ("大熊", 45, "男")
    assert any(name == "张华斌" for _i, name, _g, _r in after["relatives"])


def test_soft_confirm_yes_binds_existing_relative(monkeypatch):
    workdir = _setup(monkeypatch, "t_id_yes_")
    user, kf_id = "u_id_yes", "kf1"
    client_id = _consent(user, kf_id)
    rel_id, _none = _seed_relative(
        user, client_id, name="张华斌", gender="男", relation="爸爸")
    pipe, kf = _pipe(monkeypatch, workdir, [_page(periods=_metric_periods())])
    _run_image(pipe, kf_id, user)
    assert "是张华斌（爸爸）吗" in kf.sent[0]
    assert _snap(user, kf_id)["reports"] == []
    reply = _say(pipe, kf_id, user, "是", "yes")
    assert "收到体检报告" in reply
    snap = _snap(user, kf_id)
    assert snap["profile"] == ("大熊", 45, "男")
    assert snap["relatives"] == [(rel_id, "张华斌", "男", "爸爸")]
    assert sorted(row[0] for row in snap["reports"]) == ["2026-10-12", "2026-10-29"]
    assert {row[1] for row in snap["reports"]} == {"relative"}
    assert {row[2] for row in snap["reports"]} == {rel_id}
    assert (kf_id, user) not in pipe._pending_report_identity


def test_soft_confirm_no_and_analyze_only_do_not_bind(monkeypatch):
    workdir = _setup(monkeypatch, "t_id_no_")
    user, kf_id = "u_id_no", "kf1"
    client_id = _consent(user, kf_id)
    rel_id, _none = _seed_relative(
        user, client_id, name="张华斌", gender="男", relation="爸爸")
    pipe, kf = _pipe(monkeypatch, workdir, [_page(periods=_metric_periods())])
    _run_image(pipe, kf_id, user)
    reply = _say(pipe, kf_id, user, "不是", "no")
    assert "记到亲属档" in reply
    pending = pipe._pending_report_identity[(kf_id, user)]
    assert "soft_relative" not in pending
    assert _snap(user, kf_id)["reports"] == []
    analyzed = _say(pipe, kf_id, user, "只解读", "read")
    assert "不写入" in analyzed
    snap = _snap(user, kf_id)
    assert snap["reports"] == []
    assert snap["relatives"] == [(rel_id, "张华斌", "男", "爸爸")]
    assert snap["profile"] == ("大熊", 45, "男")
    assert (kf_id, user) not in pipe._pending_report_identity


def test_soft_confirm_new_client_does_not_force_the_slot(monkeypatch):
    workdir = _setup(monkeypatch, "t_id_new_")
    user, kf_id = "u_id_new", "kf1"
    client_id = _consent(user, kf_id)
    rel_id, _none = _seed_relative(
        user, client_id, name="张华斌", gender="男", relation="爸爸")
    pipe, _kf = _pipe(monkeypatch, workdir, [_page(periods=_metric_periods())])
    _run_image(pipe, kf_id, user)
    _say(pipe, kf_id, user, "新建", "new")
    snap = _snap(user, kf_id)
    assert snap["profile"] == ("大熊", 45, "男")
    assert snap["relatives"] == [(rel_id, "张华斌", "男", "爸爸")]
    owner_reports = [row for row in snap["reports"] if row[3] == client_id]
    assert owner_reports == []
    other = [row for row in snap["reports"] if row[3] != client_id]
    assert other
    assert {row[1] for row in other} == {"self"}


def test_two_relatives_keep_three_way_ask(monkeypatch):
    workdir = _setup(monkeypatch, "t_id_multi_")
    user, kf_id = "u_id_multi", "kf1"
    client_id = _consent(user, kf_id)
    _seed_relative(user, client_id, name="张华斌", gender="男", relation="爸爸")
    _seed_relative(user, client_id, name="李梅", gender="女", relation="妈妈", age=66)
    pipe, kf = _pipe(monkeypatch, workdir, [_page(periods=_metric_periods())])
    _run_image(pipe, kf_id, user)
    assert kf.sent[0].startswith("这份报告上的信息")
    assert "是张华斌" not in kf.sent[0]
    pending = pipe._pending_report_identity[(kf_id, user)]
    assert "soft_relative" not in pending
    assert _snap(user, kf_id)["reports"] == []


def test_exact_relative_name_still_files_without_ask(monkeypatch):
    workdir = _setup(monkeypatch, "t_id_exact_")
    user, kf_id = "u_id_exact", "kf1"
    client_id = _consent(user, kf_id)
    rel_id, _none = _seed_relative(
        user, client_id, name="张华斌", gender="男", relation="爸爸")
    page = _page(name="张华斌", periods=_metric_periods())
    pipe, kf = _pipe(monkeypatch, workdir, [page])
    _run_image(pipe, kf_id, user)
    assert not any(text.startswith("这份报告上的信息") for text in kf.sent)
    assert not any("是张华斌" in text and "吗" in text for text in kf.sent)
    snap = _snap(user, kf_id)
    assert snap["profile"] == ("大熊", 45, "男")
    assert [row[1] for row in snap["relatives"]] == ["张华斌"]
    assert {row[2] for row in snap["reports"]} == {rel_id}
    assert sorted(row[0] for row in snap["reports"]) == ["2026-10-12", "2026-10-29"]


def test_empty_identity_compare_still_asks_who(monkeypatch):
    from shared.constants import service_messages as sm

    workdir = _setup(monkeypatch, "t_id_empty_")
    user, kf_id = "u_id_empty", "kf1"
    client_id = _consent(user, kf_id)
    _seed_relative(
        user, client_id, name="张华斌", gender="男", relation="爸爸",
        exam_date="2026-10-12",
        metrics=[{"name": "葡萄糖", "type": "blood_glucose", "value": 5.6, "unit": "mmol/L"}],
    )
    pipe, _kf = _pipe(monkeypatch, workdir, [])
    pipe._pending_report_identity[(kf_id, user)] = {
        "reason": "empty_identity",
        "mode": "ask",
        "who": "",
        "payload": {
            "doc_kind": "lab_report", "exam_date": "2026-10-12",
            "metrics": [{"name": "葡萄糖", "value": 5.1}],
        },
        "period_payloads": [{
            "doc_kind": "lab_report", "exam_date": "2026-10-12",
            "metrics": [{"name": "葡萄糖", "value": 5.1}],
        }],
        "mismatch": {"reasons": ["化验单没有姓名、年龄和性别"]},
        "open_kfid": kf_id,
    }
    reply = _say(pipe, kf_id, user, "对比", "cmp")
    assert reply == sm.LAB_EMPTY_WHO_RETRY
    assert "目前只识别到一份" not in reply
    assert "按同名项目对照" not in reply
    assert pipe._pending_report_identity[(kf_id, user)]["reason"] == "empty_identity"
    assert len(_snap(user, kf_id)["reports"]) == 1


def test_compare_without_pending_still_uses_two_db_periods(monkeypatch):
    workdir = _setup(monkeypatch, "t_id_db_")
    user, kf_id = "u_id_db", "kf1"
    client_id = _consent(user, kf_id, nickname="张三")
    from persistence import db
    from persistence.report_repository import ReportRepository

    session = db.get_session()
    try:
        repo = ReportRepository(session)
        for date, value in (("2026-10-12", 6.1), ("2026-10-29", 7.2)):
            repo.add_report(
                client_id, subject_type="self", doc_kind="lab_report",
                exam_date=date, summary="本人",
                metrics=[{
                    "name": "葡萄糖", "type": "blood_glucose", "value": value,
                    "unit": "mmol/L", "flag": "N",
                }])
    finally:
        session.close()
    pipe, _kf = _pipe(monkeypatch, workdir, [])
    reply = _say(pipe, kf_id, user, "对比这两份体检报告", "cmp")
    assert "2026-10-12" in reply and "2026-10-29" in reply
    assert "目前只识别到一份" not in reply
    assert "6.1" in reply and "7.2" in reply
