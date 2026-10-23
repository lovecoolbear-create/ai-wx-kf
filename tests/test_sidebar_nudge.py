"""侧边栏催办可观测：预览在发送窗之前，结果留在同一扇窗里。

不自动发给客户。身份只认企微 OAuth 会话，?advisor= 不能把别人的队列带出来。
批量打开不发客户；确认后某一位失败不影响已经发出的，重试只含失败的。
未吃跟进同样先看文案，确认后才发，不进批量。
"""
from __future__ import annotations

import re
import tempfile
from datetime import datetime, timedelta

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import select

from ai_platform.shadow.today_queue import beijing_day, row_state
from gateway.auth.wecom_oauth import issue_session_value
from persistence import db
from persistence.models import HealthRecord, MessageLog, PendingState
from persistence.repositories import (
    ClientRepository, PlanReminderRepository, PlanRepository,
)
from shared.utils.adherence import PENDING_NAMESPACE
from sidebar.routes import create_sidebar_router

TOKEN = "sb-nudge-token"


class _Kf:
    def __init__(self):
        self.menus: list[dict] = []
        self.sent: list[str] = []
        self.fail: set[str] = set()

    def send_text(self, external_userid, open_kfid, content):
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


def _form_slice(text: str, form_id: str) -> str:
    needle = f'id="{form_id}"'
    assert needle in text, form_id
    return text.split(needle, 1)[1].split("</form>", 1)[0]


def _values(form: str, name: str) -> list[str]:
    return re.findall(rf'name="{name}" value="([^"]*)"', form)


def _row(text: str, uid: str) -> str:
    return text.split(f'id="qrow-{uid}"', 1)[1].split("</article>", 1)[0]


def _boot(monkeypatch, kf=None):
    monkeypatch.setenv("ADVISOR_USERIDS", "DaXiong|jin")
    monkeypatch.setenv("ADVISOR_SESSION_SECRET", "test-session-secret")
    monkeypatch.delenv("ADVISOR_AUTH", raising=False)
    workdir = tempfile.mkdtemp(prefix="ai_kf_sb_nudge_", dir="/tmp")
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{workdir}/t.db")
    db.reset_for_tests()
    db.init_db()
    app = FastAPI()
    app.include_router(create_sidebar_router(TOKEN, kf=kf))
    client = TestClient(app)
    client.cookies.set("wb_advisor_sess", issue_session_value("DaXiong"))
    return client


def _plan(uid, *, nick, advisor="DaXiong", script="今天鱼油吃了吗？",
          inbound_hours=1, adherence=None, window="none"):
    s = db.get_session()
    try:
        c = ClientRepository(s).get_or_create(uid, "kf1")
        c.nickname = nick
        s.commit()
        if advisor:
            ClientRepository(s).bind_advisor(uid, "kf1", advisor)
        PlanRepository(s).upsert_active(
            c.id, title="控糖营",
            items=[{"name": "鱼油", "dose": "1粒", "timing": "早", "note": ""}],
            reminder_script=script,
            starts_on=datetime.now().date())
        # starts_on 用北京今天，避免监督窗口落在昨天
        plan = PlanRepository(s).get_active(c.id)
        plan.starts_on = beijing_day()
        s.commit()
        if inbound_hours is not None:
            s.add(MessageLog(
                open_kfid="kf1", external_userid=uid, direction="in",
                content="在的",
                created_at=datetime.utcnow() - timedelta(hours=inbound_hours)))
            s.commit()
        if adherence:
            s.add(HealthRecord(
                client_id=c.id, raw_text=adherence, metrics=[], diet=[],
                symptoms=[], adherence=adherence, confidence=1.0,
                created_at=datetime.utcnow()))
            s.commit()
        if window == "open":
            s.add(PendingState(
                namespace=PENDING_NAMESPACE, open_kfid="kf1",
                external_userid=uid, payload={"kind": "plan_adherence"},
                expires_at=datetime.utcnow() + timedelta(hours=2),
                updated_at=datetime.utcnow()))
            s.commit()
        elif window == "expired":
            s.add(PendingState(
                namespace=PENDING_NAMESPACE, open_kfid="kf1",
                external_userid=uid, payload={"kind": "plan_adherence"},
                expires_at=datetime.utcnow() - timedelta(minutes=1),
                updated_at=datetime.utcnow() - timedelta(hours=2)))
            s.commit()
        return c.id
    finally:
        s.close()


