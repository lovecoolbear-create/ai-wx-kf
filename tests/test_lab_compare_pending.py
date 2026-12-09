"""先说「对比」、再发体检图：挂起等图，不冲成生活方式问答。"""
from __future__ import annotations

import asyncio
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

from ai_platform.understand.report_ocr import (
    ReportExtraction, ReportMetric, ReportPeriod,
)
from ai_platform.understand.understander import UnderstandResult

_BANNED = ("无权", "没有权限", "饮食记录", "已记录")


def _metric(name, value, *, type_="blood_glucose", flag="H", unit="mmol/L"):
    return ReportMetric(
        type=type_, name=name, value=value, unit=unit, flag=flag,
    )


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
        if not self._items:
            return None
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


def _pipe(monkeypatch, workdir, pages, *, understand=None):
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
    if understand is None:
        understand = _understand_before_lab_fact
    monkeypatch.setattr(pipe.understander, "understand", understand)
    return pipe, kf


def _consent(user, kf):
    from persistence import db
    from persistence.repositories import ClientRepository
    from shared.constants import service_messages as sm

    session = db.get_session()
    try:
        repo = ClientRepository(session)
        repo.set_consent(user, kf, sm.CONSENT_VERSION)
        repo.update_profile(user, kf, age=45, gender="男")
        repo.set_nickname(user, "张三")
    finally:
        session.close()


def _text(user, content, msgid):
    return {
        "msgtype": "text", "origin": 3, "external_userid": user,
        "msgid": msgid, "text": {"content": content},
    }


def _image(user, kf, msgid):
    return {
        "msgtype": "image", "origin": 3, "external_userid": user,
        "msgid": msgid, "image": {"media_id": msgid},
    }


def _run(pipe, kf_id, messages, *, flush=True):
    async def _go():
        for msg in messages:
            await pipe._process_msg(kf_id, msg)
        if flush:
            await pipe.debouncer.flush_all()

    asyncio.run(_go())


def _collage():
    return ReportExtraction(
        doc_kind="lab_report",
        patient_name="张三",
        age=45,
        gender="男",
        summary="两期拼图",
        periods=[
            ReportPeriod(
                exam_date="2026-10-12",
                metrics=[_metric("空腹血糖", 6.1, flag="N")],
            ),
            ReportPeriod(
                exam_date="2026-10-29",
                metrics=[_metric("空腹血糖", 7.2, flag="H")],
            ),
        ],
    )


def _one(date, value):
    return ReportExtraction(
        doc_kind="lab_report",
        patient_name="张三",
        age=45,
        gender="男",
        exam_date=date,
        summary=date,
        metrics=[_metric("空腹血糖", value)],
    )


def _understand_before_lab_fact(*args, **kwargs):
    """理解层先看。对照事实在模型把这句认成问答之后才由代码出。"""
    from shared.schemas.understanding import ExtractedData, UnderstandingOutput
    return UnderstandResult(
        output=UnderstandingOutput(
            intent="qa", qa_subtype="lifestyle",
            extracted_data=ExtractedData(),
            draft_reply="理解层先看过。",
            risk_flags=["NONE"],
        ),
        parse_error=False, model="stub", raw="")


def _forbid_understand(*args, **kwargs):
    """理解层先看。对照事实在模型把这句认成问答之后才由代码出。"""
    from shared.schemas.understanding import ExtractedData, UnderstandingOutput
    return UnderstandResult(
        output=UnderstandingOutput(
            intent="qa", qa_subtype="lifestyle",
            extracted_data=ExtractedData(),
            draft_reply="理解层先看过。",
            risk_flags=["NONE"],
        ),
        parse_error=False, model="stub", raw="")


def _forbid_describe(*args, **kwargs):
    raise AssertionError("挂起时不应走图片描述")


def test_debounce_window_stays_five_seconds(monkeypatch):
    workdir = _setup(monkeypatch, "t_win_")
    pipe, _kf = _pipe(monkeypatch, workdir, [])
    assert pipe.debouncer.window == 5


def test_t1_text_then_collage_compares_without_lifestyle(monkeypatch):
    """先「帮我做个对比」，再发双期拼图：软等图，出表，不答饮食对比。"""
    from shared.constants import service_messages as sm

    workdir = _setup(monkeypatch, "t_t1_")
    user, kf_id = "u_t1", "kf1"
    _consent(user, kf_id)
    pipe, kf = _pipe(
        monkeypatch, workdir, [_collage()], understand=_forbid_understand)
    monkeypatch.setattr(pipe, "_describe_customer_image", _forbid_describe)
    _run(pipe, kf_id, [_text(user, "帮我做个对比", "t1")])
    assert any(sm.LAB_COMPARE_WAIT_IMAGE in m for m in kf.sent)
    assert (kf_id, user) in pipe._pending_lab_compare
    _run(pipe, kf_id, [_image(user, kf_id, "img1")], flush=False)
    tables = [m for m in kf.sent if "按同名项目对照如下" in m]
    assert len(tables) == 1, kf.sent
    assert "2026-10-12" in tables[0] and "2026-10-29" in tables[0]
    assert "6.1" in tables[0] and "7.2" in tables[0]
    assert "请再传另一时期" not in tables[0]
    blob = "\n".join(kf.sent)
    for word in _BANNED:
        assert word not in blob, word
    assert (kf_id, user) not in pipe._pending_lab_compare


