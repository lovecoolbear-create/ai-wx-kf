"""今日跟进队列：事实分组、催办可观测、批量硬闸、未吃跟进。

冒烟（实现后）：
  pytest tests/test_today_queue.py tests/test_dashboard_batch.py tests/test_plan_adherence_checkin.py tests/test_daily_tasks.py tests/test_treatment_plan.py -q
五组都在 /workbench/dashboard 首屏；该催确认后进待回复；未吃「留下次跟」不产生出站消息。
"""
from __future__ import annotations

import tempfile
from datetime import datetime, timedelta, timezone
from urllib.parse import unquote

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import select

from ai_platform.scheduler.engine import run_daily_checks
from ai_platform.shadow.daily_tasks import run_daily_advisor_tasks
from ai_platform.shadow.today_queue import (
    PLAN_CHECKIN_GATE, build_today_queue, classify_followup,
    nudge_blocked_by_facts, window_status,
)
from persistence import db
from persistence.models import (
    AdviceDraft, AlertLog, HealthRecord, MessageLog, PendingState,
)
from persistence.pending_store import PendingStore
from persistence.repositories import (
    AdvisorTaskRepository, ClientRepository, PlanRepository,
)
from shared.utils.adherence import (
    PENDING_NAMESPACE, PENDING_TTL_SECONDS, adherence_window_payload,
)
from workbench.routes import create_workbench_router

TOKEN = "today-q-token"
_BJ = timezone(timedelta(hours=8))


def _bj_today():
    return datetime.now(_BJ).date()


class _Kf:
    def __init__(self):
        self.sent: list[str] = []
        self.menus: list[dict] = []
        self.fail: set[str] = set()

    def send_text(self, external_userid, open_kfid, content):
        if external_userid in self.fail:
            raise RuntimeError("down")
        self.sent.append(content)
        return {}

    def send_msgmenu(self, touser, open_kfid, *, head_content, clicks,
                     tail_content=""):
        if touser in self.fail:
            raise RuntimeError("down")
        self.menus.append({
            "touser": touser, "head": head_content, "tail": tail_content,
        })
        return {}


def _boot(monkeypatch, kf=None):
    workdir = tempfile.mkdtemp(prefix="ai_kf_tq_", dir="/tmp")
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{workdir}/t.db")
    db.reset_for_tests()
    db.init_db()
    app = FastAPI()
    app.include_router(create_workbench_router(TOKEN, kf=kf))
    return TestClient(app)


def _client(uid, kf="kf1", *, nick="", script="今天鱼油吃了吗？",
            title="控糖营", item="鱼油", inbound_hours=1, clear_script=False):
    s = db.get_session()
    try:
        c = ClientRepository(s).get_or_create(uid, kf)
        if nick:
            c.nickname = nick
            s.commit()
        PlanRepository(s).upsert_active(
            c.id, title=title,
            items=[{"name": item, "dose": "1粒", "timing": "早", "note": ""}],
            reminder_script=script or "今天鱼油吃了吗？",
            starts_on=_bj_today())
        if clear_script:
            plan = PlanRepository(s).get_active(c.id)
            plan.reminder_script = ""
            s.commit()
        if inbound_hours is not None:
            s.add(MessageLog(
                open_kfid=kf, external_userid=uid, direction="in",
                content="在的",
                created_at=datetime.utcnow() - timedelta(hours=inbound_hours)))
            s.commit()
        return c.id
    finally:
        s.close()


def _adh(client_id, status, *, hours_ago=0):
    s = db.get_session()
    try:
        s.add(HealthRecord(
            client_id=client_id, raw_text=status, metrics=[], diet=[],
            symptoms=[], adherence=status, confidence=1.0,
            created_at=datetime.utcnow() - timedelta(hours=hours_ago)))
        s.commit()
    finally:
        s.close()


