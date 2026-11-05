"""化验空身份先问；识图失败且描述像化验单时不记本人打卡。

不调用 DashScope。lab_compare 与 report_identity 分属两个挂起键。
"""
from __future__ import annotations

import asyncio
import tempfile
from pathlib import Path
from types import SimpleNamespace

from sqlalchemy import select

from ai_platform.understand.report_ocr import ReportExtraction, ReportMetric
from ai_platform.understand.understander import UnderstandResult
from gateway.debounce.debouncer import Debouncer
from gateway.pipeline import CursorStore, KfPipeline
from persistence import db
from persistence.models import HealthRecord, HealthReport, RelativeProfile
from persistence.pending_store import PendingStore
from persistence.repositories import ClientRepository, DraftRepository
from shared.constants import service_messages as sm
from shared.schemas.understanding import (
    ExtractedData, Intent, Metric, UnderstandingOutput,
)
from shared.utils.report_identity import resolve_report_subject

KF = "kf_empty"
USER = "u_empty_lab"


class _Kf:
    def __init__(self):
        self.sent = []

    def trans_service_state(self, *a, **k):
        pass

    def send_text(self, u, k, c):
        self.sent.append(c)

    def get_media(self, media_id):
        return f"img-{media_id}".encode()


class _Extractor:
    def __init__(self, page):
        self.page = page
        self.calls = 0

    def extract(self, image_bytes):
        self.calls += 1
        return self.page


class _Quiet:
    def understand(self, *a, **k):
        return UnderstandResult(
            output=UnderstandingOutput(
                intent=Intent.CHAT,
                extracted_data=ExtractedData(),
                draft_reply="收到。",
                risk_flags=["NONE"],
            ),
            parse_error=False,
            model="stub",
            raw="",
        )

    def describe_image(self, *a, **k):
        return None


def _glucose(value=5.09, name="空腹血糖"):
    return ReportMetric(
        type="blood_glucose", name=name, value=value,
        unit="mmol/L", category="biochem",
    )


def _lab(*, name=None, age=None, gender=None, exam_date="2026-11-05",
         summary="检验报告", metrics=None):
    return ReportExtraction(
        doc_kind="lab_report",
        patient_name=name,
        age=age,
        gender=gender,
        exam_date=exam_date,
        summary=summary,
        metrics=metrics if metrics is not None else [_glucose()],
    )


def _pipe(monkeypatch, page, understander=None):
    workdir = tempfile.mkdtemp(prefix="t_empty_lab_", dir="/tmp")
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{workdir}/t.db")
    monkeypatch.delenv("DASHSCOPE_API_KEY", raising=False)
    monkeypatch.delenv("COMPOSER_ENABLED", raising=False)
    db.reset_for_tests()
    db.init_db()
    kf = _Kf()
    pipe = KfPipeline(
        kf=kf,
        understander=understander or _Quiet(),
        report_extractor=_Extractor(page),
        cursor_store=CursorStore(Path(workdir) / "c.json"),
    )

    async def _noop(*a, **k):
        return None

    monkeypatch.setattr(pipe, "_assess_and_settle_report_link", _noop)
    monkeypatch.setattr(pipe, "_fill_report_comments", _noop)
    s = db.get_session()
    try:
        ClientRepository(s).set_consent(USER, KF, sm.CONSENT_VERSION)
        ClientRepository(s).update_profile(USER, KF, age=45, gender="男")
        ClientRepository(s).set_nickname(USER, "大熊")
    finally:
        s.close()
    return pipe, kf


def _image(pipe, msgid="img1"):
    msg = {
        "msgtype": "image", "origin": 3, "external_userid": USER,
        "msgid": msgid, "image": {"media_id": msgid},
    }
    asyncio.run(pipe._process_msg(KF, msg))


def _say(pipe, text, msgid="t1"):
    msg = {
        "msgtype": "text", "origin": 3, "external_userid": USER,
        "msgid": msgid, "text": {"content": text},
    }
    asyncio.run(pipe._process_msg(KF, msg))
    asyncio.run(pipe.debouncer.flush(Debouncer.make_key(KF, USER)))


def _log_in(text: str):
    from persistence.repositories import MessageLogRepository
    s = db.get_session()
    try:
        MessageLogRepository(s).log(KF, USER, "in", text)
    finally:
        s.close()


