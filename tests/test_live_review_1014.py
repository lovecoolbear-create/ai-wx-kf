"""2026-10-14 线上复盘：朋友的餐不进健康本；裸「分析下」在体检上下文里走整体分析。"""
from __future__ import annotations

import asyncio
import tempfile
import time
from pathlib import Path

from sqlalchemy import select

from ai_platform.understand.report_ocr import ReportExtraction, ReportMetric
from ai_platform.understand.understander import UnderstandResult, Understander
from gateway.pipeline import CursorStore, KfPipeline
from persistence import db
from persistence.models import MessageLog
from persistence.repositories import (
    ClientRepository, DraftRepository, MessageLogRepository, RecordRepository,
)
from shared.constants import service_messages as sm
from shared.schemas.understanding import (
    DietItem, ExtractedData, Intent, UnderstandingOutput,
)


def _outs(uid: str):
    s = db.get_session()
    try:
        return list(s.scalars(select(MessageLog).where(
            MessageLog.external_userid == uid,
            MessageLog.direction == "out",
        )))
    finally:
        s.close()


def _setup(monkeypatch, prefix: str):
    workdir = tempfile.mkdtemp(prefix=prefix, dir="/tmp")
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{workdir}/t.db")
    monkeypatch.delenv("DASHSCOPE_API_KEY", raising=False)
    monkeypatch.delenv("COMPOSER_ENABLED", raising=False)
    db.reset_for_tests()
    db.init_db()
    return workdir


class _Kf:
    def __init__(self):
        self.sent = []

    def trans_service_state(self, *a, **k):
        pass

    def send_text(self, u, k, c):
        self.sent.append(c)

    def send_msg_on_event(self, *a, **k):
        return {"errcode": 0}

    def get_media(self, media_id):
        return f"img-{media_id}".encode()


def _pipe(workdir, kf=None):
    kf = kf or _Kf()
    return KfPipeline(
        kf=kf, understander=Understander(api_key=""),
        cursor_store=CursorStore(Path(workdir) / "c.json")), kf


def _consent(user, kf):
    s = db.get_session()
    try:
        ClientRepository(s).set_consent(user, kf, sm.CONSENT_VERSION)
        return ClientRepository(s).get_or_create(user, kf)
    finally:
        s.close()


def _records(user, kf):
    s = db.get_session()
    try:
        profile = ClientRepository(s).get_or_create(user, kf)
        return RecordRepository(s).list_for_client(profile.id)
    finally:
        s.close()


def _stub_meal(monkeypatch, pipe):
    def fake_understand(message_batch, client_context, session_summary=""):
        if any((t or "").startswith("[图片]") for t in message_batch):
            return UnderstandResult(
                output=UnderstandingOutput(
                    intent=Intent.CHAT,
                    extracted_data=ExtractedData(
                        diet=[DietItem(item="豆角虾仁炸肉")]),
                    draft_reply="看起来是一餐",
                    risk_flags=["NONE"],
                ),
                parse_error=False, model="stub")
        return UnderstandResult(
            output=UnderstandingOutput(
                intent=Intent.CHAT,
                extracted_data=ExtractedData(),
                draft_reply="好的",
                risk_flags=["NONE"],
            ),
            parse_error=False, model="stub")

    def fake_critique(image_desc, **kwargs):
        assert kwargs.get("logged") is False or kwargs.get("scene") == "meal"
        return "这顿有豆角、虾仁和炸肉。\n大约 700 大卡。"

    monkeypatch.setattr(pipe.understander, "understand", fake_understand)
    monkeypatch.setattr(pipe.understander, "critique_photo", fake_critique)


def test_friend_meal_then_jixia_does_not_write_archive(monkeypatch):
    """2026-10-13 大熊：朋友的餐 + 记下，不能写入 client 健康本。"""
    user, kf = "u_friend", "kf1"
    workdir = _setup(monkeypatch, "t_friend_meal_")
    pipe, _kf = _pipe(workdir)
    _consent(user, kf)
    _stub_meal(monkeypatch, pipe)
    texts = [
        "[图片] 盘子里有豆角、虾仁和炸肉",
        "[图片] 另一盘炸肉",
        "下面这张这是我朋友的，帮我看下",
    ]
    reply = pipe._reply(texts, kf, user, "friend-img")
    assert "不会记进你的健康本" in reply
    assert "要记进健康本" not in reply
    assert "已记下" not in reply
    assert "豆角" in reply
    assert (kf, user) not in pipe._pending_confirm
    assert _records(user, kf) == []
    actions = [m.gate_action for m in _outs(user)]
    assert "photo_diet_third_party" in actions
    assert "photo_diet_analyze_ask" not in actions

    follow = pipe._reply(["记下"], kf, user, "friend-yes")
    assert "已记下" not in follow
    assert _records(user, kf) == []


