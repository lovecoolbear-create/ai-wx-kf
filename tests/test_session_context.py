"""会话上下文测试：理解层必须收到近期对话摘要（澄清追问场景）

场景：客户「今天体重」→ 助手追问 → 客户「70」，
理解层收到「70」时必须带上前序对话，否则无法理解为体重打卡。
"""
from __future__ import annotations

import asyncio
import tempfile
from pathlib import Path

import pytest

from ai_platform.understand.understander import UnderstandResult
from gateway.debounce.debouncer import Debouncer
from gateway.pipeline import CursorStore, KfPipeline
from persistence import db
from persistence.repositories import ClientRepository, MessageLogRepository
from shared.constants import service_messages as sm
from shared.schemas.understanding import ExtractedData, UnderstandingOutput

KF = "kf_ctx"
USER = "u_ctx"


class FakeKf:
    def __init__(self):
        self.sent: list[str] = []

    def trans_service_state(self, *a, **k):
        pass

    def send_text(self, external_userid, open_kfid, content):
        self.sent.append(content)

    def get_media(self, media_id):
        raise NotImplementedError


class CapturingUnderstander:
    """记录 understand() 调用参数，返回固定 chat 输出"""

    def __init__(self):
        self.calls: list[dict] = []

    def understand(self, message_batch, client_context, session_summary=""):
        self.calls.append({"batch": message_batch, "summary": session_summary})
        return UnderstandResult(
            output=UnderstandingOutput(intent="chat", extracted_data=ExtractedData()),
            parse_error=False, model="stub", raw="")


@pytest.fixture()
def env(monkeypatch):
    workdir = tempfile.mkdtemp(prefix="ai_kf_test_", dir="/tmp")
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{workdir}/t.db")
    db.reset_for_tests()
    kf = FakeKf()
    u = CapturingUnderstander()
    pipe = KfPipeline(kf=kf, understander=u,
                      cursor_store=CursorStore(Path(workdir) / "c.json"))
    s = db.get_session()
    try:
        ClientRepository(s).set_consent(USER, KF, sm.CONSENT_VERSION)
    finally:
        s.close()
    return pipe, kf, u


def _say(pipe, text, msgid):
    msg = {"msgtype": "text", "origin": 3, "external_userid": USER,
           "msgid": msgid, "text": {"content": text}}
    asyncio.run(pipe._process_msg(KF, msg))
    asyncio.run(pipe.debouncer.flush(Debouncer.make_key(KF, USER)))


def test_followup_answer_gets_dialog_context(env):
    pipe, kf, u = env
    _say(pipe, "今天体重", "m1")   # 第一轮
    assert u.calls[0]["summary"] == ""  # 第一轮无历史

    _say(pipe, "70", "m2")         # 第二轮：简短回答
    summary = u.calls[1]["summary"]
    assert "客户: 今天体重" in summary        # 含前一轮客户消息
    assert "助手:" in summary                  # 含助手的追问
    assert "70" not in summary.split("客户: 今天体重")[0]  # 当前消息不算历史


def test_within_four_hours_still_in_summary(env):
    pipe, kf, u = env
    s = db.get_session()
    try:
        repo = MessageLogRepository(s)
        repo.log(KF, USER, "in", "两小时前的午饭")
        from persistence.models import MessageLog
        from sqlalchemy import update
        from datetime import datetime, timedelta
        s.execute(update(MessageLog).values(
            created_at=datetime.utcnow() - timedelta(hours=2)))
        s.commit()
    finally:
        s.close()

    _say(pipe, "还记得吗", "m-2h")
    assert "两小时前的午饭" in u.calls[-1]["summary"]


def test_older_than_four_hours_excluded(env):
    pipe, kf, u = env
    s = db.get_session()
    try:
        repo = MessageLogRepository(s)
        repo.log(KF, USER, "in", "陈年旧事")
        from persistence.models import MessageLog
        from sqlalchemy import update
        from datetime import datetime, timedelta
        s.execute(update(MessageLog).values(
            created_at=datetime.utcnow() - timedelta(hours=5)))
        s.commit()
    finally:
        s.close()

    _say(pipe, "你好", "m9")
    assert "陈年旧事" not in u.calls[-1]["summary"]


def test_recent_dialog_keeps_sixteen(env):
    pipe, kf, u = env
    s = db.get_session()
    try:
        repo = MessageLogRepository(s)
        from persistence.models import MessageLog
        from sqlalchemy import select
        from datetime import datetime, timedelta
        base = datetime.utcnow() - timedelta(hours=3)
        for i in range(20):
            repo.log(KF, USER, "in", f"句{i:02d}")
        rows = list(s.scalars(select(MessageLog).where(
            MessageLog.external_userid == USER)))
        for row in rows:
            i = int(row.content[1:])
            row.created_at = base + timedelta(minutes=i)
        s.commit()
        kept = [m.content for m in repo.recent_dialog(USER)]
    finally:
        s.close()
    assert kept[0] == "句04"
    assert kept[-1] == "句19"
    assert len(kept) == 16
    assert "句03" not in kept


