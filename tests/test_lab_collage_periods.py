"""同图多期：拆成多行 health_report；有对比意图则当轮出表。"""
from __future__ import annotations

import asyncio
import json
import tempfile
from pathlib import Path

from ai_platform.understand.report_ocr import (
    ReportExtraction, ReportExtractor, ReportMetric, ReportPeriod,
    flatten_report_periods, merge_period_payloads, normalize_exam_date,
)

_BANNED = ("无权", "没有权限", "仅为您本人", "不支持第三方", "好转", "恶化", "确诊")


def _metric(name, value, *, type_="other", category="biochem", flag="", unit=""):
    return ReportMetric(
        type=type_, name=name, value=value, unit=unit,
        category=category, flag=flag,
    )


def test_normalize_collage_labels():
    assert normalize_exam_date("20261012") == "2026-10-12"
    assert normalize_exam_date("2026.10.29") == "2026-10-29"
    assert normalize_exam_date("2026/10/29") == "2026-10-29"
    assert normalize_exam_date("2026年10月29日") == "2026-10-29"
    assert normalize_exam_date("2026-10-12") == "2026-10-12"
    assert normalize_exam_date(None) is None
    assert normalize_exam_date("看不清") == "看不清"


def test_flatten_two_dates_keep_other_empty_date():
    extraction = ReportExtraction(
        doc_kind="lab_report",
        patient_name="张爸爸",
        age=68,
        gender="男",
        exam_date="2026-10-12",
        metrics=[_metric("不该用的顶层", 1.0)],
        periods=[
            ReportPeriod(
                exam_date="20261012",
                metrics=[_metric("空腹血糖", 6.1, type_="blood_glucose", flag="N")],
                summary="10月12日",
            ),
            ReportPeriod(
                exam_date="2026.10.29",
                metrics=[_metric("空腹血糖", 7.2, type_="blood_glucose", flag="H")],
                findings=["肝囊肿"],
                summary="10月29日",
            ),
            ReportPeriod(exam_date="2026-09-01", metrics=[], summary="血糖 8.80"),
        ],
    )
    slices = flatten_report_periods(extraction)
    by_date = {item.exam_date: item for item in slices}
    assert list(by_date) == ["2026-09-01", "2026-10-12", "2026-10-29"]
    assert all(item.periods == [] for item in slices)
    assert by_date["2026-10-12"].metrics[0].value == 6.1
    assert by_date["2026-10-29"].metrics[0].value == 7.2
    assert by_date["2026-10-29"].findings == ["肝囊肿"]
    assert by_date["2026-09-01"].metrics == []
    assert by_date["2026-09-01"].summary == "血糖 8.80"
    assert slices[0].patient_name == "张爸爸"
    assert all(m.name != "不该用的顶层" for item in slices for m in item.metrics)
    assert all(m.value != 8.8 and m.value != 8.80 for item in slices for m in item.metrics)


def test_flatten_same_day_panels_union_including_findings_only():
    extraction = ReportExtraction(
        doc_kind="lab_report",
        patient_name="李四",
        age=45,
        gender="男",
        periods=[
            ReportPeriod(
                exam_date="2026-10-12",
                metrics=[_metric("空腹血糖", 5.6, type_="blood_glucose", category="biochem")],
            ),
            ReportPeriod(
                exam_date="2026/10/12",
                metrics=[_metric("尿蛋白", 0, type_="other", category="urine")],
            ),
            ReportPeriod(
                exam_date="20261012",
                metrics=[_metric("白细胞", 6.0, type_="other", category="blood_rt")],
            ),
            ReportPeriod(
                exam_date="2026-10-12",
                metrics=[],
                findings=["肝胆胰脾未见明显异常"],
                summary="超声",
            ),
        ],
    )
    slices = flatten_report_periods(extraction)
    assert len(slices) == 1
    assert slices[0].exam_date == "2026-10-12"
    names = [m.name for m in slices[0].metrics]
    assert names == ["空腹血糖", "尿蛋白", "白细胞"]
    assert "肝胆胰脾未见明显异常" in slices[0].findings