def _seed_queue():
    due = _plan("u_due", nick="待催客户")
    _plan("u_yes", nick="已吃客户", adherence="yes")
    _plan("u_exp", nick="超时客户", window="expired")
    _plan("u_wait", nick="待回复客户", window="open")
    _plan("u_no", nick="未吃客户", adherence="no")
    _plan("u_out", nick="窗外客户", inbound_hours=49)
    _plan("u_jin", nick="金客户", advisor="jin")
    _plan("u_free", nick="路人客户", advisor="")
    s = db.get_session()
    try:
        row, _ = PlanReminderRepository(s).upsert_active(
            client_id=due, external_userid="u_due", open_kfid="kf1",
            hour=9, minute=0, next_fire_at=datetime.utcnow(),
        )
        PlanReminderRepository(s).mark_skipped(
            row, skip_on=beijing_day().isoformat(), reason="outside_48h",
            next_fire_at=datetime.utcnow() + timedelta(days=1))
    finally:
        s.close()


def test_row_state_keeps_existing_names():
    assert row_state("due") == ("pending", "待催")
    assert row_state("taken") == ("checked-in", "已打卡")
    assert row_state("expired") == ("timed-out", "已超时")
    assert row_state("awaiting") == ("awaiting", "待回复")
    assert row_state("missed") == ("missed", "今日未吃")


def test_preview_is_visible_before_send_window_and_does_not_send(monkeypatch):
    kf = _Kf()
    client = _boot(monkeypatch, kf)
    _seed_queue()
    page = client.get(f"/sidebar?t={TOKEN}&u=u_due&advisor=jin")
    assert page.status_code == 200
    text = page.text
    assert "待催客户" in text
    assert "金客户" not in text
    assert "路人客户" not in text
    for state in ("pending", "checked-in", "timed-out", "awaiting", "missed"):
        assert f'data-state="{state}"' in text
    assert 'id="qrow-u_due"' in text
    assert 'data-state="pending"' in text
    assert 'data-state="checked-in"' in text
    assert 'data-state="timed-out"' in text
    preview_at = text.find("将发出的文案")
    window_at = text.find("打开发送窗")
    assert 0 <= preview_at < window_at
    assert "今天鱼油吃了吗？" in text
    assert "已吃 / 未吃" in text
    assert 'data-open="1"' not in text
    assert "已发出。客户会看到下面这段。" not in text
    assert "今日定时提醒未发出：超过 48 小时" in text
    assert kf.menus == [] and kf.sent == []
    form = text.split('action="/sidebar/nudge/send"', 1)[1].split("</form>", 1)[0]
    assert "advisor" not in form
    assert "确认发出" in form


def test_confirm_shows_success_in_the_same_window(monkeypatch):
    kf = _Kf()
    client = _boot(monkeypatch, kf)
    _seed_queue()
    resp = client.post(
        "/sidebar/nudge/send",
        data={"t": TOKEN, "u": "u_due", "target": "u_due",
              "draft": "今天鱼油吃了吗？"},
        follow_redirects=False)
    assert resp.status_code == 303
    assert "#nudge-window" in resp.headers["location"]
    assert "advisor=" not in resp.headers["location"]
    resp = client.get(resp.headers["location"].split("#", 1)[0])
    assert resp.status_code == 200
    assert 'data-open="1"' in resp.text
    assert "已发出。客户会看到下面这段。" in resp.text
    assert "今天鱼油吃了吗？" in resp.text
    assert 'id="qrow-u_due"' in resp.text
    assert 'data-state="awaiting"' in resp.text
    # 成功后这一位不再停在待催
    assert resp.text.find('id="qrow-u_due"') < resp.text.find('id="qrow-u_out"')
    due_row = resp.text.split('id="qrow-u_due"', 1)[1].split("</article>", 1)[0]
    assert 'data-state="awaiting"' in due_row
    window = due_row.split('class="nudge-window"', 1)[1]
    assert "已发出。客户会看到下面这段。" in window
    assert 'class="badline"' not in window
    assert "还没有发给客户" not in window
    assert len(kf.menus) == 1
    assert kf.menus[0]["head"] == "今天鱼油吃了吗？"
    assert kf.menus[0]["touser"] == "u_due"
    s = db.get_session()
    try:
        out = s.scalar(select(MessageLog).where(
            MessageLog.external_userid == "u_due",
            MessageLog.direction == "out"))
    finally:
        s.close()
    assert out is not None and out.gate_action == "plan_checkin"