def test_pending_alone_compares_when_two_periods_land(monkeypatch):
    """挂起本身就能接住双期图，不靠近文把 report_context 反灌回去。"""
    workdir = _setup(monkeypatch, "t_pend_only_")
    user, kf_id = "u_po", "kf1"
    _consent(user, kf_id)
    pipe, kf = _pipe(monkeypatch, workdir, [_collage()])
    monkeypatch.setattr(pipe, "_describe_customer_image", _forbid_describe)
    pipe._pending_lab_compare[(kf_id, user)] = {
        "asked_at": 1, "raw_text": "对比",
    }
    _run(pipe, kf_id, [_image(user, kf_id, "img1")], flush=False)
    tables = [m for m in kf.sent if "按同名项目对照如下" in m]
    assert len(tables) == 1, kf.sent
    assert "6.1" in tables[0] and "7.2" in tables[0]
    assert (kf_id, user) not in pipe._pending_lab_compare


def test_t2_ocr_fail_keeps_pending_and_skips_recorded(monkeypatch):
    from shared.constants import service_messages as sm

    workdir = _setup(monkeypatch, "t_t2_")
    user, kf_id = "u_t2", "kf1"
    _consent(user, kf_id)
    pipe, kf = _pipe(
        monkeypatch, workdir, [None, _collage()], understand=_forbid_understand)
    monkeypatch.setattr(pipe, "_describe_customer_image", _forbid_describe)
    _run(pipe, kf_id, [_text(user, "对比", "t2")])
    _run(pipe, kf_id, [_image(user, kf_id, "bad")], flush=False)
    assert any(sm.LAB_COMPARE_OCR_RETRY in m for m in kf.sent)
    assert "识别超时请再发图" in "\n".join(kf.sent)
    assert "已记录" not in "\n".join(kf.sent)
    assert (kf_id, user) in pipe._pending_lab_compare
    _run(pipe, kf_id, [_image(user, kf_id, "ok")], flush=False)
    assert any("按同名项目对照如下" in m for m in kf.sent)
    assert (kf_id, user) not in pipe._pending_lab_compare


def test_one_period_asks_for_the_other_and_keeps_pending(monkeypatch):
    workdir = _setup(monkeypatch, "t_one_")
    user, kf_id = "u_one", "kf1"
    _consent(user, kf_id)
    pipe, kf = _pipe(
        monkeypatch, workdir,
        [_one("2026-10-12", 6.1), _one("2026-10-29", 7.2)],
        understand=_forbid_understand)
    monkeypatch.setattr(pipe, "_describe_customer_image", _forbid_describe)
    _run(pipe, kf_id, [_text(user, "对比一下", "t")])
    _run(pipe, kf_id, [_image(user, kf_id, "p1")], flush=False)
    assert any("目前只识别到一份" in m and "请再传另一时期" in m for m in kf.sent)
    assert (kf_id, user) in pipe._pending_lab_compare
    _run(pipe, kf_id, [_image(user, kf_id, "p2")], flush=False)
    tables = [m for m in kf.sent if "按同名项目对照如下" in m]
    assert len(tables) == 1, kf.sent
    assert "6.1" in tables[0] and "7.2" in tables[0]
    assert (kf_id, user) not in pipe._pending_lab_compare


def test_t3_lab_context_compares_immediately_without_pending(monkeypatch):
    """已有报告上下文时，裸「对比」仍立刻整理，不改成等图。"""
    from persistence import db
    from persistence.report_repository import ReportRepository
    from persistence.repositories import ClientRepository, DraftRepository

    workdir = _setup(monkeypatch, "t_t3_")
    user, kf_id = "u_t3", "kf1"
    _consent(user, kf_id)
    session = db.get_session()
    try:
        profile = ClientRepository(session).get_or_create(user, kf_id)
        ReportRepository(session).add_report(
            profile.id, subject_type="self", doc_kind="lab_report",
            exam_date="2026-10-12", summary="生化",
            metrics=[{"name": "空腹血糖", "value": 6.1, "unit": "mmol/L", "flag": "N"}],
        )
        DraftRepository(session).save_draft(user, kf_id, {
            "doc_kind": "lab_report",
            "subject_type": "self",
            "exam_date": "2026-10-12",
            "summary": "生化",
            "metrics": [{"name": "空腹血糖", "value": 6.1, "unit": "mmol/L"}],
        })
    finally:
        session.close()
    pipe, kf = _pipe(monkeypatch, workdir, [], understand=_forbid_understand)
    reply = pipe._reply(["对比"], kf_id, user, "t3")
    assert "目前只识别到一份" in reply
    assert "6.1" in reply
    assert "请发要对照的体检报告图" not in reply
    assert (kf_id, user) not in pipe._pending_lab_compare


