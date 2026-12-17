"""化验图的 VL/OCR 摘要不能写成客户自己的血糖打卡，也不能进重复打卡。

不调用 DashScope。血糖仪单次读数和客户自己打的字仍可记账。
"""
from __future__ import annotations

import asyncio
import tempfile
from pathlib import Path

from sqlalchemy import select

from ai_platform.understand.report_ocr import ReportExtraction, ReportMetric
from ai_platform.understand.understander import UnderstandResult
from gateway.debounce.debouncer import Debouncer
from gateway.pipeline import CursorStore, KfPipeline
from persistence import db
from persistence.models import HealthRecord, MessageLog
from persistence.repositories import ClientRepository, RecordRepository
from shared.constants import service_messages as sm
from shared.schemas.understanding import (
    ExtractedData, Intent, Metric, UnderstandingOutput,
)
from shared.utils.photo_intent import description_looks_like_meal
from shared.utils.report_text import looks_like_lab_report_caption

KF = "kf_cap"
USER = "wm2j_caption"
PANEL = "空腹血糖5.09，餐后血糖5.70"
SLASH = "血糖5.09/5.70"
_BANNED = ("已记下", "已记录", "已经记录", "覆盖", "新增")


def test_caption_detector_blocks_panels_and_keeps_meter():
    assert looks_like_lab_report_caption(PANEL)
    assert looks_like_lab_report_caption(SLASH)
    assert looks_like_lab_report_caption("体检：空腹血糖5.09")
    assert looks_like_lab_report_caption("甘油三酯1.8，总胆固醇4.2")
    assert looks_like_lab_report_caption("血糖5.09（参考范围3.9-6.1）")
    assert not looks_like_lab_report_caption("血糖仪显示 5.6")
    assert not looks_like_lab_report_caption("今日午餐 米饭和青菜")
    assert not looks_like_lab_report_caption("体重 70")
    assert not looks_like_lab_report_caption("胸部影像")
    assert not looks_like_lab_report_caption("这2份报告帮我做下对比")
    assert not description_looks_like_meal(PANEL)
    assert not description_looks_like_meal(SLASH)


class _Kf:
    def __init__(self):
        self.sent = []

    def trans_service_state(self, *a, **k):
        pass

    def send_text(self, *a, **k):
        self.sent.append(a[-1] if a else "")

    def get_media(self, media_id):
        return f"img-{media_id}".encode()


class _Extractor:
    def __init__(self, page):
        self.page = page
        self.calls = 0

    def extract(self, image_bytes):
        self.calls += 1
        return self.page


class _Eyes:
    def __init__(self, desc, output=None):
        self.desc = desc
        self.output = output
        self.understand_calls = 0
        self.describe_calls = 0

    def describe_image(self, image_bytes, meal_mode=False):
        self.describe_calls += 1
        if self.desc is None:
            raise AssertionError("化验摘要不得再送去餐图或打卡描述")
        return self.desc

    def understand(self, *a, **k):
        self.understand_calls += 1
        if self.output is None:
            raise AssertionError("化验描述不得进理解层")
        return UnderstandResult(
            output=self.output, parse_error=False, model="stub", raw="",
        )


def _glucose_output(value=5.6):
    return UnderstandingOutput(
        intent=Intent.INPUT,
        extracted_data=ExtractedData(metrics=[
            Metric(type="blood_glucose", value=value, unit="mmol/L"),
        ]),
        draft_reply="已经记录了这份报告的血糖。",
        risk_flags=["NONE"],
    )


def _setup(monkeypatch):
    workdir = tempfile.mkdtemp(prefix="t_lab_caption_", dir="/tmp")
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{workdir}/t.db")
    monkeypatch.delenv("DASHSCOPE_API_KEY", raising=False)
    monkeypatch.delenv("COMPOSER_ENABLED", raising=False)
    db.reset_for_tests()
    db.init_db()
    return workdir


def _pipe(monkeypatch, desc, page=None, output=None):
    workdir = _setup(monkeypatch)
    eyes = _Eyes(desc, output)
    kf = _Kf()
    pipe = KfPipeline(
        kf=kf, understander=eyes, report_extractor=_Extractor(page),
        cursor_store=CursorStore(Path(workdir) / "c.json"),
    )
    session = db.get_session()
    try:
        repo = ClientRepository(session)
        repo.set_consent(USER, KF, sm.CONSENT_VERSION)
        repo.update_profile(USER, KF, age=45, gender="男")
        repo.set_nickname(USER, "大熊")
        profile = repo.get_or_create(USER, KF)
    finally:
        session.close()
    return pipe, kf, eyes, profile


