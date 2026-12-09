"""体成分 / 体检图：无姓名先问是谁；近文有明确称呼先确认。

确认或回答是谁之后才写入对应档案，只写一次。否认、没确认、没说清都不写。
数字是代码从这张图抽出的读数，不写诊断，不编姓名。
化验单姓名、年龄、性别都空时先问是谁，不再默认本人。
"""
from __future__ import annotations

import asyncio
import tempfile
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from ai_platform.understand.report_ocr import ReportExtraction, ReportMetric
from gateway.debounce.debouncer import Debouncer
from gateway.pipeline import CursorStore, KfPipeline
from persistence import db
from persistence.models import HealthRecord, HealthReport, RelativeProfile
from persistence.repositories import (
    AdviceDraftRepository, ClientRepository, DraftRepository, MessageLogRepository,
)
from shared.constants import service_messages as sm
from shared.utils.report_identity import (
    body_comp_owner_answer, clear_relative_address, report_has_patient_name,
    resolve_report_subject,
)
from shared.utils.report_text import compare_report_numbers

KF = "kf_bc"
USER = "u_body_comp"

_DIAGNOSIS = ("诊断", "治疗", "用药", "患病", "处方", "脂肪肝", "你属于", "建议服用")

_PRIOR = (
    "姥爷体重72.6（73.1）体脂率31.3（32.0）内脂10（11）"
    "基础代谢1456（1400）水分55.2（54.8）皮下脂肪22.1（23.0）"
)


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


class _Stub:
    def __init__(self):
        self.calls = 0

    def understand(self, *a, **k):
        self.calls += 1
        raise AssertionError("体成分确认不该靠模型猜是谁")


def _pipe(monkeypatch, page):
    workdir = tempfile.mkdtemp(prefix="t_bc_", dir="/tmp")
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{workdir}/t.db")
    monkeypatch.delenv("DASHSCOPE_API_KEY", raising=False)
    monkeypatch.delenv("COMPOSER_ENABLED", raising=False)
    db.reset_for_tests()
    db.init_db()
    kf = _Kf()
    stub = _Stub()
    pipe = KfPipeline(
        kf=kf, understander=stub, report_extractor=_Extractor(page),
        cursor_store=CursorStore(Path(workdir) / "c.json"))
    s = db.get_session()
    try:
        ClientRepository(s).set_consent(USER, KF, sm.CONSENT_VERSION)
        ClientRepository(s).update_profile(USER, KF, age=40, gender="女")
        ClientRepository(s).set_nickname(USER, "李四")
    finally:
        s.close()
    return pipe, kf, stub


def _image(summary="体成分", *, kind="body_comp", name=None, exam_date="2026-10-26"):
    return ReportExtraction(
        doc_kind=kind,
        patient_name=name,
        exam_date=exam_date,
        age=70,
        gender="男",
        summary=summary,
        metrics=[
            ReportMetric(type="other", name="体重", value=72.85, unit="kg"),
            ReportMetric(type="other", name="BMI", value=27.4, unit=""),
            ReportMetric(type="other", name="体脂率", value=31.3, unit="%"),
            ReportMetric(type="other", name="骨骼肌", value=44.3, unit="kg"),
        ],
    )


def _send_image(pipe, msgid="img1"):
    msg = {
        "msgtype": "image", "origin": 3, "external_userid": USER,
        "msgid": msgid, "image": {"media_id": "m1"},
    }
    asyncio.run(pipe._process_msg(KF, msg))


def _log_in(text: str):
    s = db.get_session()
    try:
        MessageLogRepository(s).log(KF, USER, "in", text)
    finally:
        s.close()


def _assert_no_archive():
    snap = _archive()
    assert snap["profile"] == {"nickname": "李四", "age": 40, "gender": "女"}
    assert snap["shadow"] == []
    assert snap["draft"] is None
    assert snap["reports"] == []
    assert snap["relatives"] == []
    assert snap["records"] == 0
    assert snap["advice"] == []


