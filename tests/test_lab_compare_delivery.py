"""大熊 2026-11-05：检验及放射报告识图失败不得变成血糖重复打卡。

两期都在库里时，聊天只留几项，完整表走短期签名链接。
"""
from __future__ import annotations

import asyncio
import tempfile
import time
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import select

from ai_platform.understand.understander import UnderstandResult
from gateway.debounce.debouncer import Debouncer
from gateway.pipeline import CursorStore, KfPipeline
from h5.lab_compare import router as lab_compare_router
from h5.sign import (
    LAB_COMPARE_TTL_CAP, LAB_COMPARE_TTL_DEFAULT, lab_compare_url,
    sign_lab_compare, verify_lab_compare,
)
from persistence import db
from persistence.models import HealthRecord, MessageLog
from persistence.report_repository import ReportRepository
from persistence.repositories import ClientRepository, RecordRepository
from shared.constants import service_messages as sm
from shared.schemas.understanding import ExtractedData, Intent, Metric, UnderstandingOutput
from shared.utils.report_text import (
    is_lab_report_compare_ask, is_lab_report_overall_ask, looks_like_health_report,
    looks_like_lab_sheet, text_has_lab_report_context,
)

_BANNED = ("好转", "恶化", "确诊", "用药", "覆盖")
RADIATE = "江南大学附属医院检验及放射报告。可见葡萄糖5.09、糖化血红蛋白6.90"
IMAGING = "江南大学附属医院检验及影像报告。葡萄糖5.09"


def test_detectors_accept_radiology_sheet_and_counted_reports():
    assert looks_like_health_report(RADIATE)
    assert looks_like_lab_sheet(RADIATE)
    assert looks_like_health_report(IMAGING)
    assert looks_like_health_report("检验报告")
    assert looks_like_health_report("体检报告")
    assert looks_like_health_report("非常好的体检报告")
    assert not looks_like_health_report("非体检报告，为运动记录截图。")
    assert not looks_like_lab_sheet("非体检报告，为运动记录截图。")
    assert not looks_like_health_report("不是一份化验单，是运动记录截图")
    assert not looks_like_lab_sheet("并非化验单")
    assert looks_like_health_report("这不是体检报告。另一张是体检报告")
    assert not looks_like_health_report("胸部影像")
    assert not looks_like_health_report("影像")
    assert not looks_like_health_report("今日午餐 米饭和青菜")
    assert not looks_like_health_report("体重 70")
    assert is_lab_report_compare_ask("这2份报告帮我做下对比")
    assert is_lab_report_compare_ask("两份报告比较一下")
    assert not is_lab_report_compare_ask("帮我做下对比")
    assert not is_lab_report_compare_ask("对比一下这周饮食", report_context=True)
    assert not is_lab_report_compare_ask("比较一下体重", report_context=True)
    assert not is_lab_report_overall_ask("[图片] 今日午餐 米饭和青菜\n帮我看看")
    assert text_has_lab_report_context("[报告] " + RADIATE)
    assert not text_has_lab_report_context("[图片] " + RADIATE)
    assert not text_has_lab_report_context("[图片] 今日午餐 米饭和青菜")
    assert "血糖" not in sm.LAB_OCR_COMPARE_RESEND
    assert "覆盖" not in sm.LAB_OCR_COMPARE_RESEND
    assert "对照" in sm.LAB_OCR_COMPARE_RESEND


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
    def extract(self, image_bytes):
        return None


class _Eyes:
    def __init__(self, desc):
        self.desc = desc
        self.understand_calls = 0

    def describe_image(self, image_bytes, meal_mode=False):
        return self.desc

    def understand(self, *a, **k):
        self.understand_calls += 1
        return UnderstandResult(
            output=UnderstandingOutput(
                intent=Intent.INPUT,
                extracted_data=ExtractedData(metrics=[
                    Metric(type="blood_glucose", value=5.09, unit="mmol/L"),
                ]),
                draft_reply="您今天已记录过血糖，要覆盖还是新增？",
                risk_flags=["NONE"],
            ),
            parse_error=False,
            model="stub",
            raw="",
        )


def _setup(monkeypatch):
    workdir = tempfile.mkdtemp(prefix="t_lab_delivery_", dir="/tmp")
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{workdir}/t.db")
    monkeypatch.setenv("PUBLIC_BASE_URL", "https://test.example.com")
    monkeypatch.delenv("DASHSCOPE_API_KEY", raising=False)
    monkeypatch.delenv("COMPOSER_ENABLED", raising=False)
    db.reset_for_tests()
    db.init_db()
    return workdir


