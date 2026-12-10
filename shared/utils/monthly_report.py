"""N5 月报草稿生成器

把客户某月的健康打卡与告警聚合为结构化月报（HITL 审核前的中间态）。
纯数据聚合，不调 LLM——文字摘要用确定性模板拼，避免 AI 编造数值。
"""
from __future__ import annotations

from datetime import datetime, timezone, timedelta
from typing import Optional

from sqlalchemy import select, func

from persistence.models import (
    AlertLog, ClientProfile, HealthRecord, MonthlyReportDraft)

# 归一化指标类型 → 中文标签（仅统计已知类型，other/未识别跳过）
_LABELS = {
    "blood_glucose": "血糖",
    "weight": "体重",
    "blood_pressure_sys": "收缩压",
    "blood_pressure_dia": "舒张压",
    "heart_rate": "心率",
    "body_temperature": "体温",
    "sleep_duration": "睡眠时长",
}

# 单位（用于摘要展示）
_UNITS = {
    "blood_glucose": "mmol/L",
    "weight": "kg",
    "blood_pressure_sys": "mmHg",
    "blood_pressure_dia": "mmHg",
    "heart_rate": "次/分",
    "body_temperature": "℃",
    "sleep_duration": "小时",
}


def _period_bounds(period: str) -> tuple[datetime, datetime]:
    """period = 'YYYY-MM' → (当月1日 UTC, 下月1日 UTC) 左闭右开"""
    y, m = period.split("-")
    start = datetime(int(y), int(m), 1, tzinfo=timezone.utc)
    if m == "12":
        end = datetime(int(y) + 1, 1, 1, tzinfo=timezone.utc)
    else:
        end = datetime(int(y), int(m) + 1, 1, tzinfo=timezone.utc)
    return start, end


# 月均血糖达到这个值时给顾问标记。客户摘要只报数字，不写偏高或复诊。
_GLUCOSE_AVG_HIGH = 7.0


def _trend_text(stats: list[dict]) -> str:
    """血糖只报月均和高低，不判平稳/偏高，也不写复诊或改方案。"""
    bg = next((s for s in stats if s["type"] == "blood_glucose"), None)
    if bg is None:
        return "本月未见血糖记录。"
    return (
        f"血糖月均 {bg['avg']:.1f} mmol/L"
        f"（最低 {bg['min']:.1f}，最高 {bg['max']:.1f}）。"
    )


_FASTING_CTX = {"fasting", "空腹"}
_GLUCOSE_CTX = _FASTING_CTX | {"postprandial", "餐后", "random", "随机"}


def _glucose_avg_for_flag(
    stats: list[dict],
    glucose_readings: list[dict] | None = None,
) -> float | None:
    """能分空腹/餐后时只用空腹。分不出来才用全部血糖的月均。"""
    readings = list(glucose_readings or [])
    distinguished = any(
        str(r.get("context") or "").strip().lower() in _GLUCOSE_CTX
        for r in readings
    )
    if distinguished:
        fasting: list[float] = []
        for r in readings:
            ctx = str(r.get("context") or "").strip().lower()
            if ctx not in _FASTING_CTX:
                continue
            try:
                fasting.append(float(r.get("value")))
            except (TypeError, ValueError):
                continue
        if not fasting:
            return None
        return sum(fasting) / len(fasting)
    bg = next((s for s in stats if s.get("type") == "blood_glucose"), None)
    if bg is None:
        return None
    try:
        return float(bg.get("avg"))
    except (TypeError, ValueError):
        return None


def advisor_flags(
    stats: list[dict],
    glucose_readings: list[dict] | None = None,
) -> list[str]:
    """顾问侧标记。不进入 summary_text，也不发给客户。"""
    avg = _glucose_avg_for_flag(stats, glucose_readings)
    if avg is None or avg < _GLUCOSE_AVG_HIGH:
        return []
    return ["monthly_average_high"]


