"""工作台改版阶段一：计数单一信源、草稿去重、客户聚合字段。"""
from __future__ import annotations

import re
import tempfile
from datetime import datetime, timedelta, timezone
from urllib.parse import unquote

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import select

from persistence import db
from persistence.models import (
    AdviceDraft, AlertLog, ArchiveMessage, HealthRecord, MessageLog,
    MonthlyReportDraft, WeeklyReportDraft,
)
from persistence.repositories import (
    AdviceDraftRepository, ClientRepository, MonthlyReportRepository,
    WeeklyReportRepository,
)
from shared.utils.workbench_foundation import (
    classify_account_kind, overdue_days, supersede_plan,
)
from workbench.routes import create_workbench_router

TOKEN = "foundation-token"


@pytest.fixture()
def env(monkeypatch):
    workdir = tempfile.mkdtemp(prefix="ai_kf_found_", dir="/tmp")
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{workdir}/t.db")
    monkeypatch.delenv("ADVISOR_USERIDS", raising=False)
    monkeypatch.delenv("ADVISOR_AUTH", raising=False)
    db.reset_for_tests()
    db.init_db()
    app = FastAPI()
    app.include_router(create_workbench_router(TOKEN))
    yield TestClient(app)
    db.reset_for_tests()


def _badge(html: str) -> int:
    match = re.search(
        r'/workbench/alerts\?[^"]*">告警(?:<span class="badge">(\d+)</span>)?',
        html,
    )
    if match is None or not match.group(1):
        return 0
    return int(match.group(1))


def _pending_title(html: str) -> int:
    match = re.search(r"待处理 (\d+) 条", html)
    assert match, html[:500]
    return int(match.group(1))


def test_alert_counts_match_across_dashboard_title_and_list(env):
    session = db.get_session()
    client = ClientRepository(session).get_or_create("wmFoundUser0001", "kf1")
    session.add(AlertLog(
        external_userid=client.external_userid, open_kfid="kf1",
        flag="CRITICAL_HYPOGLYCEMIA", detail="3.1", status="open"))
    session.add(AlertLog(
        external_userid=client.external_userid, open_kfid="kf1",
        flag="PLAN_MISS", detail="未吃", status="open"))
    session.add(AlertLog(
        external_userid=client.external_userid, open_kfid="kf1",
        flag="REDLINE_EMERGENCY", detail="急救", status="acked"))
    session.add(AlertLog(
        external_userid=client.external_userid, open_kfid="kf1",
        flag="PLAN_MISS", detail="历史状态", status="hold"))
    session.commit()
    session.close()

    alerts = env.get(f"/workbench/alerts?t={TOKEN}")
    dashboard = env.get(f"/workbench/dashboard?t={TOKEN}")
    clients = env.get(f"/workbench/clients?t={TOKEN}")
    assert alerts.status_code == 200
    assert dashboard.status_code == 200
    title = _pending_title(alerts.text)
    assert title == 2
    assert alerts.text.count('data-alert-row="') == title
    assert _badge(alerts.text) == title
    assert _badge(dashboard.text) == title
    assert _badge(clients.text) == title
    assert "待处理告警" not in dashboard.text
    assert "窗口内可联系" not in dashboard.text
    everyone = env.get(f"/workbench/alerts?t={TOKEN}&status=all")
    assert "未归类状态" in everyone.text
    assert "急救求助" in everyone.text
    assert "REDLINE_EMERGENCY" not in everyone.text
    assert ">hold<" not in everyone.text


def test_alert_counts_follow_advisor_scope(monkeypatch):
    workdir = tempfile.mkdtemp(prefix="ai_kf_found_scope_", dir="/tmp")
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{workdir}/t.db")
    monkeypatch.setenv("ADVISOR_USERIDS", "DaXiong|jin")
    monkeypatch.setenv("ADVISOR_AUTH", "legacy")
    db.reset_for_tests()
    db.init_db()
    session = db.get_session()
    mine = ClientRepository(session).get_or_create("u_dx_found", "kf1")
    other = ClientRepository(session).get_or_create("u_jin_found", "kf1")
    ClientRepository(session).bind_advisor(mine.external_userid, "kf1", "DaXiong")
    ClientRepository(session).bind_advisor(other.external_userid, "kf1", "jin")
    session.add(AlertLog(
        external_userid=mine.external_userid, open_kfid="kf1",
        flag="PLAN_MISS", detail="我的", status="open"))
    session.add(AlertLog(
        external_userid=other.external_userid, open_kfid="kf1",
        flag="PLAN_MISS", detail="别人的", status="open"))
    session.commit()
    session.close()
    app = FastAPI()
    app.include_router(create_workbench_router(TOKEN))
    client = TestClient(app)
    query = f"t={TOKEN}&advisor=DaXiong"
    alerts = client.get(f"/workbench/alerts?{query}")
    dashboard = client.get(f"/workbench/dashboard?{query}")
    assert _pending_title(alerts.text) == 1
    assert alerts.text.count('data-alert-row="') == 1
    assert _badge(alerts.text) == 1
    assert _badge(dashboard.text) == 1
    db.reset_for_tests()


