"""营养师「今日任务」聚合：7 类 → AdvisorTask，人只做确认/稍后/略过

1 plan_adherence  方案打卡完成度（漏服）
2 need_human      聊天异常需人工（非危急 open 告警）
3 vital_gap       近窗无体征 / 今日未打卡
4 reengage        久未互动复联（可带草稿）
5 safety_pending  安全字段待确认
6 draft_review    策略/报告草稿待审
7 critical        危急/红线置顶

默认不自动发客户；can_nudge 的任务确认后才走客服。
"""
from __future__ import annotations

import logging
import re
from datetime import datetime, timedelta, timezone
from typing import Any

from ai_platform.shadow.howami import WINDOW_DAYS, slice_recent
from persistence.repositories import (
    AdviceDraftRepository, AdvisorTaskRepository, AlertRepository,
    ClientRepository, MessageLogRepository, MonthlyReportRepository,
    PlanRepository, RecordRepository, ShadowRepository, WeeklyReportRepository,
)

logger = logging.getLogger(__name__)

REENGAGE_DAYS = 7
VITAL_GAP_DAYS = 7

KIND_PRIORITY = {
    "critical": 10,
    "need_human": 20,
    "plan_adherence": 30,
    "vital_gap": 40,
    "safety_pending": 50,
    "draft_review": 60,
    "reengage": 70,
    "solar_yellow": 25,
}

KIND_LABEL = {
    "critical": "危急/红线",
    "need_human": "需人工介入",
    "plan_adherence": "方案打卡",
    "vital_gap": "体征/打卡",
    "safety_pending": "安全待确认",
    "draft_review": "草稿待审",
    "reengage": "复联建议",
    "solar_yellow": "节气层跟进",
}

# 告警 flag → 给人看的标题（禁止直接甩英文码）
FLAG_TITLE = {
    "CRITICAL_HYPOGLYCEMIA": "低血糖危急，请尽快人工跟进",
    "CRITICAL_HYPERGLYCEMIA": "高血糖危急，请尽快人工跟进",
    "CRITICAL_HYPERTENSION": "血压危急，请尽快人工跟进",
    "CRITICAL_TEMPERATURE": "高热危急，请尽快人工跟进",
    "REDLINE_EMERGENCY": "客户可能在求助急救相关问题",
    "ESCALATE_HANDOFF": "需要顾问看一眼，不是急救",
    "MODEL_HANDOFF": "模型判断需要顾问接手",
    "CONTROLLED_TOPIC_HANDOFF": "口径问题需要顾问确认",
    "REDLINE_DRUG_ADVICE": "客户在问用药，需人工把关",
    "REDLINE_DIAGNOSIS": "客户在求诊断，需人工把关",
    "REDLINE_PROMISE": "回复可能涉及疗效承诺，需人工把关",
    "DRUG_CONFLICT_TRANSFER": "用药与补充剂可能冲突，需人工判断",
    "PROFILE_INCOMPLETE": "客户档案还不完整，建议先补基本信息",
    "MISSING_CHECKIN": "今日尚未打卡",
    "PLAN_MISS": "方案今日未确认服用",
    "WORDING_CAUSAL_VIOLATION": "话术有不当归因，需人工改写",
    "LOW_CONFIDENCE_SCHEMA": "系统没听清客户意思，需人工看一眼",
}

_DEFAULT_NUDGE = "今天方便打个卡吗？记一下指标或吃没吃就好～"

# 报告类不占「现在先做」：只提示人决定是否发、何时发
_NOT_NOW_KINDS = frozenset({"draft_review"})

_WHY_NOW = {
    "critical": "危急或红线，需要你本人先看。",
    "need_human": "这条需要你看过再决定怎么回。",
    "plan_adherence": "方案监督中，今天还没确认吃了。",
    "vital_gap": "今天还没打上卡，或近几天没有体征。",
    "safety_pending": "安全信息没确认前，不能当成已核实事实。",
    "reengage": "好几天没互动，适合先关心一句。",
}


def _task_rank(task) -> tuple:
    """数字越小越该先做。稍后排在同优先级的待决之后。"""
    pri = int(getattr(task, "priority", None) or KIND_PRIORITY.get(
        getattr(task, "kind", ""), 99))
    later = 1 if getattr(task, "status", "") == "later" else 0
    return (pri, later, int(getattr(task, "id", 0) or 0))


def why_now(task) -> str:
    if task is None:
        return ""
    return _WHY_NOW.get(getattr(task, "kind", ""), "按优先级，这条最该先处理。")


