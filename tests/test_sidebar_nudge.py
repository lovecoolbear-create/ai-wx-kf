"""侧边栏催办可观测：预览在发送窗之前，结果留在同一扇窗里。

不自动发给客户。身份只认企微 OAuth 会话，?advisor= 不能把别人的队列带出来。
"""
from __future__ import annotations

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

    def send_text(self, external_userid, open_kfid, content):
        self.sent.append(content)
        return {}

    def send_msgmenu(self, touser, open_kfid, *, head_content, clicks,
                     tail_content=""):
        self.menus.append({
            "touser": touser, "head": head_content, "tail": tail_content,
        })
        return {}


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
