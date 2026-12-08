"""方案打卡：顾问确认后发微信客服 msgmenu，24h 内短确认才记依从。

Alex Wang 的规则：窗外裸「吃了」不落库；食物宾语不是方案打卡；
菜单 adh_yes/adh_no 走代码；无方案不写、回 NO_PLAN_GUIDE。
"""
from __future__ import annotations

import asyncio
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fastapi import FastAPI
from fastapi.testclient import TestClient

from ai_platform.shadow.daily_tasks import beijing_today
from ai_platform.understand.understander import UnderstandResult
from gateway.pipeline import CursorStore, KfPipeline
from gateway.webhook.kf_client import KfClient
from persistence import db
from persistence.models import MessageLog, PendingState
from persistence.pending_store import PendingStore
from persistence.repositories import (
    AdvisorTaskRepository, ClientRepository, PlanRepository, RecordRepository,
)
from shared.constants import service_messages as sm
from shared.schemas.understanding import (
    AdherenceStatus, DietItem, ExtractedData, Intent, Meal, UnderstandingOutput,
)
from shared.utils.adherence import (
    ADH_MENU_NO, ADH_MENU_YES, ADH_RECEIPT_ALREADY,
    PENDING_NAMESPACE, PENDING_TTL_SECONDS, WINDOW_CUE,
    adherence_menu_clicks, adherence_menu_head, adherence_receipt,
    adherence_span_receipt, adherence_subject_name, ate_food_item,
    infer_adherence, pending_checkin, plan_checkin_reply_only,
    statement_checkin, window_day_checkins,
)
from shared.utils.clarify_followup import is_meal_annotation
from workbench.routes import create_workbench_router

KF = "kf_adh_menu"
USER = "u_adh_menu"
TOKEN = "adh-menu-token"


class _FakeKf:
    def __init__(self):
        self.sent = []
        self.menus = []

    def trans_service_state(self, *a, **k):
        return {}

    def send_text(self, external_userid, open_kfid, content):
        self.sent.append(content)
        return {}

    def send_msgmenu(self, touser, open_kfid, *, head_content, clicks,
                     tail_content=""):
        self.menus.append({
            "touser": touser,
            "open_kfid": open_kfid,
            "head": head_content,
            "clicks": list(clicks),
            "tail": tail_content,
        })
        return {}


class _Stub:
    def __init__(self, output):
        self.output = output
        self.calls = 0

    def understand(self, message_batch, client_context, session_summary=""):
        self.calls += 1
        return UnderstandResult(
            output=self.output, parse_error=False, model="stub", raw="")


def _setup(monkeypatch, output=None, *, with_plan=True, title="控糖营",
           reminder="今天鱼油吃了吗？", plan_item="鱼油", items=None):
    workdir = tempfile.mkdtemp(prefix="t_adh_menu_", dir="/tmp")
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{workdir}/t.db")
    monkeypatch.delenv("COMPOSER_ENABLED", raising=False)
    db.reset_for_tests()
    db.init_db()
    kf = _FakeKf()
    stub = _Stub(output or UnderstandingOutput(
        intent=Intent.INPUT, extracted_data=ExtractedData(), draft_reply=""))
    pipe = KfPipeline(
        kf=kf, understander=stub,
        cursor_store=CursorStore(Path(workdir) / "c.json"),
    )
    s = db.get_session()
    try:
        ClientRepository(s).set_consent(USER, KF, sm.CONSENT_VERSION)
        profile = ClientRepository(s).get_or_create(USER, KF)
        profile.age = 45
        profile.gender = "男"
        profile.service_mode = "self"
        s.commit()
        if with_plan:
            plan_items = items if items is not None else [{
                "name": plan_item, "dose": "1粒",
                "timing": "早餐后", "note": ""}]
            PlanRepository(s).upsert_active(
                profile.id, title=title, items=plan_items,
                reminder_script=reminder)
    finally:
        s.close()
    return pipe, stub, kf


def _records():
    s = db.get_session()
    try:
        profile = ClientRepository(s).get_or_create(USER, KF)
        return RecordRepository(s).list_for_client(profile.id)
    finally:
        s.close()


def _open_window(pipe, title="控糖营"):
    pipe._pending_plan_adherence[(KF, USER)] = {
        "kind": "plan_adherence", "plan_title": title,
    }


def _reply(pipe, text, msgid):
    return pipe._reply([text], KF, USER, msgid)


def _menu_msg(menu_id, content, msgid):
    return {
        "origin": 3,
        "msgtype": "text",
        "external_userid": USER,
        "msgid": msgid,
        "send_time": int(time.time()),
        "text": {"content": content, "menu_id": menu_id},
    }


def _adh(rows):
    return [r.adherence for r in rows if r.adherence]


# ---------- 结构规则（不靠品牌词表）----------