def _image(user=USER, msgid="img1"):
    return {
        "msgtype": "image", "origin": 3, "external_userid": user,
        "msgid": msgid, "image": {"media_id": msgid},
    }


def _text(content, msgid, user=USER):
    return {
        "msgtype": "text", "origin": 3, "external_userid": user,
        "msgid": msgid, "text": {"content": content},
    }


def _run(pipe, messages):
    async def _go():
        for msg in messages:
            await pipe._process_msg(KF, msg)
        await pipe.debouncer.flush(Debouncer.make_key(KF, USER))

    asyncio.run(_go())


def _records():
    session = db.get_session()
    try:
        return list(session.scalars(select(HealthRecord)))
    finally:
        session.close()


def _gates():
    session = db.get_session()
    try:
        return list(session.scalars(select(MessageLog).where(
            MessageLog.external_userid == USER,
        )))
    finally:
        session.close()


def _seed_glucose(profile_id):
    session = db.get_session()
    try:
        RecordRepository(session).save_input(
            client_id=profile_id,
            raw_text="血糖 5.6",
            extracted=ExtractedData(metrics=[
                Metric(type="blood_glucose", value=5.6, unit="mmol/L"),
            ]),
            normalized_metrics=None,
            confidence=0.9,
            msgid="seed-glu",
        )
    finally:
        session.close()


def _no_self_checkin(kf, eyes, before=0):
    blob = "\n".join(kf.sent)
    for word in _BANNED:
        assert word not in blob, word
    assert eyes.understand_calls == 0
    assert len(_records()) == before
    assert all(row.gate_action != "dup_ask" for row in _gates())


def test_negated_lab_words_are_not_a_report():
    from shared.utils.report_text import (
        looks_like_health_report, looks_like_lab_sheet,
    )
    shot = "非体检报告，为运动记录截图。"
    assert not looks_like_lab_report_caption(shot)
    assert not looks_like_health_report(shot)
    assert not looks_like_lab_sheet(shot)
    assert not description_looks_like_meal(shot)
    assert looks_like_lab_report_caption("不是体检报告。空腹血糖5.09，餐后血糖5.70")


def test_exercise_screenshot_is_not_refused_as_lab(monkeypatch):
    """运动记录截图走运动流程，不回化验单拒收。"""
    from shared.schemas.understanding import Intent
    desc = "非体检报告，为运动记录截图。"
    page = ReportExtraction(doc_kind="other", summary=desc)
    output = UnderstandingOutput(
        intent=Intent.CHAT,
        extracted_data=ExtractedData(),
        draft_reply="收到，已经记录下今天的运动数据了。",
        risk_flags=["NONE"],
    )
    pipe, kf, eyes, _profile = _pipe(monkeypatch, desc, page=page, output=output)
    _run(pipe, [_image(msgid="img-ride")])
    assert sm.LAB_OCR_RESEND not in kf.sent
    assert all("化验单" not in text for text in kf.sent)
    assert eyes.describe_calls == 1
    assert eyes.understand_calls >= 1
    blob = "\n".join(kf.sent)
    assert "运动" in blob
    assert "已经记录下今天的运动数据" not in blob
    session = db.get_session()
    try:
        rows = list(session.scalars(select(MessageLog).where(
            MessageLog.external_userid == USER)))
    finally:
        session.close()
    inbound = [row.content for row in rows if row.direction == "in"]
    assert any(text.startswith("[图片]") and "运动记录" in text for text in inbound)
    assert not any(text.startswith("[报告]") for text in inbound)


def test_refused_lab_image_reply_is_in_message_log(monkeypatch):
    pipe, kf, _eyes, _profile = _pipe(monkeypatch, PANEL, output=_glucose_output())
    _run(pipe, [_image(msgid="img-panel-log")])
    assert kf.sent == [sm.LAB_OCR_RESEND]
    session = db.get_session()
    try:
        rows = list(session.scalars(select(MessageLog).where(
            MessageLog.external_userid == USER,
            MessageLog.direction == "out",
        )))
    finally:
        session.close()
    assert len(rows) == 1
    assert rows[0].content == sm.LAB_OCR_RESEND
    assert rows[0].gate_action == "lab_ocr_resend"


