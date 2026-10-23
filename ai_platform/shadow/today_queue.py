"""顾问「今日跟进」：按方案打卡事实分组，不靠顾问记忆。

五组（空组也保留）：
  due      该催办     监督期内、今日还没有吃/未吃、打卡窗也没开
  awaiting 待客户回复 24h 打卡窗还开着，或今日依从不明
  expired  已超时     窗在今天关掉，仍没有吃/未吃
  taken    今日已吃
  missed   今日未吃   只收监督期内的未吃；无方案不进这组。
                 跟进草稿只出现在预览里。打开窗口不发。确认后才发回访。

硬规则：
  催办必须顾问确认后才走客服；本模块只准备文案和落库，不自己发。
  同一自然日已记下「已吃」，或窗还开着，不再算一条新的该催。
  48h 是企微触达窗；24h 是催办成功后的打卡窗。两件事分开看。
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Iterable

from sqlalchemy import func, select

from persistence.models import AdviceDraft, HealthRecord, MessageLog, PendingState
from persistence.repositories import (
    AdviceDraftRepository, AdvisorTaskRepository, AlertRepository,
    MessageLogRepository, PlanRepository, RecordRepository, _beijing_today_start,
)
from shared.utils.adherence import (
    PENDING_NAMESPACE, PENDING_TTL_SECONDS, adherence_menu_head,
    adherence_menu_tail, adherence_window_payload,
)

PLAN_CHECKIN_GATE = "plan_checkin"
FOLLOWUP_SEND_GATE = "followup_send"
PLAN_NOTE_KIND = "plan_note"
PLAN_REVISIT_KIND = "plan_revisit"
FOLLOWUP_KINDS = (PLAN_NOTE_KIND, PLAN_REVISIT_KIND)

# (key, 验收用全称, 一屏短名)
GROUPS = (
    ("due", "该催办", "该催"),
    ("awaiting", "待客户回复", "待回复"),
    ("expired", "已超时", "已超时"),
    ("taken", "今日已吃", "今日已吃"),
    ("missed", "今日未吃", "今日未吃"),
)

# 行状态。pending / checked-in / timed-out 是验收口径；
# awaiting、missed 沿用既有分组名，不另起一套。
ROW_STATE = {
    "due": ("pending", "待催"),
    "taken": ("checked-in", "已打卡"),
    "expired": ("timed-out", "已超时"),
    "awaiting": ("awaiting", "待回复"),
    "missed": ("missed", "今日未吃"),
}

logger = logging.getLogger("today_queue")

_BJ = timezone(timedelta(hours=8))


def beijing_day(now: datetime | None = None):
    return _as_bj(now or _utcnow()).date()


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _naive_utc(now: datetime | None) -> datetime:
    if now is None:
        return _utcnow()
    if now.tzinfo is not None:
        return now.astimezone(timezone.utc).replace(tzinfo=None)
    return now


def _as_bj(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(_BJ)


def plan_item_names(plan) -> list[str]:
    names: list[str] = []
    for it in (getattr(plan, "items", None) or []):
        name = ""
        if isinstance(it, dict):
            name = str(it.get("name") or "").strip()
        if name and name not in names:
            names.append(name)
    return names


def copy_mentions_plan(text: str, *, title: str, names: Iterable[str]) -> bool:
    blob = text or ""
    if title and title in blob:
        return True
    return any(n and n in blob for n in names)


def final_checkin_copy(script: str, plan_title: str) -> dict:
    """确认前的最终菜单文案。空话术用方案名兜底，避免客户不知道在打哪张卡。"""
    head = adherence_menu_head(script, plan_title)
    tail = adherence_menu_tail()
    visible = f"{head}\n已吃 / 未吃\n{tail}"
    return {"head": head, "tail": tail, "visible": visible}


def resolve_checkin_copy(plan, *, draft: str = "", rewrite: str = "") -> dict:
    """单条用 draft（空则方案话术再兜底）；批量统一改写必须点名方案或产品。"""
    title = (getattr(plan, "title", None) or "").strip() if plan is not None else ""
    names = plan_item_names(plan)
    rewritten = (rewrite or "").strip()
    if rewritten:
        if not copy_mentions_plan(rewritten, title=title, names=names):
            return {
                "ok": False,
                "reason": "统一改写未点名该客户的方案或产品",
            }
        head = rewritten
        tail = adherence_menu_tail()
        visible = f"{head}\n已吃 / 未吃\n{tail}"
    else:
        script = (draft or "").strip()
        if not script and plan is not None:
            script = (getattr(plan, "reminder_script", None) or "").strip()
        packed = final_checkin_copy(script, title)
        head, tail, visible = packed["head"], packed["tail"], packed["visible"]
    return {
        "ok": True,
        "reason": "",
        "head": head,
        "tail": tail,
        "visible": visible,
        "title": title or "当前方案",
    }


def missed_revisit_draft(plan_title: str, names: Iterable[str]) -> str:
    """未吃跟进的草稿。只出现在预览里，顾问不确认就不会发给客户。"""
    picked = [n for n in names if n]
    label = picked[0] if len(picked) == 1 else ((plan_title or "").strip() or "当前方案")
    return f"看到你今天「{label}」记的是未吃。不着急，方便时跟我说一下情况就好。"


def format_bj(dt, fmt: str = "%m-%d %H:%M") -> str:
    """UTC（naive 或 aware）→ 北京时间。空值返回 —。"""
    if dt is None:
        return "—"
    return _as_bj(dt).strftime(fmt)


def followup_trail_text(kind: str, when_text: str, text: str) -> str:
    """已跟进痕迹：时间 + 短摘要。摘要是实际记下或发出的文字。"""
    label = "备注" if kind == PLAN_NOTE_KIND else "回访"
    summary = (text or "").replace("\n", " ").strip()[:80]
    return f"已跟进 · {label} · {when_text or '—'} · {summary}"


def plan_outreach_reason(last, now: datetime | None = None) -> str | None:
    """48h 触达窗。能发返回 None；不能发的原因以「窗外不可发」开头。"""
    now_aw = now or datetime.now(timezone.utc)
    if now_aw.tzinfo is None:
        now_aw = now_aw.replace(tzinfo=timezone.utc)
    if last is None:
        return "窗外不可发：尚无客户来消息，无法主动发起（等客户先发）"
    last_aw = last if getattr(last, "tzinfo", None) else last.replace(tzinfo=timezone.utc)
    if (now_aw - last_aw) > timedelta(hours=48):
        return "窗外不可发：已超过 48h 窗口（企微限制，需等客户先发消息）"
    return None


def outreach_label(last, now: datetime | None = None) -> tuple[bool, str]:
    reason = plan_outreach_reason(last, now)
    if reason:
        return False, reason
    return True, "仍在 48h 触达窗内"


def nudge_blocked_by_facts(*, adherence: str | None, window_open: bool) -> bool:
    """已吃 / 未吃 / 依从不明，或 24h 窗还开着：不要再开一条「该催」。"""
    if adherence in ("yes", "no", "unknown"):
        return True
    return bool(window_open)


def classify_followup(
        *, adherence: str | None, supervising: bool,
        window: str, expiry_is_today: bool) -> str | None:
    """window: open | expired | none。已吃优先于窗状态。

    未吃只在监督期（有启用方案且今日在督导）进「今日未吃」。
    无方案的当日未吃不进该组，也不改判成该催。
    """
    if adherence == "yes":
        return "taken"
    if adherence == "no":
        if supervising:
            return "missed"
        return None
    if adherence == "unknown":
        return "awaiting"
    if window == "open":
        return "awaiting"
    if window == "expired" and expiry_is_today:
        return "expired"
    if supervising:
        return "due"
    return None


def window_status(pending, nudge_at: datetime | None,
                  now: datetime | None = None) -> tuple[str, datetime | None, bool]:
    """返回 (open|expired|none, 到期时刻 naive UTC, 到期日是不是今天)。

    有未过期的挂起行，或催办发出尚不足 24h，都算窗开着。
    这样同一天不会在无新漏服信号时再塞一条该催。
    """
    now_n = _naive_utc(now)
    expires = None
    if pending is not None and getattr(pending, "expires_at", None) is not None:
        expires = pending.expires_at
    elif nudge_at is not None:
        expires = nudge_at + timedelta(hours=24)
    if expires is None:
        return "none", None, False
    state = "open" if expires > now_n else "expired"
    expiry_today = _as_bj(expires).date() == _as_bj(now_n).date()
    return state, expires, expiry_today


def open_window_keys(session, now: datetime | None = None) -> set[tuple[str, str]]:
    now_n = _naive_utc(now)
    rows = session.scalars(
        select(PendingState).where(
            PendingState.namespace == PENDING_NAMESPACE,
            PendingState.expires_at > now_n))
    return {(r.open_kfid or "", r.external_userid) for r in rows}


def refuse_new_plan_checkin(session, client, plan) -> str | None:
    """事实不允许再发一条方案打卡时，返回给人看的原因。48h 由调用方另判。"""
    if client is None:
        return "客户不存在"
    if plan is None or getattr(plan, "status", "") != "active":
        return "没有启用中的方案，不能发方案打卡"
    if not PlanRepository.supervising_on(plan):
        return "方案今日不在监督期，不发打卡催办"
    adh = RecordRepository(session).today_adherence(client.id)
    if adh == "yes":
        return "今日已记下已吃，不再当作该催"
    if adh == "no":
        return "今日已记下未吃，请写跟进而不是再发方案打卡"
    if adh == "unknown":
        return "今日依从不明，先看记录而不是再催"
    uid = client.external_userid
    if any(key_uid == uid for _kf, key_uid in open_window_keys(session)):
        return "已催待回，打卡窗未关，不重复发方案打卡"
    return None


def mark_plan_checkin_sent(session, *, open_kfid: str, external_userid: str,
                           client_id: int, plan, visible: str) -> None:
    """客服已发出之后才落流水、开 24h 窗、收掉当日「该催」告警和任务。"""
    from persistence.pending_store import PendingStore

    MessageLogRepository(session).log(
        open_kfid or "", external_userid, "out", visible,
        gate_action=PLAN_CHECKIN_GATE)
    PendingStore(PENDING_NAMESPACE, ttl_seconds=PENDING_TTL_SECONDS)[
        (open_kfid or "", external_userid)
    ] = adherence_window_payload(plan, client_id=client_id)
    _ack_plan_miss(session, external_userid)
    _close_plan_tasks(session, client_id)


def _ack_plan_miss(session, external_userid: str) -> None:
    from persistence.models import AlertLog
    alerts = AlertRepository(session)
    open_rows = list(session.scalars(
        select(AlertLog).where(
            AlertLog.external_userid == external_userid,
            AlertLog.flag == "PLAN_MISS",
            AlertLog.status == "open")))
    for alert in open_rows:
        alerts.set_status(alert.id, "acked")


def _close_plan_tasks(session, client_id: int) -> None:
    from persistence.models import AdvisorTask
    trepo = AdvisorTaskRepository(session)
    rows = list(session.scalars(
        select(AdvisorTask).where(
            AdvisorTask.client_id == client_id,
            AdvisorTask.kind == "plan_adherence",
            AdvisorTask.task_date == beijing_day().isoformat(),
            AdvisorTask.status.in_(("pending", "later")))))
    for row in rows:
        trepo.set_status(row.id, "done")


def record_followup(session, client, *, kind: str, text: str) -> AdviceDraft:
    """跟进痕迹。status=used，不进「待审草稿」，也不会因此去发客户。"""
    repo = AdviceDraftRepository(session)
    row = repo.save(
        client_id=client.id,
        external_userid=client.external_userid,
        open_kfid=client.open_kfid or "",
        kind=kind,
        user_text="今日未吃",
        draft_text=(text or "").strip())
    repo.mark_used(row.id)
    return row


@dataclass
class FollowupItem:
    group: str
    client_id: int
    external_userid: str
    open_kfid: str
    name: str
    plan_title: str
    item_names: list[str]
    head: str
    tail: str
    visible: str
    in_48h: bool
    window_label: str
    adherence: str | None
    window: str
    window_until: datetime | None
    last_nudge_at: datetime | None
    last_nudge_text: str
    last_missed_at: datetime | None
    followup_at: datetime | None
    followup_text: str
    followup_kind: str


@dataclass
class TodayQueue:
    groups: dict[str, list[FollowupItem]] = field(default_factory=dict)
    task_date: str = ""

    def __post_init__(self) -> None:
        for key, _full, _short in GROUPS:
            self.groups.setdefault(key, [])

    def count(self, key: str) -> int:
        return len(self.groups.get(key) or [])

    def iter_items(self) -> Iterable[FollowupItem]:
        for key, _full, _short in GROUPS:
            yield from self.groups.get(key) or []


def empty_today_queue() -> TodayQueue:
    return TodayQueue(task_date="")


def row_state(group: str) -> tuple[str, str]:
    """返回 (稳定状态名, 顾问界面用的中文)。未知分组原样返回。"""
    return ROW_STATE.get(group or "", (group or "", group or ""))


def send_plan_checkin(session, client, plan, kf, *, draft: str = "",
                      rewrite: str = "") -> dict:
    """顾问确认后才发方案打卡菜单。失败不写流水、不开 24h 窗。

    本函数不会在预览或打开发送窗时被调用。kf 为空视为没发出。
    """
    from shared.utils.adherence import adherence_menu_clicks

    blocked = refuse_new_plan_checkin(session, client, plan)
    if blocked:
        return {"ok": False, "reason": blocked, "head": "", "visible": ""}
    last = MessageLogRepository(session).last_inbound_at(client.external_userid)
    closed = plan_outreach_reason(last)
    if closed:
        return {"ok": False, "reason": closed, "head": "", "visible": ""}
    copy = resolve_checkin_copy(plan, draft=draft, rewrite=rewrite)
    if not copy["ok"]:
        return {"ok": False, "reason": copy["reason"], "head": "", "visible": ""}
    okfid = (getattr(client, "open_kfid", None) or "")
    if kf is None:
        return {"ok": False, "reason": "客服未接入，未发出",
                "head": "", "visible": ""}
    try:
        kf.send_msgmenu(
            client.external_userid, okfid,
            head_content=copy["head"],
            clicks=adherence_menu_clicks(),
            tail_content=copy["tail"],
        )
    except Exception as e:  # noqa: BLE001
        logger.warning("方案打卡催办失败 %s: %s",
                       (client.external_userid or "")[:8], e)
        return {"ok": False, "reason": f"客服接口错误：{e}",
                "head": "", "visible": ""}
    mark_plan_checkin_sent(
        session, open_kfid=okfid,
        external_userid=client.external_userid,
        client_id=client.id, plan=plan, visible=copy["visible"])
    return {"ok": True, "reason": "",
            "head": copy["head"], "visible": copy["visible"]}


def send_plan_checkin_batch(session, jobs, kf) -> list[dict]:
    """一次确认里逐条发。某一条失败不撤销已经发出的，也不停掉后面的。

    jobs 每项含 client、plan，以及可选的 draft / rewrite / uid。
    预览和打开发送窗不要调用本函数。
    """
    results = []
    for job in jobs or []:
        client = job.get("client")
        uid = (job.get("uid") or getattr(client, "external_userid", None) or "")
        try:
            result = send_plan_checkin(
                session, client, job.get("plan"), kf,
                draft=job.get("draft") or "",
                rewrite=job.get("rewrite") or "")
        except Exception as e:  # noqa: BLE001
            session.rollback()
            logger.warning("批量方案打卡失败 %s: %s", (uid or "")[:8], e)
            result = {
                "ok": False,
                "reason": f"客服接口错误：{e}",
                "head": "",
                "visible": "",
            }
        packed = dict(result)
        packed["external_userid"] = uid
        results.append(packed)
    return results


def client_is_missed_today(session, client, now: datetime | None = None) -> bool:
    """今日未吃且方案在监督期。跟进回访只发给这一类，避免把草稿当成普通催办。"""
    if client is None:
        return False
    if RecordRepository(session).today_adherence(client.id) != "no":
        return False
    plan = PlanRepository(session).get_active(client.id)
    if plan is None:
        return False
    day = None
    if now is not None:
        day = _as_bj(_naive_utc(now)).date()
    return bool(PlanRepository.supervising_on(plan, day))


def send_missed_followup(session, client, kf, *, draft: str) -> dict:
    """发送窗里的确认才发未吃回访。预览和打开窗口不会调用这里。

    失败不写流水、不记跟进、不开 24h 打卡窗、不改依从。
    """
    text = (draft or "").strip()
    if not text:
        return {"ok": False, "reason": "回访文案为空", "text": ""}
    if client is None:
        return {"ok": False, "reason": "客户不存在", "text": ""}
    if not client_is_missed_today(session, client):
        return {"ok": False, "reason": "今日不是未吃，不发回访", "text": ""}
    last = MessageLogRepository(session).last_inbound_at(client.external_userid)
    closed = plan_outreach_reason(last)
    if closed:
        return {"ok": False, "reason": closed, "text": ""}
    okfid = (getattr(client, "open_kfid", None) or "")
    if kf is None:
        return {"ok": False, "reason": "客服未接入，未发出", "text": ""}
    try:
        kf.send_text(client.external_userid, okfid, text)
    except Exception as e:  # noqa: BLE001
        logger.warning("未吃回访失败 %s: %s",
                       (client.external_userid or "")[:8], e)
        return {"ok": False, "reason": f"客服接口错误：{e}", "text": ""}
    MessageLogRepository(session).log(
        okfid, client.external_userid, "out", text,
        gate_action=FOLLOWUP_SEND_GATE)
    record_followup(session, client, kind=PLAN_REVISIT_KIND, text=text)
    return {"ok": True, "reason": "", "text": text}


def followup_attempt_view(session, external_userid: str, *, claim_ok: bool,
                          claim_err: str = "", now: datetime | None = None) -> dict:
    """未吃回访发送窗里的结果。声称成功时，必须对得上刚写下的出站流水。"""
    uid = (external_userid or "").strip()
    err = (claim_err or "").strip()
    last = None
    if uid:
        last = session.scalar(
            select(MessageLog).where(
                MessageLog.external_userid == uid,
                MessageLog.direction == "out",
                MessageLog.gate_action == FOLLOWUP_SEND_GATE,
            ).order_by(MessageLog.id.desc()))
    fresh = False
    if last is not None and last.created_at is not None:
        fresh = (_naive_utc(now) - _naive_utc(last.created_at)) <= timedelta(minutes=10)
    if claim_ok:
        if fresh:
            return {"ok": True, "text": last.content or "", "reason": ""}
        return {"ok": False, "text": "", "reason": "没有发出记录，请再确认一次"}
    if not err:
        return {"ok": False, "text": "", "reason": "未发出"}
    return {"ok": False, "text": "", "reason": err}


def nudge_attempt_view(session, external_userid: str, *, claim_ok: bool,
                       claim_err: str = "", now: datetime | None = None) -> dict:
    """发送窗里的结果。声称成功时，必须对得上刚写下的出站流水。"""
    uid = (external_userid or "").strip()
    err = (claim_err or "").strip()
    last = None
    if uid:
        last = session.scalar(
            select(MessageLog).where(
                MessageLog.external_userid == uid,
                MessageLog.direction == "out",
                MessageLog.gate_action == PLAN_CHECKIN_GATE,
            ).order_by(MessageLog.id.desc()))
    fresh = False
    if last is not None and last.created_at is not None:
        fresh = (_naive_utc(now) - last.created_at) <= timedelta(minutes=10)
    if claim_ok:
        if fresh:
            return {"ok": True, "text": last.content or "", "reason": ""}
        return {"ok": False, "text": "", "reason": "没有发出记录，请再确认一次"}
    if not err:
        return {"ok": False, "text": "", "reason": "未发出"}
    return {"ok": False, "text": "", "reason": err}


def build_today_queue(session, clients, *, now: datetime | None = None) -> TodayQueue:
    """按当前事实重算今日五组。clients 应已按顾问范围滤过。"""
    now_n = _naive_utc(now)
    day = _as_bj(now_n).date()
    start = _beijing_today_start(now_n.replace(tzinfo=timezone.utc))
    queue = TodayQueue(task_date=day.isoformat())
    client_list = list(clients or [])
    if not client_list:
        return queue

    by_id = {c.id: c for c in client_list}
    uids = [c.external_userid for c in client_list if c.external_userid]
    if not uids:
        return queue
    plans = {p.client_id: p for p in PlanRepository(session).list_active_clients()}

    adh_rows = list(session.scalars(
        select(HealthRecord).where(
            HealthRecord.client_id.in_(list(by_id)),
            HealthRecord.created_at >= start,
            HealthRecord.adherence.isnot(None),
        ).order_by(HealthRecord.created_at.desc(), HealthRecord.id.desc())))
    today_adh = {}
    for rec in adh_rows:
        if rec.client_id not in today_adh:
            today_adh[rec.client_id] = rec.adherence

    missed_rows = list(session.scalars(
        select(HealthRecord).where(
            HealthRecord.client_id.in_(list(by_id)),
            HealthRecord.adherence == "no",
        ).order_by(HealthRecord.created_at.desc(), HealthRecord.id.desc()).limit(2000)))
    last_missed = {}
    for rec in missed_rows:
        if rec.client_id not in last_missed:
            last_missed[rec.client_id] = rec.created_at

    pending_rows = list(session.scalars(
        select(PendingState).where(PendingState.namespace == PENDING_NAMESPACE)))
    pending_by_uid: dict[str, PendingState] = {}
    for row in pending_rows:
        cur = pending_by_uid.get(row.external_userid)
        if cur is None or (row.expires_at or now_n) > (cur.expires_at or now_n):
            pending_by_uid[row.external_userid] = row

    since_nudge = now_n - timedelta(days=3)
    nudge_rows = list(session.scalars(
        select(MessageLog).where(
            MessageLog.external_userid.in_(uids),
            MessageLog.direction == "out",
            MessageLog.gate_action == PLAN_CHECKIN_GATE,
            MessageLog.created_at >= since_nudge,
        ).order_by(MessageLog.created_at.desc(), MessageLog.id.desc())))
    nudge_by_uid: dict[str, MessageLog] = {}
    for row in nudge_rows:
        if row.external_userid not in nudge_by_uid:
            nudge_by_uid[row.external_userid] = row

    inbound_rows = session.execute(
        select(MessageLog.external_userid, func.max(MessageLog.created_at)).where(
            MessageLog.external_userid.in_(uids),
            MessageLog.direction == "in",
        ).group_by(MessageLog.external_userid)).all()
    last_in = {uid: ts for uid, ts in inbound_rows}

    follow_rows = list(session.scalars(
        select(AdviceDraft).where(
            AdviceDraft.external_userid.in_(uids),
            AdviceDraft.kind.in_(FOLLOWUP_KINDS),
            AdviceDraft.status == "used",
        ).order_by(AdviceDraft.id.desc())))
    follow_by_uid: dict[str, AdviceDraft] = {}
    for row in follow_rows:
        if row.external_userid not in follow_by_uid:
            follow_by_uid[row.external_userid] = row

    for client in client_list:
        uid = client.external_userid or ""
        plan = plans.get(client.id)
        supervising = bool(plan is not None and PlanRepository.supervising_on(plan, day))
        adherence = today_adh.get(client.id)
        pending = pending_by_uid.get(uid)
        nudge = nudge_by_uid.get(uid)
        nudge_at = nudge.created_at if nudge is not None else None
        window, until, expiry_today = window_status(pending, nudge_at, now_n)
        group = classify_followup(
            adherence=adherence, supervising=supervising,
            window=window, expiry_is_today=expiry_today)
        if group is None:
            continue
        title = (plan.title if plan is not None else "") or "当前方案"
        names = plan_item_names(plan)
        script = (plan.reminder_script if plan is not None else "") or ""
        packed = final_checkin_copy(script, title if plan is not None else "")
        in_48h, label = outreach_label(last_in.get(uid), now_n.replace(tzinfo=timezone.utc))
        follow = follow_by_uid.get(uid)
        nick = (getattr(client, "nickname", None) or "").strip()
        queue.groups[group].append(FollowupItem(
            group=group,
            client_id=client.id,
            external_userid=uid,
            open_kfid=client.open_kfid or "",
            name=nick or uid,
            plan_title=title,
            item_names=names,
            head=packed["head"],
            tail=packed["tail"],
            visible=packed["visible"],
            in_48h=in_48h,
            window_label=label,
            adherence=adherence,
            window=window,
            window_until=until,
            last_nudge_at=nudge_at,
            last_nudge_text=(nudge.content if nudge is not None else "") or "",
            last_missed_at=last_missed.get(client.id),
            followup_at=(follow.used_at or follow.created_at) if follow is not None else None,
            followup_text=(follow.draft_text if follow is not None else "") or "",
            followup_kind=(follow.kind if follow is not None else "") or "",
        ))
    return queue