def _say(pipe, text, msgid="t1"):
    msg = {
        "msgtype": "text", "origin": 3, "external_userid": USER,
        "msgid": msgid, "text": {"content": text},
    }
    asyncio.run(pipe._process_msg(KF, msg))
    asyncio.run(pipe.debouncer.flush(Debouncer.make_key(KF, USER)))


def _archive():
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
                "summary": rep.summary,
                "conclusions": list(rep.conclusions or []),
                "ai_comment": rep.ai_comment,
                "metrics": {i.raw_name: i.value for i in rep.indicators},
            })
        relatives = [{
            "id": rel.id, "relation": rel.relation, "name": rel.name,
            "age": rel.age, "gender": rel.gender,
        } for rel in s.scalars(select(RelativeProfile)).all()]
        return {
            "profile": {
                "nickname": profile.nickname,
                "age": profile.age,
                "gender": profile.gender,
            },
            "shadow": ClientRepository(s).list_relatives(USER),
            "draft": DraftRepository(s).get_draft(USER),
            "reports": reports,
            "relatives": relatives,
            "records": len(list(s.scalars(select(HealthRecord)))),
            "advice": AdviceDraftRepository(s).list_for_client(USER),
        }
    finally:
        s.close()


def _assert_owner_untouched(snap):
    assert snap["profile"] == {"nickname": "李四", "age": 40, "gender": "女"}
    assert snap["draft"] is None
    assert snap["records"] == 0
    assert snap["advice"] == []


def _assert_sheet_metrics(metrics: dict):
    assert metrics["体重"] == pytest.approx(72.85)
    assert metrics["BMI"] == pytest.approx(27.4)
    assert metrics["体脂率"] == pytest.approx(31.3)
    assert metrics["骨骼肌"] == pytest.approx(44.3)
    assert "内脂" not in metrics
    assert "脂肪肝" not in metrics


def _assert_no_diagnosis(text: str):
    for word in _DIAGNOSIS:
        assert word not in (text or ""), word


def test_lab_empty_identity_asks_not_self():
    """化验空身份先问。占位姓名「本人」同样不算有姓名。体成分无姓名不走这条。"""
    decision = resolve_report_subject(
        SimpleNamespace(nickname="李四", age=40, gender="女"),
        [],
        {"patient_name": None, "age": None, "gender": None},
    )
    assert decision.action == "ask"
    assert decision.ask_kind == "empty_identity"
    placeholder = resolve_report_subject(
        SimpleNamespace(nickname="李四", age=40, gender="女"),
        [],
        {"patient_name": "本人", "age": None, "gender": ""},
    )
    assert placeholder.action == "ask"
    assert placeholder.ask_kind == "empty_identity"


def test_relative_address_is_only_a_single_clear_term():
    assert clear_relative_address(["姥爷今天的体重72.6"]) == "姥爷"
    assert clear_relative_address(["家人的体成分"]) is None
    assert clear_relative_address(["我的"]) is None
    assert clear_relative_address(["姥爷和奶奶都测了"]) is None
    assert clear_relative_address(["[报告] 姥爷体重 70"]) is None
    assert report_has_patient_name(SimpleNamespace(patient_name=None)) is False
    assert report_has_patient_name(SimpleNamespace(patient_name="本人")) is False
    assert report_has_patient_name(SimpleNamespace(patient_name="王五")) is True


def test_unnamed_body_comp_asks_and_does_not_assume_self(monkeypatch):
    pipe, kf, stub = _pipe(monkeypatch, _image())
    _send_image(pipe)
    assert kf.sent == [sm.BODY_COMP_WHO_ASK]
    assert "谁" in kf.sent[0]
    assert "第1份" not in kf.sent[0]
    assert "李四" not in kf.sent[0]
    assert "张华斌" not in kf.sent[0]
    assert "本人" not in kf.sent[0]
    assert "已记下" not in kf.sent[0]
    _assert_no_diagnosis(kf.sent[0])
    _assert_no_archive()
    assert stub.calls == 0


def test_unnamed_physical_exam_also_asks(monkeypatch):
    pipe, kf, _stub = _pipe(monkeypatch, _image("体检数字", kind="physical_exam"))
    _send_image(pipe)
    assert kf.sent == [sm.BODY_COMP_WHO_ASK]
    _assert_no_archive()