def test_food_object_is_not_short_checkin():
    assert ate_food_item("吃了苹果") == "苹果"
    assert ate_food_item("吃了肯德基") == "肯德基"
    assert ate_food_item("吃了，血糖6.1") is None
    assert ate_food_item("吃了，血糖 6.1") is None
    assert statement_checkin("吃了") == AdherenceStatus.YES
    assert statement_checkin("没吃") == AdherenceStatus.NO
    assert statement_checkin("已吃") == AdherenceStatus.YES
    assert statement_checkin("未吃") == AdherenceStatus.NO
    assert statement_checkin("吃过了") == AdherenceStatus.YES
    assert statement_checkin("吃啦") == AdherenceStatus.YES
    assert statement_checkin("今天吃了") == AdherenceStatus.YES
    assert statement_checkin("今天没吃") == AdherenceStatus.NO
    assert statement_checkin("忘记吃了") == AdherenceStatus.NO
    assert statement_checkin("还没吃") == AdherenceStatus.NO
    assert statement_checkin("没吃过") == AdherenceStatus.NO
    assert statement_checkin("吃了，血糖6.1") == AdherenceStatus.YES
    assert statement_checkin("吃了苹果") is None
    assert statement_checkin("孩子吃了") is None
    assert statement_checkin("嗯") is None
    assert statement_checkin("好了") is None
    assert infer_adherence("吃了") == AdherenceStatus.YES
    assert infer_adherence("吃过了") == AdherenceStatus.YES
    assert infer_adherence("吃啦") == AdherenceStatus.YES
    assert infer_adherence("吃了苹果") is None
    assert infer_adherence("吃了肯德基") is None
    assert infer_adherence("有没有吃过肯德基") is None
    assert pending_checkin("吃了") == AdherenceStatus.YES
    assert pending_checkin("吃过了") == AdherenceStatus.YES
    assert pending_checkin("吃啦") == AdherenceStatus.YES
    assert pending_checkin("没吃过") == AdherenceStatus.NO
    assert pending_checkin("吃了苹果") is None
    assert pending_checkin("鱼油吃了") == AdherenceStatus.YES
    assert pending_checkin("吃了，血糖 6.1") == AdherenceStatus.YES


def test_receipt_names_single_item_else_plan_title():
    """恰好一个产品名用产品名；多个用方案标题。不夸奖、不追问。"""
    plan = type("P", (), {
        "title": "控糖营",
        "items": [{"name": "鱼油", "dose": "1粒"}],
    })()
    assert adherence_subject_name(
        {"plan_title": "控糖营"}, plan) == "鱼油"
    assert adherence_receipt(True, "鱼油") == "已记下：今天鱼油已吃"
    assert adherence_receipt(False, "鱼油") == "已记下：今天鱼油未吃"
    several = {"plan_title": "控糖营", "item_names": ["鱼油", "维D"]}
    assert adherence_subject_name(several, plan) == "控糖营"
    assert adherence_receipt(False, "控糖营") == "已记下：今天控糖营未吃"
    # 窗里点名的那一项，优先于后来改过的方案
    assert adherence_subject_name(
        {"item_name": "鱼油", "plan_title": "控糖营"},
        type("P", (), {"title": "别的", "items": [
            {"name": "钙片"}, {"name": "维D"}]})(),
    ) == "鱼油"
    bare = adherence_receipt(True, "")
    assert bare == "已记下：今天当前方案已吃"
    assert "好的" not in bare and "～" not in bare and "还没吃" not in bare


def test_menu_head_falls_back_to_plan_name():
    assert adherence_menu_head("今天鱼油吃了吗？", "控糖营") == "今天鱼油吃了吗？"
    head = adherence_menu_head("", "控糖营")
    assert "控糖营" in head
    assert adherence_menu_clicks() == [(ADH_MENU_YES, "已吃"), (ADH_MENU_NO, "未吃")]
    assert "完成" not in WINDOW_CUE
    assert "吃了" in WINDOW_CUE and "没吃" in WINDOW_CUE
    assert "吃过了" in WINDOW_CUE and "已吃" in WINDOW_CUE


def test_send_msgmenu_payload_is_kf_menu_not_template_card():
    captured = {}

    class _Http:
        def post(self, url, params=None, json=None):
            captured["url"] = url
            captured["json"] = json
            return type("R", (), {"json": lambda self: {"errcode": 0}})()

    class _TM:
        def get(self):
            return "tok"

    KfClient(_TM(), client=_Http()).send_msgmenu(
        "u1", "kf1",
        head_content="今天鱼油吃了吗？",
        clicks=adherence_menu_clicks(),
        tail_content=WINDOW_CUE,
    )
    body = captured["json"]
    assert body["msgtype"] == "msgmenu"
    assert "template_card" not in body
    menu = body["msgmenu"]
    assert menu["head_content"] == "今天鱼油吃了吗？"
    assert menu["tail_content"] == WINDOW_CUE
    clicks = menu["list"]
    assert len(clicks) == 2
    assert clicks[0]["type"] == "click"
    assert clicks[0]["click"] == {"id": "adh_yes", "content": "已吃"}
    assert clicks[1]["click"] == {"id": "adh_no", "content": "未吃"}


# ---------- 顾问确认 → msgmenu + 24h 窗 ----------

