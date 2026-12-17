"""阶段二今日任务与告警队列的页面数据。

计数只经 workbench_foundation.phase2_counts 对外。
本文件被那个函数调用，页面不要自己再数一遍。
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import select

from persistence.models import (
    AdviceDraft, AdvisorTask, AlertLog, ClientProfile, HealthRecord,
    MonthlyReportDraft, WeeklyReportDraft,
)
from persistence.repositories import AdviceDraftRepository, MessageLogRepository
from shared.utils.workbench_foundation import (
    account_excluded_from_phase2, as_utc, beijing_today, client_facts,
    draft_overdue_payload, isoformat, pending_advice_drafts, pending_alerts,
    pending_monthly_drafts, pending_weekly_drafts, review_deadline,
    scoped_alerts, scoped_client_list, windows_for_clients,
)
from shared.utils.workbench_labels import (
    alert_flag_label, alert_status_label, canonical_alert_status,
    metric_label, task_kind_label,
)

DISPOSITIONS = ("已联系已调整", "已联系待观察", "建议就医", "误报")
DEFER_HOURS = (2, 24, 72)
DEFER_LABEL = {2: "2 小时", 24: "1 天", 72: "3 天"}
# 裁定第二节第 1 条。天数和阈值集中在这里，报告写明取值。
DROPOFF_DAYS = 3
RECALL_DAYS = 7
STALE_RECORD_DAYS = 3
GLUCOSE_MOVE = 0.3
WEIGHT_MOVE = 0.5
_BJ = timezone(timedelta(hours=8))
_CLINICAL_KINDS = frozenset({"critical", "need_human"})
_CHECKIN_KINDS = frozenset({"plan_adherence", "vital_gap", "reengage"})
_BEHAVIOR_FLAGS = frozenset({"PLAN_MISS", "MISSING_CHECKIN"})
_DRAFT_MODELS = {
    "weekly_report": WeeklyReportDraft,
    "monthly_report": MonthlyReportDraft,
    "advice_draft": AdviceDraft,
}


def is_red_alert_flag(flag: str | None) -> bool:
    """沿用现有危急/红线分级，不另造分数。"""
    text = flag or ""
    return (text.startswith("CRITICAL_") or text.startswith("REDLINE_")
            or text == "DRUG_CONFLICT_TRANSFER")


def is_measurement_breach(flag: str | None) -> bool:
    """红旗：近期实测越界。只认危急值类，不含红线话术。"""
    return (flag or "").startswith("CRITICAL_")


def _name(client: Any, uid: str) -> str:
    nick = (getattr(client, "nickname", None) or "").strip()
    if nick:
        return nick
    if not uid:
        return "这位客户"
    if len(uid) > 12:
        return f"{uid[:6]}…{uid[-4:]}"
    return uid


def _kept_clients(session, advisor) -> tuple[list, set[str], set[int]]:
    clients = scoped_client_list(session, advisor)
    excluded = {
        c.external_userid for c in clients
        if account_excluded_from_phase2(c)
    }
    kept = [c for c in clients if c.external_userid not in excluded]
    scoped_ids = {c.id for c in clients}
    return kept, excluded, scoped_ids


def _kept_alerts(session, advisor, excluded: set[str]) -> list[AlertLog]:
    return [
        row for row in scoped_alerts(session, advisor)
        if row.external_userid not in excluded
    ]


def _drafts(session, advisor, kept_ids: set[int]):
    weekly = [r for r in pending_weekly_drafts(session, advisor) if r.client_id in kept_ids]
    monthly = [r for r in pending_monthly_drafts(session, advisor) if r.client_id in kept_ids]
    advice = [r for r in pending_advice_drafts(session, advisor) if r.client_id in kept_ids]
    return weekly, monthly, advice


def _hours_until(expires_iso: str | None, now: datetime) -> float | None:
    if not expires_iso:
        return None
    try:
        exp = datetime.fromisoformat(expires_iso)
    except ValueError:
        return None
    exp = as_utc(exp)
    if exp is None:
        return None
    return (exp - as_utc(now)).total_seconds() / 3600.0


def _wait_hours(rows, now: datetime) -> int | None:
    oldest = None
    for row in rows:
        at = as_utc(getattr(row, "created_at", None))
        if at is None:
            continue
        if oldest is None or at < oldest:
            oldest = at
    if oldest is None:
        return None
    return max(0, int((as_utc(now) - oldest).total_seconds() // 3600))


def _wait_text(hours: int | None) -> str:
    if hours is None:
        return "没有等待中的草稿"
    if hours < 24:
        return f"最久等待 {hours} 小时"
    return f"最久等待 {hours // 24} 天"


def _end_of_beijing_day(now: datetime) -> datetime:
    day = beijing_today(now)
    local = datetime(day.year, day.month, day.day, 23, 59, tzinfo=_BJ)
    return local.astimezone(timezone.utc)


def _base_deadline(session, task, now: datetime) -> datetime | None:
    """未延期时的截止。草稿 24 小时；告警为触发后 24 小时；打卡和复联为当日 23:59。"""
    ref = task.ref_type or ""
    model = _DRAFT_MODELS.get(ref)
    if model is not None and task.ref_id:
        row = session.get(model, task.ref_id)
        if row is not None:
            return review_deadline(getattr(row, "created_at", None))
    if ref == "alert" and task.ref_id:
        alert = session.get(AlertLog, task.ref_id)
        trigger = as_utc(getattr(alert, "created_at", None) if alert else None)
        if trigger is None:
            trigger = as_utc(getattr(task, "created_at", None))
        return None if trigger is None else trigger + timedelta(hours=24)
    if (task.kind or "") in _CHECKIN_KINDS:
        return _end_of_beijing_day(now)
    if (task.kind or "") in _CLINICAL_KINDS:
        created = as_utc(getattr(task, "created_at", None))
        return None if created is None else created + timedelta(hours=24)
    return None


def _deadline_for(session, task, now: datetime) -> datetime | None:
    deferred = as_utc(getattr(task, "defer_until", None))
    if deferred is not None:
        return deferred
    return _base_deadline(session, task, now)


def target_weight_kg(client: Any) -> float | None:
    """档案里若已有目标体重（千克）就读出来。没有单独的列时，体重不参与改善判定。"""
    data = getattr(client, "shadow_data", None)
    raw = None
    if isinstance(data, dict):
        raw = data.get("target_weight")
        goals = data.get("goals")
        if raw is None and isinstance(goals, dict):
            raw = goals.get("weight")
    if raw is None:
        return None
    try:
        return float(raw)
    except (TypeError, ValueError):
        return None


def _metric_of(fact: dict, code: str) -> dict | None:
    for metric in fact.get("metrics") or []:
        if metric.get("code") == code:
            return metric
    return None


def _weight_move(delta: float, target: float, latest: float) -> str:
    """toward / against / none。无目标时调用方不要用这个结果判改善。"""
    previous = latest - delta
    if target < previous:
        if delta <= -WEIGHT_MOVE:
            return "toward"
        if delta >= WEIGHT_MOVE:
            return "against"
    elif target > previous:
        if delta >= WEIGHT_MOVE:
            return "toward"
        if delta <= -WEIGHT_MOVE:
            return "against"
    elif abs(delta) >= WEIGHT_MOVE:
        return "against"
    return "none"


def _has_recent_data(fact: dict) -> bool:
    """近 7 天有数据记录：依从率 > 0，或指标最新时间落在阶段一近 7 天窗口内。

    不把「连续未打卡天数小于 7」当成有记录。窗口日期用 adherence_7d 的起止日。
    """
    adh = fact.get("adherence_7d") or {}
    try:
        rate = float(adh.get("overall_rate") or 0)
    except (TypeError, ValueError):
        rate = 0.0
    if rate > 0:
        return True
    start = adh.get("start_date")
    end = adh.get("end_date")
    if not start or not end:
        return False
    for metric in fact.get("metrics") or []:
        latest = metric.get("latest_at")
        if not latest:
            continue
        try:
            at = datetime.fromisoformat(str(latest))
        except ValueError:
            continue
        at = as_utc(at)
        if at is None:
            continue
        day = at.astimezone(_BJ).date().isoformat()
        if start <= day <= end:
            return True
    return False


def classify_dynamics(client: Any, fact: dict) -> str | None:
    """断更、停滞、正在改善互斥。返回 dropoff / stalled / improving，或 None。

    最近更新不在这里分。指标变差不进这三组。
    """
    missed = fact.get("consecutive_missed_days")
    if isinstance(missed, int) and missed >= DROPOFF_DAYS:
        return "dropoff"
    glucose = _metric_of(fact, "blood_glucose")
    weight = _metric_of(fact, "weight")
    g_delta = None if glucose is None else glucose.get("delta_vs_last_week")
    w_delta = None if weight is None else weight.get("delta_vs_last_week")
    target = target_weight_kg(client)
    latest_w = None if weight is None else weight.get("latest_value")
    worsened = g_delta is not None and g_delta >= GLUCOSE_MOVE
    if (not worsened and target is not None and w_delta is not None
            and latest_w is not None):
        worsened = _weight_move(float(w_delta), target, float(latest_w)) == "against"
    if worsened:
        return None
    recent = _has_recent_data(fact)
    below = True
    participating = False
    if g_delta is not None:
        participating = True
        if abs(float(g_delta)) >= GLUCOSE_MOVE:
            below = False
    if w_delta is not None:
        participating = True
        if abs(float(w_delta)) >= WEIGHT_MOVE:
            below = False
    if recent and (not participating or below):
        return "stalled"
    improving = g_delta is not None and float(g_delta) <= -GLUCOSE_MOVE
    if (not improving and target is not None and w_delta is not None
            and latest_w is not None):
        improving = _weight_move(float(w_delta), target, float(latest_w)) == "toward"
    if improving:
        return "improving"
    return None


def _task_is_red(session, task) -> bool:
    if (task.kind or "") == "critical":
        return True
    if (task.ref_type or "") == "alert" and task.ref_id:
        alert = session.get(AlertLog, task.ref_id)
        if alert is not None and is_red_alert_flag(alert.flag):
            return True
    return False


def _alert_still_open(session, task) -> bool:
    if (task.ref_type or "") != "alert" or not task.ref_id:
        return True
    alert = session.get(AlertLog, task.ref_id)
    if alert is None:
        return False
    return canonical_alert_status(alert.status) == "open"


def phase2_count_payload(session, advisor, *, now: datetime | None = None) -> dict[str, Any]:
    moment = as_utc(now) or datetime.now(timezone.utc)
    model = build_phase2_model(session, advisor, now=moment)
    counts = dict(model["counts"])
    counts["definitions"] = phase2_count_definitions()
    return counts


def phase2_count_definitions() -> dict[str, str]:
    return {
        "alerts_pending": "阶段一待处理告警口径，再排除有效 account_kind 为自用/演示/测试的客户。没有客户档案的告警不排除。",
        "alerts_red": "上述待处理里，类型属于既有危急/红线分级（CRITICAL_、REDLINE_、用药冲突转人工）的行数。没有另造 0–100 风险分。",
        "weekly_pending": "阶段一周报待审口径，排除已标记账号。",
        "monthly_pending": "阶段一月报待审口径，排除已标记账号。",
        "advice_pending": "阶段一话术待审口径，排除已标记账号。",
        "backlog_pending": "周报待审 + 月报待审 + 话术待审。页面积压数字用这一项，不再相加第二次。",
        "window_open_clients": "阶段一窗口内可联系口径，排除已标记账号。",
        "window_closing_6h": "上述客户里，窗口仍开着且到期不晚于现在加 6 小时。没有到期时间的通道不计入。",
        "todo_open": "今日待办：当天未完成任务，排除已标记账号；引用的告警若已不是待处理，则不再出现。",
        "todo_overdue": "今日待办里，已有截止时间并且已经过点的条数。没有截止时间的任务不计入，也不自造截止。",
        "todo_done": "当天状态为已完成、且客户未被排除的任务数。已略过不计入。",
        "todo_rate": "今日已完成 / （今日已完成 + 今日待办），整数百分比。分母为 0 时为 0。已略过不进分母。",
        "excluded_clients": "顾问可见范围内，有效标记为自用/演示/测试的客户数。",
    }


def build_phase2_model(session, advisor, *, now: datetime | None = None) -> dict[str, Any]:
    moment = as_utc(now) or datetime.now(timezone.utc)
    day = beijing_today(moment).isoformat()
    kept, excluded, scoped_ids = _kept_clients(session, advisor)
    by_uid = {c.external_userid: c for c in kept}
    kept_ids = {c.id for c in kept}
    alerts = _kept_alerts(session, advisor, excluded)
    pending = [a for a in alerts if canonical_alert_status(a.status) == "open"]
    red_alerts = [a for a in pending if is_red_alert_flag(a.flag)]
    weekly, monthly, advice = _drafts(session, advisor, kept_ids)
    windows = windows_for_clients(session, kept, now=moment)
    window_open = []
    closing = []
    for client in kept:
        window = windows.get(client.external_userid) or {}
        if window.get("open") is True:
            window_open.append(client.external_userid)
        hours = _hours_until(window.get("expires_at"), moment)
        if window.get("open") is True and hours is not None and 0 <= hours <= 6:
            closing.append({
                "uid": client.external_userid,
                "name": _name(client, client.external_userid),
                "hours": round(hours, 2),
            })
    closing.sort(key=lambda item: item["hours"])

    tasks = list(session.scalars(
        select(AdvisorTask).where(AdvisorTask.task_date == day)))
    visible_open = []
    done_n = 0
    for task in tasks:
        if task.external_userid in excluded:
            continue
        if task.client_id not in scoped_ids and task.external_userid not in by_uid:
            owner = session.get(ClientProfile, task.client_id) if task.client_id else None
            if owner is not None:
                continue
        client = by_uid.get(task.external_userid)
        if task.status == "done":
            done_n += 1
            continue
        if task.status not in ("pending", "later"):
            continue
        if not _alert_still_open(session, task):
            continue
        visible_open.append((task, client))

    from ai_platform.shadow.daily_tasks import pick_next
    chosen, _why = pick_next([task for task, _c in visible_open])
    who = ""
    if chosen is not None:
        owner = by_uid.get(chosen.external_userid)
        who = f"{_name(owner, chosen.external_userid)}（{chosen.title}）"

    msglog = MessageLogRepository(session)
    from ai_platform.shadow.today_queue import plan_outreach_reason
    todo_items = []
    overdue_n = 0
    for task, client in visible_open:
        deadline = _deadline_for(session, task, moment)
        remaining = None
        overdue = False
        if deadline is not None:
            remaining = int((deadline - moment).total_seconds())
            overdue = remaining < 0
            if overdue:
                overdue_n += 1
        window = windows.get(task.external_userid) or {}
        window_hours = _hours_until(window.get("expires_at"), moment)
        if window.get("expires_at") is None:
            window_hours = None
        last = msglog.last_inbound_at(task.external_userid)
        blocked = plan_outreach_reason(last, moment)
        red = _task_is_red(session, task)
        alert_sourced = (task.ref_type or "") == "alert" and bool(task.ref_id)
        group = "alert" if alert_sourced or red or task.kind in _CLINICAL_KINDS else "ops"
        action = "nudge" if task.can_nudge else "dispose"
        if task.kind == "draft_review":
            action = "review"
        todo_items.append({
            "id": task.id,
            "uid": task.external_userid,
            "name": _name(client, task.external_userid),
            "title": task.title or "",
            "detail": (task.detail or "")[:240],
            "draft": task.draft_text or "",
            "kind": task.kind or "",
            "kind_label": task_kind_label(task.kind),
            "group": group,
            "priority": int(task.priority or 99),
            "remaining_seconds": remaining,
            "overdue": overdue,
            "window_hours": None if window_hours is None else round(window_hours, 2),
            "can_nudge": bool(task.can_nudge),
            "nudge_blocked": blocked or "",
            "red": red,
            "pin": red,
            "can_defer": (not red) and deadline is not None,
            "defer_reason": (getattr(task, "defer_reason", None) or ""),
            "created_at": isoformat(getattr(task, "created_at", None)) or "",
            "action": action,
            "ref_type": task.ref_type or "",
            "ref_id": task.ref_id,
            "review_href": _review_href(task.ref_type or ""),
        })
    todo_items.sort(key=lambda item: (
        0 if item["pin"] else 1,
        0 if item["remaining_seconds"] is not None else 1,
        item["remaining_seconds"] if item["remaining_seconds"] is not None else item["created_at"],
        item["id"],
    ))
    open_n = len(todo_items)
    denom = open_n + done_n
    rate = int(round(100 * done_n / denom)) if denom else 0
    facts = [(c, client_facts(session, c, now=moment)) for c in kept]
    recent = [pair for pair in facts if pair[1].get("last_record_at")]
    recent.sort(key=lambda pair: pair[1]["last_record_at"], reverse=True)
    grouped = {"dropoff": [], "stalled": [], "improving": []}
    for client, fact in facts:
        kind = classify_dynamics(client, fact)
        if kind:
            grouped[kind].append((client, fact))
    grouped["dropoff"].sort(
        key=lambda pair: pair[1].get("consecutive_missed_days") or 0, reverse=True)

    def _signal_row(client, fact, *, mark: str = "") -> dict[str, Any]:
        bits = []
        for metric in fact.get("metrics") or []:
            delta = metric.get("delta_vs_last_week")
            if delta is None:
                continue
            bits.append(f"{metric.get('label') or metric_label(metric.get('code'))} {delta:+g}")
        rate_raw = (fact.get("adherence_7d") or {}).get("overall_rate")
        adherence = None if rate_raw is None else int(round(rate_raw * 100))
        missed = fact.get("consecutive_missed_days")
        return {
            "name": _name(client, client.external_userid),
            "uid": client.external_userid,
            "last_record_at": fact.get("last_record_at"),
            "adherence": adherence,
            "deltas": bits[:3],
            "missed_days": missed,
            "mark": mark,
        }

    counts = {
        "alerts_pending": len(pending),
        "alerts_red": len(red_alerts),
        "weekly_pending": len(weekly),
        "monthly_pending": len(monthly),
        "advice_pending": len(advice),
        "backlog_pending": len(weekly) + len(monthly) + len(advice),
        "window_open_clients": len(window_open),
        "window_closing_6h": len(closing),
        "todo_open": open_n,
        "todo_overdue": overdue_n,
        "todo_done": done_n,
        "todo_rate": rate,
        "excluded_clients": len(excluded),
        "recent_with_data": len(recent),
    }
    backlog = [
        {"key": "advice", "label": "话术", "count": counts["advice_pending"],
         "wait": _wait_text(_wait_hours(advice, moment)),
         "href": "/workbench/advice"},
        {"key": "weekly", "label": "周报", "count": counts["weekly_pending"],
         "wait": _wait_text(_wait_hours(weekly, moment)),
         "href": "/workbench/weekly"},
        {"key": "monthly", "label": "月报", "count": counts["monthly_pending"],
         "wait": _wait_text(_wait_hours(monthly, moment)),
         "href": "/workbench/reports"},
    ]
    return {
        "counts": counts,
        "brief": _brief(counts, who),
        "who": who,
        "closing": closing,
        "todos": todo_items,
        "backlog": backlog,
        "signals": {
            "recent": {
                "count": counts["recent_with_data"],
                "items": [_signal_row(c, f) for c, f in recent[:12]],
            },
            "improving": {
                "count": len(grouped["improving"]),
                "items": [_signal_row(c, f) for c, f in grouped["improving"][:12]],
            },
            "stalled": {
                "count": len(grouped["stalled"]),
                "items": [_signal_row(c, f) for c, f in grouped["stalled"][:12]],
            },
            "dropped": {
                "count": len(grouped["dropoff"]),
                "items": [
                    _signal_row(
                        c, f,
                        mark="重点召回" if (f.get("consecutive_missed_days") or 0) >= RECALL_DAYS else "",
                    )
                    for c, f in grouped["dropoff"][:12]
                ],
            },
        },
        "draft_samples": {
            "weekly": [draft_overdue_payload(row, kind="weekly", now=moment) for row in weekly[:3]],
            "monthly": [draft_overdue_payload(row, kind="monthly", now=moment) for row in monthly[:3]],
            "advice": [draft_overdue_payload(row, kind="advice", now=moment) for row in advice[:3]],
        },
    }


def _brief(counts: dict, who: str) -> str:
    who_bit = f"先处理{who}。" if who else "还没有要优先点名的人。"
    return (
        f"今天最要紧的：{counts['alerts_red']} 条红色告警、"
        f"{counts['window_closing_6h']} 位客户的联系窗口在 6 小时内关闭、"
        f"积压待审 {counts['backlog_pending']} 条。{who_bit}"
    )


def _review_href(ref_type: str) -> str:
    return {
        "weekly_report": "/workbench/weekly",
        "monthly_report": "/workbench/reports",
        "advice_draft": "/workbench/advice",
    }.get(ref_type, "/workbench/advice")


def alert_tier(flag: str | None) -> int:
    """0 危急值/红线，1 异常类，2 行为类。同级内再按触发时间从早到晚。"""
    text = flag or ""
    if (text.startswith("CRITICAL_") or text.startswith("REDLINE_")
            or text == "DRUG_CONFLICT_TRANSFER"):
        return 0
    if text in _BEHAVIOR_FLAGS:
        return 2
    return 1


def client_record_is_stale(fact: dict | None, *, now: datetime | None = None) -> bool:
    """最近一条数据记录距今不少于 STALE_RECORD_DAYS。没有 last_record_at 时不算过期。"""
    raw = None if not fact else fact.get("last_record_at")
    if not raw:
        return False
    try:
        at = datetime.fromisoformat(str(raw))
    except ValueError:
        return False
    at = as_utc(at)
    if at is None:
        return False
    moment = as_utc(now) or datetime.now(timezone.utc)
    return moment - at >= timedelta(days=STALE_RECORD_DAYS)


def _metric_lines(records: list[HealthRecord], *, now: datetime) -> list[str]:
    today = beijing_today(now)
    start = today - timedelta(days=6)
    lines = []
    for record in records:
        moment = as_utc(record.created_at)
        if moment is None:
            continue
        day = moment.astimezone(timezone(timedelta(hours=8))).date()
        if day < start or day > today:
            continue
        for metric in record.metrics or []:
            if not isinstance(metric, dict):
                continue
            value = metric.get("value")
            if value is None:
                continue
            label = metric_label(metric.get("type"))
            unit = metric.get("unit") or ""
            lines.append(f"{day.isoformat()} {label} {value}{unit}")
    return lines[:12]


def _safety_bits(client: ClientProfile | None) -> tuple[list[str], list[str]]:
    if client is None:
        return [], []
    meds = [str(item).strip() for item in (client.meds or []) if str(item).strip()]
    data = client.shadow_data if isinstance(client.shadow_data, dict) else {}
    lines = []
    for item in data.get("safety") or []:
        if isinstance(item, dict):
            text = str(item.get("text") or item.get("note") or "").strip()
            if text:
                lines.append(text)
        elif isinstance(item, str) and item.strip():
            lines.append(item.strip())
    return meds, lines[:8]


def build_alert_page(session, advisor, *, now: datetime | None = None,
                     status: str = "open", chip: str = "all",
                     selected: int | None = None) -> dict[str, Any]:
    moment = as_utc(now) or datetime.now(timezone.utc)
    counts = phase2_count_payload(session, advisor, now=moment)
    kept, excluded, _scoped_ids = _kept_clients(session, advisor)
    by_uid = {c.external_userid: c for c in kept}
    alerts = _kept_alerts(session, advisor, excluded)
    if status != "all":
        alerts = [a for a in alerts if canonical_alert_status(a.status) == status]
    open_rows = [a for a in alerts if canonical_alert_status(a.status) == "open"]
    facts_by_uid = {
        client.external_userid: client_facts(session, client, now=moment)
        for client in kept
    }
    ranked = sorted(open_rows if status == "open" else alerts, key=lambda row: (
        alert_tier(row.flag),
        as_utc(row.created_at).timestamp() if as_utc(row.created_at) else 0,
        row.id or 0,
    ))

    def _stale(alert) -> bool:
        return client_record_is_stale(
            facts_by_uid.get(alert.external_userid), now=moment)

    open_for_chips = open_rows if status == "open" else [
        a for a in alerts if canonical_alert_status(a.status) == "open"
    ]
    stale_n = len([a for a in open_for_chips if _stale(a) and not is_red_alert_flag(a.flag)])
    watch_n = len([
        a for a in open_for_chips
        if not is_red_alert_flag(a.flag) and not _stale(a)
    ])
    if status == "open":
        if chip == "red":
            ranked = [a for a in ranked if is_red_alert_flag(a.flag)]
        elif chip == "watch":
            ranked = [a for a in ranked if not is_red_alert_flag(a.flag) and not _stale(a)]
        elif chip == "stale":
            ranked = [a for a in ranked if _stale(a) and not is_red_alert_flag(a.flag)]
    records_by_client: dict[int, list] = {}
    rows = []
    for alert in ranked:
        client = by_uid.get(alert.external_userid)
        if client is None:
            client = session.scalar(select(ClientProfile).where(
                ClientProfile.external_userid == alert.external_userid))
        records = []
        if client is not None:
            records = records_by_client.get(client.id)
            if records is None:
                records = list(session.scalars(
                    select(HealthRecord).where(HealthRecord.client_id == client.id)))
                records_by_client[client.id] = records
        evidence = _evidence(alert, records)
        meds, safety = _safety_bits(client)
        rows.append({
            "id": alert.id,
            "name": _name(client, alert.external_userid),
            "uid": alert.external_userid,
            "flag_label": alert_flag_label(alert.flag),
            "status_label": alert_status_label(alert.status),
            "status": canonical_alert_status(alert.status),
            "red": is_red_alert_flag(alert.flag),
            "breach": is_measurement_breach(alert.flag),
            "evidence": evidence,
            "when": isoformat(alert.created_at),
            "measurements": _metric_lines(records, now=moment),
            "meds": meds,
            "safety": safety,
            "draft": _draft_for_alert(session, alert),
            "open": canonical_alert_status(alert.status) == "open",
            "stale": _stale(alert),
            "transfer_suggested": _transfer_suggested(session, alert.id),
        })
    if selected is None or not any(row["id"] == selected for row in rows):
        selected = rows[0]["id"] if rows else None
    current = next((row for row in rows if row["id"] == selected), None)
    return {
        "counts": counts,
        "rows": rows,
        "selected": current,
        "status": status,
        "chip": chip if status == "open" else "all",
        "chips": {
            "all": counts["alerts_pending"] if status == "open" else len(rows),
            "red": counts["alerts_red"] if status == "open" else 0,
            "watch": watch_n if status == "open" else 0,
            "stale": stale_n if status == "open" else 0,
        },
    }


def _evidence(alert: AlertLog, records: list) -> str:
    parts = []
    detail = (alert.detail or "").strip()
    raw = (alert.raw_text or "").strip()
    if detail:
        parts.append(detail)
    if raw and raw not in detail:
        parts.append(raw)
    values = []
    for record in records:
        for metric in record.metrics or []:
            if isinstance(metric, dict) and metric.get("value") is not None:
                label = metric_label(metric.get("type"))
                values.append(f"{label} {metric.get('value')}")
    if values:
        parts.append("近期实测 " + "、".join(values[-3:]))
    return "。".join(parts)[:400]


def _draft_for_alert(session, alert: AlertLog) -> str:
    task = session.scalar(
        select(AdvisorTask).where(
            AdvisorTask.ref_type == "alert",
            AdvisorTask.ref_id == alert.id,
            AdvisorTask.status.in_(("pending", "later")),
        ).order_by(AdvisorTask.id.desc()).limit(1))
    if task is not None and (task.draft_text or "").strip():
        return task.draft_text.strip()
    return ""


def sorted_open_ids(session, advisor) -> list[int]:
    page = build_alert_page(session, advisor, status="open", chip="all")
    return [row["id"] for row in page["rows"]]


def successor_id(ids: list[int], current: int) -> int | None:
    if current not in ids:
        return ids[0] if ids else None
    index = ids.index(current)
    if index + 1 < len(ids):
        return ids[index + 1]
    return None


def _write_trace(session, client: ClientProfile | None, *, kind: str,
                 user_text: str, text: str) -> None:
    if client is None:
        return
    repo = AdviceDraftRepository(session)
    row = repo.save(
        client_id=client.id,
        external_userid=client.external_userid,
        open_kfid=client.open_kfid or "",
        kind=kind,
        user_text=user_text,
        draft_text=text,
        dedupe=False)
    repo.mark_used(row.id)


def _client_for_alert(session, alert: AlertLog) -> ClientProfile | None:
    return session.scalar(select(ClientProfile).where(
        ClientProfile.external_userid == alert.external_userid))


def _close_tasks(session, alert_id: int, status: str = "done") -> None:
    now = datetime.now(timezone.utc)
    rows = list(session.scalars(select(AdvisorTask).where(
        AdvisorTask.ref_type == "alert",
        AdvisorTask.ref_id == alert_id,
        AdvisorTask.status.in_(("pending", "later")))))
    for row in rows:
        row.status = status
        row.resolved_at = now
    session.commit()


def close_alert_with_outcome(session, alert_id: int, outcome: str) -> str | None:
    """关闭告警，并关掉引用它的今日任务。返回错误文案；成功返回 None。"""
    if outcome not in DISPOSITIONS:
        return "必须选择处置结果"
    alert = session.get(AlertLog, alert_id)
    if alert is None:
        return "告警不存在"
    if canonical_alert_status(alert.status) != "open":
        return "告警已不在待处理"
    client = _client_for_alert(session, alert)
    _write_trace(
        session, client, kind="alert_disposition",
        user_text="告警处置",
        text=f"处置结果：{outcome}。告警：{alert_flag_label(alert.flag)}。{(alert.detail or '')[:120]}")
    alert.status = "acked"
    session.commit()
    _close_tasks(session, alert_id, "done")
    return None


def close_alert_from_send(session, alert_id: int) -> None:
    """催办已经发出。告警与对应任务一起从待办消失，不另要处置结果。"""
    alert = session.get(AlertLog, alert_id)
    if alert is None:
        return
    if canonical_alert_status(alert.status) == "open":
        alert.status = "acked"
        session.commit()
    _close_tasks(session, alert_id, "done")


def _transfer_key(alert_id: int) -> str:
    return f"建议转医生或上级（已留痕）|{int(alert_id)}"


def _transfer_suggested(session, alert_id: int) -> bool:
    row = session.scalar(
        select(AdviceDraft.id).where(
            AdviceDraft.kind == "transfer_note",
            AdviceDraft.user_text == _transfer_key(alert_id),
        ).limit(1))
    return row is not None


def record_transfer(session, alert_id: int, note: str = "") -> str | None:
    alert = session.get(AlertLog, alert_id)
    if alert is None:
        return "告警不存在"
    client = _client_for_alert(session, alert)
    if client is None:
        return "没有客户档案，不能写入跟进"
    if _transfer_suggested(session, alert_id):
        return "已经留痕，不必重复建议"
    extra = (note or "").strip()
    text = "建议转医生或上级（已留痕）。"
    if extra:
        text += extra
    if "已转交" in text:
        return "不能把尚未发生的转交写成已转交"
    _write_trace(session, client, kind="transfer_note",
                 user_text=_transfer_key(alert_id), text=text)
    return None


def defer_task(session, task: AdvisorTask, *, hours: int, reason: str) -> str | None:
    if task is None or task.status not in ("pending", "later"):
        return "任务不存在或已处理"
    if _task_is_red(session, task):
        return "红色告警不能延期"
    if hours not in DEFER_HOURS:
        return "必须选择延期时长"
    text = (reason or "").strip()
    if not text:
        return "必须填写延期原因"
    base = _deadline_for(session, task, datetime.now(timezone.utc))
    if base is None:
        return "没有原截止，不能延期"
    until = base + timedelta(hours=hours)
    task.status = "later"
    task.defer_until = until
    task.defer_hours = hours
    task.defer_reason = text
    session.commit()
    client = session.get(ClientProfile, task.client_id)
    _write_trace(
        session, client, kind="task_defer",
        user_text="待办延期",
        text=f"延期 {DEFER_LABEL.get(hours, str(hours))}。原因：{text}")
    return None


def skip_task(session, task: AdvisorTask) -> str | None:
    if task is None or task.status not in ("pending", "later"):
        return "任务不存在或已处理"
    if _task_is_red(session, task):
        return "红色告警不能用略过代替处置"
    if (task.ref_type or "") == "alert" and task.ref_id:
        alert = session.get(AlertLog, task.ref_id)
        if alert is not None and canonical_alert_status(alert.status) == "open":
            alert.status = "acked"
    task.status = "skipped"
    task.resolved_at = datetime.now(timezone.utc)
    session.commit()
    if (task.ref_type or "") == "alert" and task.ref_id:
        _close_tasks(session, task.ref_id, "skipped")
    return None
