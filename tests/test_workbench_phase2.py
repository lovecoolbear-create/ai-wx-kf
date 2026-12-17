"""工作台改版阶段二：今日任务与告警队列。"""
from __future__ import annotations

import tempfile
from datetime import datetime, timedelta, timezone

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import select

from ai_platform.shadow.daily_tasks import beijing_today
from persistence import db
from persistence.models import AdviceDraft, AlertLog, HealthRecord, MessageLog
from persistence.repositories import AdvisorTaskRepository, ClientRepository
from shared.utils.workbench_foundation import phase2_counts, workbench_counts
from workbench.routes import create_workbench_router

TOKEN = "phase2-token"


@pytest.fixture()
def env(monkeypatch):
    workdir = tempfile.mkdtemp(prefix="ai_kf_p2_", dir="/tmp")
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{workdir}/t.db")
    monkeypatch.delenv("ADVISOR_USERIDS", raising=False)
    monkeypatch.delenv("ADVISOR_AUTH", raising=False)
    db.reset_for_tests()
    db.init_db()
    app = FastAPI()
    app.include_router(create_workbench_router(TOKEN))
    yield TestClient(app)
    db.reset_for_tests()


def _seed_pair():
    session = db.get_session()
    real = ClientRepository(session).get_or_create("wmPhase2Real0001", "kf1")
    real.nickname = "周女士"
    marked = ClientRepository(session).get_or_create("wmPhase2Test0001", "kf1")
    marked.nickname = "演示号"
    marked.account_kind = "test"
    now = datetime.now(timezone.utc)
    session.add(MessageLog(
        open_kfid="kf1", external_userid=real.external_userid, direction="in",
        content="在", created_at=now - timedelta(hours=1)))
    session.add(HealthRecord(
        client_id=real.id, raw_text="空腹 8.9", confidence=0.9,
        metrics=[{"type": "blood_glucose", "value": 8.9, "unit": "mmol/L"}],
        created_at=now - timedelta(days=1)))
    session.add(AlertLog(
        external_userid=real.external_userid, open_kfid="kf1",
        flag="CRITICAL_HYPOGLYCEMIA", detail="血糖 3.1",
        raw_text="我测到 3.1", status="open",
        created_at=now - timedelta(minutes=20)))
    session.add(AlertLog(
        external_userid=marked.external_userid, open_kfid="kf1",
        flag="CRITICAL_HYPOGLYCEMIA", detail="测试号告警", status="open"))
    session.commit()
    session.close()


def _open_alert_id() -> int:
    session = db.get_session()
    try:
        row = session.scalar(select(AlertLog).where(
            AlertLog.external_userid == "wmPhase2Real0001",
            AlertLog.status == "open"))
        return row.id
    finally:
        session.close()


def _task_id(kind: str, uid: str = "wmPhase2Real0001") -> int:
    session = db.get_session()
    try:
        tasks = AdvisorTaskRepository(session).list_open(beijing_today())
        task = next(item for item in tasks if item.kind == kind
                    and item.external_userid == uid)
        return task.id
    finally:
        session.close()


def test_page_numbers_come_from_phase2_counts_and_skip_marked(env):
    _seed_pair()
    dash = env.get(f"/workbench/dashboard?t={TOKEN}")
    alerts = env.get(f"/workbench/alerts?t={TOKEN}")
    api = env.get(f"/workbench/api/foundation/counts?t={TOKEN}&exclude_marked=1")
    plain = env.get(f"/workbench/api/foundation/counts?t={TOKEN}")
    assert dash.status_code == 200
    assert alerts.status_code == 200
    body = api.json()
    assert body["alerts_pending"] == 1
    assert body["alerts_red"] == 1
    assert body["excluded_clients"] == 1
    assert plain.json()["alerts_pending"] == 2
    assert 'data-alerts-pending="1"' in dash.text
    assert 'data-alerts-red="1"' in dash.text
    assert 'data-alerts-pending="1"' in alerts.text
    assert "测试号告警" not in dash.text
    assert "测试号告警" not in alerts.text
    assert "待处理 1 条" in alerts.text
    assert "数据动态" in dash.text
    assert "晨报" in dash.text
    session = db.get_session()
    try:
        assert workbench_counts(session, "")["alerts_pending"] == 2
        assert phase2_counts(session, "")["alerts_pending"] == 1
    finally:
        session.close()