def test_two_relatives_in_chat_asks_instead_of_picking(monkeypatch):
    pipe, kf, _stub = _pipe(monkeypatch, _image())
    _log_in("姥爷和奶奶今天都测了体成分")
    _send_image(pipe)
    assert kf.sent == [sm.BODY_COMP_WHO_ASK]
    assert "姥爷" not in kf.sent[0]
    assert "奶奶" not in kf.sent[0]
    _assert_no_archive()


def test_laoye_context_confirms_and_does_not_write_archive(monkeypatch):
    pipe, kf, stub = _pipe(monkeypatch, _image())
    _log_in(_PRIOR)
    _send_image(pipe)
    assert len(kf.sent) == 1
    reply = kf.sent[0]
    assert reply.startswith("图上没有姓名")
    assert "姥爷" in reply
    assert "请确认" in reply
    assert "不会写入档案" in reply
    assert "2026-10-26" in reply
    assert "72.85" in reply
    assert "内脂 10（11）" in reply
    assert "基础代谢 1456（1400）" in reply
    assert "水分 55.2（54.8）" in reply
    assert "皮下脂肪 22.1（23.0）" in reply
    assert "李四" not in reply
    assert "张华斌" not in reply
    assert "本人" not in reply
    assert "已记下" not in reply
    assert "已预填" not in reply
    # 称呼确认包着读数，整段回复不是单独的「第1份」。
    assert not reply.strip().startswith("· 第1份")
    assert "第1份" in reply  # 近文那份没有日期，序号只是标签
    _assert_no_diagnosis(reply)
    _assert_no_archive()
    assert stub.calls == 0


def test_named_body_comp_does_not_ask_or_file(monkeypatch):
    pipe, kf, _stub = _pipe(monkeypatch, _image(name="王五"))
    _send_image(pipe)
    assert sm.BODY_COMP_WHO_ASK not in kf.sent
    assert not any("请确认是不是这位" in c for c in kf.sent)
    _assert_no_archive()


def test_compare_expands_fields_without_diagnosis():
    text = "\n".join([
        "[报告] 2026-10-26 体重 72.85（72.6） BMI 27.4 体脂率 31.3（31.5） "
        "内脂 10（11） 基础代谢 1456（1400） 水分 55.2（54.8） "
        "皮下脂肪 22.1（23） 骨骼肌 44.3",
        "考虑脂肪肝，建议治疗用药，诊断为肥胖",
    ])
    out = compare_report_numbers(text)
    assert "2026-10-26" in out
    assert "第1份" not in out
    assert "体重 72.85（72.6）" in out
    assert "内脂 10（11）" in out
    assert "基础代谢 1456（1400）" in out
    assert "水分 55.2（54.8）" in out
    assert "皮下脂肪 22.1（23）" in out
    assert "骨骼肌 44.3" in out
    assert "不下结论" in out
    _assert_no_diagnosis(out)
    assert "已记下" not in out


def test_compare_keeps_visceral_fat_label_and_current_value_delta():
    single = compare_report_numbers("[报告] 内脏脂肪 10 体重 70")
    assert "内脏脂肪 10" in single
    assert "内脂" not in single
    paired = compare_report_numbers("\n".join([
        "[报告] 体重 72.6（73.1）",
        "[报告] 体重 72.85（72.6）",
    ]))
    assert "体重 72.6 → 72.85" in paired
    assert "73.1 →" not in paired
    assert "体重 72.6（73.1）" in paired
    assert "体重 72.85（72.6）" in paired