def test_meal_followup_reaches_model_with_prior_review(env):
    """只有点评、还没有饮食记录时，纠正仍把完整点评交给模型。"""
    pipe, kf, u = env
    prior = (
        "已记下这餐。\n\n这顿我看清楚了：菠萝炒饭。\n\n"
        "整体评价：没有明显蛋白。\n\n热量估算：约 400 大卡\n"
        + ("菜" * 80)
        + "如果橙色粉是调味料"
    )
    s = db.get_session()
    try:
        repo = MessageLogRepository(s)
        repo.log(KF, USER, "in", "[图片] 菠萝炒饭，表面撒橙黄色粉")
        repo.log(KF, USER, "out", prior)
    finally:
        s.close()

    _say(pipe, "表面橙色的是肉松", "m-fix")
    assert u.calls
    summary = u.calls[-1]["summary"]
    assert "如果橙色粉是调味料" in summary
    assert "表面橙色的是肉松" in u.calls[-1]["batch"][-1]
    assert not hasattr(u, "critiques") or not getattr(u, "critiques", None)


def test_meal_correction_rewrites_diet_record(env):
    """客户纠正食材后，写回刚才那条饮食记录，不另开一餐。"""
    pipe, kf, u = env
    from persistence.repositories import ClientRepository, RecordRepository
    from shared.schemas.understanding import DietItem, ExtractedData
    s = db.get_session()
    try:
        profile = ClientRepository(s).get_or_create(USER, KF)
        RecordRepository(s).save_input(
            client_id=profile.id,
            raw_text="[图片] 菠萝炒饭，表面撒橙黄色粉",
            extracted=ExtractedData(diet=[DietItem(
                item="菠萝炒饭，表面撒橙黄色粉")]),
            normalized_metrics=[],
            confidence=0.9,
            msgid="meal-1",
        )
        MessageLogRepository(s).log(
            KF, USER, "out",
            "已记下这餐。\n\n这顿我看清楚了：菠萝炒饭。\n\n"
            "整体评价：没有明显蛋白。\n\n热量估算：约 400 大卡",
        )
    finally:
        s.close()

    from ai_platform.converse.turn import TurnResult

    class _MealScript:
        force = True
        available = True

        def complete(self, ctx):
            text = ctx["user_text"]
            if "稳血糖" in text:
                return TurnResult(reply="这顿对稳血糖还行，主食别再加了。", actions=[], model="stub")
            return TurnResult(
                reply="橙色那层是肉松，我按这个改了。",
                actions=[{"op": "update_meal_record", "note": "表面橙色的是肉松"}],
                model="stub",
            )

    pipe.conversationalist = _MealScript()
    _say(pipe, "表面橙色的是肉松", "m-fix")
    s = db.get_session()
    try:
        profile = ClientRepository(s).get_or_create(USER, KF)
        rec = RecordRepository(s).latest_with_diet(profile.id)
        assert rec.diet[0]["item"] == "菠萝炒饭，表面撒橙黄色粉"
        assert rec.diet[0]["note"] == "客户更正：表面橙色的是肉松"
        assert RecordRepository(s).latest(profile.id).id == rec.id
    finally:
        s.close()
    assert not u.calls
    assert not any("更正记下" in m for m in kf.sent)
    assert not any("表面橙色的是肉松" in m for m in kf.sent)

    _say(pipe, "这样吃对稳血糖有帮助吗", "m-q")
    s = db.get_session()
    try:
        profile = ClientRepository(s).get_or_create(USER, KF)
        rec = RecordRepository(s).latest_with_diet(profile.id)
        assert "有帮助" not in (rec.diet[0].get("note") or "")
    finally:
        s.close()


def test_exercise_correction_rewrites_same_record(env):
    pipe, kf, u = env
    from persistence.repositories import ClientRepository, RecordRepository
    from shared.schemas.understanding import ExtractedData, ExerciseItem
    s = db.get_session()
    try:
        profile = ClientRepository(s).get_or_create(USER, KF)
        RecordRepository(s).save_input(
            client_id=profile.id,
            raw_text="刚跑了三公里",
            extracted=ExtractedData(exercise=[ExerciseItem(
                activity="跑步", distance_text="三公里")]),
            normalized_metrics=[],
            confidence=0.9,
            msgid="ex-1",
        )
        MessageLogRepository(s).log(
            KF, USER, "out", "已记下这次运动。跑了三公里。")
    finally:
        s.close()
    from ai_platform.converse.turn import TurnResult

    class _ExScript:
        force = True
        available = True

        def complete(self, _ctx):
            return TurnResult(
                reply="距离按五公里记。",
                actions=[{
                    "op": "log_exercise", "activity": "跑步",
                    "distance_text": "五公里",
                }],
                model="stub",
            )

    pipe.conversationalist = _ExScript()
    _say(pipe, "跑的是五公里不是三公里", "m-ex")
    s = db.get_session()
    try:
        profile = ClientRepository(s).get_or_create(USER, KF)
        rec = RecordRepository(s).latest_logged(profile.id, kind="exercise")
        assert rec.exercise[0]["activity"] == "跑步"
        assert rec.exercise[0]["distance_text"] == "五公里"
        assert RecordRepository(s).latest(profile.id).id == rec.id
    finally:
        s.close()
    assert not any("跑的是五公里不是三公里" in m for m in kf.sent)