def _workbench(monkeypatch, kf, *, reminder="今天鱼油吃了吗？", title="控糖营",
               draft="今天鱼油吃了吗？"):
    workdir = tempfile.mkdtemp(prefix="t_adh_wb_", dir="/tmp")
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{workdir}/t.db")
    db.reset_for_tests()
    db.init_db()
    s = db.get_session()
    try:
        c = ClientRepository(s).get_or_create(USER, KF)
        bj = datetime.now(timezone(timedelta(hours=8))).date()
        PlanRepository(s).upsert_active(
            c.id, title=title,
            items=[{"name": "鱼油", "dose": "1粒", "timing": "早餐后", "note": ""}],
            reminder_script=reminder or "今天补充剂按时吃了吗？",
            starts_on=bj)
        if not (reminder or "").strip():
            plan = PlanRepository(s).get_active(c.id)
            plan.reminder_script = ""
            s.commit()
        s.add(MessageLog(
            open_kfid=KF, external_userid=USER, direction="in",
            content="在的", created_at=datetime.utcnow()))
        task = AdvisorTaskRepository(s).upsert(
            task_date=beijing_today(), client_id=c.id,
            external_userid=USER, open_kfid=KF,
            kind="plan_adherence", priority=30,
            title="方案今日未确认服用",
            draft_text=draft, can_nudge=True)
        tid = task.id
    finally:
        s.close()
    app = FastAPI()
    app.include_router(create_workbench_router(TOKEN, kf=kf))
    return TestClient(app), tid


def test_confirm_plan_task_sends_msgmenu_and_opens_24h(monkeypatch):
    kf = _FakeKf()
    client, tid = _workbench(monkeypatch, kf)
    r = client.post(
        f"/workbench/dashboard/task-confirm?t={TOKEN}",
        data={"rid": str(tid), "draft": "今天鱼油吃了吗？"},
        follow_redirects=False)
    assert r.status_code == 303
    assert kf.sent == []
    assert len(kf.menus) == 1
    menu = kf.menus[0]
    assert menu["head"] == "今天鱼油吃了吗？"
    assert menu["clicks"] == [(ADH_MENU_YES, "已吃"), (ADH_MENU_NO, "未吃")]
    assert "现在回" in menu["tail"] and "吃了" in menu["tail"]
    pending = PendingStore(PENDING_NAMESPACE, ttl_seconds=PENDING_TTL_SECONDS)
    payload = pending.get((KF, USER))
    assert payload is not None
    assert payload.get("plan_title") == "控糖营"
    assert payload.get("item_names") == ["鱼油"]
    assert pending.ttl == timedelta(seconds=24 * 3600)


def test_empty_script_head_includes_plan_name(monkeypatch):
    kf = _FakeKf()
    client, tid = _workbench(
        monkeypatch, kf, reminder="", title="控糖营", draft="")
    r = client.post(
        f"/workbench/dashboard/task-confirm?t={TOKEN}",
        data={"rid": str(tid), "draft": ""},
        follow_redirects=False)
    assert r.status_code == 303
    assert kf.menus and "控糖营" in kf.menus[0]["head"]


def test_after_nudge_menu_yes_writes_and_receipt(monkeypatch):
    pipe, stub, kf = _setup(monkeypatch)
    _open_window(pipe)
    asyncio.run(pipe._process_msg(KF, _menu_msg(ADH_MENU_YES, "已吃", "m-yes")))
    assert stub.calls == 0
    rows = _records()
    assert _adh(rows) == ["yes"]
    assert kf.sent[-1] == "已记下：今天鱼油已吃"
    assert "好的" not in kf.sent[-1]
    assert "～" not in kf.sent[-1]
    assert pipe._pending_plan_adherence.get((KF, USER)) is None


def test_menu_several_items_receipt_uses_plan_title(monkeypatch):
    pipe, stub, kf = _setup(monkeypatch, items=[
        {"name": "鱼油", "dose": "1粒", "timing": "早餐后", "note": ""},
        {"name": "维D", "dose": "1粒", "timing": "早餐后", "note": ""},
    ])
    _open_window(pipe)
    asyncio.run(pipe._process_msg(KF, _menu_msg(ADH_MENU_NO, "未吃", "m-multi")))
    assert stub.calls == 0
    assert _adh(_records()) == ["no"]
    assert kf.sent[-1] == "已记下：今天控糖营未吃"


def test_menu_receipt_prefers_pending_item_name(monkeypatch):
    pipe, _stub, kf = _setup(monkeypatch, title="控糖营", plan_item="钙片")
    pipe._pending_plan_adherence[(KF, USER)] = {
        "kind": "plan_adherence",
        "plan_title": "控糖营",
        "item_names": ["鱼油"],
    }
    asyncio.run(pipe._process_msg(KF, _menu_msg(ADH_MENU_YES, "已吃", "m-pend")))
    assert kf.sent[-1] == "已记下：今天鱼油已吃"


