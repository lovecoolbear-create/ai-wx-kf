"""沟通策略草稿：触发判定 + 落库 + 批跑（默认不发送）

优先级：漏服/异常 > 新数据 > 报告待审 > 间隔关怀。
定时任务对已有 pending/later 的客户幂等跳过；报告只提示人决定是否发、何时发。
"""
from __future__ import annotations

from typing import Any, Optional

from sqlalchemy import func, select

from ai_platform.shadow.advice_strategy import (
    Trigger, generate_advice_strategy,
)
from ai_platform.shadow.howami import WINDOW_DAYS, gate_howami_draft, slice_recent
from persistence.models import (
    AlertLog, ClientProfile, MonthlyReportDraft, WeeklyReportDraft,
)
from persistence.repositories import (
    AdviceDraftRepository, ClientRepository,
    RecordRepository, ShadowRepository,
)

# 高优先级可突破间隔；普通关怀至少间隔这么多天
MIN_INTERVAL_DAYS = 3
INTERVAL_CARE_DAYS = 7
NEW_DATA_LOOKBACK_DAYS = 3

_PLAN_MISS = "PLAN_MISS"


def _has_pending_report(session, client_id: int) -> bool:
    m = session.scalar(
        select(func.count()).select_from(MonthlyReportDraft).where(
            MonthlyReportDraft.client_id == client_id,
            MonthlyReportDraft.status == "draft")) or 0
    w = session.scalar(
        select(func.count()).select_from(WeeklyReportDraft).where(
            WeeklyReportDraft.client_id == client_id,
            WeeklyReportDraft.status == "draft")) or 0
    return (m + w) > 0


def _shadow_has_dated_within(shadow: dict, days: int) -> bool:
    sliced = slice_recent(shadow, days=days)
    return any(
        sliced.get(k)
        for k in ("vitals", "meals", "exercise", "emotion", "lifestyle")
    )


def _open_plan_miss(session, external_userid: str) -> bool:
    row = session.scalar(
        select(AlertLog).where(
            AlertLog.external_userid == external_userid,
            AlertLog.flag == _PLAN_MISS,
            AlertLog.status == "open").limit(1))
    return row is not None


def decide_trigger(
    session,
    client: ClientProfile,
    shadow: dict,
    *,
    force: Optional[Trigger | str] = None,
    days_since_last: Optional[int] = None,
) -> Optional[str]:
    """返回应生成的 trigger；None 表示本轮不生成。"""
    if force:
        return str(force)

    if _open_plan_miss(session, client.external_userid):
        return "missed_dose"

    # 影子里已确认的异常体征标签
    for s in (shadow.get("safety") or []):
        if isinstance(s, dict) and s.get("kind") == "abnormal_vital":
            return "abnormal_vital"

    if _shadow_has_dated_within(shadow, NEW_DATA_LOOKBACK_DAYS):
        return "new_data"

    if _has_pending_report(session, client.id):
        return "report_ready"

    since = days_since_last
    if since is None:
        since = AdviceDraftRepository(session).days_since_last_followup(
            client.external_userid)
    # 从未生成过：有任意近窗数据才做一次间隔关怀
    if since is None:
        if _shadow_has_dated_within(shadow, WINDOW_DAYS):
            return "interval_care"
        return None
    if since >= INTERVAL_CARE_DAYS and _shadow_has_dated_within(shadow, WINDOW_DAYS):
        return "interval_care"
    return None


def create_followup_draft(
    session,
    client: ClientProfile,
    *,
    trigger: Trigger | str = "manual",
    client_name: str = "您",
    force: bool = False,
) -> dict[str, Any]:
    """生成并落库一条 followup；默认不发送。

    force=True：顾问手动生成，忽略「已有其他问题的 open」与间隔限制。
    同一触发问题已有有效待审时仍不新增。
    force=False：已有 pending/later 则跳过；非高优且距上次 < MIN_INTERVAL_DAYS 跳过。
    """
    arepo = AdviceDraftRepository(session)
    if not force and arepo.latest_followup_open(client.external_userid):
        return {"ok": False, "skipped": True, "reason": "open_exists"}

    use_trigger = str(trigger or "manual")
    from shared.utils.workbench_foundation import find_active_advice_duplicate
    question = f"[策略] {use_trigger}"
    duplicate = find_active_advice_duplicate(
        session, client.id, "followup", question)
    if duplicate is not None:
        return {
            "ok": False, "skipped": True, "reason": "duplicate_question",
            "draft_id": duplicate.id,
        }

    days_since = arepo.days_since_last_followup(client.external_userid)

    if (not force and use_trigger not in (
            "missed_dose", "abnormal_vital", "report_ready", "manual")
            and days_since is not None and days_since < MIN_INTERVAL_DAYS):
        return {"ok": False, "skipped": True, "reason": "too_soon"}

    shadow = ShadowRepository(session).get_shadow(client.external_userid)
    adherence = RecordRepository(session).recent_adherence_lines(
        client.id, days=7)
    pending_rows = ShadowRepository(session).list_pending(client.external_userid)
    pending_bits = []
    for p in pending_rows[:8]:
        data = p.extracted_data if isinstance(p.extracted_data, dict) else {}
        kind = data.get("kind") or p.field_category or "safety"
        text = data.get("text") or str(data)[:80]
        pending_bits.append(f"- {kind}·{text}")

    result = generate_advice_strategy(
        shadow,
        trigger=use_trigger,
        client_name=client_name or "您",
        adherence_lines=adherence or None,
        pending_safety_block="\n".join(pending_bits),
        days_since_last_draft=days_since,
        profile_summary=dict(client.profile_summary or {}),
    )
    gated, alerts = gate_howami_draft(
        result["draft"],
        meds=list(client.meds or []),
        completeness=float(client.profile_completeness or 0.9),
    )
    result["draft"] = gated
    result["gate_alerts"] = alerts

    row = arepo.save(
        client_id=client.id,
        external_userid=client.external_userid,
        open_kfid=client.open_kfid or "",
        kind="followup",
        user_text=question,
        draft_text=result["draft"],
        dedupe=True,
    )
    return {
        "ok": True,
        "skipped": False,
        "draft_id": row.id,
        "trigger": use_trigger,
        "priority": result.get("priority"),
        "auto_send": False,
    }


def run_advice_strategies(session) -> dict:
    """批跑：为符合条件的客户生成沟通策略草稿（不发送）。"""
    clients = ClientRepository(session).list_all()
    checked = generated = skipped = 0
    reasons: dict[str, int] = {}
    for c in clients:
        checked += 1
        shadow = ShadowRepository(session).get_shadow(c.external_userid)
        days_since = AdviceDraftRepository(session).days_since_last_followup(
            c.external_userid)
        trigger = decide_trigger(
            session, c, shadow, days_since_last=days_since)
        if trigger is None:
            skipped += 1
            reasons["no_trigger"] = reasons.get("no_trigger", 0) + 1
            continue
        out = create_followup_draft(
            session, c, trigger=trigger, force=False)
        if out.get("ok"):
            generated += 1
        else:
            skipped += 1
            r = out.get("reason") or "other"
            reasons[r] = reasons.get(r, 0) + 1
    return {
        "checked": checked,
        "generated": generated,
        "skipped": skipped,
        "reasons": reasons,
    }