def test_t3_two_stored_periods_compare_without_lab_context(monkeypatch):
    from persistence import db
    from persistence.report_repository import ReportRepository
    from persistence.repositories import ClientRepository, DraftRepository

    workdir = _setup(monkeypatch, "t_t3b_")
    user, kf_id = "u_t3b", "kf1"
    _consent(user, kf_id)
    session = db.get_session()
    try:
        profile = ClientRepository(session).get_or_create(user, kf_id)
        repo = ReportRepository(session)
        for date, value in (("2026-09-01", 8.1), ("2026-10-12", 9.09)):
            repo.add_report(
                profile.id, subject_type="self", doc_kind="lab_report",
                exam_date=date, summary="生化",
                metrics=[{
                    "name": "空腹血糖", "value": value,
                    "unit": "mmol/L", "flag": "H",
                }],
            )
        DraftRepository(session).clear_draft(user)
    finally:
        session.close()
    pipe, _kf = _pipe(monkeypatch, workdir, [], understand=_forbid_understand)
    reply = pipe._reply(["帮我对比"], kf_id, user, "t3b")
    assert "2026-09-01" in reply and "2026-10-12" in reply
    assert "8.1" in reply and "9.09" in reply
    assert "按同名项目对照如下" in reply
    assert "请发要对照的体检报告图" not in reply
    assert (kf_id, user) not in pipe._pending_lab_compare


def test_named_report_without_image_or_data_pends(monkeypatch):
    from shared.constants import service_messages as sm

    workdir = _setup(monkeypatch, "t_named_")
    user, kf_id = "u_named", "kf1"
    _consent(user, kf_id)
    pipe, _kf = _pipe(monkeypatch, workdir, [], understand=_forbid_understand)
    reply = pipe._reply(["对比这两份体检报告"], kf_id, user, "n1")
    assert reply == sm.LAB_COMPARE_WAIT_IMAGE
    assert (kf_id, user) in pipe._pending_lab_compare


def test_t4_diet_and_exercise_do_not_pend(monkeypatch):
    from persistence import db
    from persistence.repositories import DraftRepository

    workdir = _setup(monkeypatch, "t_t4_")
    user, kf_id = "u_t4", "kf1"
    _consent(user, kf_id)
    session = db.get_session()
    try:
        DraftRepository(session).save_draft(user, kf_id, {
            "doc_kind": "lab_report",
            "exam_date": "2026-10-12",
            "summary": "生化",
            "metrics": [{"name": "空腹血糖", "value": 6.1, "unit": "mmol/L"}],
        })
    finally:
        session.close()
    seen = {"n": 0}

    def _understand(*args, **kwargs):
        seen["n"] += 1
        return UnderstandResult(output=None, parse_error=True, failure_kind="no_key")

    pipe, _kf = _pipe(monkeypatch, workdir, [], understand=_understand)
    for utterance in ("对比一下这周饮食", "帮我对比这周运动", "对照一下三餐"):
        reply = pipe._reply([utterance], kf_id, user, utterance)
        assert "请发要对照的体检报告图" not in reply
        assert "按同名项目对照如下" not in reply
        assert "目前只识别到一份" not in reply
        assert (kf_id, user) not in pipe._pending_lab_compare
    assert seen["n"] == 3


def test_t5_same_batch_body_comp_is_not_pended(monkeypatch):
    from gateway.debounce.debouncer import BufferedMessage

    workdir = _setup(monkeypatch, "t_t5_")
    user, kf_id = "u_t5", "kf1"
    _consent(user, kf_id)
    pipe, kf = _pipe(monkeypatch, workdir, [])
    assert pipe.debouncer.window == 5

    async def _go():
        await pipe.debouncer.push(kf_id, user, BufferedMessage(
            type="image",
            content="[图片] 2026-10-08 体重 70.2 BMI 24.1 体脂率 28.5",
            timestamp=1, msg_id="i1"))
        await pipe.debouncer.push(kf_id, user, BufferedMessage(
            type="image",
            content="[图片] 2026-10-09 体重 69.8 BMI 23.9 体脂率 28.1",
            timestamp=2, msg_id="i2"))
        await pipe.debouncer.push(kf_id, user, BufferedMessage(
            type="text", content="帮我对比", timestamp=3, msg_id="tx"))
        await pipe.debouncer.flush_all()

    asyncio.run(_go())
    blob = "\n".join(kf.sent)
    assert "70.2" in blob and "69.8" in blob
    assert "请发要对照的体检报告图" not in blob
    assert "按同名项目对照如下" not in blob
    assert (kf_id, user) not in pipe._pending_lab_compare