def test_after_nudge_menu_no(monkeypatch):
    pipe, stub, kf = _setup(monkeypatch)
    _open_window(pipe)
    asyncio.run(pipe._process_msg(KF, _menu_msg(ADH_MENU_NO, "未吃", "m-no")))
    assert stub.calls == 0
    assert _adh(_records()) == ["no"]
    assert kf.sent[-1] == "已记下：今天鱼油未吃"
    assert "还没吃" not in kf.sent[-1]


def test_double_menu_same_day_is_idempotent(monkeypatch):
    pipe, stub, kf = _setup(monkeypatch)
    _open_window(pipe)
    asyncio.run(pipe._process_msg(KF, _menu_msg(ADH_MENU_YES, "已吃", "m-1")))
    asyncio.run(pipe._process_msg(KF, _menu_msg(ADH_MENU_YES, "已吃", "m-2")))
    rows = _records()
    assert _adh(rows) == ["yes"]
    assert len([r for r in rows if r.adherence]) == 1
    assert kf.sent[-1] == ADH_RECEIPT_ALREADY


def test_menu_without_active_plan_does_not_write(monkeypatch):
    pipe, stub, kf = _setup(monkeypatch, with_plan=False)
    asyncio.run(pipe._process_msg(KF, _menu_msg(ADH_MENU_YES, "已吃", "m-np")))
    assert stub.calls == 0
    assert _records() == []
    assert kf.sent[-1] == sm.NO_PLAN_GUIDE


def test_pending_typed_ate_is_yes(monkeypatch):
    out = UnderstandingOutput(
        intent=Intent.CHAT,
        extracted_data=ExtractedData(),
        draft_reply="",
    )
    pipe, stub, kf = _setup(monkeypatch, out)
    _open_window(pipe)
    reply = _reply(pipe, "吃了", "t-yes")
    assert stub.calls == 1
    assert _adh(_records()) == ["yes"]
    assert reply == "已记下：今天鱼油已吃"
    assert pipe._pending_plan_adherence.get((KF, USER)) is None


def test_pending_typed_missed_names_item(monkeypatch):
    out = UnderstandingOutput(
        intent=Intent.CHAT,
        extracted_data=ExtractedData(),
        draft_reply="",
    )
    pipe, _, _kf = _setup(monkeypatch, out)
    _open_window(pipe)
    reply = _reply(pipe, "没吃", "t-no")
    assert _adh(_records()) == ["no"]
    assert reply == "已记下：今天鱼油未吃"
    assert "还没吃" not in reply
    assert "好的" not in reply


def test_pending_ate_apple_is_diet_not_adherence(monkeypatch):
    out = UnderstandingOutput(
        intent=Intent.INPUT,
        extracted_data=ExtractedData(adherence=AdherenceStatus.YES),
        draft_reply="好的。",
    )
    pipe, _, _kf = _setup(monkeypatch, out)
    _open_window(pipe)
    reply = _reply(pipe, "吃了苹果", "t-apple")
    assert sm.NO_PLAN_GUIDE not in reply
    rows = _records()
    assert _adh(rows) == []
    assert any(
        any("苹果" in (d.get("item") or "") for d in (r.diet or []))
        for r in rows
    )
    assert pipe._pending_plan_adherence.get((KF, USER)) is None


def test_pending_ate_and_glucose_writes_both_then_clears(monkeypatch):
    out = UnderstandingOutput(
        intent=Intent.INPUT,
        extracted_data=ExtractedData(adherence=AdherenceStatus.YES),
        draft_reply="",
    )
    pipe, _, _kf = _setup(monkeypatch, out)
    _open_window(pipe)
    _reply(pipe, "吃了，血糖6.1", "t-glu")
    rows = _records()
    assert _adh(rows) == ["yes"]
    assert any(
        any(m.get("type") == "blood_glucose" and abs(float(m.get("value")) - 6.1) < 0.01
            for m in (r.metrics or []))
        for r in rows
    )
    assert pipe._pending_plan_adherence.get((KF, USER)) is None


def test_pending_glucose_phrase_with_space(monkeypatch):
    out = UnderstandingOutput(
        intent=Intent.CHAT,
        extracted_data=ExtractedData(),
        draft_reply="",
    )
    pipe, _, _kf = _setup(monkeypatch, out)
    _open_window(pipe)
    _reply(pipe, "吃了，血糖 6.1", "t-glu-sp")
    rows = _records()
    assert _adh(rows) == ["yes"]
    assert any(
        any(m.get("type") == "blood_glucose" for m in (r.metrics or []))
        for r in rows
    )


def test_no_pending_food_and_child_and_bare_ate_do_not_write(monkeypatch):
    """模型即使抽出 adherence，窗外也不得落方案打卡。"""
    cases = ("吃了肯德基", "吃了苹果", "孩子吃了", "吃了")
    for i, text in enumerate(cases):
        out = UnderstandingOutput(
            intent=Intent.INPUT,
            extracted_data=ExtractedData(adherence=AdherenceStatus.YES),
            draft_reply="好的，已记下。",
        )
        pipe, _, _kf = _setup(monkeypatch, out)
        reply = _reply(pipe, text, f"out-{i}")
        assert sm.NO_PLAN_GUIDE not in reply, text
        assert _adh(_records()) == [], text


