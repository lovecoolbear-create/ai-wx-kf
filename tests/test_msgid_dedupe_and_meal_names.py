"""2026-10-14 线上：重复拉取、重启丢回复、餐名外观句、依从误伤。不调用 DashScope。"""
from __future__ import annotations

import asyncio
import tempfile
import time
from pathlib import Path

from ai_platform.understand.report_ocr import ReportExtraction
from ai_platform.understand.understander import UnderstandResult
from gateway.pipeline import CursorStore, KfPipeline
from gateway.webhook.kf_client import WeComKfApiError
from persistence import db
from persistence.models import AlertLog
from persistence.repositories import (
    AlertRepository, ClientRepository, MessageLogRepository, RecordRepository,
)
from shared.constants import service_messages as sm
from shared.schemas.understanding import (
    AdherenceStatus, DietItem, ExtractedData, Intent, UnderstandingOutput,
)
from gateway.pipeline import STARTUP_GRACE_SEC, SYSTEMD_STOP_TIMEOUT_SEC
from gateway.debounce.debouncer import BufferedMessage

KF = "kf_dedupe"
USER = "u_dedupe"
EVENT = f"<xml><Event>kf_msg_or_event</Event><OpenKfId>{KF}</OpenKfId></xml>"

PROD_VL = "饭菜：大约两盘"


class _OtherReport:
    def extract(self, image_bytes):
        return ReportExtraction(doc_kind="other")


class _Kf:
    def __init__(self, pages: dict):
        self.pages = pages
        self.syncs: list[str] = []
        self.sent: list[str] = []

    def sync_msg(self, cursor="", limit=1000, open_kfid=""):
        self.syncs.append(cursor or "")
        return self.pages.get(cursor or "", {
            "msg_list": [], "next_cursor": cursor or "", "has_more": 0,
        })

    def get_media(self, media_id):
        return b"\xff\xd8\xff"

    def send_text(self, external_userid, open_kfid, content):
        self.sent.append(content)

    def trans_service_state(self, *a, **k):
        pass

    def batchget_customers(self, external_userid_list):
        return []


class _Understand:
    def __init__(self, output):
        self.output = output
        self.calls = 0
        self.vl = 0

    def understand(self, message_batch, client_context, session_summary=""):
        self.calls += 1
        return UnderstandResult(
            output=self.output, parse_error=False, model="stub", raw="")

    def describe_image(self, image_bytes, meal_mode=False):
        self.vl += 1
        return PROD_VL

    def critique_photo(self, image_desc, **kwargs):
        return "已记下这餐。"


def _setup(monkeypatch, prefix: str):
    workdir = tempfile.mkdtemp(prefix=prefix, dir="/tmp")
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{workdir}/t.db")
    monkeypatch.delenv("COMPOSER_ENABLED", raising=False)
    db.reset_for_tests()
    db.init_db()
    return Path(workdir)


def _consent(user=USER):
    s = db.get_session()
    try:
        repo = ClientRepository(s)
        repo.set_consent(user, KF, sm.CONSENT_VERSION)
        profile = repo.get_or_create(user, KF)
        profile.nickname = "测"
        profile.service_mode = "self"
        s.commit()
    finally:
        s.close()


def _records(user=USER):
    s = db.get_session()
    try:
        profile = ClientRepository(s).get_or_create(user, KF)
        return RecordRepository(s).list_for_client(profile.id)
    finally:
        s.close()


def _inbound(user=USER) -> list[str]:
    s = db.get_session()
    try:
        rows = MessageLogRepository(s).list_for_client(user, direction="in")
        return [r.content for r in rows]
    finally:
        s.close()


def _msg(msgid, *, kind="text", text="", send_time=None, user=USER):
    now = int(time.time()) if send_time is None else int(send_time)
    base = {
        "msgid": msgid,
        "origin": 3,
        "external_userid": user,
        "send_time": now,
        "msgtype": kind,
    }
    if kind == "image":
        base["image"] = {"media_id": "media-" + msgid}
    else:
        base["text"] = {"content": text}
    return base