def test_organize_uses_code_numbers_not_model(monkeypatch):
    from ai_platform.understand.understander import UnderstandResult
    from shared.schemas.understanding import ExtractedData, UnderstandingOutput

    pipe, _kf, stub = _pipe(monkeypatch, _image())

    def _qa(*args, **kwargs):
        stub.calls += 1
        return UnderstandResult(
            output=UnderstandingOutput(
                intent="qa", qa_subtype="lifestyle",
                extracted_data=ExtractedData(),
                draft_reply="理解层先看过。",
                risk_flags=["NONE"],
            ),
            parse_error=False, model="stub", raw="")

    pipe.understander.understand = _qa
    _log_in(_PRIOR)
    _log_in("[报告] 2026-10-26 体重 72.85 BMI 27.4 体脂率 31.3 骨骼肌 44.3")
    reply = pipe._reply(
        ["按图片和上面的对话整理成今天的数据，括号里的内容不变"],
        KF, USER, "org-1")
    assert stub.calls == 1
    assert "内脂 10（11）" in reply
    assert "基础代谢 1456（1400）" in reply
    assert "水分 55.2（54.8）" in reply
    assert "皮下脂肪 22.1（23.0）" in reply
    assert "72.85" in reply
    assert "2026-10-26" in reply
    assert "李四" not in reply
    assert "张华斌" not in reply
    _assert_no_diagnosis(reply)
    s = db.get_session()
    try:
        profile = ClientRepository(s).get_or_create(USER, KF)
        assert profile.nickname == "李四" and profile.age == 40
        assert list(s.scalars(select(HealthReport))) == []
        assert list(s.scalars(select(RelativeProfile))) == []
        assert DraftRepository(s).get_draft(USER) is None
        assert ClientRepository(s).list_relatives(USER) == []
    finally:
        s.close()


@pytest.mark.parametrize("text,preselected,expected", [
    ("是", "姥爷", ("relative", "姥爷")),
    ("是的", "姥爷", ("relative", "姥爷")),
    ("对", "姥爷", ("relative", "姥爷")),
    ("姥爷", "", ("relative", "姥爷")),
    ("是奶奶的", "姥爷", ("relative", "奶奶")),
    ("不是，是奶奶", "姥爷", ("relative", "奶奶")),
    ("是我的", "姥爷", ("self", None)),
    ("不是，是我的", "姥爷", ("self", None)),
    ("我自己", "", ("self", None)),
    ("不是", "姥爷", ("reject", None)),
    ("不是姥爷", "姥爷", ("reject", None)),
    ("不是我的", "姥爷", ("reject", None)),
    ("是", "", None),
    ("是吗", "姥爷", None),
    ("是不是姥爷", "姥爷", None),
    ("姥爷和奶奶", "姥爷", None),
    ("王五", "", ("named", "王五")),
    ("这是王五的", "", ("named", "王五")),
    ("家人", "", None),
    ("嗯嗯", "姥爷", None),
])
def test_body_comp_owner_answer(text, preselected, expected):
    assert body_comp_owner_answer(text, preselected) == expected


def test_confirm_yes_writes_laoye_once(monkeypatch):
    pipe, kf, stub = _pipe(monkeypatch, _image())
    _log_in(_PRIOR + " 考虑脂肪肝，建议治疗用药")
    _send_image(pipe)
    _assert_no_archive()
    pending = pipe._pending_body_comp.get((KF, USER))
    assert pending["mode"] == "confirm" and pending["who"] == "姥爷"
    assert "脂肪肝" not in str(pending)
    _say(pipe, "是", "yes-1")
    assert stub.calls == 0
    reply = kf.sent[-1]
    assert reply == sm.BODY_COMP_FILED_RELATIVE.format(who="姥爷")
    assert "李四" not in reply and "张华斌" not in reply
    assert "本人" not in reply
    _assert_no_diagnosis(reply)
    snap = _archive()
    _assert_owner_untouched(snap)
    assert len(snap["reports"]) == 1
    assert len(snap["relatives"]) == 1
    rel = snap["relatives"][0]
    report = snap["reports"][0]
    assert rel["relation"] == "姥爷" and rel["name"] is None
    assert rel["age"] == 70 and rel["gender"] == "男"
    assert report["subject_type"] == "relative"
    assert report["relative_id"] == rel["id"]
    assert report["doc_kind"] == "body_comp"
    assert report["exam_date"] == "2026-10-26"
    assert report["summary"] == "体成分读数"
    assert report["conclusions"] == []
    assert report["ai_comment"] is None
    assert "脂肪肝" not in report["summary"]
    _assert_sheet_metrics(report["metrics"])
    assert len(snap["shadow"]) == 1
    assert snap["shadow"][0]["relation"] == "姥爷"
    assert not snap["shadow"][0]["name"]
    _say(pipe, "是", "yes-2")
    again = _archive()
    assert len(again["reports"]) == 1
    assert len(again["relatives"]) == 1
    assert pipe._pending_body_comp.get((KF, USER)) is None