def test_classify_follows_facts_not_memory():
    assert classify_followup(
        adherence="yes", supervising=True, window="open",
        expiry_is_today=True) == "taken"
    assert classify_followup(
        adherence="no", supervising=True, window="open",
        expiry_is_today=False) == "missed"
    # 无方案 / 不在督导：当日未吃不进今日未吃，也不改判该催
    assert classify_followup(
        adherence="no", supervising=False, window="none",
        expiry_is_today=False) is None
    assert classify_followup(
        adherence="no", supervising=False, window="open",
        expiry_is_today=False) is None
    assert classify_followup(
        adherence=None, supervising=True, window="open",
        expiry_is_today=False) == "awaiting"
    assert classify_followup(
        adherence="unknown", supervising=True, window="none",
        expiry_is_today=False) == "awaiting"
    assert classify_followup(
        adherence=None, supervising=True, window="expired",
        expiry_is_today=True) == "expired"
    # 窗是昨天关的：新的一天可以再进该催
    assert classify_followup(
        adherence=None, supervising=True, window="expired",
        expiry_is_today=False) == "due"
    assert classify_followup(
        adherence=None, supervising=True, window="none",
        expiry_is_today=False) == "due"
    assert classify_followup(
        adherence=None, supervising=False, window="none",
        expiry_is_today=False) is None
    assert nudge_blocked_by_facts(adherence="yes", window_open=False)
    assert nudge_blocked_by_facts(adherence="no", window_open=False)
    assert nudge_blocked_by_facts(adherence=None, window_open=True)
    assert not nudge_blocked_by_facts(adherence=None, window_open=False)


def test_window_status_uses_clock():
    now = datetime(2026, 10, 16, 6, 0, 0)  # 北京 14:00

    class _Open:
        expires_at = now + timedelta(hours=20)  # 北京次日，窗仍开着

    state, _exp, today = window_status(_Open(), None, now)
    assert state == "open" and today is False

    class _Just:
        expires_at = now - timedelta(hours=1)

    state, _exp, today = window_status(_Just(), None, now)
    assert state == "expired" and today is True

    class _Yesterday:
        expires_at = datetime(2026, 10, 15, 2, 0, 0)

    state, _exp, today = window_status(_Yesterday(), None, now)
    assert state == "expired" and today is False


def test_build_expired_today_and_due_next_day(monkeypatch):
    _boot(monkeypatch)
    now = datetime(2026, 10, 16, 6, 0, 0)
    s = db.get_session()
    try:
        late = ClientRepository(s).get_or_create("u_exp", "kf1")
        nxt = ClientRepository(s).get_or_create("u_next", "kf1")
        day = datetime(2026, 10, 16, tzinfo=_BJ).date()
        for c, uid in ((late, "u_exp"), (nxt, "u_next")):
            PlanRepository(s).upsert_active(
                c.id, title="控糖营",
                items=[{"name": "鱼油", "dose": "1", "timing": "早", "note": ""}],
                reminder_script="今天鱼油吃了吗？", starts_on=day)
        s.add(PendingState(
            namespace=PENDING_NAMESPACE, open_kfid="kf1",
            external_userid="u_exp",
            payload={"kind": "plan_adherence", "plan_title": "控糖营"},
            expires_at=now - timedelta(hours=1),
            updated_at=now - timedelta(hours=25)))
        s.add(PendingState(
            namespace=PENDING_NAMESPACE, open_kfid="kf1",
            external_userid="u_next",
            payload={"kind": "plan_adherence"},
            expires_at=datetime(2026, 10, 15, 2, 0, 0),
            updated_at=datetime(2026, 10, 14, 2, 0, 0)))
        s.commit()
        clients = [late, nxt]
        # 会话还开着，字段已加载
        queue = build_today_queue(s, clients, now=now)
    finally:
        s.close()
    assert [it.external_userid for it in queue.groups["expired"]] == ["u_exp"]
    assert [it.external_userid for it in queue.groups["due"]] == ["u_next"]


def test_dashboard_shows_all_five_groups_even_when_empty(monkeypatch):
    client = _boot(monkeypatch)
    _client("u_empty_groups", inbound_hours=None, script="x")
    # 无入站、方案在监督期 → 该催 1，其余四组为 0，栏本身都在
    page = client.get(f"/workbench/dashboard?t={TOKEN}")
    assert page.status_code == 200
    for label in ("该催办", "待客户回复", "已超时", "今日已吃", "今日未吃"):
        assert label in page.text
    assert 'id="group-due"' in page.text
    assert 'id="group-awaiting"' in page.text
    assert 'id="group-expired"' in page.text
    assert 'id="group-taken"' in page.text
    assert 'id="group-missed"' in page.text
    assert ">0<" in page.text
    for state in ("pending", "checked-in", "timed-out", "awaiting", "missed"):
        assert f'data-state="{state}"' in page.text


