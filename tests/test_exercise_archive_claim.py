"""运动图「这是我前天的运动」之后说「记在我的运动档案里」必须真写库。

2026-10-16 线上：VL 认出模拟骑行 45.20km / 1:30:41，闸门 model_draft_kept 0.65
（input 但没抽出运动）。模型回了「已经记下」，health_record 没有这条骑行。
「已经记下」当时不在完成词表里，允许路径的声称剥离没开火。
"""
from __future__ import annotations

import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

from ai_platform.understand.understander import UnderstandResult
from gateway.pipeline import CursorStore, KfPipeline
from persistence import db
from persistence.repositories import (
    ClientRepository, MessageLogRepository, RecordRepository,
)
from shared.constants import service_messages as sm
from shared.schemas.understanding import ExtractedData, UnderstandingOutput
from shared.utils.claims import resolve_false_claims
from shared.utils.exercise_log import (
    ALREADY_IN_ARCHIVE, exercise_item_from_sources, is_exercise_log_caption,
    wants_exercise_archive,
)

KF = "kf_ex_arch"
USER = "wm_ride"
_SH = timezone(timedelta(hours=8))
VL = (
    "[图片] 模拟骑行 45.20km / 1:30:41 / 149W / 29.9km/h / 809kcal"
)
CAPTION = "这是我前天的运动"
ARCHIVE = "记在我的运动档案里"
FALSE_DRAFT = (
    "好的，已经记下您前天的模拟骑行记录。"
    "这次骑行距离45.20公里，用时1小时30分。"
)


def _day_before_yesterday() -> str:
    return (datetime.now(_SH).date() - timedelta(days=2)).isoformat()


class _FakeKf:
    def trans_service_state(self, *a, **k):
        pass

    def send_text(self, external_userid, open_kfid, content):
        pass


class _Stub:
    def __init__(self, output):
        self.output = output
        self.calls = 0

    def understand(self, message_batch, client_context, session_summary=""):
        self.calls += 1
        return UnderstandResult(
            output=self.output, parse_error=False, model="stub", raw="")

    def critique_photo(self, *args, **kwargs):
        raise RuntimeError("offline")


def _pipe(monkeypatch, output):
    workdir = tempfile.mkdtemp(prefix="t_ex_arch_", dir="/tmp")
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{workdir}/t.db")
    monkeypatch.delenv("COMPOSER_ENABLED", raising=False)
    db.reset_for_tests()
    db.init_db()
    stub = _Stub(output)
    pipe = KfPipeline(
        kf=_FakeKf(), understander=stub,
        cursor_store=CursorStore(Path(workdir) / "c.json"),
    )
    s = db.get_session()
    try:
        ClientRepository(s).set_consent(USER, KF, sm.CONSENT_VERSION)
    finally:
        s.close()
    return pipe, stub


def _log_in(*lines: str) -> None:
    s = db.get_session()
    try:
        repo = MessageLogRepository(s)
        for line in lines:
            kind = "image" if line.startswith("[图片]") else "text"
            repo.log(KF, USER, "in", line, msgtype=kind)
    finally:
        s.close()


def _exercise_rows():
    s = db.get_session()
    try:
        profile = ClientRepository(s).get_or_create(USER, KF)
        rows = []
        for rec in RecordRepository(s).list_for_client(profile.id):
            for item in (rec.exercise or []):
                if isinstance(item, dict) and item.get("activity"):
                    rows.append(item)
        return rows
    finally:
        s.close()


def _empty_input(draft: str) -> UnderstandingOutput:
    """线上同款：意图是记账，但一条运动都没抽出来。"""
    return UnderstandingOutput(
        intent="input",
        extracted_data=ExtractedData(),
        draft_reply=draft,
        clarification_needed=False,
        risk_flags=["NONE"],
    )


def test_ride_screenshot_is_not_read_as_blood_pressure():
    """1:30:41 / 149W 是功率，不是 41/149 的血压。真血压对仍要拦住。"""
    from shared.constants import redlines
    from shared.utils.utterance_metrics import extract_explicit_metrics
    from shared.utils.utterance_safety import assess_critical

    blob = VL + "\n" + CAPTION
    assert extract_explicit_metrics(blob) == []
    assert assess_critical(blob, dict(redlines.CRITICAL_THRESHOLDS)) is None
    hit = assess_critical("血压190/130", dict(redlines.CRITICAL_THRESHOLDS))
    assert hit is not None and hit.flag == "CRITICAL_HYPERTENSION"