def test_pending_friend_meal_confirm_refuses_write(monkeypatch):
    """挂起里已经是别人的餐时，记下必须拒绝，不能说已记下。"""
    user, kf = "u_friend_p", "kf1"
    workdir = _setup(monkeypatch, "t_friend_pend_")
    pipe, _kf = _pipe(workdir)
    _consent(user, kf)
    _stub_meal(monkeypatch, pipe)
    pipe._pending_confirm[(kf, user)] = {
        "kind": "diet",
        "diet_item": "豆角、虾仁、炸肉",
        "raw_text": "下面这张这是我朋友的，帮我看下\n[图片] 豆角虾仁炸肉",
        "msgid": "old",
        "analyzed": True,
    }
    reply = pipe._reply(["记下"], kf, user, "friend-confirm")
    assert reply == sm.THIRD_PARTY_MEAL_REFUSE
    assert "已记下" not in reply
    assert "不会记进你的健康本" in reply
    assert _records(user, kf) == []
    assert any(m.gate_action == "confirm_third_party" for m in _outs(user))


def test_own_meal_jixia_still_writes(monkeypatch):
    """自己的餐图先问记下，回记下仍写入健康本。"""
    user, kf = "u_own", "kf1"
    workdir = _setup(monkeypatch, "t_own_meal_")
    pipe, _kf = _pipe(workdir)
    _consent(user, kf)
    _stub_meal(monkeypatch, pipe)
    reply = pipe._reply(
        ["[图片] 盘子里有豆角、虾仁和炸肉"], kf, user, "own-img")
    assert "要记进健康本" in reply
    assert (kf, user) in pipe._pending_confirm
    assert _records(user, kf) == []

    done = pipe._reply(["记下"], kf, user, "own-yes")
    assert "已记" in done
    assert "不会记进" not in done
    recs = _records(user, kf)
    assert len(recs) == 1
    assert recs[0].diet


def test_image_only_after_friend_caption_does_not_ask_to_log(monkeypatch):
    """说明句先落库、餐图后到：仍不能挂记下。"""
    user, kf = "u_friend_race", "kf1"
    workdir = _setup(monkeypatch, "t_friend_race_")
    pipe, _kf = _pipe(workdir)
    _consent(user, kf)
    _stub_meal(monkeypatch, pipe)
    s = db.get_session()
    try:
        MessageLogRepository(s).log(
            kf, user, "in", "下面这张这是我朋友的，帮我看下")
    finally:
        s.close()
    reply = pipe._reply(
        ["[图片] 盘子里有豆角、虾仁和炸肉"], kf, user, "race-img")
    assert "不会记进你的健康本" in reply
    assert "要记进健康本" not in reply
    assert (kf, user) not in pipe._pending_confirm
    assert _records(user, kf) == []


def test_bare_fenxi_with_report_batch_is_overall(monkeypatch):
    """裸「分析下」旁边有 [体检报告]，走整体分析并写入 message_log。"""
    from ai_platform.understand.understander import UnderstandResult
    from shared.schemas.understanding import ExtractedData, UnderstandingOutput

    user, kf = "u_bare", "kf1"
    workdir = _setup(monkeypatch, "t_bare_overall_")
    pipe, _kf = _pipe(workdir)

    def _qa(*args, **kwargs):
        return UnderstandResult(
            output=UnderstandingOutput(
                intent="qa", qa_subtype="lifestyle",
                extracted_data=ExtractedData(),
                draft_reply="理解层先看过。",
                risk_flags=["NONE"],
            ),
            parse_error=False, model="stub", raw="")

    pipe.understander.understand = _qa
    _consent(user, kf)
    s = db.get_session()
    try:
        DraftRepository(s).save_draft(user, kf, {
            "doc_kind": "lab_report",
            "patient_name": "林雪松",
            "age": 70,
            "gender": "男",
            "summary": "生化：空腹血糖偏高",
            "metrics": [{
                "type": "blood_glucose", "name": "空腹血糖", "value": 8.2,
                "unit": "mmol/L", "flag": "H",
            }],
            "findings": ["双肾囊性灶"],
            "comments": "【初步评估】空腹血糖偏高。",
        })
    finally:
        s.close()
    reply = pipe._reply(
        ["[体检报告] 林雪松 空腹血糖 8.2", "分析下"], kf, user, "bare1")
    assert "8.2" in reply
    assert "顾问复核" in reply
    assert "BMI" not in reply
    outs = _outs(user)
    assert any(m.gate_action == "lab_report_overall" for m in outs)
    assert any("8.2" in (m.content or "") for m in outs)