def test_preview_names_plan_fallback_and_48h(monkeypatch):
    client = _boot(monkeypatch)
    _client("u_prev", nick="金阿姨", title="控糖营", clear_script=True)
    page = client.get(f"/workbench/dashboard?t={TOKEN}")
    assert page.status_code == 200
    assert "金阿姨" in page.text
    assert "控糖营" in page.text
    assert "今天「控糖营」按计划吃了吗？" in page.text
    assert "已吃 / 未吃" in page.text
    assert "仍在 48h 触达窗内" in page.text
    assert "将发出的文案" in page.text
    assert 'id="q-due-u_prev"' in page.text
    assert "看记录" in page.text


def test_confirm_moves_to_awaiting_and_logs_menu(monkeypatch):
    kf = _Kf()
    client = _boot(monkeypatch, kf)
    _client("u_ok", nick="金阿姨")
    resp = client.post(
        f"/workbench/dashboard/plan-confirm?t={TOKEN}",
        data={"u": "u_ok", "draft": "今天鱼油吃了吗？"},
        follow_redirects=True)
    assert resp.status_code == 200
    assert "已由客服发出" in resp.text
    assert 'id="q-awaiting-u_ok"' in resp.text
    assert 'id="q-due-u_ok"' not in resp.text
    assert len(kf.menus) == 1
    assert kf.menus[0]["head"] == "今天鱼油吃了吗？"
    s = db.get_session()
    try:
        outs = list(s.scalars(select(MessageLog).where(
            MessageLog.external_userid == "u_ok",
            MessageLog.direction == "out")))
        pending = s.get(PendingState, (PENDING_NAMESPACE, "kf1", "u_ok"))
    finally:
        s.close()
    assert len(outs) == 1
    assert outs[0].gate_action == PLAN_CHECKIN_GATE
    assert "已吃 / 未吃" in outs[0].content
    assert pending is not None
    page = client.get(f"/workbench/client?t={TOKEN}&u=u_ok")
    assert "催办流水" in page.text
    assert "已吃 / 未吃" in page.text


def test_confirm_outside_window_does_not_pretend_sent(monkeypatch):
    kf = _Kf()
    client = _boot(monkeypatch, kf)
    _client("u_out", inbound_hours=49)
    resp = client.post(
        f"/workbench/dashboard/plan-confirm?t={TOKEN}",
        data={"u": "u_out", "draft": "今天鱼油吃了吗？"},
        follow_redirects=True)
    assert "窗外不可发" in resp.text
    assert "已由客服发出" not in resp.text
    assert kf.menus == []
    s = db.get_session()
    try:
        n = s.scalar(select(MessageLog).where(
            MessageLog.external_userid == "u_out",
            MessageLog.direction == "out"))
        pending = s.get(PendingState, (PENDING_NAMESPACE, "kf1", "u_out"))
    finally:
        s.close()
    assert n is None
    assert pending is None


def test_missed_without_plan_is_not_in_today_group(monkeypatch):
    """无方案的当日未吃不进「今日未吃」；有方案且在督导的未吃仍在。"""
    client = _boot(monkeypatch)
    s = db.get_session()
    try:
        bare = ClientRepository(s).get_or_create("u_noplan", "kf1")
        bare.nickname = "无方案"
        s.commit()
        bare_id = bare.id
    finally:
        s.close()
    _adh(bare_id, "no")
    planned = _client("u_plan_no", nick="有方案未吃")
    _adh(planned, "no")
    page = client.get(f"/workbench/dashboard?t={TOKEN}")
    assert 'id="q-missed-u_noplan"' not in page.text
    assert 'id="q-due-u_noplan"' not in page.text
    assert 'id="q-taken-u_noplan"' not in page.text
    assert 'id="q-missed-u_plan_no"' in page.text