def test_t6_cancel_clears_pending_and_idle_does_not(monkeypatch):
    from shared.constants import service_messages as sm

    workdir = _setup(monkeypatch, "t_t6_")
    user, kf_id = "u_t6", "kf1"
    _consent(user, kf_id)

    pipe, kf = _pipe(
        monkeypatch, workdir, [_collage()], understand=_forbid_understand)
    monkeypatch.setattr(pipe, "_describe_customer_image", _forbid_describe)
    _run(pipe, kf_id, [_text(user, "帮我做个对比", "t")])
    assert (kf_id, user) in pipe._pending_lab_compare
    idle = pipe._reply(["今天天气不错"], kf_id, user, "idle")
    assert sm.LAB_COMPARE_CANCELLED not in idle
    assert (kf_id, user) in pipe._pending_lab_compare
    for word, msgid in (
            ("不用了", "c1"), ("取消", "c2"), ("算了", "c3"), ("不要了", "c4")):
        pipe._pending_lab_compare[(kf_id, user)] = {
            "asked_at": 1, "raw_text": "对比",
        }
        reply = pipe._reply([word], kf_id, user, msgid)
        assert reply == sm.LAB_COMPARE_CANCELLED
        assert (kf_id, user) not in pipe._pending_lab_compare
    pipe._pending_lab_compare[(kf_id, user)] = {
        "asked_at": 1, "raw_text": "对比",
    }
    _run(pipe, kf_id, [_text(user, "不用了", "c-final")])
    assert (kf_id, user) not in pipe._pending_lab_compare
    _run(pipe, kf_id, [_image(user, kf_id, "img")], flush=False)
    assert not any("按同名项目对照如下" in m for m in kf.sent)
    assert (kf_id, user) not in pipe._pending_lab_compare


def test_t7_timeout_sends_one_tip_and_clears(monkeypatch):
    from persistence import db
    from persistence.models import PendingState
    from shared.constants import service_messages as sm

    workdir = _setup(monkeypatch, "t_t7_")
    user, kf_id = "u_t7", "kf1"
    _consent(user, kf_id)
    pipe, kf = _pipe(monkeypatch, workdir, [], understand=_forbid_understand)
    _run(pipe, kf_id, [_text(user, "帮我做个对比", "t7")])
    assert (kf_id, user) in pipe._pending_lab_compare
    session = db.get_session()
    try:
        row = session.get(PendingState, ("lab_compare", kf_id, user))
        assert row is not None
        row.expires_at = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(seconds=5)
        session.commit()
    finally:
        session.close()
    assert pipe._expire_lab_compare_if_due(kf_id, user) is True
    tips = [m for m in kf.sent if m == sm.LAB_COMPARE_EXPIRED]
    assert tips == [sm.LAB_COMPARE_EXPIRED]
    assert "对比" in sm.LAB_COMPARE_EXPIRED
    assert (kf_id, user) not in pipe._pending_lab_compare
    assert pipe._expire_lab_compare_if_due(kf_id, user) is False
    assert [m for m in kf.sent if m == sm.LAB_COMPARE_EXPIRED] == tips


def test_t7_expired_image_does_not_fall_through_to_recorded(monkeypatch):
    """过期后的图不再挂着等：只提示过期，不走描述、不回已记录。"""
    from persistence import db
    from persistence.models import PendingState
    from shared.constants import service_messages as sm

    workdir = _setup(monkeypatch, "t_t7b_")
    user, kf_id = "u_t7b", "kf1"
    _consent(user, kf_id)
    pipe, kf = _pipe(monkeypatch, workdir, [None], understand=_forbid_understand)
    monkeypatch.setattr(pipe, "_describe_customer_image", _forbid_describe)
    _run(pipe, kf_id, [_text(user, "对比", "t")])
    session = db.get_session()
    try:
        row = session.get(PendingState, ("lab_compare", kf_id, user))
        row.expires_at = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(seconds=5)
        session.commit()
    finally:
        session.close()
    _run(pipe, kf_id, [_image(user, kf_id, "late")], flush=False)
    assert kf.sent.count(sm.LAB_COMPARE_EXPIRED) == 1
    assert sm.LAB_COMPARE_OCR_RETRY not in "\n".join(kf.sent)
    assert "已记录" not in "\n".join(kf.sent)
    assert (kf_id, user) not in pipe._pending_lab_compare