def _pipe(monkeypatch, desc):
    workdir = _setup(monkeypatch)
    eyes = _Eyes(desc)
    kf = _Kf()
    pipe = KfPipeline(
        kf=kf, understander=eyes, report_extractor=_Extractor(),
        cursor_store=CursorStore(Path(workdir) / "c.json"))
    return pipe, kf, eyes


def _consent(user, kf_id):
    session = db.get_session()
    try:
        repo = ClientRepository(session)
        repo.set_consent(user, kf_id, sm.CONSENT_VERSION)
        repo.update_profile(user, kf_id, age=45, gender="男")
        repo.set_nickname(user, "大熊")
        return repo.get_or_create(user, kf_id)
    finally:
        session.close()


def _seed_glucose(profile_id):
    session = db.get_session()
    try:
        RecordRepository(session).save_input(
            client_id=profile_id,
            raw_text="血糖 5.09",
            extracted=ExtractedData(metrics=[
                Metric(type="blood_glucose", value=5.09, unit="mmol/L"),
            ]),
            normalized_metrics=None,
            confidence=0.9,
            msgid="seed-glu",
        )
    finally:
        session.close()


def _file_report(profile_id, *, subject_type, exam_date, metrics, name="",
                 relative_id=None, comment=""):
    session = db.get_session()
    try:
        repo = ReportRepository(session)
        if subject_type == "relative" and relative_id is None:
            relative = repo.sync_relative(profile_id, {
                "name": name, "age": 70, "gender": "男", "slot": 1,
            })
            relative_id = relative.id
        filed = repo.add_report(
            profile_id, subject_type=subject_type, relative_id=relative_id,
            doc_kind="lab_report", exam_date=exam_date, summary="检验报告",
            metrics=metrics, ai_comment=comment or None,
            conclusions=["确诊糖尿病"] if comment else None,
        )
        return relative_id, filed.id
    finally:
        session.close()


def _image(user, msgid="img1"):
    return {
        "msgtype": "image", "origin": 3, "external_userid": user,
        "msgid": msgid, "image": {"media_id": msgid},
    }


def _text(user, content, msgid):
    return {
        "msgtype": "text", "origin": 3, "external_userid": user,
        "msgid": msgid, "text": {"content": content},
    }


def _run(pipe, kf_id, messages):
    async def _go():
        for msg in messages:
            await pipe._process_msg(kf_id, msg)
        await pipe.debouncer.flush(Debouncer.make_key(kf_id, messages[0]["external_userid"]))

    asyncio.run(_go())


def _records():
    session = db.get_session()
    try:
        return list(session.scalars(select(HealthRecord)))
    finally:
        session.close()


def _gates(user):
    session = db.get_session()
    try:
        rows = list(session.scalars(select(MessageLog).where(
            MessageLog.external_userid == user,
        )))
    finally:
        session.close()
    return rows


def _metric(name, value, flag="N", ref="3.9-6.1"):
    return {
        "name": name, "type": "other", "value": value,
        "unit": "mmol/L", "flag": flag, "ref_range": ref,
    }


def test_d1_radiate_and_imaging_resend_without_dup(monkeypatch):
    user, kf_id = "u_d1", "kf1"
    for desc in (RADIATE, IMAGING):
        pipe, kf, eyes = _pipe(monkeypatch, desc)
        profile = _consent(user, kf_id)
        _seed_glucose(profile.id)
        _run(pipe, kf_id, [_image(user, "img-" + desc[:4])])
        assert kf.sent == [sm.LAB_OCR_RESEND]
        assert eyes.understand_calls == 0
        assert len(_records()) == 1
        rows = _gates(user)
        incoming = [row.content for row in rows if row.direction == "in"]
        assert incoming and incoming[0].startswith("[报告]")
        assert not any(text.startswith("[图片]") for text in incoming)
        assert all(row.gate_action != "dup_ask" for row in rows)
        db.reset_for_tests()


def test_d2_counted_reports_without_context_compare_or_hold(monkeypatch):
    pipe, _kf, eyes = _pipe(monkeypatch, RADIATE)
    user, kf_id = "u_d2", "kf1"
    profile = _consent(user, kf_id)
    reply = pipe._reply(["这2份报告帮我做下对比"], kf_id, user, "d2")
    assert eyes.understand_calls == 1
    assert reply == sm.LAB_COMPARE_WAIT_IMAGE
    assert (kf_id, user) in pipe._pending_lab_compare
    assert "饮食" not in reply
    _file_report(
        profile.id, subject_type="self", exam_date="2026-10-12",
        metrics=[_metric("葡萄糖", 5.09, flag="N")])
    reply = pipe._reply(["这2份报告帮我做下对比"], kf_id, user, "d2b")
    assert "目前只识别到一份" in reply
    assert "2026-10-12" in reply
    assert "/h5/lab-compare" not in reply
    assert eyes.understand_calls == 2