def test_vl_ride_keeps_distance_duration_and_day_before_yesterday():
    item = exercise_item_from_sources(VL, CAPTION)
    assert item is not None
    assert item.activity == "骑车"
    assert item.distance_text == "45.20km"
    assert "29.9" not in (item.distance_text or "")
    assert item.duration_text == "1:30:41"
    assert item.measured_at == _day_before_yesterday()
    pace_only = exercise_item_from_sources("[图片] 配速 29.9km/h", "今天跑步")
    assert pace_only is not None
    assert pace_only.activity == "跑步"
    assert pace_only.distance_text is None


def test_caption_and_archive_phrases():
    assert is_exercise_log_caption([VL, CAPTION])
    assert not is_exercise_log_caption([VL, "这是我朋友前天的运动"])
    assert not is_exercise_log_caption([VL, "这是我的运动吗"])
    assert not is_exercise_log_caption([VL, "有什么运动建议"])
    assert wants_exercise_archive(ARCHIVE)
    assert wants_exercise_archive("帮我记到运动档案里")
    assert not wants_exercise_archive("不要记在运动档案")
    assert not wants_exercise_archive("记在健康本里")


def test_unmeasured_exercise_must_not_claim_data_was_recorded():
    """没读到时长或距离，不许说已经记录运动数据。有数据才留这句。"""
    claim = "收到，已经记录下今天的运动数据了。"
    stripped = resolve_false_claims(claim, {"logged_exercise"}, set())
    assert "运动数据" not in stripped
    assert "已经记录" not in stripped
    kept = resolve_false_claims(
        claim, {"logged_exercise", "logged_exercise_data"}, set())
    assert "运动数据" in kept
    denied = resolve_false_claims("没有记录下运动数据。", set(), set())
    assert "没有记录下运动数据" in denied


def test_empty_exercise_reply_does_not_claim_data(monkeypatch):
    """「我今天的运动数据 / 记录下」只抽出活动名时，不说已经记录数据。"""
    from shared.schemas.understanding import ExerciseItem
    claim = "收到，已经记录下今天的运动数据了。"
    output = UnderstandingOutput(
        intent="input",
        extracted_data=ExtractedData(exercise=[ExerciseItem(activity="运动")]),
        draft_reply=claim,
        clarification_needed=False,
        risk_flags=["NONE"],
    )
    pipe, stub = _pipe(monkeypatch, output)
    reply = pipe._reply(
        ["我今天的运动数据", "记录下"], KF, USER, "ex-empty-data")
    assert stub.calls == 1
    assert "运动数据" not in reply
    assert "已经记录" not in reply
    rows = _exercise_rows()
    assert rows
    assert rows[0]["activity"] == "运动"
    assert not rows[0].get("distance_text")
    assert not rows[0].get("duration_text")


def test_measured_exercise_reply_may_claim_data(monkeypatch):
    from shared.schemas.understanding import ExerciseItem, ExtractedData
    claim = "收到，已经记录下今天的运动数据了。"
    output = UnderstandingOutput(
        intent="input",
        extracted_data=ExtractedData(exercise=[ExerciseItem(
            activity="骑车", distance_text="12公里", duration_text="40分钟")]),
        draft_reply=claim,
        clarification_needed=False,
        risk_flags=["NONE"],
    )
    pipe, _stub = _pipe(monkeypatch, output)
    reply = pipe._reply(["今天骑行12公里，40分钟，记录下"], KF, USER, "ex-data")
    assert "运动数据" in reply
    rows = _exercise_rows()
    assert rows[0]["distance_text"] == "12公里"
    assert rows[0]["duration_text"] == "40分钟"