def test_report_and_advice_titles_match_lists(env):
    session = db.get_session()
    client = ClientRepository(session).get_or_create("wmFoundRep00001", "kf1")
    now = datetime.now(timezone.utc)
    session.add(WeeklyReportDraft(
        client_id=client.id, period="2026-12-07", status="draft",
        summary="甲", created_at=now))
    session.add(WeeklyReportDraft(
        client_id=client.id, period="2026-11-30", status="draft",
        summary="乙", created_at=now))
    session.add(WeeklyReportDraft(
        client_id=client.id, period="2026-11-23", status="approved",
        summary="已确认的", created_at=now))
    session.add(MonthlyReportDraft(
        client_id=client.id, period="2026-11", status="draft", content={}))
    session.add(MonthlyReportDraft(
        client_id=client.id, period="2026-10", status="approved", content={}))
    session.add(AdviceDraft(
        client_id=client.id, external_userid=client.external_userid,
        kind="followup", user_text="[策略] manual", draft_text="话术",
        status="pending"))
    session.add(AdviceDraft(
        client_id=client.id, external_userid=client.external_userid,
        kind="qa", user_text="旧问题", draft_text="已用", status="used"))
    session.commit()
    session.close()

    weekly = env.get(f"/workbench/weekly?t={TOKEN}")
    monthly = env.get(f"/workbench/reports?t={TOKEN}")
    advice = env.get(f"/workbench/advice?t={TOKEN}")
    assert weekly.status_code == 200
    w_pending = int(re.search(
        r'data-metric="weekly-pending">(\d+)', weekly.text).group(1))
    w_queue = int(re.search(
        r'data-metric="weekly-queue" data-count="(\d+)"', weekly.text).group(1))
    assert w_pending == w_queue == weekly.text.count(">预览<")
    assert "已确认" not in weekly.text
    m_pending = int(re.search(
        r'data-metric="monthly-pending">(\d+)', monthly.text).group(1))
    m_queue = int(re.search(
        r'data-metric="monthly-queue" data-count="(\d+)"', monthly.text).group(1))
    assert m_pending == m_queue == 1
    report_badge = re.search(
        r'月报<span class="badge">(\d+)</span>', weekly.text)
    assert report_badge and int(report_badge.group(1)) == w_pending + m_pending
    assert "已确认" not in monthly.text.split("草稿队列")[-1]
    a_count = int(re.search(
        r'data-metric="advice-pending" data-count="(\d+)"', advice.text).group(1))
    assert a_count == advice.text.count(">查看<") == 1


def test_same_period_report_generation_is_blocked(env):
    session = db.get_session()
    client = ClientRepository(session).get_or_create("wmFoundGen00001", "kf1")
    cid = client.id
    session.add(HealthRecord(
        client_id=cid, raw_text="体重 70", confidence=1,
        metrics=[{"type": "weight", "value": 70, "unit": "kg"}],
        diet=[], exercise=[], symptoms=[],
        created_at=datetime(2026, 12, 8, 2, 0, 0)))
    session.commit()
    session.close()

    period = "2026-12-07"
    first = env.post(
        f"/workbench/weekly/generate?t={TOKEN}",
        data={"client_id": str(cid), "period": period},
        follow_redirects=False)
    second = env.post(
        f"/workbench/weekly/generate?t={TOKEN}",
        data={"client_id": str(cid), "period": period},
        follow_redirects=False)
    assert first.status_code == 303
    assert "err=" not in first.headers["location"]
    assert second.status_code == 303
    assert "未再生成" in unquote(second.headers["location"])
    session = db.get_session()
    rows = WeeklyReportRepository(session).list_all()
    session.close()
    assert len(rows) == 1
    assert rows[0].status == "draft"

    month = "2026-12"
    m1 = env.post(
        f"/workbench/reports/generate?t={TOKEN}",
        data={"client_id": str(cid), "period": month},
        follow_redirects=False)
    m2 = env.post(
        f"/workbench/reports/generate?t={TOKEN}",
        data={"client_id": str(cid), "period": month},
        follow_redirects=False)
    assert m1.status_code == 303 and "err=" not in m1.headers["location"]
    assert "未再生成" in unquote(m2.headers["location"])
    session = db.get_session()
    months = MonthlyReportRepository(session).list_all()
    session.close()
    assert len([row for row in months if row.period == month]) == 1