def _pipe(monkeypatch, pages, output, workdir: Path | None = None):
    if workdir is None:
        workdir = _setup(monkeypatch, "t_dedupe_")
    kf = _Kf(pages)
    brain = _Understand(output)
    pipe = KfPipeline(
        kf=kf, understander=brain, report_extractor=_OtherReport(),
        cursor_store=CursorStore(workdir / "c.json"),
    )
    return pipe, kf, brain


# ---------- 1. 同一 msgid 只进一次 ----------

def test_duplicate_callback_ingests_each_msgid_once(monkeypatch):
    """防抖窗口里再来回调：用内存游标拉下一页，重叠 msgid 不再识图、不再记日志。"""
    text = _msg("m-text", text="今天的午饭")
    image = _msg("m-img", kind="image")
    page = {"msg_list": [text, image], "next_cursor": "c1", "has_more": 0}
    # 下一页仍带回同一 msgid，模拟 sync_msg 重叠页
    overlap = {"msg_list": [text, image], "next_cursor": "c1", "has_more": 0}
    out = UnderstandingOutput(
        intent=Intent.CHAT,
        extracted_data=ExtractedData(),
        draft_reply="看到了。",
    )
    pipe, kf, brain = _pipe(monkeypatch, {"": page, "c1": overlap}, out)
    _consent()

    async def _run():
        await pipe.handle_event(EVENT)
        await pipe.handle_event(EVENT)
        assert pipe.cursors.get(KF) == ""
        assert pipe._unflushed.get(KF, 0) == 2
        await pipe.debouncer.flush_all()

    asyncio.run(_run())
    assert kf.syncs == ["", "c1"]
    assert brain.vl == 1
    assert brain.calls == 1
    inbound = _inbound()
    assert sum(1 for c in inbound if c == "今天的午饭") == 1
    assert sum(1 for c in inbound if c.startswith("[图片]")) == 1
    assert pipe.cursors.get(KF) == "c1"


def test_image_alone_does_not_persist_cursor_before_flush(monkeypatch):
    """只进了图片也要占着未冲刷计数，不能提前把游标写盘。"""
    image = _msg("m-img-only", kind="image")
    page = {"msg_list": [image], "next_cursor": "c-img", "has_more": 0}
    out = UnderstandingOutput(
        intent=Intent.CHAT,
        extracted_data=ExtractedData(),
        draft_reply="看到了。",
    )
    pipe, kf, brain = _pipe(monkeypatch, {"": page}, out)
    _consent()

    async def _run():
        await pipe.handle_event(EVENT)
        # 没有餐次原文时，一次摄入会先短描述再升级细描述。第二次回调不得再加。
        once = brain.vl
        assert once == 2
        assert pipe.cursors.get(KF) == ""
        assert pipe._unflushed.get(KF, 0) == 1
        await pipe.handle_event(EVENT)
        assert brain.vl == once
        await pipe.debouncer.flush_all()

    asyncio.run(_run())
    assert brain.vl == 2
    assert pipe.cursors.get(KF) == "c-img"


def test_sync_msg_45009_does_not_raise_or_hammer(monkeypatch):
    """45009 停在管道里：回调不抛错，冷却期内不再打接口，退避后只补拉一次。"""
    monkeypatch.setattr("gateway.pipeline.SYNC_MSG_BACKOFF_SEC", 0.2)
    calls = {"n": 0}

    class _LimitKf(_Kf):
        def sync_msg(self, cursor="", limit=1000, open_kfid=""):
            calls["n"] += 1
            if calls["n"] == 1:
                raise WeComKfApiError(45009, "Too many requests")
            return {"msg_list": [], "next_cursor": "c-ok", "has_more": 0}

    workdir = _setup(monkeypatch, "t_45009_")
    kf = _LimitKf({})
    pipe = KfPipeline(
        kf=kf, understander=_Understand(UnderstandingOutput(
            intent=Intent.CHAT, extracted_data=ExtractedData(),
            draft_reply="看到了。")),
        report_extractor=_OtherReport(),
        cursor_store=CursorStore(workdir / "c.json"),
    )

    async def _run():
        await pipe.handle_event(EVENT)
        await pipe.handle_event(EVENT)
        assert calls["n"] == 1
        task = pipe._sync_retry
        assert task is not None
        await task
        assert calls["n"] == 2

    asyncio.run(_run())