def test_d3_same_batch_fail_and_compare_never_dup(monkeypatch):
    user, kf_id = "u_d3", "kf1"
    pipe, kf, eyes = _pipe(monkeypatch, RADIATE)
    profile = _consent(user, kf_id)
    _seed_glucose(profile.id)
    _file_report(
        profile.id, subject_type="relative", name="张华斌",
        exam_date="2026-10-12", metrics=[_metric("葡萄糖", 5.09)])
    reply = pipe._reply([
        "[图片] " + RADIATE,
        "这2份报告帮我做下对比",
    ], kf_id, user, "d3")
    assert reply == sm.LAB_OCR_COMPARE_RESEND
    assert "血糖" not in reply and "覆盖" not in reply
    assert eyes.understand_calls == 1
    assert len(_records()) == 1
    assert (kf_id, user) in pipe._pending_lab_compare
    assert _gates(user)[-1].gate_action == "lab_ocr_resend"

    pipe, kf, eyes = _pipe(monkeypatch, RADIATE)
    profile = _consent(user, kf_id)
    _seed_glucose(profile.id)
    _run(pipe, kf_id, [
        _text(user, "这2份报告帮我做下对比", "t1"),
        _image(user, "img1"),
    ])
    assert kf.sent == [sm.LAB_OCR_COMPARE_RESEND]
    assert eyes.understand_calls == 1
    assert len(_records()) == 1
    assert all(row.gate_action != "dup_ask" for row in _gates(user))
    assert not any("覆盖" in text for text in kf.sent)

    pipe, kf, eyes = _pipe(monkeypatch, RADIATE)
    profile = _consent(user, kf_id)
    _seed_glucose(profile.id)
    _run(pipe, kf_id, [
        _image(user, "img2"),
        _text(user, "这2份报告帮我做下对比", "t2"),
    ])
    assert sm.LAB_OCR_RESEND in kf.sent or sm.LAB_OCR_COMPARE_RESEND in kf.sent
    assert eyes.understand_calls >= 1
    assert len(_records()) == 1
    assert all(row.gate_action != "dup_ask" for row in _gates(user))
    blob = "\n".join(kf.sent)
    assert "覆盖" not in blob
    assert "血糖" not in blob or "目前只识别到一份" in blob


def test_d4_lunch_photo_is_not_lab_overall(monkeypatch):
    pipe, _kf, eyes = _pipe(monkeypatch, "今日午餐 米饭和青菜")
    user, kf_id = "u_d4", "kf1"
    _consent(user, kf_id)
    eyes.understand = lambda *a, **k: UnderstandResult(
        output=UnderstandingOutput(
            intent=Intent.CHAT,
            extracted_data=ExtractedData(),
            draft_reply="这顿看起来是午餐。",
            risk_flags=["NONE"],
        ),
        parse_error=False, model="stub", raw="",
    )
    reply = pipe._reply(
        ["[图片] 今日午餐 米饭和青菜", "帮我看看"], kf_id, user, "d4")
    assert "目前只识别到一份" not in reply
    assert "按同名项目对照" not in reply
    assert sm.LAB_OCR_COMPARE_RESEND not in reply
    assert _gates(user)[-1].gate_action != "lab_report_overall"


def test_d5_two_periods_emit_signed_link_not_full_table(monkeypatch):
    pipe, _kf, _eyes = _pipe(monkeypatch, RADIATE)
    user, kf_id = "u_d5", "kf1"
    profile = _consent(user, kf_id)
    names = ["葡萄糖", "糖化血红蛋白", "谷丙转氨酶", "尿酸", "肌酐"]
    first = [_metric(name, 5 + i, flag="N") for i, name in enumerate(names)]
    second = [_metric(name, 6 + i, flag="H", ref="3.9-6.1") for i, name in enumerate(names)]
    rel_id, _old = _file_report(
        profile.id, subject_type="relative", name="张华斌",
        exam_date="2026-10-12", metrics=first,
        comment="建议服用二甲双胍，已经好转")
    _file_report(
        profile.id, subject_type="relative", name="张华斌",
        relative_id=rel_id, exam_date="2026-10-29", metrics=second)
    reply = pipe._reply(["这2份报告帮我做下对比"], kf_id, user, "d5")
    assert "打开可看表" in reply
    assert "已按张华斌档整理两期对照" in reply
    assert reply.count("\n· ") <= 3
    assert "肌酐" not in reply
    assert "/h5/lab-compare" in reply
    url = next(part for part in reply.split() if part.startswith("https://"))
    query = urlparse(url).query
    assert "张华斌" not in query
    parsed = parse_qs(query)
    assert parsed["who"][0] == f"r{rel_id}"
    assert verify_lab_compare(
        parsed["u"][0], parsed["who"][0], parsed["a"][0], parsed["b"][0],
        parsed["exp"][0], parsed["sig"][0])
    app = FastAPI()
    app.include_router(lab_compare_router)
    client = TestClient(app)
    page = client.get(urlparse(url).path + "?" + query)
    assert page.status_code == 200
    body = page.text
    assert "对照对象：亲属（张华斌）" in body
    assert "10-12" in body and "10-29" in body
    assert "葡萄糖" in body and "肌酐" in body
    assert "参考 3.9-6.1" in body
    assert "只整理，不做诊断" in body
    for word in _BANNED:
        assert word not in body, word
    assert "二甲双胍" not in body