def test_failure_reason_stays_in_the_window_and_does_not_log(monkeypatch):
    kf = _Kf()
    client = _boot(monkeypatch, kf)
    _seed_queue()
    resp = client.post(
        "/sidebar/nudge/send",
        data={"t": TOKEN, "u": "u_due", "target": "u_out",
              "draft": "今天鱼油吃了吗？"},
        follow_redirects=True)
    assert resp.status_code == 200
    assert 'data-open="1"' in resp.text
    assert "未发出" in resp.text
    assert "窗外不可发" in resp.text
    assert "已发出。客户会看到下面这段。" not in resp.text
    assert kf.menus == []
    assert resp.text.find('id="qrow-u_out"') < resp.text.find('id="qrow-u_due"')
    row = resp.text.split('id="qrow-u_out"', 1)[1].split("</article>", 1)[0]
    assert 'data-state="pending"' in row
    assert "窗外不可发" in row
    s = db.get_session()
    try:
        out = s.scalar(select(MessageLog).where(
            MessageLog.external_userid == "u_out",
            MessageLog.direction == "out"))
        pending = s.get(PendingState, (PENDING_NAMESPACE, "kf1", "u_out"))
    finally:
        s.close()
    assert out is None
    assert pending is None


def test_kf_down_is_a_visible_failure(monkeypatch):
    client = _boot(monkeypatch, kf=None)
    _seed_queue()
    resp = client.post(
        "/sidebar/nudge/send",
        data={"t": TOKEN, "u": "u_due", "target": "u_due",
              "draft": "今天鱼油吃了吗？"},
        follow_redirects=True)
    assert "未发出" in resp.text
    assert "客服未接入，未发出" in resp.text
    assert 'data-open="1"' in resp.text
    row = resp.text.split('id="qrow-u_due"', 1)[1].split("</article>", 1)[0]
    assert 'data-state="pending"' in row


def test_other_advisor_cannot_be_nudged_or_listed(monkeypatch):
    kf = _Kf()
    client = _boot(monkeypatch, kf)
    _seed_queue()
    denied = client.post(
        "/sidebar/nudge/send?advisor=jin",
        data={"t": TOKEN, "u": "u_due", "target": "u_jin",
              "draft": "今天鱼油吃了吗？"},
        follow_redirects=False)
    assert denied.status_code == 403
    assert kf.menus == []
    anon = TestClient(client.app)
    page = anon.get(f"/sidebar?t={TOKEN}&u=u_due&advisor=DaXiong")
    assert page.status_code == 403
    assert "待催客户" not in page.text


def test_forged_success_without_a_send_is_not_shown_as_sent(monkeypatch):
    kf = _Kf()
    client = _boot(monkeypatch, kf)
    _seed_queue()
    page = client.get(
        f"/sidebar?t={TOKEN}&u=u_due&nudge_u=u_due&nudge_ok=1")
    assert page.status_code == 200
    assert "没有发出记录，请再确认一次" in page.text
    assert "已发出。客户会看到下面这段。" not in page.text
    assert kf.menus == []


def test_batch_open_lists_failures_and_does_not_send(monkeypatch):
    kf = _Kf()
    client = _boot(monkeypatch, kf)
    _seed_queue()
    resp = client.post(
        "/sidebar/nudge/open?advisor=jin",
        data={"t": TOKEN, "u": "u_due",
              "target": ["u_due", "u_out", "u_yes", "u_jin"]},
        follow_redirects=True)
    assert resp.status_code == 200
    assert "advisor=" not in str(resp.url)
    assert kf.menus == [] and kf.sent == []
    assert "已打开 2 位" in resp.text
    assert "还没有发给客户" in resp.text
    assert "批量确认发出" in resp.text
    for uid in ("u_due", "u_out"):
        row = _row(resp.text, uid)
        assert 'data-open="1"' in row
        assert "还没有发给客户" in row
        assert "已发出。客户会看到下面这段。" not in row
    yes = _row(resp.text, "u_yes")
    assert "今日已记下已吃" in yes
    assert "还没有发给客户" not in yes
    assert "金客户" not in resp.text
    assert "不在当前顾问名下" in resp.text
    send = _form_slice(resp.text, "batch-send-form")
    assert set(_values(send, "target")) == {"u_due", "u_out"}
    assert "advisor" not in send
    retry = _form_slice(resp.text, "batch-retry-form")
    assert "/sidebar/nudge/open" in retry
    assert set(_values(retry, "target")) == {"u_yes", "u_jin"}
    assert _values(retry, "keep_open") == ["u_due", "u_out"]
    assert "advisor" not in retry
    s = db.get_session()
    try:
        outs = list(s.scalars(select(MessageLog).where(
            MessageLog.direction == "out")))
        touched = list(s.scalars(select(PendingState).where(
            PendingState.external_userid.in_(
                ["u_due", "u_out", "u_yes", "u_jin"]))))
    finally:
        s.close()
    assert outs == []
    assert touched == []