def test_other_wecom_errors_still_raise(monkeypatch):
    class _Bad(_Kf):
        def sync_msg(self, cursor="", limit=1000, open_kfid=""):
            raise WeComKfApiError(40001, "invalid credential")

    workdir = _setup(monkeypatch, "t_40001_")
    pipe = KfPipeline(
        kf=_Bad({}), understander=_Understand(UnderstandingOutput(
            intent=Intent.CHAT, extracted_data=ExtractedData(),
            draft_reply="x")),
        report_extractor=_OtherReport(),
        cursor_store=CursorStore(workdir / "c.json"),
    )

    async def _run():
        await pipe.handle_event(EVENT)

    try:
        asyncio.run(_run())
    except WeComKfApiError as e:
        assert e.errcode == 40001
    else:
        raise AssertionError("non-45009 should still raise")


# ---------- 2. 重启立刻补拉，不等下一次回调 ----------

def _qa():
    return UnderstandingOutput(
        intent=Intent.QA,
        qa_subtype="lifestyle",
        extracted_data=ExtractedData(),
        draft_reply="先按你刚才那句来答。",
    )


def test_startup_replay_answers_without_new_callback(monkeypatch):
    msg = _msg("m-q", text="中午那顿怎么吃合适")
    page = {"msg_list": [msg], "next_cursor": "c-next", "has_more": 0}
    workdir = _setup(monkeypatch, "t_replay_")
    pipe_a, kf_a, _ = _pipe(monkeypatch, {"": page}, _qa(), workdir)
    _consent()

    async def _drop_during_debounce():
        await pipe_a.handle_event(EVENT)
        tasks = list(pipe_a.debouncer._tasks.values())
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        pipe_a.debouncer._tasks.clear()

    asyncio.run(_drop_during_debounce())
    assert kf_a.sent == []
    assert pipe_a.cursors.get(KF) == ""

    pipe_b, kf_b, brain_b = _pipe(monkeypatch, {"": page}, _qa(), workdir)

    async def _replay():
        await pipe_b.replay_unflushed()

    asyncio.run(_replay())
    assert kf_b.syncs == [""]
    assert brain_b.calls == 1
    assert any("刚才那句" in s for s in kf_b.sent)
    assert pipe_b.cursors.get(KF) == "c-next"


def test_startup_replay_skips_stale_messages(monkeypatch):
    old = int(time.time()) - 16 * 60
    msg = _msg("m-old", text="中午那顿怎么吃合适", send_time=old)
    page = {"msg_list": [msg], "next_cursor": "c-old", "has_more": 0}
    workdir = _setup(monkeypatch, "t_stale_")
    pipe, kf, brain = _pipe(monkeypatch, {"": page}, _qa(), workdir)
    pipe.cursors.set(KF, "")

    async def _replay():
        await pipe.replay_unflushed()

    asyncio.run(_replay())
    assert kf.sent == []
    assert brain.calls == 0


def test_replay_does_not_duplicate_health_record(monkeypatch):
    msg = _msg("m-diet", text="午饭吃了米饭")
    page = {"msg_list": [msg], "next_cursor": "c-diet", "has_more": 0}
    out = UnderstandingOutput(
        intent=Intent.INPUT,
        extracted_data=ExtractedData(diet=[DietItem(item="米饭")]),
        draft_reply="已记下米饭。",
    )
    workdir = _setup(monkeypatch, "t_msgid_save_")
    pipe_a, _, _ = _pipe(monkeypatch, {"": page}, out, workdir)
    _consent()

    async def _flush():
        await pipe_a.handle_event(EVENT)
        await pipe_a.debouncer.flush_all()

    asyncio.run(_flush())
    assert len(_records()) == 1
    assert _records()[0].msgid == "m-diet"
    pipe_a.cursors.set(KF, "")

    pipe_b, kf_b, _ = _pipe(monkeypatch, {"": page}, out, workdir)

    async def _replay():
        await pipe_b.replay_unflushed()

    asyncio.run(_replay())
    assert kf_b.syncs == [""]
    rows = _records()
    assert len(rows) == 1
    assert rows[0].msgid == "m-diet"