def test_plan_confirm_without_kf_is_not_sent(monkeypatch):
    client = _boot(monkeypatch)
    _client("u_nokf")
    resp = client.post(
        f"/workbench/dashboard/plan-confirm?t={TOKEN}",
        data={"u": "u_nokf", "draft": "今天鱼油吃了吗？"},
        follow_redirects=True)
    assert "客服未接入，未发出" in resp.text
    assert "已由客服发出" not in resp.text
    s = db.get_session()
    try:
        n = s.scalar(select(MessageLog).where(
            MessageLog.external_userid == "u_nokf",
            MessageLog.direction == "out"))
        pending = s.get(PendingState, (PENDING_NAMESPACE, "kf1", "u_nokf"))
    finally:
        s.close()
    assert n is None
    assert pending is None


def test_followup_send_without_kf_is_not_sent(monkeypatch):
    client = _boot(monkeypatch)
    cid = _client("u_re_nokf", nick="未吃客户")
    _adh(cid, "no")
    resp = client.post(
        f"/workbench/dashboard/followup-send?t={TOKEN}",
        data={"u": "u_re_nokf", "draft": "方便说一下原因吗？"},
        follow_redirects=True)
    assert "客服未接入，未发出" in resp.text
    assert "已由客服发出回访" not in resp.text
    s = db.get_session()
    try:
        outs = list(s.scalars(select(MessageLog).where(
            MessageLog.external_userid == "u_re_nokf",
            MessageLog.direction == "out")))
        pending = s.get(PendingState, (PENDING_NAMESPACE, "kf1", "u_re_nokf"))
        revisit = s.scalar(select(AdviceDraft).where(
            AdviceDraft.external_userid == "u_re_nokf",
            AdviceDraft.kind == "plan_revisit"))
    finally:
        s.close()
    assert outs == []
    assert pending is None
    assert revisit is None


def test_taken_is_not_due_and_missed_is_visible(monkeypatch):
    client = _boot(monkeypatch)
    yes_id = _client("u_yes", nick="已吃客户")
    no_id = _client("u_no", nick="未吃客户")
    _adh(yes_id, "yes")
    _adh(no_id, "no", hours_ago=2)
    page = client.get(f"/workbench/dashboard?t={TOKEN}")
    assert 'id="q-taken-u_yes"' in page.text
    assert 'id="q-due-u_yes"' not in page.text
    assert 'id="q-missed-u_no"' in page.text
    assert 'id="q-due-u_no"' not in page.text
    assert "今日未吃" in page.text
    assert "最近一次未吃" in page.text
    assert "不会自动发给客户" in page.text
    prof = client.get(f"/workbench/client?t={TOKEN}&u=u_no")
    assert "最近一次未吃" in prof.text


def test_batch_isolates_hard_gate_failures(monkeypatch):
    """5 个可催里夹 1 个窗外、1 个客服失败：成功的照常开窗，失败逐条可见。

    步数：逐条确认要 3 次提交；批量是 1 次提交。
    """
    kf = _Kf()
    kf.fail.add("u_down")
    client = _boot(monkeypatch, kf)
    for uid in ("u_a", "u_b", "u_c", "u_down"):
        _client(uid, nick=uid)
    _client("u_closed", nick="窗外", inbound_hours=None)
    resp = client.post(
        f"/workbench/dashboard/batch-plan-confirm?t={TOKEN}",
        data={"u": ["u_down", "u_a", "u_b", "u_c", "u_closed"]},
        follow_redirects=True)
    assert "已由客服发出 3 条" in resp.text
    assert "窗外不可发" in resp.text
    assert "客服接口错误" in resp.text
    assert {m["touser"] for m in kf.menus} == {"u_a", "u_b", "u_c"}
    s = db.get_session()
    try:
        sent = list(s.scalars(select(MessageLog).where(
            MessageLog.gate_action == PLAN_CHECKIN_GATE)))
        open_uids = {
            row.external_userid for row in s.scalars(select(PendingState).where(
                PendingState.namespace == PENDING_NAMESPACE))}
    finally:
        s.close()
    assert {m.external_userid for m in sent} == {"u_a", "u_b", "u_c"}
    assert open_uids == {"u_a", "u_b", "u_c"}


