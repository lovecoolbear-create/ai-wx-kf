"""影子档案体征 → 趋势序列与 SVG（侧边栏一屏用）。

输入为 ClientProfile.shadow_data['vitals'] 条目（含 type/value/unit/recorded_at）。
血压 "138/86" 拆成 sys/dia；与 Path-KF HealthRecord 解耦。
"""
from __future__ import annotations

import html
import math
import re
from datetime import datetime, timezone
from typing import Optional

LABELS = {
    "blood_pressure_sys": "收缩压",
    "blood_pressure_dia": "舒张压",
    "blood_pressure": "血压",
    "blood_sugar": "血糖",
    "blood_glucose": "血糖",
    "weight": "体重",
    "heart_rate": "心率",
    "temperature": "体温",
}


def fmt_num(v) -> str:
    if v is None:
        return ""
    if isinstance(v, float):
        r = round(v, 2)
        if r.is_integer():
            return str(int(r))
        return f"{r:.2f}".rstrip("0").rstrip(".")
    return str(v)


def _parse_ts(v: dict) -> datetime:
    raw = v.get("recorded_at") or v.get("time") or ""
    if isinstance(raw, datetime):
        return raw
    s = str(raw).strip()
    if s:
        try:
            return datetime.fromisoformat(s.replace("Z", "+00:00"))
        except ValueError:
            pass
    return datetime.now(timezone.utc)


def _as_float(text: str) -> Optional[float]:
    m = re.search(r"-?\d+(?:\.\d+)?", str(text or ""))
    if not m:
        return None
    try:
        return float(m.group(0))
    except ValueError:
        return None


def build_shadow_vital_series(
    vitals: list[dict],
) -> dict[str, list[tuple[datetime, float]]]:
    """把 shadow vitals 聚成时间序列（升序）。"""
    series: dict[str, list[tuple[datetime, float]]] = {}
    for v in vitals or []:
        ty = str(v.get("type") or "other")
        if ty == "other":
            continue
        ts = _parse_ts(v)
        raw = str(v.get("value") or "").strip()
        if ty == "blood_pressure" and "/" in raw:
            parts = raw.split("/", 1)
            sys_v, dia_v = _as_float(parts[0]), _as_float(parts[1])
            if sys_v is not None:
                series.setdefault("blood_pressure_sys", []).append((ts, sys_v))
            if dia_v is not None:
                series.setdefault("blood_pressure_dia", []).append((ts, dia_v))
            continue
        num = _as_float(raw)
        if num is None:
            continue
        key = "blood_glucose" if ty == "blood_sugar" else ty
        series.setdefault(key, []).append((ts, num))
    for k in series:
        series[k].sort(key=lambda x: x[0])
    return series


def render_trend_svg(
    points: list[tuple[datetime, float]],
    label: str,
    extra: list | None = None,
) -> str:
    if not points:
        return ""
    all_series = [(label, points, "#2c5f4a")] + (extra or [])
    all_vals = [
        v for _, pts, _ in all_series for _, v in pts
        if v is not None and math.isfinite(v)
    ]
    if not all_vals:
        return ""
    min_v, max_v = min(all_vals), max(all_vals)
    pad = (max_v - min_v) * 0.12 or max(abs(max_v) * 0.1, 1)
    min_y, max_y = min_v - pad, max_v + pad
    if min_y == max_y:
        min_y, max_y = min_y - 1, max_y + 1

    w, h = 260, 110
    ml, mr, mt, mb = 34, 12, 14, 20
    gw, gh = w - ml - mr, h - mt - mb
    t0, t1 = points[0][0], points[-1][0]
    dt = max((t1 - t0).total_seconds(), 1)

    def sx(ts: datetime) -> float:
        return ml + ((ts - t0).total_seconds() / dt) * gw

    def sy(v: float) -> float:
        return mt + gh - ((v - min_y) / (max_y - min_y)) * gh

    grid = "".join(
        f'<line x1="{ml}" y1="{mt + gh * i / 4}" x2="{w - mr}" '
        f'y2="{mt + gh * i / 4}" stroke="#e8e2d9" stroke-width="1"/>'
        for i in range(5)
    )
    axis = (
        f'<line x1="{ml}" y1="{mt}" x2="{ml}" y2="{h - mb}" stroke="#a89f94"/>'
        f'<line x1="{ml}" y1="{h - mb}" x2="{w - mr}" y2="{h - mb}" stroke="#a89f94"/>'
    )
    y_labs = "".join(
        f'<text x="{ml - 4}" y="{mt + gh * i / 4 + 3}" font-size="9" fill="#8a837a" '
        f'text-anchor="end">{fmt_num(min_y + (max_y - min_y) * (4 - i) / 4)}</text>'
        for i in range(5)
    )
    x_labs = (
        f'<text x="{ml}" y="{h - mb + 12}" font-size="9" fill="#8a837a">'
        f'{t0:%m-%d}</text>'
        f'<text x="{w - mr}" y="{h - mb + 12}" font-size="9" fill="#8a837a" '
        f'text-anchor="end">{t1:%m-%d}</text>'
    )

    lines = ""
    for lab, pts, color in all_series:
        if len(pts) == 1:
            x, y = sx(pts[0][0]), sy(pts[0][1])
            lines += f'<circle cx="{x}" cy="{y}" r="3" fill="{color}"/>'
        else:
            pts_svg = " ".join(f"{sx(ts)},{sy(v)}" for ts, v in pts)
            lines += (
                f'<polyline points="{pts_svg}" fill="none" stroke="{color}" '
                f'stroke-width="2" stroke-linecap="round" stroke-linejoin="round"/>'
            )
    leg = "".join(
        f'<span style="color:{c};font-size:11px;margin-right:8px">● {html.escape(l)}</span>'
        for l, _, c in all_series
    )
    avg = sum(all_vals) / len(all_vals)
    latest = points[-1][1]
    stats = (
        f"均值 {fmt_num(avg)} · 最高 {fmt_num(max_v)} · "
        f"最低 {fmt_num(min_v)} · 最近 {fmt_num(latest)}"
    )
    return (
        f'<div class="trend"><div class="trend-head">'
        f'<span class="label">{html.escape(label)}</span>{leg}</div>'
        f'<svg viewBox="0 0 {w} {h}" preserveAspectRatio="none">{grid}{axis}{lines}'
        f'{y_labs}{x_labs}</svg><div class="stat">{stats}</div></div>'
    )


def render_shadow_trend_charts(vitals: list[dict]) -> str:
    """按指标生成趋势卡片；无可用数值则空串。"""
    series = build_shadow_vital_series(vitals)
    if not series:
        return ""
    charts: list[str] = []
    sys_pts = series.pop("blood_pressure_sys", [])
    dia_pts = series.pop("blood_pressure_dia", [])
    if sys_pts or dia_pts:
        base = sys_pts if sys_pts else dia_pts
        extra = [("舒张压", dia_pts, "#8b5a2b")] if dia_pts else []
        charts.append(render_trend_svg(base, "血压", extra=extra))
    for ty, pts in series.items():
        charts.append(render_trend_svg(pts, LABELS.get(ty, ty)))
    if not charts:
        return ""
    return f'<div class="trend-grid">{"".join(charts)}</div>'