def test_batch_open_retry_keeps_already_opened(monkeypatch):
    kf = _Kf()
    client = _boot(monkeypatch, kf)
    _seed_queue()
    first = client.post(
        "/sidebar/nudge/open",
        data={"t": TOKEN, "u": "u_due",
              "target": ["u_due", "u_yes", "u_jin"]},
        follow_redirects=True)
    retry = _form_slice(first.text, "batch-retry-form")
    again = client.post(
        "/sidebar/nudge/open",
        data={
            "t": TOKEN, "u": "u_due",
            "target": _values(retry, "target"),
            "keep_open": _values(retry, "keep_open"),
        },
        follow_redirects=True)
    assert kf.menus == [] and kf.sent == []
    opened = _row(again.text, "u_due")
    assert 'data-open="1"' in opened
    assert "还没有发给客户" in opened
    send = _form_slice(again.text, "batch-send-form")
    assert _values(send, "target") == ["u_due"]
    retry_again = _form_slice(again.text, "batch-retry-form")
    assert set(_values(retry_again, "target")) == {"u_yes", "u_jin"}
    assert "u_due" not in _values(retry_again, "target")
    assert "金客户" not in again.text


def test_batch_send_partial_failure_retry_skips_successes(monkeypatch):
    kf = _Kf()
    kf.fail.add("u_down")
    client = _boot(monkeypatch, kf)
    _plan("u_a", nick="甲", script="甲的鱼油吃了吗")
    _plan("u_b", nick="乙", script="乙的维D吃了吗")
    _plan("u_down", nick="客服故障", script="故障这位的鱼油")
    _plan("u_closed", nick="窗外客户", script="窗外这位的鱼油", inbound_hours=49)
    opened = client.post(
        "/sidebar/nudge/open",
        data={"t": TOKEN, "u": "u_a",
              "target": ["u_down", "u_a", "u_b", "u_closed"]},
        follow_redirects=True)
    assert kf.menus == [] and kf.sent == []
    assert "已打开 4 位" in opened.text
    assert "未打开" not in opened.text
    for uid in ("u_down", "u_a", "u_b", "u_closed"):
        row = _row(opened.text, uid)
        assert 'data-open="1"' in row
        assert "还没有发给客户" in row
    send = _form_slice(opened.text, "batch-send-form")
    assert _values(send, "target") == ["u_down", "u_a", "u_b", "u_closed"]
    sent = client.post(
        "/sidebar/nudge/batch",
        data={"t": TOKEN, "u": "u_a", "target": _values(send, "target")},
        follow_redirects=True)
    assert "已发出 2 位" in sent.text
    assert "未发出 2 位" in sent.text
    assert {m["touser"] for m in kf.menus} == {"u_a", "u_b"}
    assert {m["head"] for m in kf.menus} == {"甲的鱼油吃了吗", "乙的维D吃了吗"}
    for uid in ("u_a", "u_b"):
        row = _row(sent.text, uid)
        assert 'data-state="awaiting"' in row
        assert "已发出。客户会看到下面这段。" in row
        assert "甲的鱼油吃了吗" in row or "乙的维D吃了吗" in row
    assert "客服接口错误" in _row(sent.text, "u_down")
    assert 'data-state="pending"' in _row(sent.text, "u_down")
    assert "窗外不可发" in _row(sent.text, "u_closed")
    assert 'data-state="pending"' in _row(sent.text, "u_closed")
    retry = _form_slice(sent.text, "batch-retry-form")
    assert "/sidebar/nudge/batch" in retry
    assert set(_values(retry, "target")) == {"u_down", "u_closed"}
    assert set(_values(retry, "keep_sent")) == {"u_a", "u_b"}
    kf.fail.clear()
    again = client.post(
        "/sidebar/nudge/batch",
        data={
            "t": TOKEN, "u": "u_a",
            "target": _values(retry, "target"),
            "keep_sent": _values(retry, "keep_sent"),
        },
        follow_redirects=True)
    assert [m["touser"] for m in kf.menus].count("u_a") == 1
    assert [m["touser"] for m in kf.menus].count("u_b") == 1
    assert [m["touser"] for m in kf.menus].count("u_down") == 1
    assert "u_closed" not in {m["touser"] for m in kf.menus}
    assert "已发出 3 位" in again.text
    assert "未发出 1 位" in again.text
    assert "已发出。客户会看到下面这段。" in _row(again.text, "u_a")
    assert "已发出。客户会看到下面这段。" in _row(again.text, "u_down")
    assert "窗外不可发" in _row(again.text, "u_closed")
    retry_left = _form_slice(again.text, "batch-retry-form")
    assert _values(retry_left, "target") == ["u_closed"]
    assert set(_values(retry_left, "keep_sent")) == {"u_a", "u_b", "u_down"}
    s = db.get_session()
    try:
        sent_rows = list(s.scalars(select(MessageLog).where(
            MessageLog.direction == "out",
            MessageLog.gate_action == "plan_checkin")))
        open_uids = {
            row.external_userid for row in s.scalars(select(PendingState).where(
                PendingState.namespace == PENDING_NAMESPACE))}
    finally:
        s.close()
    assert {row.external_userid for row in sent_rows} == {"u_a", "u_b", "u_down"}
    assert open_uids == {"u_a", "u_b", "u_down"}