def test_shutdown_flush_persists_cursor(monkeypatch):
    msg = _msg("m-bye", text="中午那顿怎么吃合适")
    page = {"msg_list": [msg], "next_cursor": "c-shut", "has_more": 0}
    workdir = _setup(monkeypatch, "t_shut_")
    pipe_a, kf_a, _ = _pipe(monkeypatch, {"": page, "c-shut": {
        "msg_list": [], "next_cursor": "c-shut", "has_more": 0,
    }}, _qa(), workdir)
    _consent()

    async def _shutdown():
        await pipe_a.handle_event(EVENT)
        assert pipe_a.cursors.get(KF) == ""
        await pipe_a.flush_pending()

    asyncio.run(_shutdown())
    assert any("刚才那句" in s for s in kf_a.sent)
    assert pipe_a.cursors.get(KF) == "c-shut"

    pipe_b, kf_b, brain_b = _pipe(
        monkeypatch, {"c-shut": {
            "msg_list": [], "next_cursor": "c-shut", "has_more": 0,
        }}, _qa(), workdir)

    async def _replay():
        await pipe_b.replay_unflushed()

    asyncio.run(_replay())
    assert kf_b.syncs == ["c-shut"]
    assert brain_b.calls == 0
    assert kf_b.sent == []


def _alert_rows() -> list[AlertLog]:
    s = db.get_session()
    try:
        return AlertRepository(s).list_alerts()
    finally:
        s.close()


# ---------- 3. kill -9 之后补拉不再重发回复和告警 ----------

def test_replay_after_kill_does_not_resend_reply_or_alert(monkeypatch):
    """游标还停在落盘前，回复和告警已经写过 msgid，补拉不能再发一次。"""
    msg = _msg("m-low", text="血糖2.8")
    page = {"msg_list": [msg], "next_cursor": "c-low", "has_more": 0}
    out = UnderstandingOutput(
        intent=Intent.CHAT, extracted_data=ExtractedData(), draft_reply="不该走模型")
    workdir = _setup(monkeypatch, "t_kill_")
    pipe_a, kf_a, brain_a = _pipe(monkeypatch, {"": page}, out, workdir)
    _consent()

    async def _first():
        await pipe_a.handle_event(EVENT)
        await pipe_a.debouncer.flush_all()

    asyncio.run(_first())
    assert kf_a.sent
    assert brain_a.calls == 0
    alerts = _alert_rows()
    assert len(alerts) == 1
    assert alerts[0].times == 1
    assert len(_records()) == 1
    # 模拟 kill -9：磁盘游标没推进，进程里的回复/告警认领还在库里
    pipe_a.cursors.set(KF, "")

    pipe_b, kf_b, brain_b = _pipe(monkeypatch, {"": page}, out, workdir)

    async def _replay():
        await pipe_b.replay_unflushed()

    asyncio.run(_replay())
    assert kf_b.sent == []
    assert brain_b.calls == 0
    alerts = _alert_rows()
    assert len(alerts) == 1
    assert alerts[0].times == 1
    assert len(_records()) == 1