def test_flatten_dual_empty_dates_stay_two_slices():
    """两个体检日都没有指标：各留一份空切片，不编数值，也不塌成一天。"""
    extraction = ReportExtraction(
        doc_kind="lab_report",
        patient_name="张雯爸爸",
        gender="男",
        exam_date="2026-10-29",
        summary="具体数值因图片模糊无法准确提取",
        metrics=[_metric("不该用的顶层", 9.9)],
        periods=[
            ReportPeriod(exam_date="2026-10-12", metrics=[], summary="2026-10-12"),
            ReportPeriod(exam_date="2026-10-29", metrics=[], summary="2026-10-29"),
        ],
    )
    slices = flatten_report_periods(extraction)
    assert [item.exam_date for item in slices] == ["2026-10-12", "2026-10-29"]
    assert all(item.metrics == [] for item in slices)
    assert all(item.periods == [] for item in slices)
    assert all(m.name != "不该用的顶层" for item in slices for m in item.metrics)


def test_flatten_undated_empty_does_not_invent_a_second_period():
    extraction = ReportExtraction(
        doc_kind="lab_report",
        patient_name="张三",
        exam_date="2026-10-12",
        periods=[
            ReportPeriod(exam_date="2026-10-12", metrics=[], summary="只看到一天"),
            ReportPeriod(exam_date="看不清", metrics=[], summary="日期未识别"),
        ],
    )
    slices = flatten_report_periods(extraction)
    assert len(slices) == 1


def test_flatten_without_periods_stays_one_slice():
    extraction = ReportExtraction(
        doc_kind="lab_report",
        patient_name="李四",
        exam_date="2026.10.29",
        metrics=[_metric("尿酸", 420, type_="uric_acid")],
    )
    slices = flatten_report_periods(extraction)
    assert len(slices) == 1
    assert slices[0].exam_date == "2026-10-29"
    assert slices[0].metrics[0].name == "尿酸"
    assert slices[0].periods == []


def test_parse_periods_normalizes_dates_and_drops_bad_metric():
    raw = json.dumps({
        "doc_kind": "lab_report",
        "patient_name": "张爸爸",
        "exam_date": "2026.10.29",
        "periods": [
            {
                "exam_date": "20261012",
                "metrics": [{
                    "type": "blood_glucose", "name": "空腹血糖",
                    "value": "6.1", "unit": "mmol/L", "category": "biochem", "flag": "N",
                }],
                "findings": [],
                "summary": "第一期",
            },
            {
                "exam_date": "2026.10.29",
                "metrics": [{"name": "坏值", "value": "偏高"}],
                "summary": "空的",
            },
        ],
    }, ensure_ascii=False)
    parsed = ReportExtractor._parse(raw)
    assert parsed is not None
    assert parsed.exam_date == "2026-10-29"
    assert parsed.periods[0].exam_date == "2026-10-12"
    assert parsed.periods[0].metrics[0].value == 6.1
    assert parsed.periods[1].metrics == []
    slices = flatten_report_periods(parsed)
    assert [item.exam_date for item in slices] == ["2026-10-12", "2026-10-29"]
    assert slices[0].metrics[0].value == 6.1
    assert slices[1].metrics == []
    assert all(m.name != "坏值" for item in slices for m in item.metrics)


def test_merge_period_payloads_unions_same_day_and_keeps_other_day():
    merged = merge_period_payloads(
        [{"exam_date": "2026-10-12", "metrics": [
            {"name": "空腹血糖", "type": "blood_glucose", "value": 6.1}]}],
        [
            {"exam_date": "20261012", "metrics": [
                {"name": "尿蛋白", "type": "other", "value": 0}]},
            {"exam_date": "2026.10.29", "metrics": [
                {"name": "空腹血糖", "type": "blood_glucose", "value": 7.2}]},
        ],
    )
    assert [item["exam_date"] for item in merged] == ["2026-10-12", "2026-10-29"]
    assert "periods" not in merged[0]
    names = [m["name"] for m in merged[0]["metrics"]]
    assert names == ["空腹血糖", "尿蛋白"]


class _Kf:
    def __init__(self):
        self.sent = []

    def trans_service_state(self, *args, **kwargs):
        return {"errcode": 0}

    def send_text(self, *args, **kwargs):
        self.sent.append(args[-1] if args else "")
        return {"errcode": 0}

    def get_media(self, media_id):
        return f"img-{media_id}".encode()


class _Seq:
    def __init__(self, items):
        self._items = list(items)
        self.calls = 0

    def extract(self, image_bytes):
        self.calls += 1
        return self._items.pop(0)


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


