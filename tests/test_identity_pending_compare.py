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
    IdentityMismatch, format_report_identity_prompt, looks_like_kinship_nickname,
    open_pending_soft_relative, resolve_report_subject, soft_relative_candidate,
    soft_relative_confirm_answer,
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


def test_kinship_nickname_is_not_asserted_as_report_name():
    assert looks_like_kinship_nickname("张雯爸爸")
    assert looks_like_kinship_nickname("李妈妈")
    assert looks_like_kinship_nickname("父母")
    assert not looks_like_kinship_nickname("张华斌")
    assert not looks_like_kinship_nickname("王五")
    mm = IdentityMismatch(
        profile_age=45, profile_gender="男", report_age=None,
        report_gender="男", report_name="张雯爸爸", profile_name="大熊",
        reasons=["姓名 大熊≠张雯爸爸"],
    )
    soft = format_report_identity_prompt(mm, candidate="张华斌（爸爸）")
    assert "张雯爸爸" not in soft
    assert "是挂到张华斌（爸爸）吗" in soft
    assert "这份报告上的信息（" not in soft
    assert "亲属" in soft
    plain = format_report_identity_prompt(mm)
    assert "张雯爸爸" not in plain
    assert "姓名看不清" not in plain
    assert "对不上" in plain
    assert "记到亲属档" in plain
    assert "是张华斌" not in plain
    real = IdentityMismatch(
        profile_age=45, profile_gender="男", report_age=70,
        report_gender="男", report_name="张华斌", profile_name="大熊",
        reasons=["年龄"],
    )
    asked = format_report_identity_prompt(real)
    assert "张华斌" in asked and "70" in asked
    dad = SimpleNamespace(
        id=3, slot=1, name="张华斌", age=68, gender="男", relation="爸爸")
    exact = open_pending_soft_relative([dad], "张华斌", "男", allow_exact=True)
    assert exact["name"] == "张华斌" and exact["relative_id"] == 3
    assert open_pending_soft_relative([dad], "张华斌", "男") is None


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
    from ai_platform.understand.understander import UnderstandResult
    from gateway.pipeline import CursorStore, KfPipeline
    from shared.schemas.understanding import ExtractedData, UnderstandingOutput

    class _Qa:
        def understand(self, *args, **kwargs):
            return UnderstandResult(
                output=UnderstandingOutput(
                    intent="qa", qa_subtype="lifestyle",
                    extracted_data=ExtractedData(),
                    draft_reply="理解层先看过。",
                    risk_flags=["NONE"],
                ),
                parse_error=False, model="stub", raw="")

    kf = _Kf()
    pipe = KfPipeline(
        kf=kf, understander=_Qa(),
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
    assert "是挂到张华斌（爸爸）吗" in kf.sent[0]
    assert "张雯爸爸" not in kf.sent[0]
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
    assert "是挂到张华斌（爸爸）吗" in kf.sent[0]
    assert "张雯爸爸" not in kf.sent[0]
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
    assert "是张华斌" not in kf.sent[0]
    assert "张雯爸爸" not in kf.sent[0]
    assert (
        kf.sent[0].startswith("这份报告上的信息")
        or "两个体检日" in kf.sent[0]
    )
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


def _stale_pending(pipe, kf_id, user, *, name="张雯爸爸", dates=("2026-10-29",)):
    """部署前留下的身份挂起：有 VL 昵称，没有 soft_relative。"""
    pipe._pending_report_identity[(kf_id, user)] = {
        "payload": {
            "doc_kind": "lab_report",
            "patient_name": name,
            "gender": "男",
            "exam_date": dates[-1],
            "metrics": [],
            "summary": "旧挂起",
        },
        "period_payloads": [
            {
                "doc_kind": "lab_report",
                "patient_name": name,
                "gender": "男",
                "exam_date": day,
                "metrics": [],
                "summary": day,
            }
            for day in dates
        ],
        "mismatch": {
            "profile_age": 45,
            "profile_gender": "男",
            "profile_name": "大熊",
            "report_age": None,
            "report_gender": "男",
            "report_name": name,
            "reasons": [f"姓名 大熊≠{name}"],
        },
        "ask_kind": "name_mismatch",
        "open_kfid": kf_id,
        "asked_at": 1.0,
    }


def test_stale_pending_without_soft_compare_asks_relative(monkeypatch):
    """陈旧挂起没有 soft_relative。「对比」重算唯一亲属，不把 VL 昵称当报告姓名。"""
    workdir = _setup(monkeypatch, "t_id_stale_")
    user, kf_id = "u_id_stale", "kf1"
    client_id = _consent(user, kf_id)
    rel_id, _none = _seed_relative(
        user, client_id, name="张华斌", gender="男", relation="爸爸")
    pipe, _kf = _pipe(monkeypatch, workdir, [])
    _stale_pending(pipe, kf_id, user)
    before = _snap(user, kf_id)
    reply = _say(pipe, kf_id, user, "对比", "cmp")
    assert "张华斌" in reply
    assert "吗" in reply
    assert "张雯爸爸" not in reply
    assert "这份报告上的信息（张雯爸爸" not in reply
    assert "目前只识别到一份" not in reply
    pending = pipe._pending_report_identity[(kf_id, user)]
    assert pending["soft_relative"]["relative_id"] == rel_id
    assert pending["soft_relative"]["name"] == "张华斌"
    mid = _snap(user, kf_id)
    assert mid == before

    filed = _say(pipe, kf_id, user, "是", "yes")
    assert "收到体检报告" in filed
    after = _snap(user, kf_id)
    assert after["profile"] == ("大熊", 45, "男")
    assert after["relatives"] == [(rel_id, "张华斌", "男", "爸爸")]
    assert after["reports"]
    assert {row[1] for row in after["reports"]} == {"relative"}
    assert {row[2] for row in after["reports"]} == {rel_id}
    assert all(name != "张雯爸爸" for _i, name, _g, _r in after["relatives"])
    assert all(nick != "张雯爸爸" for _uid, nick, _a, _g in after["people"])
    assert (kf_id, user) not in pipe._pending_report_identity


def test_stale_pending_two_date_utterance_uses_soft_copy(monkeypatch):
    """客户先说图里有两个日期：即使挂起里只塌了一期，也不复读 VL 昵称。"""
    workdir = _setup(monkeypatch, "t_id_stale_two_")
    user, kf_id = "u_id_stale_two", "kf1"
    client_id = _consent(user, kf_id)
    rel_id, _none = _seed_relative(
        user, client_id, name="张华斌", gender="男", relation="爸爸")
    pipe, _kf = _pipe(monkeypatch, workdir, [])
    _stale_pending(pipe, kf_id, user)
    reply = _say(
        pipe, kf_id, user,
        "这张图里有我朋友2个日期的体检报告，帮我做个对比", "cmp")
    assert "是挂到张华斌（爸爸）吗" in reply
    assert "张雯爸爸" not in reply
    assert "目前只识别到一份" not in reply
    pending = pipe._pending_report_identity[(kf_id, user)]
    assert pending["soft_relative"]["relative_id"] == rel_id
    snap = _snap(user, kf_id)
    assert snap["reports"] == []
    assert snap["relatives"] == [(rel_id, "张华斌", "男", "爸爸")]
    assert snap["profile"] == ("大熊", 45, "男")


def test_merge_open_pending_recomputes_soft(monkeypatch):
    """连发并入时 soft 缺失：重算，并在问法变化时补一句，不落档、不复读昵称。"""
    workdir = _setup(monkeypatch, "t_id_merge_")
    user, kf_id = "u_id_merge", "kf1"
    client_id = _consent(user, kf_id)
    rel_id, _none = _seed_relative(
        user, client_id, name="张华斌", gender="男", relation="爸爸")
    pipe, kf = _pipe(monkeypatch, workdir, [_page(periods=_metric_periods())])
    _stale_pending(pipe, kf_id, user)
    _run_image(pipe, kf_id, user)
    pending = pipe._pending_report_identity[(kf_id, user)]
    assert pending["soft_relative"]["name"] == "张华斌"
    assert pending["soft_relative"]["relative_id"] == rel_id
    assert pending["mismatch"]["report_name"] == "张雯爸爸"
    assert len(pipe._pending_normal_dates(pending)) == 2
    blob = "\n".join(kf.sent)
    assert "张雯爸爸" not in blob
    assert "是挂到张华斌（爸爸）吗" in blob
    snap = _snap(user, kf_id)
    assert snap["profile"] == ("大熊", 45, "男")
    assert snap["relatives"] == [(rel_id, "张华斌", "男", "爸爸")]
    assert snap["reports"] == []
    assert all(nick != "张雯爸爸" for _uid, nick, _a, _g in snap["people"])


def test_merge_open_pending_updates_changed_ocr_name(monkeypatch):
    """后到的 OCR 姓名变了：挂起改用新名字，精确对上唯一亲属也只问、不静默落档。"""
    workdir = _setup(monkeypatch, "t_id_merge_name_")
    user, kf_id = "u_id_merge_name", "kf1"
    client_id = _consent(user, kf_id)
    rel_id, _none = _seed_relative(
        user, client_id, name="张华斌", gender="男", relation="爸爸")
    pipe, kf = _pipe(
        monkeypatch, workdir, [_page(name="张华斌", periods=_metric_periods())])
    _stale_pending(pipe, kf_id, user)
    _run_image(pipe, kf_id, user)
    pending = pipe._pending_report_identity[(kf_id, user)]
    assert pending["mismatch"]["report_name"] == "张华斌"
    assert pending["soft_relative"]["relative_id"] == rel_id
    blob = "\n".join(kf.sent)
    assert "张雯爸爸" not in blob
    assert "张华斌" in blob and "吗" in blob
    snap = _snap(user, kf_id)
    assert snap["relatives"] == [(rel_id, "张华斌", "男", "爸爸")]
    assert snap["profile"] == ("大熊", 45, "男")
    assert snap["reports"] == []


def test_compare_waits_for_inflight_ocr_before_identity_hold(monkeypatch):
    """对照句和还在识的图同一轮：短等 OCR 写回挂起，再问一次，不复读旧昵称。"""
    import threading
    import time

    from gateway.debounce.debouncer import BufferedMessage, MessageBatch

    started = threading.Event()
    release = threading.Event()

    class _Slow:
        def extract(self, image_bytes):
            started.set()
            assert release.wait(5)
            return _page(name="张华斌", periods=_metric_periods())

    workdir = _setup(monkeypatch, "t_id_wait_")
    user, kf_id = "u_id_wait", "kf1"
    client_id = _consent(user, kf_id)
    rel_id, _none = _seed_relative(
        user, client_id, name="张华斌", gender="男", relation="爸爸")
    pipe, kf = _pipe(monkeypatch, workdir, [])
    pipe.report_extractor = _Slow()
    _stale_pending(pipe, kf_id, user)
    entered = asyncio.Event()
    original = pipe._wait_lab_ocr_before_identity_hold

    async def _wrapped(*args, **kwargs):
        entered.set()
        return await original(*args, **kwargs)

    pipe._wait_lab_ocr_before_identity_hold = _wrapped

    async def _go():
        img = asyncio.create_task(pipe._process_msg(kf_id, _image(user, kf_id, "img-wait")))
        assert await asyncio.to_thread(started.wait, 5)
        batch = MessageBatch(
            open_kfid=kf_id, external_userid=user,
            messages=[BufferedMessage(
                type="text", content="对比", timestamp=time.time(), msg_id="cmp")])
        flush = asyncio.create_task(pipe._on_flush(batch))
        await asyncio.wait_for(entered.wait(), 5)
        release.set()
        await img
        await flush

    asyncio.run(_go())
    blob = "\n".join(kf.sent)
    assert "张雯爸爸" not in blob
    assert "是挂到张华斌（爸爸）吗" in blob
    asks = [text for text in kf.sent if "吗" in text]
    assert len(asks) == 1
    pending = pipe._pending_report_identity[(kf_id, user)]
    assert pending["mismatch"]["report_name"] == "张华斌"
    assert pending["soft_relative"]["relative_id"] == rel_id
    snap = _snap(user, kf_id)
    assert snap["reports"] == []
    assert snap["relatives"] == [(rel_id, "张华斌", "男", "爸爸")]
    assert snap["profile"] == ("大熊", 45, "男")


def test_t4_rejected_candidate_does_not_revive_slot(monkeypatch):
    """T4：否定候选后不再问回来，也不按「张雯爸爸」复活或新建亲属槽。"""
    workdir = _setup(monkeypatch, "t_id_rej_")
    user, kf_id = "u_id_rej", "kf1"
    client_id = _consent(user, kf_id)
    rel_id, _none = _seed_relative(
        user, client_id, name="张华斌", gender="男", relation="爸爸")
    pipe, kf = _pipe(monkeypatch, workdir, [])
    _stale_pending(pipe, kf_id, user)
    asked = _say(pipe, kf_id, user, "对比", "cmp")
    assert "是挂到张华斌" in asked
    denied = _say(pipe, kf_id, user, "不是", "no")
    assert "记到亲属档" in denied
    assert "是挂到张华斌" not in denied
    pending = pipe._pending_report_identity[(kf_id, user)]
    assert "soft_relative" not in pending
    assert pending["soft_rejected"]["relative_id"] == rel_id
    again = _say(pipe, kf_id, user, "对比", "cmp2")
    assert "是挂到张华斌" not in again
    assert "张雯爸爸" not in again
    assert "soft_relative" not in pipe._pending_report_identity[(kf_id, user)]
    pipe.report_extractor = _Seq([_page(
        name="张雯爸爸",
        periods=[ReportPeriod(exam_date="2026-10-29", metrics=[_metric("葡萄糖", 7.2)], summary="一期")],
    )])
    _run_image(pipe, kf_id, user)
    pending = pipe._pending_report_identity[(kf_id, user)]
    assert "soft_relative" not in pending
    assert not any("是挂到张华斌" in text for text in kf.sent)
    snap = _snap(user, kf_id)
    assert snap["reports"] == []
    assert snap["relatives"] == [(rel_id, "张华斌", "男", "爸爸")]
    assert snap["profile"] == ("大熊", 45, "男")


def test_stale_soft_invalidated(monkeypatch):
    """T-stale-soft-invalidated：已写上的候选不再唯一时，不能沿用，也不能用「是」落档。"""
    workdir = _setup(monkeypatch, "t_id_badsoft_")
    user, kf_id = "u_id_badsoft", "kf1"
    client_id = _consent(user, kf_id)
    rel_id, _none = _seed_relative(
        user, client_id, name="张华斌", gender="男", relation="爸爸")
    other_id, _none = _seed_relative(
        user, client_id, name="王强", gender="男", relation="哥哥", age=40)
    pipe, _kf = _pipe(monkeypatch, workdir, [])
    _stale_pending(pipe, kf_id, user)
    pending = pipe._pending_report_identity[(kf_id, user)]
    pending["soft_relative"] = {
        "relative_id": rel_id, "name": "张华斌", "relation": "爸爸",
    }
    pending["soft_shown"] = {
        "relative_id": rel_id, "name": "张华斌", "relation": "爸爸",
    }
    pending["ask_shown"] = {
        "relative_id": rel_id, "name": "张华斌", "relation": "爸爸",
        "two_dates": False,
    }
    pipe._pending_report_identity[(kf_id, user)] = pending
    reply = _say(pipe, kf_id, user, "对比", "cmp")
    assert "是挂到张华斌" not in reply
    assert "张雯爸爸" not in reply
    assert "soft_relative" not in pipe._pending_report_identity[(kf_id, user)]
    yes = _say(pipe, kf_id, user, "是", "yes")
    assert "收到体检报告" not in yes
    snap = _snap(user, kf_id)
    assert snap["reports"] == []
    assert snap["profile"] == ("大熊", 45, "男")
    assert {name for _i, name, _g, _r in snap["relatives"]} == {"张华斌", "王强"}
    assert other_id in {row[0] for row in snap["relatives"]}


def test_yes_bound_to_presented_candidate(monkeypatch):
    """T-yes-bound-to-presented-candidate：「是」不绑定后台换过、用户没见过的候选人。"""
    workdir = _setup(monkeypatch, "t_id_shown_")
    user, kf_id = "u_id_shown", "kf1"
    client_id = _consent(user, kf_id)
    rel_id, _none = _seed_relative(
        user, client_id, name="张华斌", gender="男", relation="爸爸")
    pipe, _kf = _pipe(monkeypatch, workdir, [])
    _stale_pending(pipe, kf_id, user)
    asked = _say(pipe, kf_id, user, "对比", "cmp")
    assert "是挂到张华斌" in asked
    from persistence import db
    from persistence.models import RelativeProfile
    from persistence.repositories import ClientRepository
    from sqlalchemy.orm.attributes import flag_modified

    session = db.get_session()
    try:
        row = session.get(RelativeProfile, rel_id)
        session.delete(row)
        client = ClientRepository(session).get_or_create(user, kf_id)
        data = dict(client.shadow_data or {})
        data["relatives"] = [
            item for item in (data.get("relatives") or [])
            if not (isinstance(item, dict) and item.get("name") == "张华斌")
        ]
        client.shadow_data = data
        flag_modified(client, "shadow_data")
        session.commit()
    finally:
        session.close()
    new_id, _none = _seed_relative(
        user, client_id, name="李四", gender="男", relation="哥哥", age=40)
    reply = _say(pipe, kf_id, user, "是", "yes")
    assert "收到体检报告" not in reply
    assert "是挂到李四" in reply
    snap = _snap(user, kf_id)
    assert snap["reports"] == []
    assert snap["profile"] == ("大熊", 45, "男")
    assert [name for _i, name, _g, _r in snap["relatives"]] == ["李四"]
    assert snap["relatives"][0][0] == new_id


def test_compare_text_does_not_use_single_db_row_while_collage_arrives(monkeypatch):
    """文先到、图后到：不拿库里唯一旧行说「只识别到一份」，两期 OCR 走软问且不念绰号。"""
    import threading
    import time

    from gateway.debounce.debouncer import BufferedMessage, MessageBatch

    monkeypatch.setattr("gateway.pipeline.LAB_COMPARE_MEDIA_GRACE_S", 2.0)
    started = threading.Event()
    release = threading.Event()

    class _Slow:
        def extract(self, image_bytes):
            started.set()
            assert release.wait(5)
            return _page(name="张雯爸爸", periods=_empty_periods())

    workdir = _setup(monkeypatch, "t_id_race_")
    user, kf_id = "u_id_race", "kf1"
    client_id = _consent(user, kf_id)
    rel_id, _old = _seed_relative(
        user, client_id, name="张华斌", gender="男", relation=None,
        exam_date="2026-10-12",
        metrics=[{"name": "葡萄糖", "type": "blood_glucose", "value": 5.6, "unit": "mmol/L"}],
    )
    pipe, kf = _pipe(monkeypatch, workdir, [])
    pipe.report_extractor = _Slow()

    async def _go():
        img = asyncio.create_task(
            pipe._process_msg(kf_id, _image(user, kf_id, "img-race")))
        assert await asyncio.to_thread(started.wait, 5)
        batch = MessageBatch(
            open_kfid=kf_id, external_userid=user,
            messages=[BufferedMessage(
                type="text", content="帮我做个对比",
                timestamp=time.time(), msg_id="cmp")])
        flush = asyncio.create_task(pipe._on_flush(batch))
        await asyncio.sleep(0.05)
        release.set()
        await img
        await flush

    asyncio.run(_go())
    blob = "\n".join(kf.sent)
    assert "目前只识别到一份" not in blob
    assert "张雯爸爸" not in blob
    assert "是挂到张华斌吗" in blob
    snap = _snap(user, kf_id)
    assert snap["profile"] == ("大熊", 45, "男")
    assert [row[0] for row in snap["reports"]] == ["2026-10-12"]
    assert {row[2] for row in snap["reports"]} == {rel_id}
    assert all(name == "张华斌" for _i, name, _g, _r in snap["relatives"])


def test_compare_grace_timeout_asks_for_image_not_old_row(monkeypatch):
    """短等结束仍没有图：请发两期，不把库里那一份说成这张拼图。"""
    import time

    from gateway.debounce.debouncer import BufferedMessage, MessageBatch

    monkeypatch.setattr("gateway.pipeline.LAB_COMPARE_MEDIA_GRACE_S", 0.15)
    workdir = _setup(monkeypatch, "t_id_grace_")
    user, kf_id = "u_id_grace", "kf1"
    client_id = _consent(user, kf_id)
    _seed_relative(
        user, client_id, name="张华斌", gender="男", relation="爸爸",
        exam_date="2026-10-12",
        metrics=[{"name": "葡萄糖", "type": "blood_glucose", "value": 5.6, "unit": "mmol/L"}],
    )
    pipe, kf = _pipe(monkeypatch, workdir, [])
    batch = MessageBatch(
        open_kfid=kf_id, external_userid=user,
        messages=[BufferedMessage(
            type="text", content="帮我做个对比",
            timestamp=time.time(), msg_id="cmp")])

    async def _go():
        await pipe._on_flush(batch)

    asyncio.run(_go())
    blob = "\n".join(kf.sent)
    assert "目前只识别到一份" not in blob
    assert "请发要对照的体检报告图" in blob
    assert "张雯爸爸" not in blob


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


def _profile_client():
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from h5.lab_compare import router as lab_compare_router
    from h5.routes import router as h5_router

    app = FastAPI()
    app.include_router(h5_router)
    app.include_router(lab_compare_router)
    return TestClient(app)


def _report_bindings(client_id):
    from persistence import db
    from persistence.models import HealthReport

    session = db.get_session()
    try:
        rows = list(session.scalars(select(HealthReport).where(
            HealthReport.client_id == client_id)))
        return {row.id: row.relative_id for row in rows}
    finally:
        session.close()


def _save_profile_vl_name(user, kf_id):
    """档案页交回识图称呼。草稿里的锁定字段保留，只把姓名改回「张雯爸爸」。"""
    from h5.sign import sign_uid
    from persistence import db
    from persistence.repositories import DraftRepository

    session = db.get_session()
    try:
        draft = DraftRepository(session).get_draft(user)
        assert draft is not None
        poisoned = dict(draft.payload or {})
        poisoned["patient_name"] = "张雯爸爸"
        DraftRepository(session).save_draft(user, kf_id, poisoned)
        metrics = list(poisoned.get("metrics") or [])
    finally:
        session.close()
    data = {"rel_name": "张雯爸爸", "age": "69", "gender": "男"}
    for i, metric in enumerate(metrics):
        data[f"m{i}_on"] = "1"
        data[f"m{i}_value"] = str(metric.get("value"))
        data[f"m{i}_type"] = metric.get("type") or "other"
        data[f"m{i}_unit"] = metric.get("unit") or ""
        data[f"m{i}_name"] = metric.get("name") or ""
    client = _profile_client()
    saved = client.post(
        f"/h5/profile?u={user}&sig={sign_uid(user)}", data=data)
    assert saved.status_code == 200
    assert "另建" not in saved.text
    return client


def _assert_only_zhang_huabin(user, kf_id, client_id, rel_id, before_ids):
    from persistence import db
    from persistence.models import RelativeProfile
    from persistence.repositories import ClientRepository

    session = db.get_session()
    try:
        rows = list(session.scalars(select(RelativeProfile).where(
            RelativeProfile.client_id == client_id)))
        assert [(row.id, row.name) for row in rows] == [(rel_id, "张华斌")]
        assert all(row.name != "张雯爸爸" for row in rows)
        people = ClientRepository(session).list_relatives(user)
        assert [item.get("name") for item in people] == ["张华斌"]
        owner = ClientRepository(session).get_or_create(user, kf_id)
        assert (owner.nickname, owner.age, owner.gender) == ("大熊", 45, "男")
    finally:
        session.close()
    assert _report_bindings(client_id) == before_ids
    assert set(before_ids.values()) == {rel_id}


def test_t1_soft_yes_zhang_huabin_does_not_create_vl_slot(monkeypatch):
    """T1：软确认「是」只挂张华斌，VL「张雯爸爸」不能再建一位亲属。"""
    from h5.sign import sign_uid
    from persistence import db
    from persistence.repositories import DraftRepository

    workdir = _setup(monkeypatch, "t_id_t1_")
    user, kf_id = "u_id_t1", "kf1"
    client_id = _consent(user, kf_id)
    rel_id, _none = _seed_relative(
        user, client_id, name="张华斌", gender="男", relation="爸爸")
    pipe, kf = _pipe(monkeypatch, workdir, [_page(periods=_metric_periods())])
    _run_image(pipe, kf_id, user)
    assert "是挂到张华斌（爸爸）吗" in kf.sent[0]
    assert "张雯爸爸" not in kf.sent[0]
    reply = _say(pipe, kf_id, user, "是", "yes")
    assert "收到体检报告" in reply

    session = db.get_session()
    try:
        payload = dict(DraftRepository(session).get_draft(user).payload or {})
    finally:
        session.close()
    assert payload.get("patient_name") == "张华斌"
    assert payload.get("subject_relative_id") == rel_id
    assert "张雯爸爸" not in (payload.get("patient_name") or "")
    before_ids = _report_bindings(client_id)
    assert len(before_ids) == 2
    assert set(before_ids.values()) == {rel_id}

    form = _profile_client().get(f"/h5/profile?u={user}&sig={sign_uid(user)}")
    assert form.status_code == 200
    assert 'value="张华斌"' in form.text
    assert "张雯爸爸" not in form.text
    _save_profile_vl_name(user, kf_id)
    _assert_only_zhang_huabin(user, kf_id, client_id, rel_id, before_ids)


def test_t2_signed_compare_who_survives_vl_profile_save(monkeypatch):
    """T2：已签 who=rN&a=&b= 后，这两行不能被「张雯爸爸」改挂；原链接仍然有效。"""
    from urllib.parse import parse_qs, urlparse

    from persistence import db
    from persistence.repositories import DraftRepository, MessageLogRepository

    workdir = _setup(monkeypatch, "t_id_t2_")
    user, kf_id = "u_id_t2", "kf1"
    client_id = _consent(user, kf_id)
    rel_id, _none = _seed_relative(
        user, client_id, name="张华斌", gender="男", relation="爸爸")
    pipe, kf = _pipe(monkeypatch, workdir, [_page(periods=_metric_periods())])
    _run_image(pipe, kf_id, user)
    session = db.get_session()
    try:
        MessageLogRepository(session).log(
            kf_id, user, "in", "对比这两份体检报告")
    finally:
        session.close()
    reply = _say(pipe, kf_id, user, "是", "yes-t2")
    assert "收到体检报告" in reply
    link_text = next(text for text in kf.sent if "/h5/lab-compare?" in text)
    url = next(part for part in link_text.split() if "/h5/lab-compare?" in part)
    parsed = parse_qs(urlparse(url).query)
    who = parsed["who"][0]
    pair = {int(parsed["a"][0]), int(parsed["b"][0])}
    assert who == f"r{rel_id}"
    before_ids = _report_bindings(client_id)
    assert pair == set(before_ids)
    assert set(before_ids.values()) == {rel_id}

    session = db.get_session()
    try:
        payload = dict(DraftRepository(session).get_draft(user).payload or {})
    finally:
        session.close()
    assert payload.get("lab_compare_who") == who
    assert set(payload.get("lab_compare_report_ids") or []) == pair
    assert payload.get("subject_relative_id") == rel_id

    client = _save_profile_vl_name(user, kf_id)
    _assert_only_zhang_huabin(user, kf_id, client_id, rel_id, before_ids)
    page = client.get(urlparse(url).path + "?" + urlparse(url).query)
    assert page.status_code == 200
    assert "text/html" in (page.headers.get("content-type") or "").lower()
    assert "charset=utf-8" in (page.headers.get("content-type") or "").lower()
    assert "对照对象：亲属（张华斌）" in page.text
    assert "张雯爸爸" not in page.text


def test_t3_soft_ask_before_confirm_then_lock(monkeypatch):
    """T3：未确认前仍只软询问；确认后 VL 姓名不能静默改挂。"""
    workdir = _setup(monkeypatch, "t_id_t3_")
    user, kf_id = "u_id_t3", "kf1"
    client_id = _consent(user, kf_id)
    rel_id, _none = _seed_relative(
        user, client_id, name="张华斌", gender="男", relation="爸爸")
    pipe, kf = _pipe(monkeypatch, workdir, [_page(periods=_metric_periods())])
    _run_image(pipe, kf_id, user)
    assert "是挂到张华斌（爸爸）吗" in kf.sent[0]
    assert "张雯爸爸" not in "\n".join(kf.sent)
    assert _snap(user, kf_id)["reports"] == []
    assert _snap(user, kf_id)["relatives"] == [(rel_id, "张华斌", "男", "爸爸")]
    reply = _say(pipe, kf_id, user, "是", "yes-t3")
    assert "收到体检报告" in reply
    before_ids = _report_bindings(client_id)
    assert set(before_ids.values()) == {rel_id}
    _save_profile_vl_name(user, kf_id)
    _assert_only_zhang_huabin(user, kf_id, client_id, rel_id, before_ids)