def test_confirm_reject_does_not_write_and_later_yes_does_not(monkeypatch):
    pipe, kf, stub = _pipe(monkeypatch, _image())
    _log_in(_PRIOR)
    _send_image(pipe)
    _say(pipe, "不是", "no-1")
    assert kf.sent[-1] == sm.BODY_COMP_NOT_FILED
    assert stub.calls == 0
    _assert_no_archive()
    assert pipe._pending_body_comp.get((KF, USER)) is None
    _say(pipe, "是", "yes-after-no")
    _assert_no_archive()


def test_unclear_confirm_does_not_write(monkeypatch):
    pipe, kf, stub = _pipe(monkeypatch, _image())
    _log_in(_PRIOR)
    _send_image(pipe)
    _say(pipe, "哦", "hm")
    assert kf.sent[-1] == sm.BODY_COMP_CONFIRM_RETRY.format(who="姥爷")
    assert "不会写入档案" in kf.sent[-1]
    assert stub.calls == 0
    _assert_no_archive()
    assert pipe._pending_body_comp.get((KF, USER))["who"] == "姥爷"


def test_who_ask_bare_yes_still_asks_then_name_writes_once(monkeypatch):
    pipe, kf, stub = _pipe(monkeypatch, _image())
    _send_image(pipe)
    assert kf.sent == [sm.BODY_COMP_WHO_ASK]
    _assert_no_archive()
    _say(pipe, "是", "bare")
    assert kf.sent == [sm.BODY_COMP_WHO_ASK, sm.BODY_COMP_WHO_ASK]
    assert stub.calls == 0
    _assert_no_archive()
    _say(pipe, "姥爷", "who")
    assert stub.calls == 0
    assert kf.sent[-1] == sm.BODY_COMP_FILED_RELATIVE.format(who="姥爷")
    snap = _archive()
    _assert_owner_untouched(snap)
    assert len(snap["reports"]) == 1
    assert snap["relatives"][0]["relation"] == "姥爷"
    assert snap["relatives"][0]["name"] is None
    assert snap["reports"][0]["subject_type"] == "relative"
    _assert_sheet_metrics(snap["reports"][0]["metrics"])
    _say(pipe, "姥爷", "who-2")
    assert len(_archive()["reports"]) == 1


def test_who_ask_self_writes_self_without_changing_profile(monkeypatch):
    pipe, kf, stub = _pipe(monkeypatch, _image())
    _send_image(pipe)
    _say(pipe, "是我的", "mine")
    assert stub.calls == 0
    assert kf.sent[-1] == sm.BODY_COMP_FILED_SELF
    assert "姥爷" not in kf.sent[-1]
    _assert_no_diagnosis(kf.sent[-1])
    snap = _archive()
    _assert_owner_untouched(snap)
    assert snap["relatives"] == []
    assert snap["shadow"] == []
    assert len(snap["reports"]) == 1
    report = snap["reports"][0]
    assert report["subject_type"] == "self" and report["relative_id"] is None
    assert report["doc_kind"] == "body_comp"
    assert report["conclusions"] == [] and report["ai_comment"] is None
    _assert_sheet_metrics(report["metrics"])


