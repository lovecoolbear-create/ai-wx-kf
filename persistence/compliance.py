"""健康数据合规：撤回、导出、级联删除、保留期匿名化、审计。"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from persistence.models import (
    AdviceDraft, AdvisorTask, AlertLog, ArchiveMessage, AuditLog,
    BackupDrillLog, ClientProfile, ConsentRecord, DataSubjectRequest,
    HealthRecord, HealthReport, HandoffState, KnowledgePushLog, MessageLog,
    MonthlyReportDraft, OfftopicTurn, PendingState, PlanReminder,
    ProfileDraft, ProfilePending, QualityReview, RelativeProfile,
    ReportIndicator, RetentionJobLog, SolarTipEvent, SolarTipState,
    TreatmentPlan, WeeklyReportDraft,
)

RETENTION_DAYS = 730
DELETE_SLA_DAYS = 7
ANON_PREFIX = "anon_"


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _secret() -> bytes:
    raw = (os.environ.get("PROFILE_LINK_SECRET")
           or os.environ.get("WEWORK_SECRET")
           or "compliance-dev-secret")
    return raw.encode()


def anon_token(external_userid: str) -> str:
    digest = hmac.new(
        _secret(), (external_userid or "").encode(), hashlib.sha256
    ).hexdigest()[:20]
    return f"{ANON_PREFIX}{digest}"


def write_audit(session: Session, *, actor: str, action: str,
                target: str = "", detail: str = "") -> AuditLog:
    row = AuditLog(
        actor=(actor or "")[:64],
        action=(action or "")[:40],
        target=(target or "")[:64],
        detail=detail or "",
    )
    session.add(row)
    session.commit()
    return row


def consent_channel_of(client: ClientProfile | None) -> str:
    if client is None:
        return "kf"
    shadow = dict(getattr(client, "shadow_data", None) or {})
    via = str((shadow.get("entry") or {}).get("via") or "").strip()
    if via == "advisor_qr":
        return "kf_advisor_qr"
    if via == "walk_in":
        return "kf_walk_in"
    if (getattr(client, "bound_advisor_userid", None) or "").strip():
        return "kf_advisor_qr"
    return "kf_walk_in"


def notice_shown(client: ClientProfile | None) -> bool:
    if client is None:
        return False
    shadow = dict(getattr(client, "shadow_data", None) or {})
    privacy = dict(shadow.get("privacy") or {})
    return bool(privacy.get("notice_shown_at"))


def delete_confirm_pending(client: ClientProfile | None) -> bool:
    if client is None:
        return False
    shadow = dict(getattr(client, "shadow_data", None) or {})
    privacy = dict(shadow.get("privacy") or {})
    return bool(privacy.get("delete_pending"))


def set_delete_confirm_pending(session: Session, client: ClientProfile,
                               pending: bool) -> None:
    from sqlalchemy.orm.attributes import flag_modified
    if not hasattr(client, "shadow_data"):
        return
    shadow = dict(client.shadow_data or {})
    privacy = dict(shadow.get("privacy") or {})
    if pending:
        privacy["delete_pending"] = True
    else:
        privacy.pop("delete_pending", None)
    shadow["privacy"] = privacy
    client.shadow_data = shadow
    flag_modified(client, "shadow_data")
    session.commit()


def mark_notice_shown(session: Session, client: ClientProfile) -> None:
    from sqlalchemy.orm.attributes import flag_modified
    if not hasattr(client, "shadow_data"):
        return
    shadow = dict(client.shadow_data or {})
    privacy = dict(shadow.get("privacy") or {})
    privacy["notice_shown_at"] = _utcnow().isoformat(timespec="seconds")
    shadow["privacy"] = privacy
    client.shadow_data = shadow
    flag_modified(client, "shadow_data")
    session.commit()


def withdraw_consent(session: Session, external_userid: str, open_kfid: str = "",
                     *, channel: str = "kf", reason: str = "customer_stop",
                     actor: str = "") -> ClientProfile | None:
    client = session.scalar(
        select(ClientProfile).where(
            ClientProfile.external_userid == external_userid))
    if client is None:
        return None
    now = datetime.now(timezone.utc)
    version = client.consent_version or ""
    client.consented_at = None
    client.consent_withdrawn_at = now
    if reason == "advisor_disable":
        client.service_disabled_at = now
    session.add(ConsentRecord(
        external_userid=external_userid,
        open_kfid=open_kfid or client.open_kfid or "",
        action="withdraw",
        version=version,
        channel=(channel or "kf")[:32],
        reason=(reason or "")[:40],
    ))
    session.commit()
    write_audit(
        session, actor=actor or external_userid, action="consent_withdraw",
        target=external_userid, detail=reason)
    return client


def export_client_data(session: Session, external_userid: str) -> dict[str, Any]:
    client = session.scalar(
        select(ClientProfile).where(
            ClientProfile.external_userid == external_userid))
    if client is None:
        return {"external_userid": external_userid, "found": False}

    def _rows(model, *where):
        items = []
        for row in session.scalars(select(model).where(*where)):
            items.append(_row_dict(row))
        return items

    reports = list(session.scalars(
        select(HealthReport).where(HealthReport.client_id == client.id)))
    report_ids = [r.id for r in reports]
    indicators = []
    if report_ids:
        indicators = [
            _row_dict(r) for r in session.scalars(
                select(ReportIndicator).where(
                    ReportIndicator.report_id.in_(report_ids)))
        ]
    payload = {
        "exported_at": _utcnow().isoformat(timespec="seconds"),
        "profile": _row_dict(client),
        "records": _rows(HealthRecord, HealthRecord.client_id == client.id),
        "messages": _rows(MessageLog, MessageLog.external_userid == external_userid),
        "alerts": _rows(AlertLog, AlertLog.external_userid == external_userid),
        "plans": _rows(TreatmentPlan, TreatmentPlan.client_id == client.id),
        "reports": [_row_dict(r) for r in reports],
        "report_indicators": indicators,
        "relatives": _rows(RelativeProfile, RelativeProfile.client_id == client.id),
        "consent_records": _rows(
            ConsentRecord, ConsentRecord.external_userid == external_userid),
    }
    write_audit(
        session, actor=external_userid, action="data_export",
        target=external_userid, detail="customer_export")
    return payload


def _row_dict(row) -> dict[str, Any]:
    data = {}
    for col in row.__table__.columns:
        value = getattr(row, col.name)
        if isinstance(value, datetime):
            value = value.isoformat(timespec="seconds")
        data[col.name] = value
    return data


def request_delete(session: Session, external_userid: str, open_kfid: str = "",
                   *, identity_method: str = "kf_session") -> DataSubjectRequest:
    now = _utcnow()
    row = DataSubjectRequest(
        external_userid=external_userid,
        open_kfid=open_kfid or "",
        kind="delete",
        status="pending",
        identity_method=identity_method,
        requested_at=now,
        due_at=now + timedelta(days=DELETE_SLA_DAYS),
    )
    session.add(row)
    session.commit()
    write_audit(
        session, actor=external_userid, action="delete_request",
        target=external_userid, detail=identity_method)
    return row


def execute_delete(session: Session, request_id: int) -> dict[str, Any]:
    req = session.get(DataSubjectRequest, request_id)
    if req is None:
        return {"ok": False, "reason": "missing"}
    if req.status == "done":
        return {"ok": True, "already": True, "receipt": req.receipt}
    uid = req.external_userid
    counts = cascade_delete_client(session, uid)
    token = anon_token(uid)
    receipt = (
        f"删除已完成。请求编号 {req.id}，完成时间 "
        f"{_utcnow().isoformat(timespec='seconds')}。"
        "档案、指标、对话、告警已级联删除。"
    )
    req.status = "done"
    req.completed_at = _utcnow()
    req.receipt = receipt
    req.subject_key = token
    req.external_userid = token
    session.commit()
    write_audit(
        session, actor=token, action="delete_done",
        target=token, detail=json.dumps(counts, ensure_ascii=False))
    return {"ok": True, "receipt": receipt, "counts": counts, "request_id": req.id}


def cascade_delete_client(session: Session, external_userid: str) -> dict[str, int]:
    """级联删除档案 / 指标 / 对话 / 告警及同客户附属行。"""
    uid = (external_userid or "").strip()
    counts: dict[str, int] = {}
    client = session.scalar(
        select(ClientProfile).where(ClientProfile.external_userid == uid))
    client_id = client.id if client is not None else None

    report_ids: list[int] = []
    if client_id is not None:
        report_ids = list(session.scalars(
            select(HealthReport.id).where(HealthReport.client_id == client_id)))
    if report_ids:
        counts["report_indicator"] = _delete_where(
            session, ReportIndicator, ReportIndicator.report_id.in_(report_ids))
        counts["health_report"] = _delete_where(
            session, HealthReport, HealthReport.id.in_(report_ids))

    by_uid = [
        (MessageLog, MessageLog.external_userid == uid, "message_log"),
        (AlertLog, AlertLog.external_userid == uid, "alert_log"),
        (ProfileDraft, ProfileDraft.external_userid == uid, "profile_draft"),
        (HandoffState, HandoffState.external_userid == uid, "handoff_state"),
        (AdviceDraft, AdviceDraft.external_userid == uid, "advice_draft"),
        (ProfilePending, ProfilePending.external_userid == uid, "profile_pending"),
        (ArchiveMessage, ArchiveMessage.external_userid == uid, "archive_message"),
        (QualityReview, QualityReview.external_userid == uid, "quality_review"),
        (PendingState, PendingState.external_userid == uid, "pending_state"),
        (SolarTipState, SolarTipState.external_userid == uid, "solar_tip_state"),
        (SolarTipEvent, SolarTipEvent.external_userid == uid, "solar_tip_event"),
        (OfftopicTurn, OfftopicTurn.external_userid == uid, "offtopic_turn"),
        (PlanReminder, PlanReminder.external_userid == uid, "plan_reminder"),
        (ConsentRecord, ConsentRecord.external_userid == uid, "consent_record"),
        (AdvisorTask, AdvisorTask.external_userid == uid, "advisor_task"),
    ]
    for model, clause, name in by_uid:
        counts[name] = _delete_where(session, model, clause)

    if client_id is not None:
        by_cid = [
            (HealthRecord, HealthRecord.client_id == client_id, "health_record"),
            (TreatmentPlan, TreatmentPlan.client_id == client_id, "treatment_plan"),
            (MonthlyReportDraft, MonthlyReportDraft.client_id == client_id,
             "monthly_report_draft"),
            (WeeklyReportDraft, WeeklyReportDraft.client_id == client_id,
             "weekly_report_draft"),
            (KnowledgePushLog, KnowledgePushLog.client_id == client_id,
             "knowledge_push_log"),
            (RelativeProfile, RelativeProfile.client_id == client_id,
             "relative_profile"),
            (AdvisorTask, AdvisorTask.client_id == client_id, "advisor_task_cid"),
            (OfftopicTurn, OfftopicTurn.client_id == client_id, "offtopic_cid"),
        ]
        for model, clause, name in by_cid:
            counts[name] = _delete_where(session, model, clause)
        counts["client_profile"] = _delete_where(
            session, ClientProfile, ClientProfile.id == client_id)

    session.commit()
    _scrub_golden_set(uid)
    return counts


def _delete_where(session: Session, model, clause) -> int:
    result = session.execute(delete(model).where(clause))
    return int(result.rowcount or 0)


def _scrub_golden_set(external_userid: str) -> None:
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    path = os.path.join(root, "harness", "golden_set", "quality_feedback.jsonl")
    if not os.path.isfile(path):
        return
    kept = []
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            raw = line.strip()
            if not raw:
                continue
            try:
                item = json.loads(raw)
            except json.JSONDecodeError:
                kept.append(line)
                continue
            if str(item.get("external_userid") or "") == external_userid:
                continue
            kept.append(line if line.endswith("\n") else line + "\n")
    with open(path, "w", encoding="utf-8") as fh:
        fh.writelines(kept)


def process_due_deletes(session: Session) -> dict[str, int]:
    """处理尚未完成的删除请求。7 天是完成时限，接到请求后尽快执行。"""
    rows = list(session.scalars(
        select(DataSubjectRequest).where(
            DataSubjectRequest.kind == "delete",
            DataSubjectRequest.status == "pending")))
    done = 0
    for row in rows:
        execute_delete(session, row.id)
        done += 1
    return {"pending_processed": done}


def _anon_if_needed(value: str) -> str:
    text = (value or "").strip()
    if not text or text.startswith(ANON_PREFIX):
        return text
    return anon_token(text)


def run_retention_job(session: Session, *, now: datetime | None = None) -> dict:
    """对话 / 指标 / 日志超过 2 年则去身份标识，并记下本次执行。"""
    now = now or _utcnow()
    if now.tzinfo is not None:
        now = now.replace(tzinfo=None)
    cutoff = now - timedelta(days=RETENTION_DAYS)
    anonymized_rows = 0
    anonymized_clients = 0

    def _naive(value):
        if value is None:
            return None
        return value.replace(tzinfo=None) if getattr(value, "tzinfo", None) else value

    clients = list(session.scalars(select(ClientProfile)))
    for client in clients:
        if (client.external_userid or "").startswith(ANON_PREFIX):
            continue
        last_msg = session.scalar(
            select(MessageLog.created_at).where(
                MessageLog.external_userid == client.external_userid
            ).order_by(MessageLog.created_at.desc()).limit(1))
        last_rec = None
        if client.id:
            last_rec = session.scalar(
                select(HealthRecord.created_at).where(
                    HealthRecord.client_id == client.id
                ).order_by(HealthRecord.created_at.desc()).limit(1))
        stamps = [_naive(t) for t in (
            client.created_at, last_msg, last_rec, client.consented_at) if t]
        newest = max(stamps) if stamps else None
        if newest is None or newest >= cutoff:
            continue
        old_uid = client.external_userid
        token = anon_token(old_uid)
        client.external_userid = token
        client.nickname = None
        client.open_kfid = ""
        client.anonymized_at = now
        shadow = dict(client.shadow_data or {})
        relatives = []
        for item in shadow.get("relatives") or []:
            if isinstance(item, dict):
                cleaned = dict(item)
                cleaned["name"] = None
                relatives.append(cleaned)
        if relatives:
            shadow["relatives"] = relatives
        client.shadow_data = shadow
        for rel in session.scalars(
                select(RelativeProfile).where(RelativeProfile.client_id == client.id)):
            rel.name = None
        anonymized_clients += 1
        anonymized_rows += 1

    def _anon_uid_rows(model, uid_attr="external_userid", time_attr="created_at"):
        nonlocal anonymized_rows
        time_col = getattr(model, time_attr)
        rows = list(session.scalars(select(model).where(time_col < cutoff)))
        for row in rows:
            current = getattr(row, uid_attr, "") or ""
            if current.startswith(ANON_PREFIX):
                continue
            setattr(row, uid_attr, _anon_if_needed(current))
            if hasattr(row, "open_kfid"):
                row.open_kfid = ""
            anonymized_rows += 1

    _anon_uid_rows(MessageLog)
    _anon_uid_rows(AlertLog)
    _anon_uid_rows(ArchiveMessage)
    _anon_uid_rows(SolarTipEvent)
    _anon_uid_rows(OfftopicTurn)
    _anon_uid_rows(QualityReview)
    _anon_uid_rows(AdviceDraft)
    _anon_uid_rows(ProfilePending)
    _anon_uid_rows(ConsentRecord)

    old_records = list(session.scalars(
        select(HealthRecord).where(HealthRecord.created_at < cutoff)))
    for rec in old_records:
        rec.raw_text = "[已匿名化]"
        rec.metrics = list(rec.metrics or [])
        anonymized_rows += 1

    log = RetentionJobLog(
        ran_at=now,
        cutoff_at=cutoff,
        anonymized_rows=anonymized_rows,
        anonymized_clients=anonymized_clients,
        detail=f"retention_days={RETENTION_DAYS}",
    )
    session.add(log)
    session.commit()
    write_audit(
        session, actor="system", action="retention_job",
        target="all",
        detail=f"rows={anonymized_rows};clients={anonymized_clients}")
    return {
        "anonymized_rows": anonymized_rows,
        "anonymized_clients": anonymized_clients,
        "cutoff_at": cutoff.isoformat(timespec="seconds"),
        "job_id": log.id,
    }


def record_backup_drill(session: Session, *, kind: str, ok: bool,
                        detail: str = "") -> BackupDrillLog:
    row = BackupDrillLog(kind=kind, ok=ok, detail=detail or "")
    session.add(row)
    session.commit()
    write_audit(
        session, actor="system", action=f"backup_{kind}",
        target="database", detail=detail or "")
    return row


def run_compliance_jobs(session: Session) -> dict:
    deletes = process_due_deletes(session)
    retention = run_retention_job(session)
    return {"deletes": deletes, "retention": retention}