def test_batch_rewrite_must_name_each_plan(monkeypatch):
    kf = _Kf()
    client = _boot(monkeypatch, kf)
    _client("u_rw", nick="甲")
    _client("u_rw2", nick="乙", title="维D方案", script="今天维D吃了吗？",
            item="维D")
    # 统一改写只点了鱼油，维D 那条失败，鱼油那条成功
    resp = client.post(
        f"/workbench/dashboard/batch-plan-confirm?t={TOKEN}",
        data={"u": ["u_rw", "u_rw2"], "rewrite": "今天鱼油记得吃"},
        follow_redirects=True)
    assert "已由客服发出 1 条" in resp.text
    assert "未点名" in resp.text
    assert [m["touser"] for m in kf.menus] == ["u_rw"]
    assert "鱼油" in kf.menus[0]["head"]


def test_batch_of_five_is_one_submit(monkeypatch):
    kf = _Kf()
    client = _boot(monkeypatch, kf)
    uids = [f"u_five_{i}" for i in range(5)]
    for uid in uids:
        _client(uid)
    resp = client.post(
        f"/workbench/dashboard/batch-plan-confirm?t={TOKEN}",
        data={"u": uids},
        follow_redirects=False)
    assert resp.status_code == 303
    assert "已由客服发出" in unquote(resp.headers["location"])
    assert len(kf.menus) == 5


def test_missed_note_does_not_send_and_leaves_trace(monkeypatch):
    kf = _Kf()
    client = _boot(monkeypatch, kf)
    cid = _client("u_note", nick="未吃客户")
    _adh(cid, "no")
    resp = client.post(
        f"/workbench/dashboard/followup-note?t={TOKEN}",
        data={"u": "u_note", "draft": "明天再问一次鱼油"},
        follow_redirects=True)
    assert "已记下跟进，未发给客户" in resp.text
    assert "已跟进" in resp.text
    assert "明天再问一次鱼油" in resp.text
    assert kf.sent == [] and kf.menus == []
    s = db.get_session()
    try:
        outs = list(s.scalars(select(MessageLog).where(
            MessageLog.external_userid == "u_note",
            MessageLog.direction == "out")))
        note = s.scalar(select(AdviceDraft).where(
            AdviceDraft.external_userid == "u_note",
            AdviceDraft.kind == "plan_note"))
        pending = s.get(PendingState, (PENDING_NAMESPACE, "kf1", "u_note"))
    finally:
        s.close()
    assert outs == []
    assert note is not None and note.status == "used"
    assert pending is None
    prof = client.get(f"/workbench/client?t={TOKEN}&u=u_note")
    assert "已跟进" in prof.text
    assert "明天再问一次鱼油" in prof.text


def test_missed_revisit_sends_only_after_confirm(monkeypatch):
    kf = _Kf()
    client = _boot(monkeypatch, kf)
    cid = _client("u_re", nick="未吃客户")
    _adh(cid, "no")
    sent = "今天鱼油没吃也没关系，方便说一下原因吗？"
    resp = client.post(
        f"/workbench/dashboard/followup-send?t={TOKEN}&advisor=someone",
        data={"u": "u_re", "draft": sent},
        follow_redirects=False)
    assert resp.status_code == 303
    loc = resp.headers["location"]
    assert "advisor=" not in loc
    assert "fu_ok=1" in loc
    assert "#followup-window" in loc
    page = client.get(loc.split("#", 1)[0])
    assert "已由客服发出回访" in page.text
    assert "已发出。客户会看到下面这段。" in page.text
    assert sent in page.text
    assert kf.sent == [sent]
    assert kf.menus == []
    assert 'id="q-missed-u_re"' in page.text
    assert 'data-open="1"' in page.text
    import re
    trail = page.text.split('class="meta followup-trail"', 1)[1].split("</div>", 1)[0]
    assert "已跟进 · 回访 ·" in trail
    assert re.search(r"\d{2}-\d{2} \d{2}:\d{2}", trail)
    assert sent in trail
    s = db.get_session()
    try:
        out = s.scalar(select(MessageLog).where(
            MessageLog.external_userid == "u_re",
            MessageLog.direction == "out"))
        pending = s.get(PendingState, (PENDING_NAMESPACE, "kf1", "u_re"))
        adh = s.scalar(select(HealthRecord).where(
            HealthRecord.client_id == cid,
            HealthRecord.adherence.isnot(None)))
    finally:
        s.close()
    assert out is not None and out.gate_action == "followup_send"
    assert out.content == sent
    assert pending is None
    assert adh.adherence == "no"
    prof = client.get(f"/workbench/client?t={TOKEN}&u=u_re")
    assert 'class="followup-trail"' in prof.text
    assert sent in prof.text
    assert "已跟进 · 回访 ·" in prof.text


