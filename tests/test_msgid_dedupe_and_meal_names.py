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
from persistence.repositories import (
    ClientRepository, MessageLogRepository, RecordRepository,
)
from shared.constants import service_messages as sm
from shared.schemas.understanding import (
    AdherenceStatus, DietItem, ExtractedData, Intent, UnderstandingOutput,
)
from shared.utils.meal_critique import (
    critique_text_from_model, normalize_meal_receipt, plain_food_names,
)

KF = "kf_dedupe"
USER = "u_dedupe"
EVENT = f"<xml><Event>kf_msg_or_event</Event><OpenKfId>{KF}</OpenKfId></xml>"

PROD_VL = (
    "带红油酱汁的浅褐色肉片、深褐色菌菇片、绿色长豆角段、少许肉丝、"
    "红辣椒段、浅褐色长条状豆制品、金黄色块状煎蛋、白色颗粒状米饭、浅色清汤"
)
PROD_NAMES = [
    "肉片", "菌菇片", "长豆角", "肉丝", "红辣椒", "豆制品", "煎蛋", "米饭", "清汤",
]
GENERIC_OVERALL = "这是一份包含多种食材的均衡餐食。"
GENERIC_TIP = "可以考虑增加一些蔬菜来丰富膳食纤维。"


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
        return (
            "已记下这餐，有"
            + PROD_VL
            + "。\n"
            + GENERIC_OVERALL
            + "\n"
            + GENERIC_TIP
            + "\n大约 600–800 大卡。"
        )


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


# ---------- 3. 餐名是日常叫法；没有依据的总评和建议不发 ----------

def test_plain_names_from_appearance_paragraph():
    names = plain_food_names(PROD_VL)
    assert names == PROD_NAMES
    for name in names:
        assert name in PROD_VL
    assert "红烧肉" not in names
    assert "浅褐色" not in "".join(names)
    assert plain_food_names("深色酱汁裹着五花肉片") == ["五花肉片"]
    assert plain_food_names(
        "桌上有菜花炒肉、豆芽炖肉、凉拌猪耳朵、清淡白菜汤，配白米饭",
    ) == ["菜花炒肉", "豆芽炖肉", "凉拌猪耳朵", "白菜汤", "白米饭"]
    assert plain_food_names("一份沙拉和鸡胸肉") == ["沙拉", "鸡胸肉"]
    assert plain_food_names("糙米饭") == ["糙米饭"]
    assert plain_food_names("肠粉或米皮卷") == ["肠粉或米皮卷"]
    assert plain_food_names("有机蔬菜") == ["有机蔬菜"]
    assert plain_food_names("不是饭菜：健身房哑铃") == []
    assert plain_food_names("看不清") == []


def test_ungrounded_overall_and_tip_are_omitted():
    raw = (
        '{"items":["带红油酱汁的浅褐色肉片","菌菇片","米饭"],'
        '"overall":"这是一份包含多种食材的均衡餐食",'
        '"kcal":"大约 600–800 大卡",'
        '"tip":"可以考虑增加一些蔬菜来丰富膳食纤维"}'
    )
    text = critique_text_from_model(raw, meal_desc=PROD_VL, logged=True)
    assert "肉片" in text and "米饭" in text
    assert "浅褐色" not in text
    assert "均衡餐食" not in text
    assert "膳食纤维" not in text
    assert "600" in text
    assert "红烧肉" not in text

    sauce = critique_text_from_model(
        '{"items":["肉片"],"overall":"","kcal":"大约 600 大卡",'
        '"tip":"酱汁偏多"}',
        meal_desc=PROD_VL, logged=True,
    )
    assert "酱汁偏多" in sauce

    weight = critique_text_from_model(
        '{"items":["米饭"],"overall":"","kcal":"",'
        '"tip":"按减重目标这一餐可以少一点"}',
        meal_desc="白色颗粒状米饭",
        ground_facts=["标签 减重"],
        logged=True,
    )
    assert "减重" in weight

    receipt = (
        "已记下这餐，有" + PROD_VL + "。\n"
        + GENERIC_OVERALL + "\n" + GENERIC_TIP + "\n大约 600–800 大卡。"
    )
    normalized = normalize_meal_receipt(receipt, PROD_VL, logged=True)
    assert "浅褐色" not in normalized
    assert "均衡餐食" not in normalized
    assert "膳食纤维" not in normalized
    assert "600" in normalized
    assert "肉片" in normalized and "清汤" in normalized
    third = normalize_meal_receipt(
        "这顿有豆角、虾仁和炸肉。\n大约 700 大卡。",
        "盘子里有豆角、虾仁和炸肉",
        logged=False,
    )
    assert not third.startswith("已记下")
    assert "豆角" in third


def test_meal_record_and_receipt_use_spoken_names(monkeypatch):
    """理解层把整段外观写进 item 时，落库和回执仍用代码认定的叫法。"""
    out = UnderstandingOutput(
        intent=Intent.CHAT,
        extracted_data=ExtractedData(diet=[DietItem(item=PROD_VL)]),
        draft_reply="看起来是午饭。",
    )
    workdir = _setup(monkeypatch, "t_meal_names_")
    pipe, _, brain = _pipe(monkeypatch, {}, out, workdir)
    _consent()
    reply = pipe._reply(
        ["今天的午饭", f"[图片] {PROD_VL}"], KF, USER, "meal-49")
    assert "浅褐色" not in reply
    assert "均衡餐食" not in reply
    assert "膳食纤维" not in reply
    assert "红烧肉" not in reply
    assert "600" in reply
    for name in ("肉片", "米饭", "煎蛋", "清汤"):
        assert name in reply
    rows = _records()
    assert len(rows) == 1
    diet = rows[0].diet[0]
    assert diet["foods"] == PROD_NAMES
    assert diet["item"] == "、".join(PROD_NAMES)
    assert PROD_VL not in diet["item"]
    assert rows[0].raw_text.count("今天的午饭") == 1
    assert brain.calls == 1


# ---------- 4. 饮食史和血糖问句不走无方案依从 ----------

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