def test_no_plan_typed_ate_is_guide(monkeypatch):
    out = UnderstandingOutput(
        intent=Intent.INPUT,
        extracted_data=ExtractedData(adherence=AdherenceStatus.YES),
        draft_reply="已记下。",
    )
    pipe, _, _kf = _setup(monkeypatch, out, with_plan=False)
    reply = _reply(pipe, "吃了", "np-ate")
    assert reply == sm.NO_PLAN_GUIDE
    assert _records() == []


def test_kfc_history_is_not_no_plan(monkeypatch):
    draft = "这周的饮食记录里没有看到这一项。"
    out = UnderstandingOutput(
        intent=Intent.QA,
        qa_subtype="lifestyle",
        extracted_data=ExtractedData(adherence=AdherenceStatus.NO),
        draft_reply=draft,
    )
    pipe, stub, _kf = _setup(monkeypatch, out, with_plan=False)
    reply = _reply(pipe, "有没有吃过肯德基", "kfc-q")
    assert sm.NO_PLAN_GUIDE not in reply
    assert "没有启用中的专属健康计划" not in reply
    assert stub.calls == 1
    assert _adh(_records()) == []


def test_plan_name_outside_window_still_counts(monkeypatch):
    """补剂/方案名语境在窗外仍可记。裸「吃了」不行，见上一条。"""
    out = UnderstandingOutput(
        intent=Intent.CHAT,
        extracted_data=ExtractedData(),
        draft_reply="",
    )
    pipe, _, _kf = _setup(monkeypatch, out, plan_item="鱼油")
    reply = _reply(pipe, "鱼油吃了", "fish")
    assert _adh(_records()) == ["yes"]
    assert reply == "已记下：今天鱼油已吃"


def test_hmm_inside_window_does_not_clear(monkeypatch):
    out = UnderstandingOutput(
        intent=Intent.CHAT,
        extracted_data=ExtractedData(),
        draft_reply="在的。",
    )
    pipe, _, _kf = _setup(monkeypatch, out)
    _open_window(pipe)
    _reply(pipe, "嗯", "hmm")
    assert pipe._pending_plan_adherence.get((KF, USER)) is not None
    assert _adh(_records()) == []


def test_expired_window_bare_ate_does_not_write(monkeypatch):
    out = UnderstandingOutput(
        intent=Intent.INPUT,
        extracted_data=ExtractedData(adherence=AdherenceStatus.YES),
        draft_reply="好的，已记下。",
    )
    pipe, _, _kf = _setup(monkeypatch, out)
    _open_window(pipe)
    s = db.get_session()
    try:
        row = s.get(PendingState, (PENDING_NAMESPACE, KF, USER))
        assert row is not None
        row.expires_at = datetime.utcnow() - timedelta(minutes=1)
        s.commit()
    finally:
        s.close()
    assert pipe._pending_plan_adherence.get((KF, USER)) is None
    reply = _reply(pipe, "吃了", "expired")
    assert sm.NO_PLAN_GUIDE not in reply
    assert _adh(_records()) == []




def test_pending_chiguole_with_model_draft_still_receipt(monkeypatch):
    """复现 2026-10-18：窗内回「吃过了」，模型带了草稿+澄清，客户仍应看到打卡回执。"""
    out = UnderstandingOutput(
        intent=Intent.CHAT,
        extracted_data=ExtractedData(),
        draft_reply="好的～",
        clarification_needed=True,
        clarification_question=(
            "想跟您确认一下：您是要记饮食、运动或身体指标，"
            "还是有营养/生活方式方面的问题？直接回一句，我按您的意思处理～"
        ),
    )
    pipe, stub, _kf = _setup(monkeypatch, out)
    _open_window(pipe)
    reply = _reply(pipe, "吃过了", "t-chiguole")
    assert stub.calls == 1
    assert _adh(_records()) == ["yes"]
    assert reply == "已记下：今天鱼油已吃"
    assert "想跟您确认一下" not in reply
    assert pipe._pending_plan_adherence.get((KF, USER)) is None


def test_pending_chila_is_yes(monkeypatch):
    out = UnderstandingOutput(
        intent=Intent.CHAT,
        extracted_data=ExtractedData(),
        draft_reply="",
    )
    pipe, _, _kf = _setup(monkeypatch, out)
    _open_window(pipe)
    reply = _reply(pipe, "吃啦", "t-chila")
    assert _adh(_records()) == ["yes"]
    assert reply == "已记下：今天鱼油已吃"


def _bj_day(dt):
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone(timedelta(hours=8))).date()


def _adh_by_day(rows):
    out = {}
    for row in rows:
        if not row.adherence:
            continue
        out[_bj_day(row.created_at)] = row.adherence
    return out