def test_same_question_advice_is_not_duplicated(env):
    from ai_platform.shadow.advice_strategy_run import create_followup_draft

    session = db.get_session()
    client = ClientRepository(session).get_or_create("wmFoundAdv00001", "kf1")
    first = create_followup_draft(session, client, trigger="manual", force=True)
    second = create_followup_draft(session, client, trigger="manual", force=True)
    other = create_followup_draft(
        session, client, trigger="new_data", force=True)
    assert first["ok"] is True
    assert second["skipped"] is True
    assert second["reason"] == "duplicate_question"
    assert other["ok"] is True
    AdviceDraftRepository(session).save(
        client_id=client.id, external_userid=client.external_userid,
        open_kfid="kf1", kind="qa", user_text="你好？",
        draft_text="第一份", dedupe=True)
    AdviceDraftRepository(session).save(
        client_id=client.id, external_userid=client.external_userid,
        open_kfid="kf1", kind="qa", user_text="你好",
        draft_text="不该再写一份", dedupe=True)
    rows = AdviceDraftRepository(session).list_for_client(client.external_userid)
    session.close()
    qa = [row for row in rows if row.kind == "qa"]
    assert len(qa) == 1
    assert qa[0].draft_text == "第一份"


def test_supersede_script_marks_without_deleting(env, monkeypatch):
    session = db.get_session()
    client = ClientRepository(session).get_or_create("wmFoundDup00001", "kf1")
    older = WeeklyReportDraft(
        client_id=client.id, period="2026-12-07", status="draft",
        summary="旧稿", created_at=datetime(2026, 12, 8, 1, 0, 0))
    newer = WeeklyReportDraft(
        client_id=client.id, period="2026-12-07", status="draft",
        summary="新稿", created_at=datetime(2026, 12, 9, 1, 0, 0))
    session.add(older)
    session.add(newer)
    session.add(AdviceDraft(
        client_id=client.id, external_userid=client.external_userid,
        kind="qa", user_text="同一问题", draft_text="旧话术", status="pending",
        created_at=datetime(2026, 12, 1, 1, 0, 0)))
    session.add(AdviceDraft(
        client_id=client.id, external_userid=client.external_userid,
        kind="qa", user_text="同一问题！", draft_text="新话术", status="pending",
        created_at=datetime(2026, 12, 2, 1, 0, 0)))
    session.commit()
    session.close()

    session = db.get_session()
    planned = supersede_plan(session)
    session.close()
    assert len(planned) == 2
    assert db.init_db is not None
    session = db.get_session()
    assert all(row.status == "draft" for row in WeeklyReportRepository(session).list_all())
    session.close()

    from scripts.mark_superseded_drafts import main
    assert main([]) == 0
    session = db.get_session()
    assert all(row.status == "draft" for row in WeeklyReportRepository(session).list_all())
    session.close()

    assert main(["--apply"]) == 0
    session = db.get_session()
    weekly = WeeklyReportRepository(session).list_all()
    kept = [row for row in weekly if row.status == "draft"]
    marked = [row for row in weekly if row.status == "superseded"]
    assert len(weekly) == 2
    assert len(kept) == 1 and kept[0].summary == "新稿"
    assert len(marked) == 1 and marked[0].summary == "旧稿"
    assert marked[0].superseded_by_id == kept[0].id
    advice = AdviceDraftRepository(session).list_for_client(client.external_userid)
    assert len(advice) == 2
    assert sum(row.status == "superseded" for row in advice) == 1
    session.close()
    assert main(["--apply"]) == 0
    session = db.get_session()
    assert sum(
        row.status == "superseded"
        for row in WeeklyReportRepository(session).list_all()
    ) == 1
    session.close()