def test_replay_still_answers_when_nothing_was_sent(monkeypatch):
    """防抖窗口里被杀掉、还没回复的消息，补拉仍然要回。"""
    msg = _msg("m-open", text="中午那顿怎么吃合适")
    page = {"msg_list": [msg], "next_cursor": "c-open", "has_more": 0}
    workdir = _setup(monkeypatch, "t_open_")
    pipe_a, kf_a, _ = _pipe(monkeypatch, {"": page}, _qa(), workdir)
    _consent()

    async def _drop():
        await pipe_a.handle_event(EVENT)
        tasks = list(pipe_a.debouncer._tasks.values())
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    asyncio.run(_drop())
    assert kf_a.sent == []

    pipe_b, kf_b, _ = _pipe(monkeypatch, {"": page}, _qa(), workdir)

    async def _replay():
        await pipe_b.replay_unflushed()

    asyncio.run(_replay())
    assert any("刚才那句" in s for s in kf_b.sent)


# ---------- 4. 补拉和关停停在 systemd 90 秒停机超时里 ----------

def test_startup_grace_matches_systemd_stop_timeout():
    assert SYSTEMD_STOP_TIMEOUT_SEC == 90
    assert STARTUP_GRACE_SEC == SYSTEMD_STOP_TIMEOUT_SEC


def test_shutdown_waits_for_inflight_flush_and_skips_after_deadline(monkeypatch):
    """已经在跑的模型调用要等完；预算用尽就不再开下一批。"""
    monkeypatch.setattr("gateway.pipeline.SYSTEMD_STOP_TIMEOUT_SEC", 5)
    msg = _msg("m-a", text="中午那顿怎么吃合适")
    page = {"msg_list": [msg], "next_cursor": "c-a", "has_more": 0}
    workdir = _setup(monkeypatch, "t_budget_")
    pipe, kf, _ = _pipe(monkeypatch, {"": page}, _qa(), workdir)
    _consent()
    started = asyncio.Event()
    release = asyncio.Event()
    seen: list[str] = []
    original = pipe.debouncer.on_flush

    async def _slow(batch):
        seen.append("start:" + batch.external_userid)
        started.set()
        await release.wait()
        seen.append("done:" + batch.external_userid)
        await original(batch)

    pipe.debouncer.on_flush = _slow

    async def _run():
        await pipe.handle_event(EVENT)
        key = pipe.debouncer.make_key(KF, USER)
        inflight = asyncio.create_task(pipe.debouncer.flush(key))
        await started.wait()
        await pipe.debouncer.push(KF, "other", BufferedMessage(
            type="text", content="另一句", timestamp=time.time(), msg_id="m-b"))
        pipe._deadline_owner = "shutdown"
        pipe._deadline_mono = time.monotonic() + 2
        release.set()
        await inflight
        await pipe.debouncer.flush_all(deadline=time.monotonic())
        return inflight

    asyncio.run(_run())
    assert seen == ["start:" + USER, "done:" + USER]
    assert any("刚才那句" in s for s in kf.sent)
    assert not any(s.startswith("start:other") for s in seen)


# ---------- 5. 饮食史和血糖问句不走无方案依从 ----------

def test_diet_history_and_glucose_question_skip_plan_adherence(monkeypatch):
    """没吃/吃过出现在饮食史或读数问句里时，不回无方案罐头。"""
    cases = [
        (
            ["我这周有没有吃过肯德基"],
            "这周的饮食记录里没有看到肯德基。",
            "kfc-reg",
        ),
        (
            ["[报告] 连续血糖监测图", "没吃碳水，为什么餐后血糖会高？"],
            "餐后血糖升高不一定只来自这一口碳水。",
            "cgm-reg",
        ),
    ]
    for texts, draft, msgid in cases:
        out = UnderstandingOutput(
            intent=Intent.QA,
            qa_subtype="lifestyle",
            extracted_data=ExtractedData(adherence=AdherenceStatus.NO),
            draft_reply=draft,
        )
        workdir = _setup(monkeypatch, "t_adh_")
        pipe, _, brain = _pipe(monkeypatch, {}, out, workdir)
        _consent()
        reply = pipe._reply(texts, KF, USER, msgid)
        assert sm.NO_PLAN_GUIDE not in reply, texts
        assert "没有启用中的专属健康计划" not in reply, texts
        assert draft in reply, texts
        assert brain.calls == 1
        assert all(r.adherence is None for r in _records()), texts
