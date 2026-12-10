"""周报短草稿：只给本周有打卡的客户生成三五行（纯模板，零 LLM）

period = 该周周一日期（北京时间）YYYY-MM-DD。
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Optional

from sqlalchemy import select

from persistence.models import ClientProfile, HealthRecord, WeeklyReportDraft

_CN = timezone(timedelta(hours=8))


def week_monday(now: Optional[datetime] = None) -> datetime:
    now = now or datetime.now(_CN)
    if now.tzinfo is None:
        now = now.replace(tzinfo=_CN)
    bj = now.astimezone(_CN)
    monday = bj.replace(hour=0, minute=0, second=0, microsecond=0)
    monday = monday - timedelta(days=monday.weekday())
    return monday


def period_bounds(period: str) -> tuple[datetime, datetime]:
    """period=YYYY-MM-DD（周一）→ [周一, 下周一) UTC naive 兼容。"""
    y, m, d = period.split("-")
    start = datetime(int(y), int(m), int(d), tzinfo=_CN)
    end = start + timedelta(days=7)
    return (start.astimezone(timezone.utc).replace(tzinfo=None),
            end.astimezone(timezone.utc).replace(tzinfo=None))


def build_weekly_summary(session, client: ClientProfile, period: str) -> Optional[dict]:
    """无打卡返回 None（不生成草稿）。"""
    start, end = period_bounds(period)
    records = list(session.scalars(
        select(HealthRecord).where(
            HealthRecord.client_id == client.id,
            HealthRecord.created_at >= start,
            HealthRecord.created_at < end)))
    if not records:
        return None

    glu, weights, yes, no = [], [], 0, 0
    for r in records:
        for m in (r.metrics or []):
            if m.get("type") == "blood_glucose" and m.get("value") is not None:
                glu.append(float(m["value"]))
            if m.get("type") == "weight" and m.get("value") is not None:
                weights.append(float(m["value"]))
        if r.adherence == "yes":
            yes += 1
        elif r.adherence == "no":
            no += 1

    lines = [f"本周共打卡 {len(records)} 次。"]
    if glu:
        lines.append(f"血糖记录 {len(glu)} 次，均值 {sum(glu)/len(glu):.1f} mmol/L。")
    if weights:
        lines.append(
            f"体重记录 {len(weights)} 次，最近 {weights[-1]:g} kg"
            + (f"（相较本周首次 {weights[0]:g} kg）" if len(weights) > 1 else "")
            + "。")
    if yes or no:
        lines.append(f"补充剂打卡：按时 {yes} 次，未吃 {no} 次。")
    lines.append("以上为记录汇总，供您与顾问一起回顾；不构成医疗诊断或效果承诺。")
    summary = "\n".join(lines)
    return {
        "summary": summary,
        "checkins": len(records),
        "glucose_n": len(glu),
        "weight_n": len(weights),
        "adhere_yes": yes,
        "adhere_no": no,
    }


def create_weekly_draft(session, client: ClientProfile, period: str,
                        reviewer: Optional[str] = None) -> Optional[WeeklyReportDraft]:
    from shared.utils.workbench_foundation import find_active_report_draft
    active = find_active_report_draft(
        session, WeeklyReportDraft, client.id, period)
    if active is not None:
        return active
    data = build_weekly_summary(session, client, period)
    if data is None:
        return None
    draft = WeeklyReportDraft(
        client_id=client.id, period=period, status="draft",
        summary=data["summary"], content=data, reviewer=reviewer)
    session.add(draft)
    session.commit()
    return draft