def test_client_facts_api_includes_window_source(env):
    session = db.get_session()
    kf_user = ClientRepository(session).get_or_create("wmFoundKf000001", "kf1")
    contact = ClientRepository(session).get_or_create("wmFoundArc00001", "")
    unknown = ClientRepository(session).get_or_create("wmFoundNone0001", "kf1")
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    session.add(MessageLog(
        open_kfid="kf1", external_userid=kf_user.external_userid,
        direction="in", content="在", created_at=now - timedelta(hours=1)))
    session.add(MessageLog(
        open_kfid="kf1", external_userid=kf_user.external_userid,
        direction="out", content="回", created_at=now - timedelta(minutes=30)))
    session.add(ArchiveMessage(
        msg_id="arc-1", external_userid=contact.external_userid,
        content="存档里的话", created_at=now - timedelta(hours=2)))
    session.add(HealthRecord(
        client_id=kf_user.id, raw_text="昨天体重",
        metrics=[{"type": "weight", "value": 70, "unit": "kg"}],
        diet=[], exercise=[], symptoms=[],
        created_at=now - timedelta(days=8)))
    session.add(HealthRecord(
        client_id=kf_user.id, raw_text="今天饮食和体重",
        metrics=[
            {"type": "weight", "value": 69, "unit": "kg"},
            {"type": "blood_glucose", "value": 6.2, "unit": "mmol/L"},
        ],
        diet=[{"item": "燕麦"}], exercise=[{"activity": "走"}], symptoms=[],
        created_at=now))
    kf_user.is_advisor = False
    session.commit()
    kf_id = kf_user.external_userid
    arc_id = contact.external_userid
    none_id = unknown.external_userid
    session.close()

    kf = env.get(f"/workbench/api/foundation/client?t={TOKEN}&u={kf_id}")
    arc = env.get(f"/workbench/api/foundation/client?t={TOKEN}&u={arc_id}")
    none = env.get(f"/workbench/api/foundation/client?t={TOKEN}&u={none_id}")
    assert kf.status_code == 200
    body = kf.json()
    assert body["last_contact_at"]
    assert body["last_customer_message_at"]
    assert body["window"]["channel"] == "wechat_kf"
    assert body["window"]["channel_label"] == "微信客服"
    assert "48" in body["window"]["channel_source"]
    assert body["window"]["expires_at"]
    assert body["window"]["open"] is True
    assert body["window"]["rule"] == "wechat_kf_48h"
    adh = body["adherence_7d"]
    assert "按记录命中" in body["definitions"]["adherence_7d"]
    for key in ("overall_rate", "diet_rate", "weight_rate",
                "exercise_rate", "glucose_rate"):
        assert key in adh
    assert adh["diet_days"] == 1
    assert adh["weight_days"] == 1
    assert adh["exercise_days"] == 1
    assert adh["glucose_days"] == 1
    weight = next(item for item in body["metrics"] if item["code"] == "weight")
    assert weight["label"] == "体重"
    assert weight["latest_value"] == 69
    assert weight["previous_week_value"] == 70
    assert weight["delta_vs_last_week"] == -1
    glucose = next(item for item in body["metrics"] if item["code"] == "blood_glucose")
    assert glucose["label"] == "血糖"
    assert glucose["delta_vs_last_week"] is None
    assert body["consecutive_missed_days"] == 0
    assert body["last_record_at"]

    arc_body = arc.json()
    assert arc_body["window"]["channel"] == "wecom_contact"
    assert arc_body["window"]["expires_at"] is None
    assert arc_body["window"]["open"] is None
    assert "不套用 48" in arc_body["window"]["channel_source"]
    assert arc_body["last_customer_message_at"]
    assert "无方向" in arc_body["last_customer_message_source"]

    none_body = none.json()
    assert none_body["window"]["channel"] == "undetermined"
    assert none_body["window"]["expires_at"] is None
    assert "通道判定不了" in none_body["window"]["channel_source"]
    assert none_body["consecutive_missed_days"] is None