def pick_next(tasks) -> tuple:
    """从当天未决任务里选出「现在先做」的一条。

    危急/红线优先级最高；同一客户只取最高的一条参与竞选；
    报告草稿不进这一格。没有可催/可审的非报告任务时返回 (None, "")。
    """
    best_by_client: dict = {}
    for task in tasks or []:
        if getattr(task, "kind", "") in _NOT_NOW_KINDS:
            continue
        cid = getattr(task, "client_id", None)
        cur = best_by_client.get(cid)
        if cur is None or _task_rank(task) < _task_rank(cur):
            best_by_client[cid] = task
    if not best_by_client:
        return None, ""
    chosen = min(best_by_client.values(), key=_task_rank)
    return chosen, why_now(chosen)


def _flag_title(flag: str) -> str:
    return FLAG_TITLE.get(flag) or f"需要人工看一下（{flag}）"


def _human_detail(flag: str, detail: str, raw: str = "") -> str:
    """把闸门技术原因翻成口语。"""
    text = (detail or raw or "").strip()
    low = text.lower()
    if flag == "PROFILE_INCOMPLETE" or "profile_completeness" in low:
        # 例：profile_completeness_gate; 0.00 < 0.8
        pct = ""
        m = re.search(r"(\d+(?:\.\d+)?)\s*<\s*(\d+(?:\.\d+)?)", text)
        if m:
            try:
                cur = float(m.group(1))
                pct = f"当前完整度约 {int(round(cur * 100))}%，"
            except ValueError:
                pct = ""
        return (
            f"{pct}还缺年龄/性别/慢病或用药确认等。"
            "补全后，个性化建议才更稳妥；可先在客户列表里补档，或让客户在客服窗口说一下。"
        )
    if text.startswith("profile_") or "_gate" in low or text.isupper():
        return FLAG_TITLE.get(flag) or "请打开告警详情或客户档案核对。"
    return text[:300]


def _optional_attr(obj, name: str):
    """缺字段、或读取时抛错，都当没有。任务聚合不能因此中断。"""
    if obj is None:
        return None
    try:
        return getattr(obj, name, None)
    except Exception:
        logger.warning("草稿字段 %s 读取失败，按空继续", name, exc_info=True)
        return None


def draft_summary_text(draft) -> str:
    """顾问任务里的草稿正文。

    周报在 summary 列。月报模型没有 summary，正文在 content.summary_text。
    列、键、值只要缺一处就当空字符串，不抛 AttributeError。
    """
    if draft is None:
        return ""
    column = _optional_attr(draft, "summary")
    if isinstance(column, str) and column.strip():
        return column.strip()
    content = _optional_attr(draft, "content")
    if isinstance(content, dict):
        for key in ("summary_text", "summary"):
            nested = content.get(key)
            if isinstance(nested, str) and nested.strip():
                return nested.strip()
    return ""


def _safe_draft_bits(draft, kind_label: str) -> tuple[str, str, object]:
    """(展示名, 正文, id)。缺 period / summary / id 都继续，不让刷新 500。"""
    try:
        period = _optional_attr(draft, "period")
        period_s = period.strip() if isinstance(period, str) else ""
        label = f"{kind_label} {period_s}".strip() if period_s else kind_label
        return label, draft_summary_text(draft)[:500], _optional_attr(draft, "id")
    except Exception:
        logger.warning("草稿缺字段，按空正文继续 kind=%s", kind_label, exc_info=True)
        return kind_label, "", None


def beijing_today() -> str:
    bj = datetime.now(timezone.utc) + timedelta(hours=8)
    return bj.strftime("%Y-%m-%d")


def _is_critical(flag: str) -> bool:
    return (flag.startswith("CRITICAL_") or flag.startswith("REDLINE_")
            or flag == "DRUG_CONFLICT_TRANSFER")


def _vital_recent(shadow: dict, days: int = VITAL_GAP_DAYS) -> bool:
    sliced = slice_recent(shadow, days=days)
    return bool(sliced.get("vitals"))


def _silence_days(last_inbound) -> int | None:
    if last_inbound is None:
        return None
    created = last_inbound
    if getattr(created, "tzinfo", None) is None:
        created = created.replace(tzinfo=timezone.utc)
    delta = datetime.now(timezone.utc) - created.astimezone(timezone.utc)
    return max(0, delta.days)