def test_batch_empty_selection_does_not_send(monkeypatch):
    kf = _Kf()
    client = _boot(monkeypatch, kf)
    _seed_queue()
    resp = client.post(
        "/sidebar/nudge/open",
        data={"t": TOKEN, "u": "u_due"},
        follow_redirects=True)
    assert "未勾选任何待催客户" in resp.text
    assert 'data-open="1"' not in resp.text
    assert kf.menus == [] and kf.sent == []


def test_batch_page_of_other_advisor_is_refused(monkeypatch):
    kf = _Kf()
    client = _boot(monkeypatch, kf)
    _seed_queue()
    denied = client.post(
        "/sidebar/nudge/batch?advisor=jin",
        data={"t": TOKEN, "u": "u_jin", "target": ["u_due", "u_jin"]},
        follow_redirects=False)
    assert denied.status_code == 403
    assert kf.menus == []
    anon = TestClient(client.app)
    blocked = anon.post(
        "/sidebar/nudge/batch",
        data={"t": TOKEN, "u": "u_due", "target": ["u_due"]},
        follow_redirects=False)
    assert blocked.status_code == 403
    assert kf.menus == []


def test_forged_batch_sent_is_not_shown_as_sent(monkeypatch):
    kf = _Kf()
    client = _boot(monkeypatch, kf)
    _seed_queue()
    page = client.get(f"/sidebar?t={TOKEN}&u=u_due&batch=send&sent_u=u_due")
    assert page.status_code == 200
    assert "没有发出记录，请再确认一次" in page.text
    assert "已发出。客户会看到下面这段。" not in page.text
    assert "已发出 1 位" not in page.text
    retry = _form_slice(page.text, "batch-retry-form")
    assert _values(retry, "target") == ["u_due"]
    assert _values(retry, "keep_sent") == []
    assert kf.menus == []


def test_missed_followup_preview_does_not_send(monkeypatch):
    kf = _Kf()
    client = _boot(monkeypatch, kf)
    _seed_queue()
    page = client.get(f"/sidebar?t={TOKEN}&u=u_no&advisor=jin")
    assert page.status_code == 200
    row = page.text.split('id="qrow-u_no"', 1)[1].split("</article>", 1)[0]
    assert "未吃客户" in row
    assert 'data-state="missed"' in row
    assert row.find("将发出的跟进") < row.find("打开发送窗")
    assert "看到你今天「鱼油」记的是未吃" in row
    assert "不会自动发给客户" in row
    assert "打开这个窗口还没有发给客户" in row
    assert 'data-open="1"' not in row
    form = row.split('action="/sidebar/followup/send"', 1)[1].split("</form>", 1)[0]
    assert "advisor" not in form
    assert "确认发出" in form
    assert "target" in form
    assert kf.sent == [] and kf.menus == []
    forged = client.get(f"/sidebar?t={TOKEN}&u=u_no&fu_u=u_no&fu_ok=1")
    assert "没有发出记录，请再确认一次" in forged.text
    assert "已发出。客户会看到下面这段。" not in forged.text
    assert kf.sent == []


