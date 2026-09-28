"""健康成长曲线：从打卡记录聚合指标序列与依从日历（纯代码，零 LLM）

曲线只展示「记录到的变化」，不做因果归因。
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Optional

_CN = timezone(timedelta(hours=8))

METRIC_LABEL = {
    "blood_glucose": "血糖",
    "weight": "体重",
    "blood_pressure_sys": "收缩压",
    "blood_pressure_dia": "舒张压",
    "heart_rate": "心率",
}


def beijing_today(now: Optional[datetime] = None) -> datetime:
    now = now or datetime.now(_CN)
    if now.tzinfo is None:
        now = now.replace(tzinfo=_CN)
    return now.astimezone(_CN).replace(hour=0, minute=0, second=0, microsecond=0)


def resolve_period(range_key: str = "30d", plan_started_at: Optional[datetime] = None,
                   now: Optional[datetime] = None) -> tuple[datetime, str]:
    """返回 (since_utc_naive_or_aware, 中文标签)。

    range_key: 7d | 30d | plan | all
    plan 无开始时间时降级为 30d。
    """
    now = now or datetime.now(timezone.utc)
    key = (range_key or "30d").lower()
    if key == "7d":
        return now - timedelta(days=6), "近 7 天"
    if key == "all":
        return datetime(2000, 1, 1, tzinfo=timezone.utc), "全部记录"
    if key == "plan" and plan_started_at is not None:
        start = plan_started_at
        if start.tzinfo is None:
            start = start.replace(tzinfo=timezone.utc)
        return start, "方案执行期"
    return now - timedelta(days=29), "近 30 天"


def filter_records_since(records: list, since: datetime) -> list:
    if since.tzinfo is not None:
        since_cmp = since.replace(tzinfo=None) if (
            records and getattr(records[0], "created_at", None) is not None
            and getattr(records[0].created_at, "tzinfo", None) is None
        ) else since
    else:
        since_cmp = since
    out = []
    for r in records:
        ts = r.created_at
        if ts is None:
            continue
        if ts.tzinfo is not None and since_cmp.tzinfo is None:
            ts = ts.replace(tzinfo=None)
        elif ts.tzinfo is None and getattr(since_cmp, "tzinfo", None) is not None:
            since_cmp_local = since_cmp.replace(tzinfo=None)
            if ts >= since_cmp_local:
                out.append(r)
            continue
        if ts >= since_cmp:
            out.append(r)
    return out


def build_metric_series(records: list) -> dict[str, list[tuple[datetime, float]]]:
    """按指标聚合时间序列（升序）。血压拆 sys/dia。"""
    series: dict[str, list[tuple[datetime, float]]] = {}
    # 输入可能是倒序或乱序，统一按时间排
    ordered = sorted(
        (r for r in records if r.created_at),
        key=lambda r: r.created_at.replace(tzinfo=None)
        if r.created_at.tzinfo else r.created_at)
    for rec in ordered:
        bp_queue: list[float] = []
        for m in (rec.metrics or []):
            ty = m.get("type")
            v = m.get("value")
            if ty in ("blood_pressure_sys", "blood_pressure_dia") and v is not None:
                series.setdefault(ty, []).append((rec.created_at, float(v)))
            elif ty == "blood_pressure" and v is not None:
                bp_queue.append(float(v))
            elif ty == "other" or v is None:
                continue
            else:
                series.setdefault(ty, []).append((rec.created_at, float(v)))
        for i, val in enumerate(bp_queue):
            key = "blood_pressure_sys" if i % 2 == 0 else "blood_pressure_dia"
            series.setdefault(key, []).append((rec.created_at, val))
    return series


def build_adherence_by_day(records: list) -> list[tuple[str, str]]:
    """按北京时间日期聚合依从：返回 [(YYYY-MM-DD, yes|no|unknown), ...] 升序。

    同日多条时：有 yes 优先；否则取最新一条。
    """
    by_day: dict[str, list[tuple[datetime, str]]] = {}
    for r in records:
        adh = getattr(r, "adherence", None)
        if not adh or not r.created_at:
            continue
        ts = r.created_at
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=timezone.utc)
        day = ts.astimezone(_CN).strftime("%Y-%m-%d")
        by_day.setdefault(day, []).append((ts, adh))
    out = []
    for day in sorted(by_day):
        rows = sorted(by_day[day], key=lambda x: x[0])
        if any(a == "yes" for _, a in rows):
            out.append((day, "yes"))
        else:
            out.append((day, rows[-1][1]))
    return out


def adherence_summary(by_day: list[tuple[str, str]]) -> dict:
    yes = sum(1 for _, a in by_day if a == "yes")
    no = sum(1 for _, a in by_day if a == "no")
    unknown = sum(1 for _, a in by_day if a == "unknown")
    total = yes + no + unknown
    rate = round(100 * yes / total) if total else None
    return {"yes": yes, "no": no, "unknown": unknown, "total": total, "rate": rate}


def primary_metrics(series: dict) -> list[str]:
    """成长曲线优先展示的指标顺序（有数据才出）。"""
    order = ["weight", "blood_glucose", "blood_pressure_sys", "heart_rate"]
    return [k for k in order if series.get(k)]