def test_already_noted_without_logged_exercise_is_stripped():
    """「已经记下」必须和「已记下」一样，没有落库就删掉。"""
    out = resolve_false_claims(FALSE_DRAFT, set(), set())
    assert "已经记下" not in out
    assert "已记下" not in out
    assert "45.20" in out
    kept = resolve_false_claims(
        "好的，已经记下您前天的模拟骑行记录。",
        {"logged_exercise"}, set())
    assert "已经记下" in kept
    meal_only = resolve_false_claims(
        "好的，已经记下您前天的模拟骑行记录。",
        {"logged_meal"}, set())
    assert "已经记下" not in meal_only
    diet = resolve_false_claims(
        "好的，已经记下了这餐。", {"logged_meal"}, set())
    assert "已经记下" in diet


def test_followup_archives_the_prior_ride_when_the_first_turn_did_not(monkeypatch):
    """生产形状：上一轮只描述、库里没有。这轮点名运动档案，代码写库后再说已记下。"""
    pipe, stub = _pipe(monkeypatch, _empty_input(FALSE_DRAFT))
    _log_in(VL, CAPTION)
    s = db.get_session()
    try:
        MessageLogRepository(s).log(
            KF, USER, "out", "照片里是一次模拟骑行，距离 45.20 公里。",
            gate_action="allow")
    finally:
        s.close()
    reply = pipe._reply([ARCHIVE], KF, USER, "m-archive")
    assert stub.calls == 1
    assert "已记下" in reply
    assert "45.20" in reply
    assert "前天" in reply
    rows = _exercise_rows()
    assert len(rows) == 1
    assert rows[0]["activity"] == "骑车"
    assert rows[0]["distance_text"] == "45.20km"
    assert rows[0]["duration_text"] == "1:30:41"
    assert rows[0]["measured_at"] == _day_before_yesterday()


def test_caption_then_archive_writes_once_and_does_not_claim_again(monkeypatch):
    """图 +「这是我前天的运动」先写入；再要求记档时不重复写，也不再称已记下。"""
    described = (
        "从截图看是一次模拟骑行，距离 45.20 公里，用时 1 小时 30 分，"
        "平均功率 149 瓦。我先按屏幕上的数字描述。"
    )
    pipe, stub = _pipe(monkeypatch, _empty_input(described))
    _log_in(VL, CAPTION)
    first = pipe._reply([VL, CAPTION], KF, USER, "m-photo")
    rows = _exercise_rows()
    assert len(rows) == 1, first
    assert rows[0]["distance_text"] == "45.20km"
    assert rows[0]["duration_text"] == "1:30:41"
    assert rows[0]["measured_at"] == _day_before_yesterday()
    assert "已记下" in first
    calls_after_photo = stub.calls
    second = pipe._reply([ARCHIVE], KF, USER, "m-archive")
    assert stub.calls == calls_after_photo + 1
    assert second == ALREADY_IN_ARCHIVE
    assert "已记下" not in second
    assert "已经记下" not in second
    assert len(_exercise_rows()) == 1


def test_false_archive_claim_with_no_ride_is_stripped(monkeypatch):
    """没有运动图、也没写库：模型草稿里的「已经记下」不能发给客户。"""
    pipe, stub = _pipe(monkeypatch, _empty_input(FALSE_DRAFT))
    reply = pipe._reply([ARCHIVE], KF, USER, "m-empty")
    assert stub.calls == 1
    assert "已经记下" not in reply
    assert "已记下" not in reply
    assert _exercise_rows() == []
    assert "45.20" in reply


def test_image_only_confirm_writes_vl_distance(monkeypatch):
    """只发运动图先问；「记在我的运动档案里」按图上的距离和时长写入。"""
    pipe, _stub = _pipe(monkeypatch, _empty_input("看到一张骑行软件截图。"))
    _log_in(VL)
    asked = pipe._reply([VL], KF, USER, "m-img")
    assert _exercise_rows() == []
    assert "已记下" not in asked
    assert "要记成" in asked
    saved = pipe._reply([ARCHIVE], KF, USER, "m-yes")
    assert "已记" in saved
    rows = _exercise_rows()
    assert len(rows) == 1
    assert rows[0]["activity"] == "骑车"
    assert rows[0]["distance_text"] == "45.20km"
    assert rows[0]["duration_text"] == "1:30:41"
    assert not rows[0].get("measured_at")
