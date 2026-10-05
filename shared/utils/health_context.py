"""客户健康上下文：档案 + 打卡/指标摘要（纯代码统计，不过 LLM）

给理解层每次作答用：数字只来自 health_record / 档案 / 方案，禁止模型口算或编造。
"""
from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

_CN = timezone(timedelta(hours=8))

_METRIC_LABEL = {
    "blood_glucose": "血糖",
    "blood_pressure": "血压",
    "weight": "体重",
    "heart_rate": "心率",
    "sleep_duration": "睡眠时长",
    "body_temperature": "体温",
    "blood_lipid_tc": "总胆固醇",
    "blood_lipid_tg": "甘油三酯",
    "blood_lipid_hdl": "HDL",
    "blood_lipid_ldl": "LDL",
    "hba1c": "糖化血红蛋白",
    "uric_acid": "尿酸",
}

_UNIT = {
    "blood_glucose": "mmol/L",
    "weight": "kg",
    "heart_rate": "次/分",
    "sleep_duration": "小时",
    "body_temperature": "℃",
    "blood_lipid_tc": "mmol/L",
    "blood_lipid_tg": "mmol/L",
    "blood_lipid_hdl": "mmol/L",
    "blood_lipid_ldl": "mmol/L",
    "hba1c": "%",
    "uric_acid": "μmol/L",
}


def _as_naive_utc(dt) -> Optional[datetime]:
    if dt is None:
        return None
    if getattr(dt, "tzinfo", None) is not None:
        return dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt


def _bj_date(dt) -> str:
    naive = _as_naive_utc(dt)
    if naive is None:
        return ""
    return naive.replace(tzinfo=timezone.utc).astimezone(_CN).strftime("%Y-%m-%d")


REVOKED_MARK = "[已撤销]"


def is_revoked_record(record) -> bool:
    """软删记录：raw_text 带撤销标记。饮食/运动不能只清 metrics 就当还在。"""
    raw = getattr(record, "raw_text", None) or ""
    return str(raw).startswith(REVOKED_MARK)


def _fmt(v) -> str:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return str(v)
    return str(int(f)) if f == int(f) else f"{f:.1f}"


def _metric_stats(values: list[tuple[datetime, float]]) -> dict:
    nums = [v for _, v in values]
    latest_at, latest = values[-1]
    return {
        "count": len(nums),
        "latest": _fmt(latest),
        "latest_on": _bj_date(latest_at),
        "avg": _fmt(sum(nums) / len(nums)),
        "min": _fmt(min(nums)),
        "max": _fmt(max(nums)),
        "unit": "",
    }