def _clarify_output(intent=Intent.INPUT, adherence=None, draft=""):
    """复现 2026-11-02：模型没抽出依从，闸门置信度 0.65 要澄清。"""
    return UnderstandingOutput(
        intent=intent,
        extracted_data=ExtractedData(adherence=adherence),
        draft_reply=draft,
        clarification_needed=True,
        clarification_question=(
            "想跟您确认一下：您是要记饮食、运动或身体指标，"
            "还是有营养/生活方式方面的问题？直接回一句，我按您的意思处理～"
        ),
    )


def test_optional_de_and_cross_day_clauses_stay_independent():
    """「的」不能让短确认落空；后半句今天吃了不能吃掉昨天没吃。"""
    assert statement_checkin("吃了") == AdherenceStatus.YES
    assert statement_checkin("没吃") == AdherenceStatus.NO
    assert statement_checkin("今天的吃了") == AdherenceStatus.YES
    assert statement_checkin("今天的没吃") == AdherenceStatus.NO
    assert statement_checkin("昨天的没吃") is None
    assert statement_checkin("前天的没吃") is None
    assert statement_checkin("昨天没吃，今天吃了") is None
    assert statement_checkin("昨天的没吃，今天的吃了") is None
    assert pending_checkin("今天的吃了") == AdherenceStatus.YES
    assert pending_checkin("昨天的没吃") == AdherenceStatus.NO
    assert pending_checkin("前天没吃") == AdherenceStatus.NO
    assert pending_checkin("昨天没吃，今天吃了") is None
    assert pending_checkin("昨天的没吃，今天的吃了") is None
    assert pending_checkin("吃了") == AdherenceStatus.YES
    assert pending_checkin("没吃") == AdherenceStatus.NO

    def pairs(text, names=()):
        return [(item.offset, item.status) for item in window_day_checkins(
            text, plan_names=names)]

    both = [(-1, AdherenceStatus.NO), (0, AdherenceStatus.YES)]
    assert pairs("昨天的没吃，今天的吃了") == both
    assert pairs("昨天没吃，今天吃了") == both
    assert pairs("今天的吃了，昨天的没吃") == [
        (0, AdherenceStatus.YES), (-1, AdherenceStatus.NO)]
    assert pairs("今天的吃了") == [(0, AdherenceStatus.YES)]
    assert pairs("吃了") == [(None, AdherenceStatus.YES)]
    assert pairs("没吃") == [(None, AdherenceStatus.NO)]
    assert pairs("前天的没吃") == [(-2, AdherenceStatus.NO)]
    assert pairs("我昨天的没吃") == [(-1, AdherenceStatus.NO)]
    assert pairs("鱼油昨天没吃，今天吃了", ["鱼油"]) == both
    assert pairs("吃了苹果") == []
    assert pairs("今天的吃了苹果") == []
    assert ate_food_item("今天的吃了苹果") == "苹果"
    assert statement_checkin("今日的吃了") == AdherenceStatus.YES
    assert pairs("昨日的没吃，今日的吃了") == both
    assert pairs("我昨天没吃晚饭") == []
    assert pairs("昨天吃过肯德基") == []
    days = window_day_checkins("今天的吃了，昨天的没吃")
    assert adherence_span_receipt("鱼油", days) == "已记下：昨天鱼油未吃，今天鱼油已吃"


def test_pending_cross_day_with_de_writes_both_and_closes(monkeypatch):
    """2026-11-02 大熊：窗还开着，『昨天的没吃，今天的吃了』要记两天，不能再追问。"""
    pipe, stub, _kf = _setup(monkeypatch, _clarify_output(
        draft="今天吃了。"))
    _open_window(pipe)
    reply = _reply(pipe, "昨天的没吃，今天的吃了", "t-cross-de")
    assert stub.calls == 1
    today = datetime.now(timezone(timedelta(hours=8))).date()
    rows = _records()
    assert len([r for r in rows if r.adherence]) == 2
    assert _adh_by_day(rows) == {today - timedelta(days=1): "no", today: "yes"}
    assert reply == "已记下：昨天鱼油未吃，今天鱼油已吃"
    assert "想跟您确认一下" not in reply
    assert pipe._pending_plan_adherence.get((KF, USER)) is None


def test_pending_cross_day_without_de_does_not_drop_yesterday(monkeypatch):
    pipe, _stub, _kf = _setup(monkeypatch, _clarify_output())
    _open_window(pipe)
    reply = _reply(pipe, "昨天没吃，今天吃了", "t-cross")
    today = datetime.now(timezone(timedelta(hours=8))).date()
    rows = _records()
    assert len([r for r in rows if r.adherence]) == 2
    assert _adh_by_day(rows) == {
        today - timedelta(days=1): "no", today: "yes"}
    assert reply == "已记下：昨天鱼油未吃，今天鱼油已吃"
    assert pipe._pending_plan_adherence.get((KF, USER)) is None