def test_same_event_gone_after_alert_close(env):
    _seed_pair()
    env.get(f"/workbench/dashboard?t={TOKEN}")
    alert_id = _open_alert_id()
    closed = env.post(
        f"/workbench/alerts/{alert_id}/status?t={TOKEN}&status=acked",
        data={"outcome": "已联系待观察"}, follow_redirects=False)
    assert closed.status_code == 303
    dash = env.get(f"/workbench/dashboard?t={TOKEN}")
    alerts = env.get(f"/workbench/alerts?t={TOKEN}")
    api = env.get(f"/workbench/api/foundation/counts?t={TOKEN}&exclude_marked=1")
    assert "我测到 3.1" not in alerts.text
    assert "低血糖危急" not in dash.text
    assert api.json()["alerts_pending"] == 0
    assert api.json()["alerts_red"] == 0
    session = db.get_session()
    try:
        assert session.get(AlertLog, alert_id).status == "acked"
        tasks = AdvisorTaskRepository(session).list_open(beijing_today())
        assert all(task.ref_id != alert_id for task in tasks)
        traces = list(session.scalars(select(AdviceDraft).where(
            AdviceDraft.kind == "alert_disposition")))
        assert traces and "已联系待观察" in traces[0].draft_text
        assert traces[0].status == "used"
    finally:
        session.close()


def test_same_event_gone_after_dashboard_close(env):
    _seed_pair()
    env.get(f"/workbench/dashboard?t={TOKEN}")
    tid = _task_id("critical")
    alert_id = _open_alert_id()
    closed = env.post(
        f"/workbench/dashboard/task-confirm?t={TOKEN}",
        data={"rid": str(tid), "outcome": "建议就医"},
        follow_redirects=False)
    assert closed.status_code == 303
    assert "err=" not in closed.headers["location"]
    dash = env.get(f"/workbench/dashboard?t={TOKEN}")
    alerts = env.get(f"/workbench/alerts?t={TOKEN}")
    assert "低血糖危急" not in dash.text
    assert f'data-alert-row="{alert_id}"' not in alerts.text
    session = db.get_session()
    try:
        assert session.get(AlertLog, alert_id).status == "acked"
    finally:
        session.close()


def test_disposition_required_and_red_cannot_defer(env):
    _seed_pair()
    env.get(f"/workbench/dashboard?t={TOKEN}")
    alert_id = _open_alert_id()
    tid = _task_id("critical")
    missing = env.post(
        f"/workbench/alerts/{alert_id}/status?t={TOKEN}&status=acked",
        data={"outcome": ""}, follow_redirects=False)
    assert missing.status_code == 303
    assert "err=" in missing.headers["location"]
    session = db.get_session()
    try:
        assert session.get(AlertLog, alert_id).status == "open"
    finally:
        session.close()
    deferred = env.post(
        f"/workbench/dashboard/task-later?t={TOKEN}",
        data={"rid": str(tid), "defer_hours": "24", "defer_reason": "明天再说"},
        follow_redirects=False)
    assert "err=" in deferred.headers["location"]
    skipped = env.post(
        f"/workbench/dashboard/task-skip?t={TOKEN}",
        data={"rid": str(tid)}, follow_redirects=False)
    assert "err=" in skipped.headers["location"]
    session = db.get_session()
    try:
        task = AdvisorTaskRepository(session).get(tid)
        assert task.status in ("pending", "later")
        assert session.get(AlertLog, alert_id).status == "open"
        assert not (task.defer_reason or "")
    finally:
        session.close()


def test_defer_needs_duration_and_reason_and_leaves_a_trace(env):
    session = db.get_session()
    client = ClientRepository(session).get_or_create("wmPhase2Ops00001", "kf1")
    client.nickname = "陈先生"
    session.add(MessageLog(
        open_kfid="kf1", external_userid=client.external_userid, direction="in",
        content="在", created_at=datetime.now(timezone.utc)))
    session.add(AlertLog(
        external_userid=client.external_userid, open_kfid="kf1",
        flag="MISSING_CHECKIN", detail="今天还没记", status="open"))
    session.commit()
    session.close()
    env.get(f"/workbench/dashboard?t={TOKEN}")
    tid = _task_id("vital_gap", "wmPhase2Ops00001")
    bare = env.post(
        f"/workbench/dashboard/task-later?t={TOKEN}",
        data={"rid": str(tid)}, follow_redirects=False)
    assert "err=" in bare.headers["location"]
    session = db.get_session()
    try:
        assert AdvisorTaskRepository(session).get(tid).status == "pending"
    finally:
        session.close()
    ok = env.post(
        f"/workbench/dashboard/task-later?t={TOKEN}",
        data={"rid": str(tid), "defer_hours": "2", "defer_reason": "客户正在开会"},
        follow_redirects=False)
    assert ok.status_code == 303
    assert "err=" not in ok.headers["location"]
    session = db.get_session()
    try:
        task = AdvisorTaskRepository(session).get(tid)
        assert task.status == "later"
        assert task.defer_hours == 2
        assert task.defer_reason == "客户正在开会"
        assert task.defer_until is not None
        traces = list(session.scalars(select(AdviceDraft).where(
            AdviceDraft.kind == "task_defer")))
        assert traces and "客户正在开会" in traces[0].draft_text
    finally:
        session.close()
    page = env.get(f"/workbench/dashboard?t={TOKEN}")
    assert "客户正在开会" in page.text


