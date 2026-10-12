"""个人健康本视图模型：客户自己的客观打卡记录（health_record）为主。

2026-10-11 线上：/h5/me 只读 shadow_data（会话存档抽取），KF 主通道记下的
饮食/指标/运动从来不显示；「我最近怎么样」吃 10-02 的滚动摘要 + 空近窗，
于是说「近窗暂无比摘要更新的明细」。本模块把 health_record 变成健康本条目，
并给出摘要是否过期的判定。

权限清单：只放客观记录。不放方案依从、顾问草稿、AI 点评。
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, Iterable, Optional

from shared.utils.health_context import is_revoked_record

WINDOW_DAYS = 14
_CST = timedelta(hours=8)

_MEAL_CN = {"breakfast": "早餐", "lunch": "午餐", "dinner": "晚餐", "snack": "加餐"}
_METRIC_CN = {
    "blood_glucose": "血糖", "blood_pressure": "血压",
    "blood_pressure_sys": "收缩压", "blood_pressure_dia": "舒张压",
    "weight": "体重", "heart_rate": "心率", "sleep_duration": "睡眠时长",
    "body_temperature": "体温", "body_fat_rate": "体脂率", "bmi": "BMI",
}
_ITEM_MAX = 40


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _cst_label(dt: Optional[datetime]) -> str:
    if dt is None:
        return ""
    return (dt + _CST).strftime("%m-%d %H:%M")


def _short(s: str, n: int = _ITEM_MAX) -> str:
    s = (s or "").strip().replace("\n", " ")
    return s if len(s) <= n else s[: n - 1] + "…"


def meal_entry_text(d: dict) -> str:
    """一餐的展示文字：优先菜名清单，其次短 item；长识图描述截断。"""
    foods = d.get("foods")
    if isinstance(foods, list) and foods:
        return "、".join(str(f) for f in foods if str(f).strip())
    item = str(d.get("item") or "")
    amount = str(d.get("amount_text") or "").strip()
    txt = _short(item)
    if amount and amount not in txt and amount != "未吃":
        txt = f"{txt}（{amount}）"
    return txt


def build_health_book(records: Iterable[Any], shadow: dict | None = None, *,
                      now: Optional[datetime] = None,
                      days: int = WINDOW_DAYS) -> dict:
    """records: HealthRecord（任意顺序）。返回按时间倒序的条目。"""
    now = now or _utcnow()
    cutoff = now - timedelta(days=days)
    meals: list[dict] = []
    metrics: list[dict] = []
    exercise: list[dict] = []
    newest: Optional[datetime] = None
    for r in records or []:
        if is_revoked_record(r):
            continue
        at = getattr(r, "created_at", None)
        if at is None or at < cutoff:
            continue
        edited = getattr(r, "edited_at", None)
        touched = max(at, edited) if edited else at
        has_obj = False
        for d in (getattr(r, "diet", None) or []):
            if not isinstance(d, dict):
                continue
            text = meal_entry_text(d)
            if not text:
                continue
            note = str(d.get("note") or "").strip()
            meals.append({
                "at": at, "time": _cst_label(at),
                "meal": _MEAL_CN.get(str(d.get("meal") or ""), ""),
                "text": text,
                "note": note,
                "edited": bool(edited),
                "record_id": getattr(r, "id", None),
            })
            has_obj = True
        for m in (getattr(r, "metrics", None) or []):
            if not isinstance(m, dict) or m.get("value") is None:
                continue
            ty = str(m.get("type") or "")
            metrics.append({
                "at": at, "time": _cst_label(at),
                "type": ty, "label": _METRIC_CN.get(ty, ty),
                "value": m.get("value"), "unit": m.get("unit") or "",
                "context": m.get("context") or "",
            })
            has_obj = True
        for e in (getattr(r, "exercise", None) or []):
            if not isinstance(e, dict):
                continue
            bits = [str(e.get("activity") or "运动")]
            for k in ("distance_text", "duration_text"):
                if e.get(k):
                    bits.append(str(e[k]))
            exercise.append({"at": at, "time": _cst_label(at), "text": " · ".join(bits)})
            has_obj = True
        # 只有方案依从的记录不进健康本（权限清单：不放方案）
        if has_obj and (newest is None or touched > newest):
            newest = touched
    key = lambda x: x["at"]  # noqa: E731
    meals.sort(key=key, reverse=True)
    metrics.sort(key=key, reverse=True)
    exercise.sort(key=key, reverse=True)
    shadow = shadow or {}
    return {
        "window_days": days,
        "meals": meals,
        "metrics": metrics,
        "exercise": exercise,
        "emotion": list(shadow.get("emotion") or []),
        "lifestyle": list(shadow.get("lifestyle") or []),
        "safety": list(shadow.get("safety") or []),
        "newest_record_at": newest,
    }


def records_as_shadow(book: dict) -> dict:
    """把健康本条目转成 howami 近窗能吃的 shadow 形状（带 recorded_at）。"""
    def iso(dt): return dt.isoformat(timespec="seconds") if dt else None
    meals = []
    for m in reversed(book.get("meals") or []):
        head = f"{m['time']} {m['meal']}".strip()
        meals.append({"text": f"{head} {m['text']}".strip(), "recorded_at": iso(m["at"])})
    vitals = []
    for v in reversed(book.get("metrics") or []):
        vitals.append({"type": v["type"], "name": v["label"], "value": v["value"],
                       "unit": v["unit"], "recorded_at": iso(v["at"])})
    exercise = []
    for e in reversed(book.get("exercise") or []):
        exercise.append({"activity": e["text"], "recorded_at": iso(e["at"])})
    return {"meals": meals, "vitals": vitals, "exercise": exercise}


def merge_shadow(shadow: dict | None, extra: dict) -> dict:
    out = {k: list(v) for k, v in dict(shadow or {}).items() if isinstance(v, list)}
    for k in ("vitals", "meals", "exercise", "safety", "emotion", "lifestyle"):
        out.setdefault(k, [])
    for k, items in (extra or {}).items():
        out.setdefault(k, [])
        out[k] = list(out[k]) + list(items)
    return out


def _parse(ts) -> Optional[datetime]:
    if isinstance(ts, datetime):
        return ts.replace(tzinfo=None)
    if not ts or not isinstance(ts, str):
        return None
    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00")).replace(tzinfo=None)
    except ValueError:
        return None


def summary_is_stale(summary: dict | None, newest_record_at: Optional[datetime], *,
                     now: Optional[datetime] = None,
                     window_days: int = WINDOW_DAYS) -> bool:
    """滚动摘要过期：比最新记录旧，或已超出它自称的「近 N 天」窗口。"""
    if not summary or not str(summary.get("text") or "").strip():
        return False
    now = now or _utcnow()
    upd = _parse(summary.get("updated_at"))
    if upd is None:
        return True
    win = int(summary.get("window_days") or window_days)
    if upd < now - timedelta(days=win):
        return True
    return bool(newest_record_at and newest_record_at > upd)


def draft_is_stale(draft_created_at: Optional[datetime],
                   newest_record_at: Optional[datetime]) -> bool:
    return bool(draft_created_at and newest_record_at
                and newest_record_at > draft_created_at)