def test_pending_today_de_is_single_today_yes(monkeypatch):
    pipe, _stub, _kf = _setup(monkeypatch, _clarify_output())
    _open_window(pipe)
    reply = _reply(pipe, "今天的吃了", "t-today-de")
    today = datetime.now(timezone(timedelta(hours=8))).date()
    assert _adh_by_day(_records()) == {today: "yes"}
    assert reply == "已记下：今天鱼油已吃"
    assert pipe._pending_plan_adherence.get((KF, USER)) is None


def test_pending_yesterday_de_writes_that_day_only(monkeypatch):
    pipe, _stub, _kf = _setup(monkeypatch, _clarify_output())
    _open_window(pipe)
    reply = _reply(pipe, "昨天的没吃", "t-y-de")
    today = datetime.now(timezone(timedelta(hours=8))).date()
    assert _adh_by_day(_records()) == {today - timedelta(days=1): "no"}
    assert reply == "已记下：昨天鱼油未吃"
    assert "今天" not in reply
    assert pipe._pending_plan_adherence.get((KF, USER)) is None


def test_outside_window_yesterday_de_not_swallowed(monkeypatch):
    """窗外、句里没有方案名：不能把『昨天的没吃』当成方案短确认。"""
    out = _clarify_output(
        adherence=AdherenceStatus.NO, draft="您是说哪一餐没吃？")
    pipe, _stub, _kf = _setup(monkeypatch, out)
    reply = _reply(pipe, "昨天的没吃", "out-yde")
    assert _adh(_records()) == []
    assert sm.NO_PLAN_GUIDE not in reply
    assert "鱼油未吃" not in reply

    pipe, _stub, _kf = _setup(monkeypatch, out, with_plan=False)
    reply = _reply(pipe, "昨天的没吃", "out-yde-np")
    assert _records() == []
    assert reply != sm.NO_PLAN_GUIDE


def test_outside_window_cross_day_does_not_write_only_today(monkeypatch):
    out = _clarify_output(
        adherence=AdherenceStatus.YES, draft="已记下今天吃了。")
    pipe, _stub, _kf = _setup(monkeypatch, out)
    reply = _reply(pipe, "昨天没吃，今天吃了", "out-cross")
    assert _adh(_records()) == []
    assert "鱼油已吃" not in reply
    assert "鱼油未吃" not in reply

    pipe, _stub, _kf = _setup(monkeypatch, out, with_plan=False)
    reply = _reply(pipe, "昨天的没吃，今天的吃了", "out-cross-np")
    assert reply != sm.NO_PLAN_GUIDE
    assert _records() == []


def test_skip_meal_and_diet_history_not_checkin_inside_window(monkeypatch):
    out = UnderstandingOutput(
        intent=Intent.CHAT,
        extracted_data=ExtractedData(),
        draft_reply="晚饭空着的话，可以先垫一点。",
    )
    pipe, _stub, _kf = _setup(monkeypatch, out)
    _open_window(pipe)
    reply = _reply(pipe, "我昨天没吃晚饭", "skip-y")
    assert _adh(_records()) == []
    assert "鱼油" not in reply

    out = UnderstandingOutput(
        intent=Intent.QA,
        extracted_data=ExtractedData(adherence=AdherenceStatus.NO),
        draft_reply="这周的记录里没有这一项。",
    )
    pipe, _stub, _kf = _setup(monkeypatch, out)
    _open_window(pipe)
    reply = _reply(pipe, "昨天吃过肯德基", "kfc-y")
    assert _adh(_records()) == []
    assert "鱼油未吃" not in reply
    assert sm.NO_PLAN_GUIDE not in reply


def _invented_dinner():
    """线上：模型把没点餐次的「没吃」写成未吃晚餐。"""
    return UnderstandingOutput(
        intent=Intent.INPUT,
        extracted_data=ExtractedData(diet=[DietItem(
            item="未吃晚餐", amount_text="未吃", meal=Meal.DINNER)]),
        draft_reply="记下了您昨天没吃晚餐。",
    )


def _age_open_window(hours_ago: int = 16):
    """打卡窗仍开着，但已经过了一夜（仍在 24h 内）。"""
    s = db.get_session()
    try:
        row = s.get(PendingState, (PENDING_NAMESPACE, KF, USER))
        assert row is not None
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        row.updated_at = now - timedelta(hours=hours_ago)
        row.expires_at = now + timedelta(hours=24 - hours_ago)
        s.commit()
    finally:
        s.close()


def _diet_rows(rows):
    return [row for row in rows if row.diet]


def test_clarify_prefix_and_named_supplement_keep_the_day():
    """「我是说昨天没吃鱼油」是昨天的未吃，不是这餐备注。"""
    text = "我是说昨天没吃鱼油……"
    assert is_meal_annotation(text) is False
    assert is_meal_annotation("加了蛋白粉") is True
    assert is_meal_annotation("鱼油") is True
    assert window_day_checkins(text, ["鱼油"])[0].offset == -1
    assert window_day_checkins(text, ["鱼油"])[0].status == AdherenceStatus.NO
    assert window_day_checkins("没吃")[0].offset is None
    assert window_day_checkins("未吃")[0].status == AdherenceStatus.NO
    assert plan_checkin_reply_only("我昨天没吃", window_open=True)
    assert not plan_checkin_reply_only("我昨天没吃", window_open=False)
    assert plan_checkin_reply_only(text, ["鱼油"], window_open=False)
    assert not plan_checkin_reply_only("我昨天没吃晚饭", window_open=True)
    assert not plan_checkin_reply_only("中午吃了牛肉面", window_open=True)