def test_defer_extends_from_the_existing_deadline_not_from_now(env):
    from shared.utils.workbench_phase2 import _base_deadline
    session = db.get_session()
    client = ClientRepository(session).get_or_create("wmPhase2Defer0001", "kf1")
    client.nickname = "吴女士"
    session.add(MessageLog(
        open_kfid="kf1", external_userid=client.external_userid, direction="in",
        content="在", created_at=datetime.now(timezone.utc)))
    session.add(AlertLog(
        external_userid=client.external_userid, open_kfid="kf1",
        flag="MISSING_CHECKIN", detail="未记", status="open"))
    session.commit()
    session.close()
    env.get(f"/workbench/dashboard?t={TOKEN}")
    tid = _task_id("vital_gap", "wmPhase2Defer0001")
    session = db.get_session()
    try:
        task = AdvisorTaskRepository(session).get(tid)
        base = _base_deadline(session, task, datetime.now(timezone.utc))
    finally:
        session.close()
    assert base is not None
    expected = base + timedelta(hours=2)
    env.post(
        f"/workbench/dashboard/task-later?t={TOKEN}",
        data={"rid": str(tid), "defer_hours": "2", "defer_reason": "会后联系"},
        follow_redirects=False)
    session = db.get_session()
    try:
        task = AdvisorTaskRepository(session).get(tid)
        end = task.defer_until
        if end.tzinfo is None:
            end = end.replace(tzinfo=timezone.utc)
        else:
            end = end.astimezone(timezone.utc)
        assert abs((end - expected).total_seconds()) < 2
    finally:
        session.close()


def test_dynamics_groups_are_mutually_exclusive():
    from shared.utils.workbench_phase2 import classify_dynamics
    from types import SimpleNamespace
    client = SimpleNamespace(shadow_data={})

    def fact(missed, glucose=None, rate=0.0):
        metrics = []
        if glucose is not None:
            metrics.append({
                "code": "blood_glucose", "delta_vs_last_week": glucose,
                "latest_value": 6,
                "latest_at": "2026-12-16T02:00:00+00:00",
            })
        return {
            "consecutive_missed_days": missed,
            "metrics": metrics,
            "adherence_7d": {
                "overall_rate": rate,
                "start_date": "2026-12-11",
                "end_date": "2026-12-17",
            },
        }

    assert classify_dynamics(client, fact(3, glucose=-1, rate=0.2)) == "dropoff"
    assert classify_dynamics(client, fact(9, rate=0.2)) == "dropoff"
    assert classify_dynamics(client, fact(1, glucose=0.1, rate=0.2)) == "stalled"
    assert classify_dynamics(client, fact(1, glucose=-0.4, rate=0.2)) == "improving"
    assert classify_dynamics(client, fact(1, glucose=0.4, rate=0.2)) is None
    never = fact(None, rate=0)
    never["metrics"] = []
    assert classify_dynamics(client, never) is None
    gap_only = fact(1, rate=0)
    gap_only["metrics"] = []
    assert classify_dynamics(client, gap_only) is None
    metric_only = fact(1, rate=0)
    metric_only["metrics"] = [{
        "code": "blood_pressure_sys",
        "delta_vs_last_week": None,
        "latest_at": "2026-12-16T02:00:00+00:00",
    }]
    assert classify_dynamics(client, metric_only) == "stalled"