def _snap():
    s = db.get_session()
    try:
        profile = ClientRepository(s).get_or_create(USER, KF)
        reports = []
        for rep in s.scalars(select(HealthReport)).all():
            reports.append({
                "subject_type": rep.subject_type,
                "relative_id": rep.relative_id,
                "doc_kind": rep.doc_kind,
                "exam_date": rep.exam_date,
                "metrics": {i.raw_name: i.value for i in rep.indicators},
            })
        relatives = [{
            "id": rel.id, "relation": rel.relation, "name": rel.name,
            "age": rel.age, "gender": rel.gender, "slot": rel.slot,
        } for rel in s.scalars(select(RelativeProfile)).all()]
        records = []
        for row in s.scalars(select(HealthRecord)).all():
            records.append(list(row.metrics or []))
        return {
            "profile": {
                "nickname": profile.nickname,
                "age": profile.age,
                "gender": profile.gender,
            },
            "reports": reports,
            "relatives": relatives,
            "records": records,
            "draft": DraftRepository(s).get_draft(USER),
        }
    finally:
        s.close()


def _no_self_file(snap):
    assert snap["profile"] == {"nickname": "大熊", "age": 45, "gender": "男"}
    assert snap["records"] == []
    assert not any(r["subject_type"] == "self" for r in snap["reports"])
    assert snap["draft"] is None


def _no_self_words(texts):
    blob = "\n".join(texts)
    assert "你的血糖" not in blob
    assert "您的血糖" not in blob


def test_named_unique_self_stays_silent_and_zhang_is_not_empty_ask():
    """L7 / L4 归人口径：有姓名的唯一本人不问；张华斌对不上本人不是空身份。"""
    self_hit = resolve_report_subject(
        SimpleNamespace(nickname="大熊", age=45, gender="男"),
        [],
        {"patient_name": "大熊", "age": 45, "gender": "男"},
    )
    assert self_hit.action == "self"
    other = resolve_report_subject(
        SimpleNamespace(nickname="大熊", age=45, gender="男"),
        [],
        {"patient_name": "张华斌", "age": 70, "gender": "男"},
    )
    assert other.action == "new_relative"
    assert other.ask_kind != "empty_identity"
    # 有年龄性别且唯一对上本人：不问。不是「每张化验都先问」。
    partial = resolve_report_subject(
        SimpleNamespace(nickname="大熊", age=45, gender="男"),
        [],
        {"patient_name": None, "age": 45, "gender": "男"},
    )
    assert partial.action == "self"
    # 本人档空白、报告有姓名、没有亲属冲突：仍本人。与「全空」不是同一条。
    blank_profile = resolve_report_subject(
        SimpleNamespace(nickname=None, age=None, gender=None),
        [],
        {"patient_name": "张华斌", "age": 70, "gender": "男"},
    )
    assert blank_profile.action == "self"


def test_l1_empty_lab_asks_and_does_not_file_self(monkeypatch):
    pipe, kf = _pipe(monkeypatch, _lab())
    _image(pipe)
    assert kf.sent == [sm.LAB_EMPTY_WHO_ASK]
    assert "先不写入" in kf.sent[0]
    assert "称呼" in kf.sent[0]
    _no_self_words(kf.sent)
    snap = _snap()
    _no_self_file(snap)
    assert snap["reports"] == []
    assert snap["relatives"] == []
    pending = pipe._pending_report_identity.get((KF, USER))
    assert pending["reason"] == "empty_identity"
    assert pending["mode"] == "ask"
    assert pipe._pending_body_comp.get((KF, USER)) is None


def test_l2_yes_mine_files_self_once(monkeypatch):
    pipe, kf = _pipe(monkeypatch, _lab())
    _image(pipe)
    _say(pipe, "是我的", "mine")
    snap = _snap()
    assert snap["profile"] == {"nickname": "大熊", "age": 45, "gender": "男"}
    assert len(snap["reports"]) == 1
    assert snap["reports"][0]["subject_type"] == "self"
    assert snap["reports"][0]["relative_id"] is None
    assert snap["reports"][0]["metrics"]["空腹血糖"] == 5.09
    assert snap["relatives"] == []
    assert snap["records"] == []
    _no_self_words(kf.sent[:1])
    assert pipe._pending_report_identity.get((KF, USER)) is None
    _say(pipe, "是我的", "mine-2")
    assert len(_snap()["reports"]) == 1


