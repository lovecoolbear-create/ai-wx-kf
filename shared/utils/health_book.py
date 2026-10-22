"""个人健康本视图模型：客户自己的客观打卡记录（health_record）为主。

2026-10-11 线上：/h5/me 只读 shadow_data（会话存档抽取），KF 主通道记下的
饮食/指标/运动从来不显示；「我最近怎么样」吃 10-02 的滚动摘要 + 空近窗，
于是说「近窗暂无比摘要更新的明细」。本模块把 health_record 变成健康本条目，
并给出摘要是否过期的判定。

权限清单：只放客观记录。不放方案依从、顾问草稿、AI 点评。
"""
from __future__ import annotations

import re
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
            for k in ("distance_text", "duration_text", "measured_at"):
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


def _as_naive_utc(dt: datetime) -> datetime:
    if dt.tzinfo is not None:
        return dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt


def _beijing_today(today: Optional[datetime] = None):
    from datetime import date as date_cls
    if isinstance(today, date_cls) and not isinstance(today, datetime):
        return today
    if isinstance(today, datetime):
        return (_as_naive_utc(today) + _CST).date()
    return (_utcnow() + _CST).date()


def group_meals_by_day(meals: Iterable[dict], *,
                       today: Optional[datetime] = None) -> list[dict]:
    """把饮食条目按北京日历日分组。新的一天在前；同一天内从早到晚。

    无时间的条目归到最后一组。day 为 YYYY-MM-DD（无时间则为空串）。
    """
    from datetime import date as date_cls, timedelta as td
    today_d = _beijing_today(today)
    buckets: dict[str, list] = {}
    for m in meals or []:
        if not isinstance(m, dict):
            continue
        at = m.get("at")
        if isinstance(at, datetime):
            day = (_as_naive_utc(at) + _CST).date().isoformat()
        else:
            day = ""
        buckets.setdefault(day, []).append(m)

    def _sort_at(item: dict):
        at = item.get("at")
        if isinstance(at, datetime):
            return (0, _as_naive_utc(at))
        return (1, datetime.min)

    days = sorted((d for d in buckets if d), reverse=True)
    if "" in buckets:
        days.append("")
    out = []
    for day in days:
        items = sorted(buckets[day], key=_sort_at)
        if not day:
            label = "更早提到"
        else:
            d = date_cls.fromisoformat(day)
            if d == today_d:
                label = "今天"
            elif d == today_d - td(days=1):
                label = "昨天"
            else:
                label = d.strftime("%m-%d")
        out.append({"day": day, "label": label, "items": items})
    return out


def shadow_meals_as_entries(shadow_meals: Iterable[dict],
                            existing_texts: Iterable[str]) -> list[dict]:
    """聊天抽取的饮食，补进按天分组；与打卡菜名重复的不再列一次。"""
    seen = [str(t).strip() for t in existing_texts if str(t).strip()]
    out: list[dict] = []
    for m in shadow_meals or []:
        if not isinstance(m, dict):
            continue
        text = str(m.get("text") or "").strip()
        if not text or _meal_text_dup(text, seen):
            continue
        at = _parse(m.get("recorded_at"))
        out.append({
            "at": at,
            "time": _cst_label(at) if at else "",
            "meal": str(m.get("time") or "").strip(),
            "text": text,
            "note": "",
            "edited": False,
        })
        seen.append(text)
    return out


def _meal_text_dup(text: str, seen: list[str]) -> bool:
    for other in seen:
        if text == other:
            return True
        short, long = (text, other) if len(text) <= len(other) else (other, text)
        if len(short) >= 2 and short in long:
            return True
    return False


_TODAY_LABEL = {
    "yes": "已吃",
    "no": "未吃",
    # 监督日内还没打卡。不写成「还没说」——那会被看成方案没起名。
    "not_yet": "",
    "unknown": "说不清",
    "no_plan": "今天没有要跟的方案",
    "paused": "方案已暂停",
    "not_started": "方案还没开始",
    "ended": "方案已结束",
}