def test_page_has_no_internal_ruling_words_or_score_ruler(env):
    _seed_pair()
    dash = env.get(f"/workbench/dashboard?t={TOKEN}")
    alerts = env.get(f"/workbench/alerts?t={TOKEN}")
    assert "口径待裁定" not in dash.text
    assert "口径待裁定" not in alerts.text
    assert "标尺" not in alerts.text
    assert ">100<" not in alerts.text


def test_transfer_trace_does_not_claim_it_already_happened(env):
    _seed_pair()
    env.get(f"/workbench/dashboard?t={TOKEN}")
    alert_id = _open_alert_id()
    first = env.post(
        f"/workbench/alerts/{alert_id}/transfer?t={TOKEN}",
        follow_redirects=False)
    assert first.status_code == 303
    assert "已转交" not in first.headers["location"]
    page = env.get(f"/workbench/alerts?t={TOKEN}&sel={alert_id}")
    assert "已建议转交" in page.text
    assert "已转交。" not in page.text
    assert ">已转交<" not in page.text
    session = db.get_session()
    try:
        row = session.scalar(select(AdviceDraft).where(
            AdviceDraft.kind == "transfer_note"))
        assert row is not None
        assert row.draft_text.startswith("建议转医生或上级（已留痕）")
        assert "已转交" not in row.draft_text
        assert session.get(AlertLog, alert_id).status == "open"
    finally:
        session.close()


def test_stale_flag_uses_last_record_at(env):
    from shared.utils.workbench_phase2 import client_record_is_stale
    now = datetime(2026, 12, 17, 12, 0, tzinfo=timezone.utc)
    almost = (now - timedelta(days=3) + timedelta(seconds=30)).isoformat()
    exact = (now - timedelta(days=3)).isoformat()
    assert client_record_is_stale({
        "last_record_at": almost,
        "consecutive_missed_days": 3,
    }, now=now) is False
    assert client_record_is_stale({
        "last_record_at": exact,
        "consecutive_missed_days": 0,
    }, now=now) is True
    assert client_record_is_stale({
        "last_record_at": None,
        "consecutive_missed_days": 10,
    }, now=now) is False


def test_transfer_mark_follows_one_alert(env):
    import re
    session = db.get_session()
    client = ClientRepository(session).get_or_create("wmPhase2Two00001", "kf1")
    client.nickname = "赵女士"
    first = AlertLog(
        external_userid=client.external_userid, open_kfid="kf1",
        flag="CRITICAL_HYPOGLYCEMIA", detail="第一条", status="open")
    second = AlertLog(
        external_userid=client.external_userid, open_kfid="kf1",
        flag="REDLINE_EMERGENCY", detail="第二条", status="open")
    session.add(first)
    session.add(second)
    session.commit()
    first_id, second_id = first.id, second.id
    session.close()
    marked = env.post(
        f"/workbench/alerts/{first_id}/transfer?t={TOKEN}",
        follow_redirects=False)
    assert marked.status_code == 303
    assert "err=" not in marked.headers["location"]
    page = env.get(f"/workbench/alerts?t={TOKEN}")
    rows = re.split(r'(?=<a class="row alert-row)', page.text)
    by_id = {}
    for row in rows:
        match = re.search(r'data-alert-row="(\d+)"', row)
        if match:
            by_id[int(match.group(1))] = row.split("</a>", 1)[0]
    assert "已建议转交" in by_id[first_id]
    assert "已建议转交" not in by_id[second_id]
    other = env.post(
        f"/workbench/alerts/{second_id}/transfer?t={TOKEN}",
        follow_redirects=False)
    assert other.status_code == 303
    assert "err=" not in other.headers["location"]
    session = db.get_session()
    try:
        notes = list(session.scalars(select(AdviceDraft).where(
            AdviceDraft.kind == "transfer_note")))
        assert len(notes) == 2
        assert {row.user_text for row in notes} == {
            f"建议转医生或上级（已留痕）|{first_id}",
            f"建议转医生或上级（已留痕）|{second_id}",
        }
        assert all("已转交" not in row.draft_text for row in notes)
        assert session.get(AlertLog, first_id).status == "open"
        assert session.get(AlertLog, second_id).status == "open"
    finally:
        session.close()


def test_outreach_eligible_follows_48h():
    from workbench.routes import _outreach_eligible
    inside, _ = _outreach_eligible(datetime.utcnow() - timedelta(hours=1))
    outside, reason = _outreach_eligible(datetime.utcnow() - timedelta(hours=49))
    missing, _ = _outreach_eligible(None)
    assert inside is True
    assert outside is False
    assert "48" in reason
    assert missing is False