def test_l3_relative_confirm_uses_slot_and_full_slots_do_not_fall_back(monkeypatch):
    pipe, kf = _pipe(monkeypatch, _lab())
    _log_in("姥爷这张化验我先拍给你")
    _image(pipe)
    assert len(kf.sent) == 1
    assert "姥爷" in kf.sent[0]
    assert "请确认" in kf.sent[0]
    assert "不会写入档案" in kf.sent[0]
    _no_self_file(_snap())
    _say(pipe, "是", "yes-laoye")
    snap = _snap()
    assert snap["profile"]["age"] == 45 and snap["profile"]["gender"] == "男"
    assert len(snap["reports"]) == 1
    assert snap["reports"][0]["subject_type"] == "relative"
    assert len(snap["relatives"]) == 1
    assert snap["relatives"][0]["relation"] == "姥爷"
    assert snap["reports"][0]["relative_id"] == snap["relatives"][0]["id"]
    assert not any(r["subject_type"] == "self" for r in snap["reports"])

    pipe, kf = _pipe(monkeypatch, _lab(name=None))
    _image(pipe, "img-friend")
    _say(pipe, "张雯", "friend")
    snap = _snap()
    assert len(snap["relatives"]) == 1
    assert snap["relatives"][0]["name"] == "张雯"
    assert snap["relatives"][0]["slot"] <= 2
    assert snap["reports"][0]["subject_type"] == "relative"
    assert not any(r["subject_type"] == "self" for r in snap["reports"])

    pipe, kf = _pipe(monkeypatch, _lab())
    s = db.get_session()
    try:
        repo = ClientRepository(s)
        repo.upsert_relative_archive(
            USER, relation="爸爸", name="爸名", age=70, gender="男")
        repo.upsert_relative_archive(
            USER, relation="妈妈", name="妈名", age=66, gender="女")
    finally:
        s.close()
    _image(pipe, "img-full")
    _say(pipe, "爸爸", "dad")
    snap = _snap()
    s = db.get_session()
    try:
        shadow = ClientRepository(s).list_relatives(USER)
    finally:
        s.close()
    assert len(shadow) == 2
    assert {r.get("relation") for r in shadow} == {"爸爸", "妈妈"}
    dad_shadow = next(r for r in shadow if r.get("relation") == "爸爸")
    assert dad_shadow.get("age") == 70
    dad = next(r for r in snap["relatives"] if r["relation"] == "爸爸")
    assert dad["age"] == 70
    assert len(snap["reports"]) == 1
    assert snap["reports"][0]["subject_type"] == "relative"
    assert snap["reports"][0]["relative_id"] == dad["id"]
    assert not any(r["subject_type"] == "self" for r in snap["reports"])

    pipe, kf = _pipe(monkeypatch, _lab())
    s = db.get_session()
    try:
        repo = ClientRepository(s)
        repo.upsert_relative_archive(
            USER, relation="爸爸", name="爸名", age=70, gender="男")
        repo.upsert_relative_archive(
            USER, relation="妈妈", name="妈名", age=66, gender="女")
    finally:
        s.close()
    _image(pipe, "img-new")
    _say(pipe, "王五", "third")
    snap = _snap()
    assert snap["reports"] == []
    assert snap["records"] == []
    assert snap["profile"] == {"nickname": "大熊", "age": 45, "gender": "男"}
    assert kf.sent[-1].startswith("这份报告上的信息")
    assert "2" in kf.sent[-1]
    pending = pipe._pending_report_identity.get((KF, USER))
    assert pending is not None
    assert pending.get("reason") != "empty_identity"
    assert "亲属档已满 2 位" in (pending.get("mismatch") or {}).get("reasons", [])


def test_l4_named_zhang_files_relative_without_empty_ask(monkeypatch):
    pipe, kf = _pipe(monkeypatch, _lab(name="张华斌", age=70, gender="男"))
    _image(pipe)
    assert sm.LAB_EMPTY_WHO_ASK not in kf.sent
    assert not any("没有姓名" in c for c in kf.sent)
    assert not any(c.startswith("这份报告上的信息") for c in kf.sent)
    snap = _snap()
    assert snap["profile"] == {"nickname": "大熊", "age": 45, "gender": "男"}
    assert len(snap["reports"]) == 1
    assert snap["reports"][0]["subject_type"] == "relative"
    assert len(snap["relatives"]) == 1
    assert snap["relatives"][0]["name"] == "张华斌"
    assert snap["relatives"][0]["age"] == 70
    assert not any(r["subject_type"] == "self" for r in snap["reports"])


def test_l5_ocr_fail_lab_describe_does_not_check_in(monkeypatch):
    class _Desc:
        def __init__(self):
            self.understand_calls = 0

        def describe_image(self, image_bytes, meal_mode=False):
            return "江南大学附属医院检验报告 空腹血糖 5.09 餐后血糖 7.8"

        def understand(self, *a, **k):
            self.understand_calls += 1
            raise AssertionError("化验描述不得进理解层")

    desc = _Desc()
    pipe, kf = _pipe(monkeypatch, None, understander=desc)
    pipe.report_extractor = _Extractor(None)
    store = PendingStore("lab_compare", ttl_seconds=7 * 24 * 3600)
    pipe._pending_lab_compare = store
    store[(KF, USER)] = {"text": "帮我做个对比"}
    _image(pipe, "ocr-fail")
    # 对照已经挂起时，识别失败先回重试，不进入图片描述，也不清掉挂起。
    assert kf.sent == [sm.LAB_COMPARE_OCR_RETRY]
    _no_self_words(kf.sent)
    assert "血糖" not in kf.sent[0]
    assert "覆盖" not in kf.sent[0]
    assert desc.understand_calls == 0
    snap = _snap()
    assert snap["reports"] == []
    assert snap["records"] == []
    assert store.get((KF, USER)) is not None