def test_window_open_count_is_api_only_and_page_uses_48h(env):
    session = db.get_session()
    inside = ClientRepository(session).get_or_create("wmFoundIn000001", "kf1")
    outside = ClientRepository(session).get_or_create("wmFoundOut00001", "kf1")
    contact = ClientRepository(session).get_or_create("wmFoundCt000001", "")
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    session.add(MessageLog(
        open_kfid="kf1", external_userid=inside.external_userid,
        direction="in", content="在窗内", created_at=now - timedelta(hours=1)))
    session.add(MessageLog(
        open_kfid="kf1", external_userid=outside.external_userid,
        direction="in", content="窗外", created_at=now - timedelta(hours=49)))
    session.add(ArchiveMessage(
        msg_id="arc-window", external_userid=contact.external_userid,
        content="客户联系", created_at=now - timedelta(hours=1)))
    session.commit()
    session.close()

    dashboard = env.get(f"/workbench/dashboard?t={TOKEN}")
    outreach = env.get(f"/workbench/outreach?t={TOKEN}")
    assert "窗口内可联系" not in dashboard.text
    assert "待处理告警" not in dashboard.text
    assert outreach.text.count("可主动发") == 1
    assert "窗口外" in outreach.text
    assert "待裁定" not in outreach.text
    assert "仅可在客户最后来消息" in outreach.text
    assert "48 小时" in outreach.text

    counts = env.get(f"/workbench/api/foundation/counts?t={TOKEN}")
    assert counts.json()["window_open_clients"] == 1
    assert counts.json()["alerts_pending"] == 0


def test_outreach_send_follows_48h_not_channel(env):
    """发送校验与 main 原逻辑一致：只看最近一条入站是否在 48 小时内。"""
    session = db.get_session()
    contact = ClientRepository(session).get_or_create("wmFoundSendCt01", "kf1")
    late = ClientRepository(session).get_or_create("wmFoundSendLate1", "kf1")
    archive_only = ClientRepository(session).get_or_create("wmFoundSendArc01", "")
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    session.add(MessageLog(
        open_kfid="kf1", external_userid=contact.external_userid,
        direction="in", content="先发过", created_at=now - timedelta(hours=2)))
    session.add(ArchiveMessage(
        msg_id="arc-later", external_userid=contact.external_userid,
        content="更晚的存档", created_at=now - timedelta(minutes=10)))
    session.add(MessageLog(
        open_kfid="kf1", external_userid=late.external_userid,
        direction="in", content="太早", created_at=now - timedelta(hours=49)))
    session.add(ArchiveMessage(
        msg_id="arc-only", external_userid=archive_only.external_userid,
        content="只有存档", created_at=now - timedelta(minutes=5)))
    session.commit()
    session.close()

    facts = env.get(
        f"/workbench/api/foundation/client?t={TOKEN}&u={contact.external_userid}")
    assert facts.json()["window"]["channel"] == "wecom_contact"
    assert facts.json()["window"]["open"] is None

    page = env.get(f"/workbench/outreach?t={TOKEN}")
    assert page.text.count("可主动发") == 1
    assert "待裁定" not in page.text

    sent = env.post(
        f"/workbench/outreach/send?t={TOKEN}",
        data={"u": contact.external_userid, "open_kfid": "kf1", "msg": "随访一句"},
        follow_redirects=False)
    assert sent.status_code == 303
    sent_loc = unquote(sent.headers["location"])
    assert "不套用" not in sent_loc
    assert "待裁定" not in sent_loc
    assert "通道判定" not in sent_loc
    session = db.get_session()
    outs = list(session.scalars(
        select(MessageLog).where(
            MessageLog.external_userid == contact.external_userid,
            MessageLog.direction == "out")))
    session.close()
    assert len(outs) == 1
    assert outs[0].content == "随访一句"

    blocked = env.post(
        f"/workbench/outreach/send?t={TOKEN}",
        data={"u": late.external_userid, "open_kfid": "kf1", "msg": "不该发出"},
        follow_redirects=False)
    assert "已超过 48h 窗口" in unquote(blocked.headers["location"])
    assert "不套用" not in unquote(blocked.headers["location"])
    session = db.get_session()
    late_out = list(session.scalars(
        select(MessageLog).where(
            MessageLog.external_userid == late.external_userid,
            MessageLog.direction == "out")))
    session.close()
    assert late_out == []

    no_in = env.post(
        f"/workbench/outreach/send?t={TOKEN}",
        data={"u": archive_only.external_userid, "open_kfid": "", "msg": "也不该发"},
        follow_redirects=False)
    assert "尚无客户来消息" in unquote(no_in.headers["location"])
    assert "待裁定" not in unquote(no_in.headers["location"])