def run_daily_advisor_tasks(session, *, task_date: str | None = None) -> dict[str, Any]:
    """扫描在册客户，幂等写入当日任务。返回统计。"""
    task_date = task_date or beijing_today()
    clients = ClientRepository(session).list_all()
    plans = {p.client_id: p for p in PlanRepository(session).list_active_clients()}
    open_alerts = AlertRepository(session).list_alerts("open", limit=500)
    alerts_by_uid: dict[str, list] = {}
    for a in open_alerts:
        alerts_by_uid.setdefault(a.external_userid, []).append(a)

    pending_safety = ShadowRepository(session).list_all_pending(limit=500)
    pending_by_uid: dict[str, list] = {}
    for p in pending_safety:
        pending_by_uid.setdefault(p.external_userid, []).append(p)

    monthly_by_cid: dict[int, list] = {}
    for d in MonthlyReportRepository(session).list_all(status="draft"):
        monthly_by_cid.setdefault(d.client_id, []).append(d)
    weekly_by_cid: dict[int, list] = {}
    for d in WeeklyReportRepository(session).list_all(status="draft"):
        weekly_by_cid.setdefault(d.client_id, []).append(d)

    arepo = AdviceDraftRepository(session)
    trepo = AdvisorTaskRepository(session)
    msglog = MessageLogRepository(session)
    records = RecordRepository(session)
    from ai_platform.shadow.today_queue import (
        nudge_blocked_by_facts, open_window_keys,
    )
    open_windows = open_window_keys(session)

    created = updated = skipped_resolved = 0
    kinds_n: dict[str, int] = {}

    def _put(**kwargs):
        nonlocal created, updated, skipped_resolved
        before = trepo.find_open(task_date, kwargs["client_id"], kwargs["kind"])
        row = trepo.upsert(task_date=task_date, **kwargs)
        if row is None:
            skipped_resolved += 1
            return None
        if before is None:
            created += 1
        else:
            updated += 1
        kinds_n[kwargs["kind"]] = kinds_n.get(kwargs["kind"], 0) + 1
        return row

    for c in clients:
        uid = c.external_userid
        kf = c.open_kfid or ""
        shadow = ShadowRepository(session).get_shadow(uid)
        last = msglog.last_inbound_at(uid)
        silent = _silence_days(last)
        alerts = alerts_by_uid.get(uid, [])

        # —— 告警分流：危急 / 人工 / 方案 / 打卡 ——
        for a in alerts:
            if a.flag == "PLAN_MISS":
                plan = plans.get(c.id)
                adh = records.today_adherence(c.id)
                window_open = any(
                    key_uid == uid for _kf, key_uid in open_windows)
                if nudge_blocked_by_facts(
                        adherence=adh, window_open=window_open):
                    # 已吃/未吃/窗未关：事实队列接管，不再刷成一条新的该催
                    existing = trepo.find_open(
                        task_date, c.id, "plan_adherence")
                    if existing is not None:
                        trepo.set_status(existing.id, "skipped")
                    if a.status == "open":
                        AlertRepository(session).set_status(a.id, "acked")
                    continue
                script = _DEFAULT_NUDGE
                if plan and (plan.reminder_script or "").strip():
                    script = plan.reminder_script.strip()
                _put(
                    client_id=c.id, external_userid=uid, open_kfid=kf,
                    kind="plan_adherence",
                    priority=KIND_PRIORITY["plan_adherence"],
                    title="方案今日未确认服用",
                    detail=(a.detail or "")[:200],
                    draft_text=script, can_nudge=True,
                    ref_type="alert", ref_id=a.id)
            elif a.flag == "MISSING_CHECKIN":
                _put(
                    client_id=c.id, external_userid=uid, open_kfid=kf,
                    kind="vital_gap",
                    priority=KIND_PRIORITY["vital_gap"],
                    title="今日尚未打卡",
                    detail=(a.detail or "当日无打卡记录")[:200],
                    draft_text=_DEFAULT_NUDGE, can_nudge=True,
                    ref_type="alert", ref_id=a.id)
            elif _is_critical(a.flag):
                _put(
                    client_id=c.id, external_userid=uid, open_kfid=kf,
                    kind="critical",
                    priority=KIND_PRIORITY["critical"],
                    title=_flag_title(a.flag),
                    detail=_human_detail(a.flag, a.detail or "", a.raw_text or ""),
                    draft_text="", can_nudge=False,
                    ref_type="alert", ref_id=a.id)
            else:
                draft = ""
                if a.flag == "PROFILE_INCOMPLETE":
                    draft = (
                        "方便的话跟我说一下您的年龄、性别，"
                        "有没有在吃药或医生说过的慢病？我帮您记进档案，"
                        "之后提醒会更贴您的情况。"
                    )
                _put(
                    client_id=c.id, external_userid=uid, open_kfid=kf,
                    kind="need_human",
                    priority=KIND_PRIORITY["need_human"],
                    title=_flag_title(a.flag),
                    detail=_human_detail(a.flag, a.detail or "", a.raw_text or ""),
                    draft_text=draft, can_nudge=bool(draft),
                    ref_type="alert", ref_id=a.id)

        # 体征断录（有方案、近窗无 vitals、且今日未因 MISSING 建 vital_gap）
        has_miss_checkin = any(a.flag == "MISSING_CHECKIN" for a in alerts)
        if c.id in plans and not _vital_recent(shadow) and not has_miss_checkin:
            _put(
                client_id=c.id, external_userid=uid, open_kfid=kf,
                kind="vital_gap",
                priority=KIND_PRIORITY["vital_gap"],
                title=f"近 {VITAL_GAP_DAYS} 天无体征记录",
                detail="档案近窗未见血压/血糖/体重等",
                draft_text="最近身体指标方便测一下吗？有空跟我说一声，我帮你记上。",
                can_nudge=True, ref_type="", ref_id=None)

        # 安全待确认
        pend = pending_by_uid.get(uid) or []
        if pend:
            bits = []
            for p in pend[:5]:
                data = p.extracted_data if isinstance(p.extracted_data, dict) else {}
                bits.append(
                    f"{data.get('kind') or p.field_category}·{data.get('text') or ''}")
            _put(
                client_id=c.id, external_userid=uid, open_kfid=kf,
                kind="safety_pending",
                priority=KIND_PRIORITY["safety_pending"],
                title=f"有 {len(pend)} 条安全信息待确认",
                detail="；".join(bits)[:300],
                draft_text="", can_nudge=False,
                ref_type="pending", ref_id=pend[0].id)

        # 草稿待审（策略 + 周/月报合成一条）
        draft_parts = []
        follow = arepo.latest_followup_open(uid)
        ref_type, ref_id, draft_body = "", None, ""
        if follow is not None:
            draft_parts.append("沟通策略")
            ref_type, ref_id = "advice_draft", follow.id
            draft_body = (follow.draft_text or "")[:800]
        for d in monthly_by_cid.get(c.id, []):
            label, body, did = _safe_draft_bits(d, "月报")
            draft_parts.append(label)
            if not ref_type:
                ref_type, ref_id, draft_body = "monthly_report", did, body
        for d in weekly_by_cid.get(c.id, []):
            label, body, did = _safe_draft_bits(d, "周报")
            draft_parts.append(label)
            if not ref_type:
                ref_type, ref_id, draft_body = "weekly_report", did, body
        if draft_parts:
            _put(
                client_id=c.id, external_userid=uid, open_kfid=kf,
                kind="draft_review",
                priority=KIND_PRIORITY["draft_review"],
                title="草稿待审：" + "、".join(draft_parts),
                detail="报告/策略默认不发送，由你决定是否发、何时发",
                draft_text=draft_body, can_nudge=False,
                ref_type=ref_type, ref_id=ref_id)

        # 复联
        if silent is not None and silent >= REENGAGE_DAYS:
            topics = []
            near = slice_recent(shadow, days=WINDOW_DAYS)
            if near.get("vitals"):
                v = near["vitals"][-1]
                topics.append(f"上次记下的{v.get('type')} {v.get('value')}")
            if near.get("meals"):
                topics.append(f"近期饮食「{near['meals'][-1].get('text') or ''}」")
            if not topics:
                topics.append("整体近况（开放式关心）")
            script = (
                f"好久没联系了，最近还好吗？"
                f"想起来可以跟我聊聊：{'；'.join(topics[:2])}。"
            )
            _put(
                client_id=c.id, external_userid=uid, open_kfid=kf,
                kind="reengage",
                priority=KIND_PRIORITY["reengage"],
                title=f"已 {silent} 天无互动，建议复联",
                detail="可聊：" + "；".join(topics),
                draft_text=script, can_nudge=True,
                ref_type="", ref_id=None)

    return {
        "task_date": task_date,
        "clients": len(clients),
        "created": created,
        "updated": updated,
        "skipped_resolved": skipped_resolved,
        "open": trepo.count_open(task_date),
        "kinds": kinds_n,
    }