def test_l5_save_gate_drops_metrics_and_self_attribution(monkeypatch):
    class _Glu:
        def understand(self, *a, **k):
            return UnderstandResult(
                output=UnderstandingOutput(
                    intent=Intent.INPUT,
                    extracted_data=ExtractedData(metrics=[
                        Metric(type="blood_glucose", value=5.09, unit="mmol/L"),
                    ]),
                    draft_reply="报告显示你的血糖（空腹 5.09）。",
                    risk_flags=["NONE"],
                ),
                parse_error=False,
                model="stub",
                raw="",
            )

        def describe_image(self, *a, **k):
            return None

    pipe, _kf = _pipe(monkeypatch, None, understander=_Glu())
    reply = pipe._reply(
        ["[图片] 江南大学附属医院检验报告 空腹血糖 5.09 餐后血糖 7.8"],
        KF, USER, "gate-1",
    )
    assert reply == sm.LAB_OCR_RESEND
    assert "你的" not in reply
    assert "血糖" not in reply
    snap = _snap()
    assert snap["records"] == []
    assert snap["reports"] == []


def test_l6_unnamed_body_comp_still_asks(monkeypatch):
    page = ReportExtraction(
        doc_kind="body_comp",
        patient_name=None,
        exam_date="2026-10-26",
        age=70,
        gender="男",
        summary="体成分",
        metrics=[ReportMetric(type="other", name="体重", value=72.85, unit="kg")],
    )
    pipe, kf = _pipe(monkeypatch, page)
    _image(pipe, "bc")
    assert kf.sent == [sm.BODY_COMP_WHO_ASK]
    assert pipe._pending_body_comp.get((KF, USER))["mode"] == "ask"
    assert pipe._pending_report_identity.get((KF, USER)) is None
    snap = _snap()
    assert snap["reports"] == []
    assert snap["records"] == []


def test_l7_named_self_files_without_asking(monkeypatch):
    pipe, kf = _pipe(
        monkeypatch, _lab(name="大熊", age=45, gender="男", summary="本人生化"))
    _image(pipe)
    assert sm.LAB_EMPTY_WHO_ASK not in kf.sent
    assert not any("没有姓名" in c for c in kf.sent)
    assert not any(c.startswith("这份报告上的信息") for c in kf.sent)
    snap = _snap()
    assert len(snap["reports"]) == 1
    assert snap["reports"][0]["subject_type"] == "self"
    assert snap["reports"][0]["relative_id"] is None
    assert snap["relatives"] == []
    assert snap["profile"] == {"nickname": "大熊", "age": 45, "gender": "男"}
    assert pipe._pending_report_identity.get((KF, USER)) is None


def test_l8_identity_before_lab_compare(monkeypatch):
    pipe, kf = _pipe(monkeypatch, _lab(exam_date="2026-10-12"))
    store = PendingStore("lab_compare", ttl_seconds=7 * 24 * 3600)
    pipe._pending_lab_compare = store
    store[(KF, USER)] = {"text": "帮我做个对比"}
    _image(pipe)
    assert kf.sent == [sm.LAB_EMPTY_WHO_ASK]
    assert "目前只识别到一份" not in kf.sent[0]
    assert "按同名项目对照" not in kf.sent[0]
    _no_self_file(_snap())
    assert pipe._pending_report_identity.get((KF, USER))["reason"] == "empty_identity"
    assert store.get((KF, USER)) == {"text": "帮我做个对比"}
    _say(pipe, "帮我做个对比", "cmp")
    assert all("目前只识别到一份" not in c for c in kf.sent)
    assert all("按同名项目对照" not in c for c in kf.sent)
    assert all("目前还没有识别到可对照" not in c for c in kf.sent)
    _no_self_file(_snap())
    assert store.get((KF, USER)) == {"text": "帮我做个对比"}
    assert pipe._pending_report_identity.get((KF, USER))["reason"] == "empty_identity"
    _say(pipe, "是我的", "mine")
    snap = _snap()
    assert len(snap["reports"]) == 1
    assert snap["reports"][0]["subject_type"] == "self"
    assert any(
        ("目前只识别到一份" in c) or ("按同名项目对照" in c)
        or ("目前还没有识别到可对照" in c)
        for c in kf.sent
    )
    assert store.get((KF, USER)) is None
    _no_self_words([kf.sent[0]])