def test_confirm_then_other_person_or_self(monkeypatch):
    pipe, kf, _stub = _pipe(monkeypatch, _image())
    _log_in(_PRIOR)
    _send_image(pipe)
    _say(pipe, "不是，是奶奶", "grandma")
    snap = _archive()
    _assert_owner_untouched(snap)
    assert len(snap["reports"]) == 1
    assert snap["relatives"][0]["relation"] == "奶奶"
    assert snap["relatives"][0]["name"] is None
    assert "姥爷" not in kf.sent[-1]
    assert kf.sent[-1] == sm.BODY_COMP_FILED_RELATIVE.format(who="奶奶")

    pipe, kf, _stub = _pipe(monkeypatch, _image())
    _log_in(_PRIOR)
    _send_image(pipe)
    _say(pipe, "不是，是我的", "mine")
    snap = _archive()
    _assert_owner_untouched(snap)
    assert snap["relatives"] == []
    assert len(snap["reports"]) == 1
    assert snap["reports"][0]["subject_type"] == "self"
    assert kf.sent[-1] == sm.BODY_COMP_FILED_SELF


def test_spoken_name_files_that_name_not_an_invented_one(monkeypatch):
    pipe, kf, stub = _pipe(monkeypatch, _image())
    _send_image(pipe)
    _say(pipe, "王五", "name")
    assert stub.calls == 0
    snap = _archive()
    _assert_owner_untouched(snap)
    assert len(snap["reports"]) == 1
    assert snap["relatives"][0]["name"] == "王五"
    assert snap["relatives"][0]["relation"] is None
    assert snap["reports"][0]["subject_type"] == "relative"
    assert kf.sent[-1] == sm.BODY_COMP_FILED_RELATIVE.format(who="王五")
    assert "张华斌" not in kf.sent[-1]
    assert "李四" not in kf.sent[-1]


def test_own_nickname_answers_self(monkeypatch):
    pipe, kf, _stub = _pipe(monkeypatch, _image())
    _send_image(pipe)
    _say(pipe, "李四", "nick")
    snap = _archive()
    _assert_owner_untouched(snap)
    assert snap["relatives"] == []
    assert len(snap["reports"]) == 1
    assert snap["reports"][0]["subject_type"] == "self"
    assert kf.sent[-1] == sm.BODY_COMP_FILED_SELF


def test_physical_exam_confirm_writes_that_kind(monkeypatch):
    pipe, kf, stub = _pipe(monkeypatch, _image("体检数字", kind="physical_exam"))
    _log_in("姥爷今天测了体检")
    _send_image(pipe)
    assert "请确认" in kf.sent[0]
    _assert_no_archive()
    _say(pipe, "是的", "yes")
    assert stub.calls == 0
    snap = _archive()
    _assert_owner_untouched(snap)
    assert len(snap["reports"]) == 1
    assert snap["reports"][0]["doc_kind"] == "physical_exam"
    assert snap["reports"][0]["summary"] == "体检读数"
    assert snap["reports"][0]["subject_type"] == "relative"
    assert snap["relatives"][0]["relation"] == "姥爷"
    _assert_sheet_metrics(snap["reports"][0]["metrics"])


def test_full_relative_slots_do_not_write_self(monkeypatch):
    pipe, kf, stub = _pipe(monkeypatch, _image())
    s = db.get_session()
    try:
        ClientRepository(s).upsert_relative_archive(
            USER, name="奶奶", relation="奶奶", age=68, gender="女")
        ClientRepository(s).upsert_relative_archive(
            USER, name="爷爷", relation="爷爷", age=70, gender="男")
    finally:
        s.close()
    _log_in(_PRIOR)
    _send_image(pipe)
    _say(pipe, "是", "yes")
    assert kf.sent[-1] == sm.BODY_COMP_RELATIVE_FULL
    assert stub.calls == 0
    snap = _archive()
    _assert_owner_untouched(snap)
    assert snap["reports"] == []
    assert [r["relation"] for r in snap["shadow"]] == ["奶奶", "爷爷"]
    assert all(r["name"] in ("奶奶", "爷爷") for r in snap["shadow"])
    _say(pipe, "是我的", "mine")
    snap = _archive()
    _assert_owner_untouched(snap)
    assert len(snap["reports"]) == 1
    assert snap["reports"][0]["subject_type"] == "self"
    assert [r["relation"] for r in snap["shadow"]] == ["奶奶", "爷爷"]