def test_report_vl_caption_does_not_check_in(monkeypatch):
    pipe, kf, eyes, _profile = _pipe(monkeypatch, PANEL, output=_glucose_output())
    _run(pipe, [_image(msgid="img-panel")])
    assert kf.sent == [sm.LAB_OCR_RESEND]
    _no_self_checkin(kf, eyes)
    assert eyes.describe_calls == 1


def test_slash_caption_same_batch_compare_never_dup(monkeypatch):
    pipe, kf, eyes, profile = _pipe(monkeypatch, SLASH, output=_glucose_output(5.09))
    _seed_glucose(profile.id)
    reply = pipe._reply([
        "[图片] " + SLASH,
        "这2份报告帮我做下对比",
    ], KF, USER, "cmp")
    assert reply == sm.LAB_OCR_COMPARE_RESEND
    assert "血糖" not in reply
    assert eyes.understand_calls >= 1
    assert len(_records()) == 1
    assert all(row.gate_action != "dup_ask" for row in _gates())

    pipe, kf, eyes, profile = _pipe(monkeypatch, SLASH, output=_glucose_output(5.09))
    _seed_glucose(profile.id)
    _run(pipe, [
        _text("这2份报告帮我做下对比", "t1"),
        _image(msgid="img-slash"),
    ])
    assert kf.sent == [sm.LAB_OCR_COMPARE_RESEND]
    assert len(_records()) == 1
    assert all(row.gate_action != "dup_ask" for row in _gates())

    pipe, kf, eyes, profile = _pipe(monkeypatch, PANEL, output=_glucose_output())
    _seed_glucose(profile.id)
    _run(pipe, [
        _image(msgid="img-first"),
        _text("这2份报告帮我做下对比", "t2"),
    ])
    assert sm.LAB_OCR_RESEND in kf.sent
    assert all("覆盖" not in text for text in kf.sent)
    assert all("已记录" not in text and "已记下" not in text for text in kf.sent)
    assert len(_records()) == 1
    assert all(row.gate_action != "dup_ask" for row in _gates())


def test_partial_ocr_panel_does_not_check_in(monkeypatch):
    page = ReportExtraction(
        doc_kind="other",
        summary="空腹血糖5.09 餐后血糖5.70",
        metrics=[
            ReportMetric(type="blood_glucose", name="空腹血糖", value=5.09, unit="mmol/L"),
            ReportMetric(type="blood_glucose", name="餐后血糖", value=5.70, unit="mmol/L"),
        ],
    )
    pipe, kf, eyes, profile = _pipe(
        monkeypatch, None, page=page, output=_glucose_output())
    _seed_glucose(profile.id)
    _run(pipe, [_image(msgid="img-partial")])
    assert kf.sent == [sm.LAB_OCR_RESEND]
    assert eyes.describe_calls == 0
    _no_self_checkin(kf, eyes, before=1)


def test_meter_photo_can_still_check_in(monkeypatch):
    pipe, kf, eyes, _profile = _pipe(
        monkeypatch, "血糖仪显示 5.6", output=_glucose_output(5.6))
    _run(pipe, [_image(msgid="img-meter")])
    assert eyes.understand_calls == 1
    recs = _records()
    assert len(recs) == 1
    assert recs[0].metrics[0]["type"] == "blood_glucose"
    assert recs[0].metrics[0]["value"] == 5.6
    assert all(row.gate_action != "dup_ask" for row in _gates())


def test_caption_plus_unrelated_text_does_not_claim_saved(monkeypatch):
    pipe, _kf, eyes, profile = _pipe(
        monkeypatch, PANEL, output=_glucose_output())
    _seed_glucose(profile.id)
    reply = pipe._reply([
        "[图片] " + PANEL,
        "不同时期的体检指标",
    ], KF, USER, "later")
    assert eyes.understand_calls == 1
    assert len(_records()) == 1
    assert "覆盖" not in reply and "新增" not in reply
    assert "已记下" not in reply and "已记录" not in reply and "已经记录" not in reply
    assert all(row.gate_action != "dup_ask" for row in _gates())


def test_typed_glucose_can_still_check_in(monkeypatch):
    pipe, _kf, eyes, _profile = _pipe(
        monkeypatch, None, output=_glucose_output(6.1))
    _run(pipe, [_text("今天空腹血糖 6.1", "glu")])
    assert eyes.understand_calls == 1
    recs = _records()
    assert len(recs) == 1
    assert recs[0].metrics[0]["value"] == 6.1