def test_late_yesterday_miss_is_plan_not_invented_dinner(monkeypatch):
    """次日仍在 24h 窗内：「我昨天没吃」记昨天鱼油未吃，不记晚餐。"""
    pipe, _stub, _kf = _setup(monkeypatch, _invented_dinner())
    _open_window(pipe)
    _age_open_window(16)
    reply = _reply(pipe, "我昨天没吃", "late-yesterday")
    today = datetime.now(timezone(timedelta(hours=8))).date()
    rows = _records()
    assert _adh_by_day(rows) == {today - timedelta(days=1): "no"}
    assert _diet_rows(rows) == []
    assert reply == "已记下：昨天鱼油未吃"
    assert "晚餐" not in reply
    assert pipe._pending_plan_adherence.get((KF, USER)) is None


def test_bare_miss_inside_window_is_not_dinner(monkeypatch):
    """窗内「没吃 / 未吃」即使用模型写成没吃晚餐，也只记今天的方案未吃。"""
    for text, msgid in (("没吃", "bare-no"), ("未吃", "bare-not")):
        pipe, _stub, _kf = _setup(monkeypatch, _invented_dinner())
        _open_window(pipe)
        reply = _reply(pipe, text, msgid)
        today = datetime.now(timezone(timedelta(hours=8))).date()
        rows = _records()
        assert _adh_by_day(rows) == {today: "no"}, text
        assert _diet_rows(rows) == [], text
        assert reply == "已记下：今天鱼油未吃", text
        assert "晚餐" not in reply


def test_fish_oil_clarification_after_wrong_meal_is_plan(monkeypatch):
    """错记成晚餐之后，点名鱼油的更正改记方案，不走 meal_annotation。"""
    pipe, stub, _kf = _setup(monkeypatch, _invented_dinner())
    s = db.get_session()
    try:
        profile = ClientRepository(s).get_or_create(USER, KF)
        RecordRepository(s).save_input(
            client_id=profile.id,
            raw_text="我昨天没吃",
            extracted=ExtractedData(diet=[DietItem(
                item="未吃晚餐", amount_text="未吃", meal=Meal.DINNER)]),
            normalized_metrics=[],
            confidence=0.9,
            msgid="wrong-dinner",
        )
        from persistence.repositories import MessageLogRepository
        MessageLogRepository(s).log(
            KF, USER, "out", "记下了您昨天没吃晚餐。", gate_action="allow")
    finally:
        s.close()
    reply = _reply(pipe, "我是说昨天没吃鱼油……", "clarify-oil")
    assert stub.calls == 1
    assert "不另开一条" not in reply
    assert "这餐按" not in reply
    assert reply == "已记下：昨天鱼油未吃"
    today = datetime.now(timezone(timedelta(hours=8))).date()
    rows = _records()
    assert _adh_by_day(rows) == {today - timedelta(days=1): "no"}
    diets = _diet_rows(rows)
    assert len(diets) == 1
    assert diets[0].diet[0].get("amount_text") == "未吃"
    assert "鱼油" not in (diets[0].diet[0].get("amount_text") or "")


def test_genuine_meal_without_checkin_window_still_logs(monkeypatch):
    """没有打卡窗时，跳餐和说清的一餐仍记饮食，不改成鱼油依从。"""
    skip = UnderstandingOutput(
        intent=Intent.CHAT,
        extracted_data=ExtractedData(),
        draft_reply="晚饭空着的话，可以先垫一点。",
    )
    pipe, _stub, _kf = _setup(monkeypatch, skip)
    reply = _reply(pipe, "我今天没吃晚饭……", "real-skip")
    assert _adh(_records()) == []
    assert any(
        "未吃" in (item.get("item") or "")
        for row in _records() for item in (row.diet or []))
    assert "鱼油未吃" not in reply

    stated = UnderstandingOutput(
        intent=Intent.CHAT,
        extracted_data=ExtractedData(),
        draft_reply="",
    )
    pipe, _stub, _kf = _setup(monkeypatch, stated)
    reply = _reply(pipe, "中午吃了牛肉面", "real-lunch")
    assert _adh(_records()) == []
    assert any(
        "牛肉面" in (item.get("item") or "")
        for row in _records() for item in (row.diet or []))
    assert "鱼油" not in reply


def test_bare_yesterday_without_window_is_not_forced_to_plan(monkeypatch):
    """窗外、又没点补剂名：「我昨天没吃」不按鱼油落库。"""
    pipe, _stub, _kf = _setup(monkeypatch, _invented_dinner())
    reply = _reply(pipe, "我昨天没吃", "no-window-yesterday")
    assert _adh(_records()) == []
    assert "鱼油" not in reply