def _consent(user, kf, *, nickname, age, gender):
    from persistence import db
    from persistence.repositories import ClientRepository
    from shared.constants import service_messages as sm

    session = db.get_session()
    try:
        repo = ClientRepository(session)
        repo.set_consent(user, kf, sm.CONSENT_VERSION)
        repo.update_profile(user, kf, age=age, gender=gender)
        repo.set_nickname(user, nickname)
    finally:
        session.close()


def _image(user, kf, msgid):
    return {
        "msgtype": "image", "origin": 3, "external_userid": user,
        "msgid": msgid, "image": {"media_id": msgid},
    }


def _text(user, content, msgid):
    return {
        "msgtype": "text", "origin": 3, "external_userid": user,
        "msgid": msgid, "text": {"content": content},
    }


def _run(pipe, kf_id, messages, *, flush=False):
    async def _go():
        for msg in messages:
            await pipe._process_msg(kf_id, msg)
        if flush:
            await pipe.debouncer.flush_all()

    asyncio.run(_go())


def _reports(user, kf_id, *, subject_type=None):
    from persistence import db
    from persistence.report_repository import ReportRepository
    from persistence.repositories import ClientRepository

    session = db.get_session()
    try:
        profile = ClientRepository(session).get_or_create(user, kf_id)
        rows = ReportRepository(session).list_reports(
            profile.id, subject_type=subject_type)
        return [{
            "exam_date": row.exam_date,
            "subject_type": row.subject_type,
            "relative_id": row.relative_id,
            "names": [
                (ind.raw_name or ind.name or "").strip()
                for ind in (row.indicators or [])
            ],
            "conclusions": list(row.conclusions or []),
        } for row in rows]
    finally:
        session.close()


def _draft(user):
    from persistence import db
    from persistence.repositories import DraftRepository

    session = db.get_session()
    try:
        draft = DraftRepository(session).get_draft(user)
        return dict(draft.payload or {}) if draft is not None else None
    finally:
        session.close()


def _names(report):
    return report["names"]


def _collage_self():
    return ReportExtraction(
        doc_kind="lab_report",
        patient_name="张三",
        age=45,
        gender="男",
        exam_date="2026-10-29",
        summary="两期拼图",
        periods=[
            ReportPeriod(
                exam_date="20261012",
                metrics=[_metric(
                    "空腹血糖", 6.1, type_="blood_glucose", flag="N", unit="mmol/L")],
                summary="10月12日生化",
            ),
            ReportPeriod(
                exam_date="2026.10.29",
                metrics=[_metric(
                    "空腹血糖", 7.2, type_="blood_glucose", flag="H", unit="mmol/L")],
                summary="10月29日生化",
            ),
        ],
    )


def test_m1_collage_two_rows_and_same_turn_compare(monkeypatch):
    """拼图 20261012 + 2026.10.29，这轮已经说了对比：两行，当轮出表，不再要第二张。"""
    workdir = _setup(monkeypatch, "t_m1_")
    user, kf_id = "u_m1", "kf1"
    _consent(user, kf_id, nickname="张三", age=45, gender="男")
    pipe, kf = _pipe(monkeypatch, workdir, [_collage_self()])
    _run(pipe, kf_id, [
        _text(user, "帮我对比这两份体检报告", "t1"),
        _image(user, kf_id, "img1"),
    ], flush=True)
    rows = _reports(user, kf_id, subject_type="self")
    assert sorted(r["exam_date"] for r in rows) == ["2026-10-12", "2026-10-29"]
    by_date = {r["exam_date"]: _names(r) for r in rows}
    assert by_date["2026-10-12"] == ["空腹血糖"]
    assert by_date["2026-10-29"] == ["空腹血糖"]
    draft = _draft(user)
    assert draft is not None
    assert "periods" not in draft
    assert draft["exam_date"] == "2026-10-29"
    tables = [m for m in kf.sent if "按同名项目对照如下" in m]
    assert len(tables) == 1, kf.sent
    table = tables[0]
    assert "2026-10-12" in table and "2026-10-29" in table
    assert "6.1" in table and "7.2" in table
    assert "请再传另一时期" not in table
    assert "目前只识别到一份" not in table
    for word in _BANNED:
        assert word not in table, word