def test_bare_fenxi_without_report_context_unchanged(monkeypatch):
    """没有体检上下文时，裸「分析下」不走整体分析。"""
    user, kf = "u_bare_no", "kf1"
    workdir = _setup(monkeypatch, "t_bare_no_")
    pipe, _kf = _pipe(workdir)
    _consent(user, kf)
    reply = pipe._reply(["分析下"], kf, user, "bare-no")
    assert reply == sm.LLM_TEMP_UNAVAILABLE
    assert "顾问复核" not in reply
    assert not any(m.gate_action == "lab_report_overall" for m in _outs(user))


def test_upload_session_skips_repeat_prefill_and_sends_one_overall(monkeypatch):
    """身份已建立的同一次上传里，后续页不再重发亲属预填；有「分析下」则给一次整体分析。"""
    import gateway.pipeline as gp

    user, kf = "u_upload", "kf1"
    workdir = _setup(monkeypatch, "t_upload_sess_")
    monkeypatch.setattr(gp, "LAB_REPORT_COALESCE_SEC", 0)
    fake = _Kf()

    class _Stub:
        def __init__(self, pages):
            self._pages = list(pages)

        def extract(self, image_bytes):
            return self._pages.pop(0)

    page1 = ReportExtraction(
        doc_kind="lab_report", patient_name="林雪松", age=70, gender="男",
        exam_date="2026-09-01", summary="页1",
        metrics=[ReportMetric(
            type="blood_glucose", name="空腹血糖", value=8.2,
            unit="mmol/L", category="biochem", flag="H")])
    page2 = ReportExtraction(
        doc_kind="lab_report", patient_name="林雪松", age=70, gender="男",
        exam_date="2026-09-01", summary="页2",
        metrics=[ReportMetric(
            type="uric_acid", name="尿酸", value=480,
            unit="μmol/L", category="biochem", flag="H")])
    pipe = KfPipeline(
        kf=fake, understander=Understander(api_key=""),
        report_extractor=_Stub([page1, page2]),
        cursor_store=CursorStore(Path(workdir) / "c.json"))
    s = db.get_session()
    try:
        repo = ClientRepository(s)
        repo.set_consent(user, kf, sm.CONSENT_VERSION)
        profile = repo.get_or_create(user, kf)
        profile.nickname = "金金"
        profile.age = 45
        profile.gender = "女"
        s.commit()
    finally:
        s.close()

    async def _drain():
        for _ in range(40):
            pending = [t for t in asyncio.all_tasks()
                       if t is not asyncio.current_task() and not t.done()]
            if not pending:
                break
            await asyncio.wait(pending, timeout=0.2)

    def _send(msgid, media):
        msg = {"msgtype": "image", "origin": 3, "external_userid": user,
               "msgid": msgid, "image": {"media_id": media}}

        async def _run():
            await pipe._process_msg(kf, msg)
            await _drain()

        asyncio.run(_run())

    _send("p1", "m1")
    prefills = [m for m in fake.sent if "已按亲属档预填" in m]
    assert len(prefills) == 1, fake.sent
    assert "林雪松" in prefills[0]

    s = db.get_session()
    try:
        MessageLogRepository(s).log(kf, user, "in", "分析下")
    finally:
        s.close()
    key = (kf, user)
    pipe._lab_report_last_page[key] = time.time() - 180
    pipe._recent_lab_report_wait[key] = time.time() - 180

    _send("p2", "m2")
    prefills = [m for m in fake.sent if "已按亲属档预填" in m]
    assert len(prefills) == 1, fake.sent
    overalls = [m for m in _outs(user) if m.gate_action == "lab_report_overall"]
    assert len(overalls) == 1
    assert "8.2" in overalls[0].content or "480" in overalls[0].content
    assert any("顾问复核" in (m or "") for m in fake.sent)