# 表单空态 / 依从占位，不能当客户看到的方案名。
_BAN_DISPLAY = frozenset({"还没说", "未命名", "暂无", "待填写"})
# 多个补剂名用「、」接；再长就收成「{首名}等」，免得 22px 大字铺成一整段。
_DISPLAY_JOIN_MAX = 12
# 库里的试验标题。客户侧改用品名，闲聊里也不要复述。
_INTERNAL_TITLE_RE = re.compile(
    r"e2e|测试|内部|(?<![A-Za-z])test(?![A-Za-z])",
    re.IGNORECASE,
)


def looks_internal_plan_title(title: str) -> bool:
    """E2E / 测试 / test / 内部码 这类不是给客户看的方案名。"""
    return bool(_INTERNAL_TITLE_RE.search((title or "").strip()))


def _public_item_names(items) -> list[str]:
    names: list[str] = []
    for it in items or []:
        if isinstance(it, dict):
            name = str(it.get("name") or "").strip()
        else:
            name = str(getattr(it, "name", "") or "").strip()
        if not name or name in _BAN_DISPLAY or looks_internal_plan_title(name):
            continue
        names.append(name)
    return names


def customer_plan_label(title: str, items=None) -> str | None:
    """客户可见方案名。人话标题优先；内部代号让位给品名（如鱼油）。

    没有能给客户看的名字时返回 None。打卡回执不走这里。
    """
    raw = (title or "").strip()
    if raw and raw not in _BAN_DISPLAY and not looks_internal_plan_title(raw):
        return raw
    names = _public_item_names(items)
    if len(names) == 1:
        return names[0]
    if len(names) > 1:
        joined = "、".join(names)
        if len(joined) > _DISPLAY_JOIN_MAX:
            return f"{names[0]}等"
        return joined
    return None


def plan_display_name(plan) -> str:
    """客户可见方案名：人话标题 → 补剂名 → 「今日补剂」。

    不读 plan.notes，也不读条目 note（顾问内部）。
    title 或补剂名若是禁词（还没说 / 未命名 / 暂无 / 待填写）则跳过。
    标题像内部代号（E2E / 测试 / test / 内部码）时也跳过，改用品名。
    """
    if plan is None:
        return "今日补剂"
    return customer_plan_label(
        str(getattr(plan, "title", "") or ""),
        getattr(plan, "items", None) or [],
    ) or "今日补剂"


def today_eat_status(plan, adherence: Optional[str], *,
                     today: Optional[datetime] = None) -> dict:
    """「今日该吃」只读一瞥。不写打卡。

    code: yes | no | not_yet | unknown | no_plan | paused | not_started | ended
    display_name: 客户看见的方案名（大字）。title 是库里的原标题，可为空或禁词。
    label: 次要依从提示。not_yet 为空，不写「还没说」。
    show_items 仅在方案当天确实要跟时为真，避免把还没开始的方案说成今天该吃。
    """
    today_d = _beijing_today(today)
    title = ""
    items: list[dict] = []
    if plan is not None:
        title = str(getattr(plan, "title", "") or "").strip()
        for it in (getattr(plan, "items", None) or []):
            if not isinstance(it, dict):
                continue
            name = str(it.get("name") or "").strip()
            if not name:
                continue
            items.append({
                "name": name,
                "dose": str(it.get("dose") or "").strip(),
                "timing": str(it.get("timing") or "").strip(),
            })
    status = str(getattr(plan, "status", "") or "") if plan is not None else ""
    starts = getattr(plan, "starts_on", None) if plan is not None else None
    if plan is None or status not in ("active", "paused"):
        code = "no_plan"
    elif status == "paused":
        code = "paused"
    else:
        from persistence.repositories import PlanRepository
        if PlanRepository.supervising_on(plan, today_d):
            adh = str(adherence or "").strip().lower()
            if adh == "yes":
                code = "yes"
            elif adh == "no":
                code = "no"
            elif adh == "unknown":
                code = "unknown"
            else:
                code = "not_yet"
        elif starts is not None and today_d < starts:
            code = "not_started"
        else:
            code = "ended"
    label = _TODAY_LABEL[code]
    if code == "not_started" and starts is not None:
        label = f"方案 {starts.isoformat()} 开始"
    return {
        "code": code,
        "label": label,
        "title": title,
        "display_name": plan_display_name(plan),
        "items": items,
        "show_items": code in ("yes", "no", "not_yet", "unknown"),
        "starts_on": starts.isoformat() if starts is not None else "",
    }