def test_missed_followup_confirm_leaves_workbench_trail(monkeypatch):
    from workbench.routes import create_workbench_router

    kf = _Kf()
    client = _boot(monkeypatch, kf)
    _seed_queue()
    sent = "今天鱼油先别补，明天再说"
    resp = client.post(
        "/sidebar/followup/send?advisor=jin",
        data={"t": TOKEN, "u": "u_no", "target": "u_no", "draft": sent},
        follow_redirects=False)
    assert resp.status_code == 303
    loc = resp.headers["location"]
    assert "advisor=" not in loc
    assert "fu_ok=1" in loc
    assert "#followup-window" in loc
    page = client.get(loc.split("#", 1)[0])
    assert page.status_code == 200
    row = page.text.split('id="qrow-u_no"', 1)[1].split("</article>", 1)[0]
    assert 'data-open="1"' in row
    assert "已发出。客户会看到下面这段。" in row
    assert sent in row
    assert "followup-trail" in row
    assert re.search(r"已跟进 · 回访 · \d{2}-\d{2} \d{2}:\d{2}", row)
    assert sent in row.split("followup-trail", 1)[1]
    assert "还没有发给客户" not in row
    assert kf.sent == [sent]
    assert kf.menus == []
    s = db.get_session()
    try:
        out = s.scalar(select(MessageLog).where(
            MessageLog.external_userid == "u_no",
            MessageLog.direction == "out",
            MessageLog.gate_action == "followup_send"))
        pending = s.get(PendingState, (PENDING_NAMESPACE, "kf1", "u_no"))
    finally:
        s.close()
    assert out is not None and out.content == sent
    assert pending is None

    wb_app = FastAPI()
    wb_app.include_router(create_workbench_router("wb-fu-token", kf=kf))
    wb = TestClient(wb_app)
    wb.cookies.set("wb_advisor_sess", issue_session_value("DaXiong"))
    board = wb.get("/workbench/dashboard?t=wb-fu-token&advisor=jin")
    assert board.status_code == 200
    assert "未吃客户" in board.text
    assert "金客户" not in board.text
    card = board.text.split('id="q-missed-u_no"', 1)[1].split('id="group-', 1)[0]
    assert "已跟进 · 回访 ·" in card
    assert re.search(r"\d{2}-\d{2} \d{2}:\d{2}", card)
    assert sent in card
    prof = wb.get("/workbench/client?t=wb-fu-token&u=u_no&advisor=jin")
    assert prof.status_code == 200
    assert "已跟进 · 回访 ·" in prof.text
    assert sent in prof.text


def test_other_advisor_cannot_confirm_missed_followup(monkeypatch):
    kf = _Kf()
    client = _boot(monkeypatch, kf)
    _seed_queue()
    denied = client.post(
        "/sidebar/followup/send?advisor=jin",
        data={"t": TOKEN, "u": "u_no", "target": "u_jin",
              "draft": "不该发给金的客户"},
        follow_redirects=False)
    assert denied.status_code == 403
    assert kf.sent == []
    anon = TestClient(client.app)
    blocked = anon.post(
        "/sidebar/followup/send?advisor=DaXiong",
        data={"t": TOKEN, "u": "u_no", "target": "u_no", "draft": "没登录"},
        follow_redirects=False)
    assert blocked.status_code == 403
    assert kf.sent == []


def test_missed_followup_failure_does_not_leave_sent_trail(monkeypatch):
    client = _boot(monkeypatch, kf=None)
    _seed_queue()
    resp = client.post(
        "/sidebar/followup/send",
        data={"t": TOKEN, "u": "u_no", "target": "u_no",
              "draft": "客服没接上"},
        follow_redirects=True)
    assert "未发出" in resp.text
    assert "客服未接入，未发出" in resp.text
    assert "已发出。客户会看到下面这段。" not in resp.text
    assert 'data-open="1"' in resp.text
    row = resp.text.split('id="qrow-u_no"', 1)[1].split("</article>", 1)[0]
    assert 'data-state="missed"' in row
    assert "客服未接入，未发出" in row
    assert "followup-trail" not in row
    s = db.get_session()
    try:
        out = s.scalar(select(MessageLog).where(
            MessageLog.external_userid == "u_no",
            MessageLog.direction == "out"))
    finally:
        s.close()
    assert out is None