def test_m1_compare_already_logged_then_image_replies_this_turn(monkeypatch):
    """对比已经说过、缓冲已空：拼图入库后这一轮直接出表，不用再说一次对比。"""
    from persistence import db
    from persistence.repositories import MessageLogRepository

    workdir = _setup(monkeypatch, "t_m1b_")
    user, kf_id = "u_m1b", "kf1"
    _consent(user, kf_id, nickname="张三", age=45, gender="男")
    session = db.get_session()
    try:
        MessageLogRepository(session).log(
            kf_id, user, "in", "帮我对比这两份体检报告")
    finally:
        session.close()
    pipe, kf = _pipe(monkeypatch, workdir, [_collage_self()])
    _run(pipe, kf_id, [_image(user, kf_id, "img1")])
    assert len(_reports(user, kf_id)) == 2
    tables = [m for m in kf.sent if "按同名项目对照如下" in m]
    assert len(tables) == 1, kf.sent
    assert "2026-10-12" in tables[0] and "2026-10-29" in tables[0]
    assert "6.1" in tables[0] and "7.2" in tables[0]
    assert "请再传另一时期" not in tables[0]


def test_upload_only_persists_two_rows_without_compare_table(monkeypatch):
    workdir = _setup(monkeypatch, "t_up_")
    user, kf_id = "u_up", "kf1"
    _consent(user, kf_id, nickname="张三", age=45, gender="男")
    pipe, kf = _pipe(monkeypatch, workdir, [_collage_self()])
    _run(pipe, kf_id, [_image(user, kf_id, "img1")])
    assert sorted(r["exam_date"] for r in _reports(user, kf_id)) == [
        "2026-10-12", "2026-10-29"]
    blob = "\n".join(kf.sent)
    assert "按同名项目对照如下" not in blob
    assert "请再传另一时期" not in blob


def test_m2_same_day_panels_one_row(monkeypatch):
    workdir = _setup(monkeypatch, "t_m2_")
    user, kf_id = "u_m2", "kf1"
    _consent(user, kf_id, nickname="李四", age=45, gender="男")
    page = ReportExtraction(
        doc_kind="lab_report",
        patient_name="李四",
        age=45,
        gender="男",
        summary="同日三单",
        periods=[
            ReportPeriod(
                exam_date="2026-10-12",
                metrics=[_metric("空腹血糖", 5.6, type_="blood_glucose", category="biochem")],
            ),
            ReportPeriod(
                exam_date="2026/10/12",
                metrics=[_metric("尿蛋白", 0, category="urine")],
            ),
            ReportPeriod(
                exam_date="20261012",
                metrics=[_metric("白细胞", 6.0, category="blood_rt")],
            ),
            ReportPeriod(
                exam_date="2026-10-12",
                findings=["肝胆胰脾未见明显异常"],
                summary="超声",
            ),
        ],
    )
    pipe, kf = _pipe(monkeypatch, workdir, [page])
    _run(pipe, kf_id, [_image(user, kf_id, "img1")])
    rows = _reports(user, kf_id)
    assert len(rows) == 1
    assert rows[0]["exam_date"] == "2026-10-12"
    assert _names(rows[0]) == ["空腹血糖", "尿蛋白", "白细胞"]
    assert "肝胆胰脾未见明显异常" in (rows[0]["conclusions"] or [])


def test_same_day_two_images_still_one_row(monkeypatch):
    """两张图、同一天：仍走续页合并，不拆成两期。"""
    workdir = _setup(monkeypatch, "t_same_day_")
    user, kf_id = "u_sameday", "kf1"
    _consent(user, kf_id, nickname="李四", age=45, gender="男")
    first = ReportExtraction(
        doc_kind="lab_report", patient_name="李四", age=45, gender="男",
        exam_date="2026-10-12", summary="生化",
        metrics=[_metric("空腹血糖", 5.6, type_="blood_glucose", category="biochem")],
    )
    second = ReportExtraction(
        doc_kind="lab_report", patient_name="李四", age=45, gender="男",
        exam_date="2026-10-12", summary="尿常规",
        metrics=[_metric("尿蛋白", 0, category="urine")],
    )
    pipe, kf = _pipe(monkeypatch, workdir, [first, second])
    _run(pipe, kf_id, [
        _image(user, kf_id, "img1"),
        _image(user, kf_id, "img2"),
    ])
    rows = _reports(user, kf_id, subject_type="self")
    assert len(rows) == 1
    assert rows[0]["exam_date"] == "2026-10-12"
    assert _names(rows[0]) == ["空腹血糖", "尿蛋白"]