_LUCY_DENY = (
    "对照链接已失效",
    "这份体检对照打不开了，多半是链接过期或档案已更新。",
    "请回到企微对话，再说一次「对比」，我给你发新的对照链接。",
)
_DENY_BANNED = ("无权", "拒绝", "错误码", "诊断", "恐吓", "硬闸", "误建")


def _assert_html_deny(response):
    """L3：403 是企微可读 HTML，文案是 Lucy 定稿三条，不是裸 JSON。"""
    ctype = (response.headers.get("content-type") or "").lower()
    assert response.status_code == 403
    assert "text/html" in ctype
    assert "charset=utf-8" in ctype
    assert 'meta charset="utf-8"' in response.text
    for line in _LUCY_DENY:
        assert line in response.text
    assert "<h1>对照链接已失效</h1>" in response.text
    assert '"detail"' not in response.text
    assert not response.text.lstrip().startswith("{")
    for word in _DENY_BANNED:
        assert word not in response.text, word


def test_d6_bad_and_expired_signature_are_403(monkeypatch):
    _setup(monkeypatch)
    user = "u_d6"
    profile = _consent(user, "kf1")
    _rel, first = _file_report(
        profile.id, subject_type="self", exam_date="2026-10-12",
        metrics=[_metric("葡萄糖", 6.1, flag="N")])
    _rel, second = _file_report(
        profile.id, subject_type="self", exam_date="2026-10-29",
        metrics=[_metric("葡萄糖", 7.2, flag="H")])
    app = FastAPI()
    app.include_router(lab_compare_router)
    client = TestClient(app)
    url = lab_compare_url(user, "self", first, second)
    parsed = parse_qs(urlparse(url).query)
    _assert_html_deny(client.get("/h5/lab-compare"))
    assert client.get(urlparse(url).path + "?" + urlparse(url).query).status_code == 200
    tampered = dict(parsed)
    tampered["b"] = [str(int(parsed["b"][0]) + 9)]
    _assert_html_deny(client.get(
        "/h5/lab-compare", params={k: v[0] for k, v in tampered.items()}))
    expired = int(time.time()) - 30
    sig = sign_lab_compare(user, "self", first, second, expired)
    assert not verify_lab_compare(user, "self", first, second, expired, sig)
    _assert_html_deny(client.get("/h5/lab-compare", params={
        "u": user, "who": "self", "a": first, "b": second,
        "exp": expired, "sig": sig,
    }))
    too_long = int(time.time()) + LAB_COMPARE_TTL_CAP + 3600
    long_sig = sign_lab_compare(user, "self", first, second, too_long)
    assert not verify_lab_compare(user, "self", first, second, too_long, long_sig)
    foreign = lab_compare_url("someone-else", "self", first, second)
    _assert_html_deny(client.get(urlparse(foreign).path + "?" + urlparse(foreign).query))
    wrong_who = lab_compare_url(user, "r99", first, second)
    _assert_html_deny(client.get(
        urlparse(wrong_who).path + "?" + urlparse(wrong_who).query))
    fresh = urlparse(lab_compare_url(user, "self", first, second))
    delta = int(parse_qs(fresh.query)["exp"][0]) - int(time.time())
    assert LAB_COMPARE_TTL_DEFAULT - 5 <= delta <= LAB_COMPARE_TTL_DEFAULT + 5
    capped = urlparse(lab_compare_url(
        user, "self", first, second, ttl_seconds=10 * 24 * 3600))
    cap_delta = int(parse_qs(capped.query)["exp"][0]) - int(time.time())
    assert LAB_COMPARE_TTL_CAP - 5 <= cap_delta <= LAB_COMPARE_TTL_CAP + 5
    page = client.get(fresh.path + "?" + fresh.query)
    assert page.status_code == 200
    assert "对照对象：本人" in page.text
    assert "6.1" in page.text and "7.2" in page.text
    assert "+1.1" in page.text
    assert "只整理，不做诊断" in page.text
    for word in _BANNED:
        assert word not in page.text, word