def build_health_context(profile, records: list, plan=None,
                         today_adh: Optional[str] = None,
                         now: Optional[datetime] = None) -> dict[str, Any]:
    """汇总档案 + 近期打卡，供理解层 client_context.health 使用。"""
    now = now or datetime.now(_CN)
    today = now.date()
    window_days = 90
    # list_since 已是升序；这里再按时间排一次，避免调用方打乱后 [0] 又不是最近一餐
    recs = sorted(
        list(records or []),
        key=lambda r: _as_naive_utc(getattr(r, "created_at", None)) or datetime.min,
    )

    by_type: dict[str, list[tuple[datetime, float]]] = defaultdict(list)
    bp_pairs: list[tuple[datetime, float, float]] = []
    recent_lines: list[str] = []
    diet_items: list[str] = []
    newest_diet_at = None
    adh_yes = adh_no = 0
    days_with_record: set[str] = set()

    for r in recs:
        if is_revoked_record(r):
            continue
        created = _as_naive_utc(getattr(r, "created_at", None)) or datetime.utcnow()
        day = _bj_date(created)
        days_with_record.add(day)
        adh = getattr(r, "adherence", None)
        if adh == "yes":
            adh_yes += 1
        elif adh == "no":
            adh_no += 1

        mets = list(getattr(r, "metrics", None) or [])
        sys_v = dia_v = None
        parts = []
        for m in mets:
            t = (m.get("type") or "").strip()
            if not t or t == "other":
                continue
            try:
                val = float(m.get("value"))
            except (TypeError, ValueError):
                continue
            ctx = m.get("context")
            if t in ("blood_pressure_sys", "systolic"):
                sys_v = val
                continue
            if t in ("blood_pressure_dia", "diastolic"):
                dia_v = val
                continue
            if t == "blood_pressure":
                # 单值血压：当作收缩压，等同条舒张再配对
                if sys_v is None:
                    sys_v = val
                else:
                    dia_v = val
                continue
            by_type[t].append((created, val))
            extra = f"（{ctx}）" if ctx else ""
            parts.append(f"{_METRIC_LABEL.get(t, t)}{_fmt(val)}{extra}")

        if sys_v is not None and dia_v is not None:
            bp_pairs.append((created, sys_v, dia_v))
            parts.append(f"血压{int(sys_v)}/{int(dia_v)}")
        elif sys_v is not None:
            parts.append(f"血压{int(sys_v)}")

        for d in (getattr(r, "diet", None) or []):
            name = (d.get("item") or d.get("name") or "").strip()
            note = (d.get("note") or "").strip()
            if name and note:
                name = f"{name}（{note}）"
            if name:
                diet_items.append(name)
                newest_diet_at = created
                parts.append(f"饮食:{name}")
        for e in (getattr(r, "exercise", None) or []):
            act = (e.get("activity") or "").strip()
            feel = (e.get("feeling") or "").strip()
            if act and feel:
                parts.append(f"运动:{act}（{feel}）")
            elif act:
                parts.append(f"运动:{act}")
        if adh:
            parts.append(f"方案:{'已吃' if adh == 'yes' else ('未吃' if adh == 'no' else adh)}")
        if parts:
            recent_lines.append(f"{day} " + "；".join(parts[:6]))

    metrics_out = {}
    for t, series in by_type.items():
        series.sort(key=lambda x: x[0])
        st = _metric_stats(series)
        st["unit"] = _UNIT.get(t, "")
        st["label"] = _METRIC_LABEL.get(t, t)
        metrics_out[t] = st

    if bp_pairs:
        bp_pairs.sort(key=lambda x: x[0])
        syss = [a for _, a, _ in bp_pairs]
        dias = [b for _, _, b in bp_pairs]
        last_at, ls, ld = bp_pairs[-1]
        metrics_out["blood_pressure"] = {
            "count": len(bp_pairs),
            "latest": f"{int(ls)}/{int(ld)}",
            "latest_on": _bj_date(last_at),
            "avg": f"{_fmt(sum(syss)/len(syss))}/{_fmt(sum(dias)/len(dias))}",
            "min": f"{int(min(syss))}/{int(min(dias))}",
            "max": f"{int(max(syss))}/{int(max(dias))}",
            "unit": "mmHg",
            "label": "血压",
        }

    plan_items = []
    plan_title = None
    plan_window = None
    if plan is not None:
        plan_title = getattr(plan, "title", None)
        so = getattr(plan, "starts_on", None)
        eo = getattr(plan, "ends_on", None)
        plan_window = f"{so or '未设'} ～ {eo or '不限期'}"
        for it in (getattr(plan, "items", None) or []):
            name = (it.get("name") or "").strip()
            if name:
                plan_items.append({
                    "name": name,
                    "dose": it.get("dose") or "",
                    "timing": it.get("timing") or "",
                })

    # 近 7 / 30 天打卡天数
    def _days_in(n: int) -> int:
        cutoff = (today - timedelta(days=n - 1)).isoformat()
        return sum(1 for d in days_with_record if d >= cutoff)

    health = {
        "as_of": today.isoformat(),
        "window_days": window_days,
        "record_count": len(recs),
        "checkin_days_7": _days_in(7),
        "checkin_days_30": _days_in(30),
        "today_adherence": today_adh,
        "adherence_in_window": {"yes": adh_yes, "no": adh_no},
        "metrics": metrics_out,
        # 最新在前、去重后最多 12 条。list_since 是升序，dict.fromkeys 会把
        # 最先出现的旧餐留在 [0]；追问「这顿」和模型都把 [0] 当最近一餐。
        "recent_diet": list(dict.fromkeys(reversed(diet_items)))[:12],
        # 最新一条饮食的时间，供追问时和会话餐评比新旧
        "recent_diet_at": (
            newest_diet_at.replace(tzinfo=timezone.utc).isoformat()
            if newest_diet_at is not None else None
        ),
        # 最新在前，最多 18 条。旧实现 [:18] 留的是窗口里最早的几天。
        "recent_timeline": list(reversed(recent_lines[-18:])),
        "plan": {
            "title": plan_title,
            "window": plan_window,
            "items": plan_items,
        } if plan_items or plan_title else None,
        "note": (
            "以上数字由系统从打卡记录统计，回答客户关于自己数据的问题时"
            "只能引用这里出现的数字；没有的指标就说尚未记录，禁止编造。"
            "recent_diet 与 recent_timeline 都按时间新到旧排列，第一条是最近一餐或最近一条记录。"
        ),
    }
    return health


def profile_block(profile) -> dict[str, Any]:
    return {
        "age": getattr(profile, "age", None),
        "gender": getattr(profile, "gender", None),
        "tags": list(getattr(profile, "tags", None) or []),
        "meds": list(getattr(profile, "meds", None) or []),
        "profile_completeness": getattr(profile, "profile_completeness", 0),
    }