def test_missed_preview_does_not_send_until_confirm(monkeypatch):
    """打开今日、看到草稿、打开发送窗，都不调用客服。只有确认才发。"""
    kf = _Kf()
    client = _boot(monkeypatch, kf)
    cid = _client("u_prev", nick="未吃客户")
    _adh(cid, "no")
    page = client.get(f"/workbench/dashboard?t={TOKEN}")
    assert page.status_code == 200
    card = page.text.split('id="q-missed-u_prev"', 1)[1]
    card = card.split('id="group-', 1)[0]
    assert card.find("将发出的文案") < card.find("打开发送窗")
    assert "不会自动发给客户" in card
    assert "打开这个窗口还没有发给客户" in card
    assert 'data-open="1"' not in card
    details = card.split("<details", 1)[1].split("</details>", 1)[0]
    assert "/workbench/dashboard/followup-send?" in details
    assert "确认发出" in details
    assert "advisor" not in details
    assert "留下次跟" not in details
    note = card.split("</details>", 1)[1]
    assert "/workbench/dashboard/followup-note?" in note
    assert "留下次跟（不发给客户）" in note
    assert "followup-send" not in note
    assert "advisor" not in note.split("</form>", 1)[0]
    assert kf.sent == [] and kf.menus == []
    s = db.get_session()
    try:
        outs = list(s.scalars(select(MessageLog).where(
            MessageLog.external_userid == "u_prev",
            MessageLog.direction == "out")))
        revisit = s.scalar(select(AdviceDraft).where(
            AdviceDraft.external_userid == "u_prev",
            AdviceDraft.kind == "plan_revisit"))
    finally:
        s.close()
    assert outs == []
    assert revisit is None
    forged = client.get(
        f"/workbench/dashboard?t={TOKEN}&fu_u=u_prev&fu_ok=1")
    assert "没有发出记录，请再确认一次" in forged.text
    assert "已发出。客户会看到下面这段。" not in forged.text
    assert kf.sent == []


def test_followup_send_refuses_when_not_missed(monkeypatch):
    kf = _Kf()
    client = _boot(monkeypatch, kf)
    _client("u_due_send", nick="该催客户")
    resp = client.post(
        f"/workbench/dashboard/followup-send?t={TOKEN}",
        data={"u": "u_due_send", "draft": "不该把催办当成未吃回访"},
        follow_redirects=True)
    assert "今日不是未吃，不发回访" in resp.text
    assert "已发出。客户会看到下面这段。" not in resp.text
    assert kf.sent == [] and kf.menus == []