def generate_monthly_report(session, client: ClientProfile,
                            period: str) -> dict:
    """聚合客户当月数据 → 结构化月报 content dict（不直接入库）"""
    start, end = _period_bounds(period)

    records = session.scalars(
        select(HealthRecord).where(
            HealthRecord.client_id == client.id,
            HealthRecord.created_at >= start,
            HealthRecord.created_at < end,
        )
    ).all()

    # 指标按 type 分组
    buckets: dict[str, list[float]] = {}
    contexts: dict[str, set] = {}
    glucose_readings: list[dict] = []
    checkin_days: set[str] = set()
    for rec in records:
        if rec.created_at is not None:
            checkin_days.add(rec.created_at.astimezone(
                timezone(timedelta(hours=8))).strftime("%Y-%m-%d"))
        for m in (rec.metrics or []):
            t = m.get("type")
            try:
                v = float(m.get("value"))
            except (TypeError, ValueError):
                continue
            buckets.setdefault(t, []).append(v)
            if m.get("context"):
                contexts.setdefault(t, set()).add(m["context"])
            if t == "blood_glucose":
                glucose_readings.append({
                    "value": v,
                    "context": m.get("context") or "",
                })

    stats: list[dict] = []
    for t, vals in buckets.items():
        if t not in _LABELS:
            continue
        stats.append({
            "type": t,
            "label": _LABELS[t],
            "unit": _UNITS.get(t, (vals and "") or ""),
            "count": len(vals),
            "avg": round(sum(vals) / len(vals), 2),
            "min": round(min(vals), 2),
            "max": round(max(vals), 2),
            "context": "/".join(sorted(contexts.get(t, set()))) or "",
        })
    stats.sort(key=lambda s: list(_LABELS).index(s["type"]))

    alerts_count = session.scalar(
        select(func.count(AlertLog.id)).where(
            AlertLog.external_userid == client.external_userid,
            AlertLog.created_at >= start,
            AlertLog.created_at < end,
        )
    ) or 0

    trend = _trend_text(stats)
    summary_text = (
        f"{period} 月度健康小结：共打卡 {len(checkin_days)} 天、记录 "
        f"{len(records)} 条，触发告警 {alerts_count} 次。{trend}\n"
        f"本小结由 AI 依据您的打卡数据初步生成，仅供参考，不替代医生诊断。"
    )

    # 数据缺失率（图载特性 v2.1.3）：打卡缺失率 = 1 - 当月打卡天数/当月天数
    # 缺失率 > 50% 视为数据不足以支撑结论，月报正文加降级水印。
    days_in_month = (end - start).days
    missing_rate = round(1 - (len(checkin_days) / days_in_month), 3) \
        if days_in_month else 1.0
    degraded = missing_rate > 0.5
    if degraded:
        pct = round(missing_rate * 100)
        watermark = (
            f"⚠️ 数据缺失提醒：本月打卡缺失率 {pct}% 已超过 50%"
            f"（打卡 {len(checkin_days)}/{days_in_month} 天）。"
            f"数据量不足以支撑趋势结论，本健康小结仅供参考，"
            f"建议引导客户补齐打卡后再确认发布。")
    else:
        watermark = ""

    return {
        "period": period,
        "days_in_month": days_in_month,
        "checkin_days": len(checkin_days),
        "missing_rate": missing_rate,
        "degraded": degraded,
        "watermark": watermark,
        "total_records": len(records),
        "alerts_count": int(alerts_count),
        "stats": stats,
        "summary_text": summary_text,
        "advisor_flags": advisor_flags(stats, glucose_readings),
    }


def build_draft(session, client: ClientProfile, period: str,
                reviewer: Optional[str] = None) -> MonthlyReportDraft:
    """生成并落库一条月报草稿（status=draft）。已有有效待审则返回原行。"""
    from shared.utils.workbench_foundation import find_active_report_draft
    active = find_active_report_draft(
        session, MonthlyReportDraft, client.id, period)
    if active is not None:
        return active
    content = generate_monthly_report(session, client, period)
    draft = MonthlyReportDraft(
        client_id=client.id, period=period, status="draft",
        content=content, reviewer=reviewer)
    session.add(draft)
    session.commit()
    session.refresh(draft)
    return draft


def compute_missing(period: str, checkin_days: int) -> dict:
    """图载 v2.1.3 特性：数据缺失率（打卡缺失率）。

    缺失率 = 1 - 当月打卡天数 / 当月天数。> 50% 视为数据不足，
    返回降级水印文案（degraded=True）。恰好 50% 不降级（严格 > 50%）。
    """
    start, end = _period_bounds(period)
    days_in_month = (end - start).days
    missing_rate = round(1 - (checkin_days / days_in_month), 3) \
        if days_in_month else 1.0
    degraded = missing_rate > 0.5
    if degraded:
        pct = round(missing_rate * 100)
        watermark = (
            f"⚠️ 数据缺失提醒：本月打卡缺失率 {pct}% 已超过 50%"
            f"（打卡 {checkin_days}/{days_in_month} 天）。"
            f"数据量不足以支撑趋势结论，本健康小结仅供参考，"
            f"建议引导客户补齐打卡后再确认发布。")
    else:
        watermark = ""
    return {
        "days_in_month": days_in_month,
        "missing_rate": missing_rate,
        "degraded": degraded,
        "watermark": watermark,
    }