def test_m3_two_images_two_days_still_two_rows(monkeypatch):
    workdir = _setup(monkeypatch, "t_m3_")
    user, kf_id = "u_m3", "kf1"
    _consent(user, kf_id, nickname="李四", age=45, gender="男")
    first = ReportExtraction(
        doc_kind="lab_report", patient_name="李四", age=45, gender="男",
        exam_date="2026-10-12", summary="第一张",
        metrics=[_metric("空腹血糖", 6.1, type_="blood_glucose")],
    )
    second = ReportExtraction(
        doc_kind="lab_report", patient_name="李四", age=45, gender="男",
        exam_date="2026-10-29", summary="第二张",
        metrics=[_metric("尿酸", 480, type_="uric_acid")],
    )
    pipe, kf = _pipe(monkeypatch, workdir, [first, second])
    _run(pipe, kf_id, [
        _image(user, kf_id, "img1"),
        _image(user, kf_id, "img2"),
    ])
    rows = _reports(user, kf_id, subject_type="self")
    assert [r["exam_date"] for r in rows] == ["2026-10-29", "2026-10-12"]
    assert _names(rows[0]) == ["尿酸"]
    assert _names(rows[1]) == ["空腹血糖"]


def test_m4_relative_dad_two_periods_compare_without_fake_denial(monkeypatch):
    from persistence import db
    from persistence.repositories import MessageLogRepository

    workdir = _setup(monkeypatch, "t_m4_")
    user, kf_id = "u_m4", "kf1"
    _consent(user, kf_id, nickname="张雯", age=32, gender="女")
    page = ReportExtraction(
        doc_kind="lab_report",
        patient_name="张爸爸",
        age=68,
        gender="男",
        summary="爸爸两期",
        periods=[
            ReportPeriod(
                exam_date="20261012",
                metrics=[_metric(
                    "葡萄糖", 8.1, type_="blood_glucose", flag="H", unit="mmol/L")],
            ),
            ReportPeriod(
                exam_date="2026.10.29",
                metrics=[_metric(
                    "葡萄糖", 9.09, type_="blood_glucose", flag="H", unit="mmol/L")],
            ),
        ],
    )
    session = db.get_session()
    try:
        MessageLogRepository(session).log(
            kf_id, user, "in", "对比爸爸这两次体检报告")
    finally:
        session.close()
    pipe, kf = _pipe(monkeypatch, workdir, [page])
    _run(pipe, kf_id, [_image(user, kf_id, "img1")])
    rel_rows = _reports(user, kf_id, subject_type="relative")
    self_rows = _reports(user, kf_id, subject_type="self")
    assert self_rows == []
    assert sorted(r["exam_date"] for r in rel_rows) == ["2026-10-12", "2026-10-29"]
    assert all(r["relative_id"] for r in rel_rows)
    tables = [m for m in kf.sent if "按同名项目对照如下" in m]
    assert len(tables) == 1, kf.sent
    table = tables[0]
    assert "张爸爸" in table
    assert "8.1" in table and "9.09" in table
    assert "请再传另一时期" not in table
    for word in _BANNED:
        assert word not in table, word


def test_m5_empty_period_is_dropped_and_compare_asks_honestly(monkeypatch):
    workdir = _setup(monkeypatch, "t_m5_")
    user, kf_id = "u_m5", "kf1"
    _consent(user, kf_id, nickname="张三", age=45, gender="男")
    page = ReportExtraction(
        doc_kind="lab_report",
        patient_name="张三",
        age=45,
        gender="男",
        summary="只看清一期",
        periods=[
            ReportPeriod(
                exam_date="2026-10-12",
                metrics=[_metric(
                    "葡萄糖", 9.09, type_="blood_glucose", flag="H", unit="mmol/L")],
            ),
            ReportPeriod(exam_date="2026-09-01", metrics=[], summary="血糖 8.80"),
        ],
    )
    pipe, kf = _pipe(monkeypatch, workdir, [page])
    _run(pipe, kf_id, [_image(user, kf_id, "img1")])
    rows = _reports(user, kf_id)
    assert [r["exam_date"] for r in rows] == ["2026-10-12"]
    reply = pipe._reply(["对比这两份体检报告"], kf_id, user, "cmp")
    assert "目前只识别到一份" in reply
    assert "2026-10-12" in reply
    assert "请再传另一时期" in reply
    assert "9.09" in reply
    assert "2026-09-01" not in reply
    assert "8.80" not in reply
    for word in _BANNED:
        assert word not in reply, word
