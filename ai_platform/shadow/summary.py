"""滚动档案摘要（ADR-004）：异步压摘要，在线只读摘要+近窗。

确定性压缩，不调大模型；写入 ClientProfile.profile_summary。
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Optional

from ai_platform.shadow.howami import WINDOW_DAYS, slice_recent

SUMMARY_VERSION = 1


def _utcnow_iso() -> str:
    return datetime.now(timezone.utc).replace(tzinfo=None).isoformat(timespec="seconds")


def build_profile_summary(
    shadow: dict,
    *,
    meds: list | None = None,
    days: int = WINDOW_DAYS,
) -> dict[str, Any]:
    """从影子档案压出滚动摘要（给人看短、给模型当默认上下文）。"""
    sliced = slice_recent(shadow or {}, days=days)
    vitals = sliced.get("vitals") or []
    meals = sliced.get("meals") or []
    exercise = sliced.get("exercise") or []
    safety = sliced.get("safety") or []
    emotion = sliced.get("emotion") or []
    lifestyle = sliced.get("lifestyle") or []
    meds = [str(m).strip() for m in (meds or []) if str(m).strip()]

    lines: list[str] = [f"近 {days} 天档案摘要："]
    stats: dict[str, Any] = {
        "vitals_n": len(vitals),
        "meals_n": len(meals),
        "exercise_n": len(exercise),
        "safety_n": len(safety),
        "emotion_n": len(emotion),
        "lifestyle_n": len(lifestyle),
        "meds_n": len(meds),
    }

    bp = [v for v in vitals if v.get("type") == "blood_pressure"]
    bg = [v for v in vitals if v.get("type") in ("blood_sugar", "blood_glucose")]
    wt = [v for v in vitals if v.get("type") == "weight"]

    if bp:
        last = bp[-1].get("value")
        stats["bp_n"] = len(bp)
        stats["bp_last"] = last
        lines.append(f"· 血压记录 {len(bp)} 次，最近 {last} mmHg。")
    if bg:
        last = bg[-1].get("value")
        stats["bg_n"] = len(bg)
        stats["bg_last"] = last
        lines.append(f"· 血糖记录 {len(bg)} 次，最近 {last} mmol/L。")
    if wt:
        last = wt[-1]
        stats["weight_last"] = last.get("value")
        lines.append(
            f"· 体重最近 {last.get('value')} {last.get('unit') or ''}".rstrip() + "。"
        )
    other_n = len(vitals) - len(bp) - len(bg) - len(wt)
    if other_n > 0:
        lines.append(f"· 其他体征 {other_n} 条。")

    if meals:
        samples = [str(m.get("text") or "") for m in meals[-3:] if m.get("text")]
        bit = "、".join(samples) if samples else f"{len(meals)} 条"
        lines.append(f"· 饮食随手记 {len(meals)} 条（如：{bit}）。")

    if exercise:
        acts = []
        for e in exercise[-3:]:
            a = str(e.get("activity") or "")
            if e.get("distance_text"):
                a = f"{a}{e['distance_text']}"
            elif e.get("duration_text"):
                a = f"{a}{e['duration_text']}"
            if a:
                acts.append(a)
        lines.append(
            f"· 运动 {len(exercise)} 次"
            + (f"（{'；'.join(acts)}）" if acts else "")
            + "。"
        )

    if safety:
        bits = [
            f"{s.get('kind') or ''}·{s.get('text') or ''}".strip("·")
            for s in safety[-5:]
        ]
        lines.append(f"· 已确认需留意：{'；'.join(bits)}。")
    if emotion:
        labs = [str(e.get("label") or "") for e in emotion[-5:] if e.get("label")]
        if labs:
            lines.append(f"· 情绪/状态：{'、'.join(labs)}。")
    if lifestyle:
        labs = [str(e.get("label") or "") for e in lifestyle[-5:] if e.get("label")]
        if labs:
            lines.append(f"· 生活场景：{'、'.join(labs)}。")
    if meds:
        lines.append(f"· 在服药（画像）：{'、'.join(meds[:8])}。")

    if len(lines) == 1:
        text = f"近 {days} 天还没有足够的体征/饮食/运动记录。"
    else:
        text = "\n".join(lines)

    return {
        "version": SUMMARY_VERSION,
        "window_days": days,
        "updated_at": _utcnow_iso(),
        "text": text,
        "stats": stats,
    }


def summary_text(summary: dict | None) -> str:
    if not summary or not isinstance(summary, dict):
        return ""
    return str(summary.get("text") or "").strip()


def refresh_client_summary(session, external_userid: str) -> Optional[dict]:
    """读影子档案 → 写回 profile_summary。无客户则 None。"""
    from persistence.repositories import ShadowRepository

    repo = ShadowRepository(session)
    client = repo.get_or_create_client(external_userid)
    shadow = repo.get_shadow(external_userid)
    summary = build_profile_summary(shadow, meds=list(client.meds or []))
    client.profile_summary = summary
    from sqlalchemy.orm.attributes import flag_modified
    flag_modified(client, "profile_summary")
    session.commit()
    return summary


def run_profile_summary_batch(session, *, limit: int = 200) -> dict:
    """批量为有影子数据的客户刷新摘要（调度入口）。"""
    from persistence.models import ClientProfile
    from sqlalchemy import select

    rows = session.scalars(
        select(ClientProfile).order_by(ClientProfile.id.desc()).limit(limit)
    ).all()
    refreshed = skipped = 0
    for c in rows:
        data = c.shadow_data or {}
        if not any(data.get(k) for k in ("vitals", "meals", "exercise", "safety")):
            skipped += 1
            continue
        c.profile_summary = build_profile_summary(
            data, meds=list(c.meds or []))
        from sqlalchemy.orm.attributes import flag_modified
        flag_modified(c, "profile_summary")
        refreshed += 1
    session.commit()
    return {"refreshed": refreshed, "skipped": skipped, "scanned": len(rows)}