def test_labels_api_returns_chinese_with_codes(env):
    catalog = env.get(f"/workbench/api/foundation/labels?t={TOKEN}")
    assert catalog.status_code == 200
    body = catalog.json()
    assert body["alert_flag"]["REDLINE_EMERGENCY"] == "急救求助"
    assert body["alert_status"]["open"] == "待处理"
    assert body["alert_status"]["acked"] == "已处理"
    assert body["advice_kind"]["hold"] == "暂缓待顾问"
    assert body["send_mode"]["hold"] == "暂缓不直发"
    assert body["advice_status"]["pending"] == "待阅"
    session = db.get_session()
    client = ClientRepository(session).get_or_create("wmFoundLbl00001", "kf1")
    session.add(AlertLog(
        external_userid=client.external_userid, open_kfid="kf1",
        flag="REDLINE_EMERGENCY", detail="急救", status="open"))
    session.commit()
    session.close()
    alerts = env.get(f"/workbench/api/foundation/alerts?t={TOKEN}")
    item = alerts.json()["items"][0]
    assert item["flag"] == "REDLINE_EMERGENCY"
    assert item["flag_label"] == "急救求助"
    assert item["status"] == "open"
    assert item["status_label"] == "待处理"
    assert alerts.json()["pending"] == 1


def test_overdue_days_use_one_deadline(env):
    created = datetime.now(timezone.utc) - timedelta(hours=72)
    assert overdue_days(created) == 2
    assert overdue_days(datetime.now(timezone.utc)) == 0
    assert overdue_days(None) is None
    session = db.get_session()
    client = ClientRepository(session).get_or_create("wmFoundDue00001", "kf1")
    session.add(WeeklyReportDraft(
        client_id=client.id, period="2026-12-07", status="draft",
        summary="逾期", created_at=created))
    session.commit()
    session.close()
    payload = env.get(f"/workbench/api/foundation/drafts?t={TOKEN}")
    row = payload.json()["weekly"][0]
    assert row["overdue_days"] == 2
    assert row["status"] == "draft"
    assert row["status_label"] == "待审"
    assert row["kind_label"] == "周报"
    assert row["deadline_at"]


def test_account_kind_rules_and_script_do_not_delete(env):
    session = db.get_session()
    test_user = ClientRepository(session).get_or_create("test_client_dx", "kf_test")
    test_user.nickname = "测试客户-熊"
    demo = ClientRepository(session).get_or_create("demo_booth", "kf1")
    demo.nickname = "展台"
    staff = ClientRepository(session).get_or_create("wmStaffSelf0001", "kf1")
    staff.is_advisor = True
    real = ClientRepository(session).get_or_create("wmRealCust00001", "kf1")
    real.service_mode = "self"
    real.nickname = "普通客户"
    session.commit()
    assert classify_account_kind(test_user) == "test"
    assert classify_account_kind(demo) == "demo"
    assert classify_account_kind(staff) == "self"
    assert classify_account_kind(real) is None
    session.close()

    from sqlalchemy import select

    from persistence.models import ClientProfile
    from scripts.mark_account_kind import main
    assert main([]) == 0
    session = db.get_session()
    before = {
        row.external_userid: row.account_kind
        for row in session.scalars(select(ClientProfile))
    }
    session.close()
    assert before["test_client_dx"] in (None, "")
    assert main(["--apply"]) == 0
    session = db.get_session()
    rows = {
        row.external_userid: row
        for row in session.scalars(select(ClientProfile))
    }
    assert rows["test_client_dx"].account_kind == "test"
    assert rows["demo_booth"].account_kind == "demo"
    assert rows["wmStaffSelf0001"].account_kind == "self"
    assert rows["wmRealCust00001"].account_kind in (None, "")
    assert len(rows) >= 4
    session.close()
    body = env.get(
        f"/workbench/api/foundation/client?t={TOKEN}&u=test_client_dx").json()
    assert body["account_kind"] == "test"
    assert body["account_kind_label"] == "测试"
    plain = env.get(
        f"/workbench/api/foundation/client?t={TOKEN}&u=wmRealCust00001").json()
    assert plain["account_kind"] is None
    assert plain["account_kind_label"] == "未标记"


def test_startup_migration_only_adds_nullable_columns(env):
    from sqlalchemy import text
    session = db.get_session()
    cols = {
        row[1]: row
        for row in session.execute(text("PRAGMA table_info(client_profile)"))
    }
    assert "account_kind" in cols
    # PRAGMA: notnull 是第 4 列（下标 3）
    assert cols["account_kind"][3] == 0
    weekly_cols = {
        row[1] for row in session.execute(text("PRAGMA table_info(weekly_report_draft)"))
    }
    assert "superseded_at" in weekly_cols
    assert "superseded_by_id" in weekly_cols
    session.close()