def relative_label(entry: dict) -> str:
    name = str(entry.get("name") or "").strip()
    relation = str(entry.get("relation") or "").strip()
    if relation and name:
        return f"{relation}·{name}"
    if name:
        return name
    if relation:
        return relation
    return f"亲属{entry.get('slot') or ''}"


def _slot_of(entry) -> Optional[int]:
    raw = entry.get("slot") if isinstance(entry, dict) else getattr(entry, "slot", None)
    try:
        slot = int(raw or 0)
    except (TypeError, ValueError):
        return None
    return slot if slot >= 1 else None


def _field(entry, key: str):
    if isinstance(entry, dict):
        return entry.get(key)
    return getattr(entry, key, None)


def merge_relative_slots(shadow_rels: Iterable[dict] | None,
                         profiles: Iterable | None = None) -> list[dict]:
    """本人名下的亲属档：shadow_data.relatives 与 relative_profile 按 slot 合并。

    不接受别人的 external_userid。profile_id 用来把体检报告挂回这一位。
    """
    by: dict[int, dict] = {}
    for raw in shadow_rels or []:
        if not isinstance(raw, dict):
            continue
        slot = _slot_of(raw)
        if slot is None:
            continue
        row = dict(raw)
        row["slot"] = slot
        by[slot] = row
    for prof in profiles or []:
        slot = _slot_of(prof)
        if slot is None:
            continue
        cur = by.get(slot) or {"slot": slot}
        for key in ("relation", "name", "age", "gender"):
            if cur.get(key) in (None, "") and _field(prof, key) not in (None, ""):
                cur[key] = _field(prof, key)
        pid = _field(prof, "id")
        if pid is not None:
            cur["profile_id"] = pid
        cur["slot"] = slot
        by[slot] = cur
    return [by[s] for s in sorted(by)]


def _who_slot(who: str) -> Optional[int]:
    """self / 空 / 无法识别 → None（本人）。r1、rel:2、slot-1 取 slot。"""
    raw = (who or "").strip().lower()
    if raw in ("", "self", "me", "mine", "我", "我的"):
        return None
    token = raw
    for prefix in ("relative", "slot", "rel", "r"):
        if token.startswith(prefix):
            token = token[len(prefix):].lstrip(":-_")
            break
    if token.isdigit():
        slot = int(token)
        return slot if slot >= 1 else None
    return None


def resolve_book_person(who: str, relatives: Iterable[dict] | None) -> dict:
    """签名链接的主人在自己的档案之间切换。对不上的 who 回到本人，不查别人。"""
    rels = merge_relative_slots(relatives)
    options = [{
        "key": "self", "kind": "self", "slot": None,
        "label": "我", "relative": None,
    }]
    for r in rels:
        slot = int(r["slot"])
        options.append({
            "key": f"r{slot}", "kind": "relative", "slot": slot,
            "label": relative_label(r), "relative": r,
        })
    slot = _who_slot(who)
    selected = options[0]
    if slot is not None:
        for opt in options:
            if opt["slot"] == slot:
                selected = opt
                break
    return {
        "selected": selected,
        "options": options,
        "has_relatives": len(options) > 1,
    }