def test_followup_confirm_ignores_forged_advisor(monkeypatch):
    monkeypatch.setenv("ADVISOR_USERIDS", "DaXiong|jin")
    monkeypatch.setenv("ADVISOR_SESSION_SECRET", "test-session-secret")
    monkeypatch.delenv("ADVISOR_AUTH", raising=False)
    from gateway.auth.wecom_oauth import issue_session_value
    kf = _Kf()
    client = _boot(monkeypatch, kf)
    client.cookies.set("wb_advisor_sess", issue_session_value("DaXiong"))
    own = _client("u_own", nick="熊客户")
    other = _client("u_jin", nick="金客户")
    _adh(own, "no")
    _adh(other, "no")
    s = db.get_session()
    try:
        ClientRepository(s).bind_advisor("u_own", "kf1", "DaXiong")
        ClientRepository(s).bind_advisor("u_jin", "kf1", "jin")
        s.add(MessageLog(
            open_kfid="kf1", external_userid="u_jin", direction="out",
            content="金的回访不该被熊看到", gate_action="followup_send",
            created_at=datetime.utcnow()))
        s.commit()
    finally:
        s.close()
    page = client.get(f"/workbench/dashboard?t={TOKEN}&advisor=jin")
    assert page.status_code == 200
    assert "熊客户" in page.text
    assert "金客户" not in page.text
    assert "金的回访不该被熊看到" not in page.text
    leaked = client.get(
        f"/workbench/dashboard?t={TOKEN}&advisor=jin&fu_u=u_jin&fu_ok=1")
    assert "金的回访不该被熊看到" not in leaked.text
    assert "已发出。客户会看到下面这段。" not in leaked.text
    denied = client.post(
        f"/workbench/dashboard/followup-send?t={TOKEN}&advisor=jin",
        data={"u": "u_jin", "draft": "冒充金发出"},
        follow_redirects=False)
    assert denied.status_code == 403
    assert kf.sent == []
    anon = TestClient(client.app)
    blocked = anon.post(
        f"/workbench/dashboard/followup-send?t={TOKEN}&advisor=DaXiong",
        data={"u": "u_own", "draft": "没登录不该发出"},
        follow_redirects=False)
    assert blocked.status_code == 403
    assert kf.sent == []
    sent = "熊顾问确认后的回访"
    ok = client.post(
        f"/workbench/dashboard/followup-send?t={TOKEN}&advisor=jin",
        data={"u": "u_own", "draft": sent},
        follow_redirects=True)
    assert ok.status_code == 200
    assert sent in ok.text
    assert "已跟进 · 回访 ·" in ok.text
    assert kf.sent == [sent]


def test_scheduler_skips_missed_and_open_window(monkeypatch):
    _boot(monkeypatch)
    from ai_platform.shadow.daily_tasks import beijing_today
    s = db.get_session()
    try:
        missed = ClientRepository(s).get_or_create("u_sched_no", "kf1")
        waiting = ClientRepository(s).get_or_create("u_sched_wait", "kf1")
        plain = ClientRepository(s).get_or_create("u_sched_due", "kf1")
        for c in (missed, waiting, plain):
            PlanRepository(s).upsert_active(
                c.id, title="控糖营",
                items=[{"name": "鱼油", "dose": "1", "timing": "早", "note": ""}],
                reminder_script="吃了吗", starts_on=_bj_today())
        s.add(HealthRecord(
            client_id=missed.id, raw_text="未吃", metrics=[], diet=[],
            symptoms=[], adherence="no", confidence=1.0,
            created_at=datetime.utcnow()))
        # 即使巡检没拦住，聚合也不把已吃/未吃/窗未关再刷成该催
        for uid in ("u_sched_no", "u_sched_wait", "u_sched_due"):
            s.add(AlertLog(
                open_kfid="kf1", external_userid=uid,
                flag="PLAN_MISS", detail="未确认", status="open"))
        s.commit()
        plan = PlanRepository(s).get_active(waiting.id)
        PendingStore(PENDING_NAMESPACE, ttl_seconds=PENDING_TTL_SECONDS)[
            ("kf1", "u_sched_wait")
        ] = adherence_window_payload(plan, client_id=waiting.id)
        out = run_daily_checks(s)
        run_daily_advisor_tasks(s)
        miss_uids = {
            a.external_userid for a in s.scalars(select(AlertLog).where(
                AlertLog.flag == "PLAN_MISS", AlertLog.status == "open"))}
        open_tasks = AdvisorTaskRepository(s).list_open(beijing_today())
    finally:
        s.close()
    # 巡检只给「还没记下、窗也没开」的人新开 PLAN_MISS；已有的三条里，
    # 未吃和窗未关会在任务聚合时收掉。
    assert out["plan_miss"] == 1
    assert "u_sched_no" not in miss_uids
    assert "u_sched_wait" not in miss_uids
    kinds = {(t.external_userid, t.kind) for t in open_tasks}
    assert ("u_sched_due", "plan_adherence") in kinds
    assert ("u_sched_no", "plan_adherence") not in kinds
    assert ("u_sched_wait", "plan_adherence") not in kinds
