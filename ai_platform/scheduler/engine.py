"""周期任务引擎：断录/方案巡检 + 晚间柔性唤醒 + 月报/周报 + 方案知识推送

- 断录巡检（每日 09:00）：当日无任何打卡 → MISSING_CHECKIN
- 方案未吃（每日 09:00）：有 active 方案且当日在 starts_on～ends_on 内、
  今日还没有吃/未吃记录、24h 打卡窗也没开 → PLAN_MISS
  （未到开始日 / 已过结束日不催；已记下未吃走跟进，不另开该催）
- 晚间柔性唤醒（每日 20:00）：复用同一套巡检；不自动发给客户，只进工作台例行催办
- 月报：每月 1 日为在册客户生成上月草稿
- 周报：每周一为「上周有打卡」的客户生成短草稿（无打卡跳过）
- 沟通策略：每日 10:00 按优先级生成 followup 草稿（默认不发送）
- 今日任务：每日 09:15（巡检后）聚合 7 类任务供营养师确认/略过
- 方案知识：`run_knowledge_push` 尊重「小知识推送开关」，仅供手工/后续 HITL，
  **不挂定时、不自动直发**。方案打卡催办与该开关无关。
- 客户定时提醒：`run_due_plan_reminders` 到点发方案打卡（或无方案时的短提醒）。
  挂在已有 APScheduler 上，每分钟看一次 `plan_reminder.next_fire_at`（上海钟点）。
  同一天不发第二次；当日已吃/未吃/窗未关则跳过。企微 48h 窗外不发，也不把失败记成已发。
  网关进程在装了 APScheduler 时启动这一条；没装则只打日志，纯函数仍可单测。

提供纯函数入口便于单测。
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone as tz
from typing import Callable, Optional

from persistence.repositories import (
    AlertRepository, ClientRepository, KnowledgePushRepository,
    KnowledgeRepository, MessageLogRepository, MonthlyReportRepository,
    PlanRepository, RecordRepository, WeeklyReportRepository)


def run_advice_strategies(session) -> dict:
    from ai_platform.shadow.advice_strategy_run import (
        run_advice_strategies as _run,
    )
    return _run(session)


def run_daily_advisor_tasks(session, **kwargs) -> dict:
    from ai_platform.shadow.daily_tasks import run_daily_advisor_tasks as _run
    return _run(session, **kwargs)


def run_advisor_bot_push(session, app_client=None) -> dict:
    """推送今日任务到企微营养师；无 ADVISOR_USERIDS 或无 client 则跳过。"""
    from ai_platform.shadow.advisor_bot import push_daily_digest
    if app_client is None:
        app_client = _build_app_client()
    if app_client is None:
        return {"ok": False, "skipped": True, "reason": "no_app_client"}
    return push_daily_digest(session, app_client)


def _build_app_client():
    """从环境变量装配企微应用消息客户端；失败返回 None。"""
    import os
    try:
        from shared.config.settings import WeComKfConfig, load_dotenv
        from gateway.webhook.kf_client import AccessTokenManager
        from gateway.webhook.app_client import WeComAppClient
        load_dotenv()
        if not (os.environ.get("ADVISOR_USERIDS") or "").strip():
            return None
        cfg = WeComKfConfig.from_env()
        return WeComAppClient(AccessTokenManager(cfg), cfg.agentid)
    except Exception:
        return None


MISSING_CHECKIN_FLAG = "MISSING_CHECKIN"
PLAN_MISS_FLAG = "PLAN_MISS"
_KB_BODY_MAX = 400


def _prev_month_period(now: Optional[datetime] = None) -> str:
    now = now or datetime.now(tz(timedelta(hours=8)))
    first = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    prev = first - timedelta(days=1)
    return f"{prev.year:04d}-{prev.month:02d}"


def _prev_week_period(now: Optional[datetime] = None) -> str:
    """上周一日期 YYYY-MM-DD（北京时间）"""
    from shared.utils.weekly_report import week_monday
    this_monday = week_monday(now)
    last_monday = this_monday - timedelta(days=7)
    return last_monday.strftime("%Y-%m-%d")


def _in_48h_window(last_inbound) -> bool:
    if last_inbound is None:
        return False
    now = datetime.now(tz.utc)
    last_utc = last_inbound.replace(tzinfo=tz.utc)
    return (now - last_utc) <= timedelta(hours=48)


def _format_knowledge_msg(product: str, title: str, content: str) -> str:
    body = (content or "").strip()
    if len(body) > _KB_BODY_MAX:
        body = body[:_KB_BODY_MAX].rstrip() + "…"
    return f"【{product}小知识】{title}\n{body}"


def run_daily_checks(session) -> dict:
    """断录 + 方案未吃巡检。返回 {checked, missing, plan_miss, raised}。

    不向客户直发；告警进工作台「例行催办」由顾问勾选发送。
    不受小知识推送开关影响。
    """
    from ai_platform.shadow.today_queue import (
        nudge_blocked_by_facts, open_window_keys,
    )
    clients = ClientRepository(session).list_all()
    records = RecordRepository(session)
    plans = PlanRepository(session)
    alerts = AlertRepository(session)
    active_plan_ids = {p.client_id: p for p in plans.list_active_clients()}
    open_windows = open_window_keys(session)
    checked = missing = plan_miss = raised = 0
    for c in clients:
        checked += 1
        uid = c.external_userid or f"client#{c.id}"
        kf = c.open_kfid or ""
        plan = active_plan_ids.get(c.id)
        if plan is not None and PlanRepository.supervising_on(plan):
            adh = records.today_adherence(c.id)
            window_open = any(key_uid == uid for _kf, key_uid in open_windows)
            if nudge_blocked_by_facts(adherence=adh, window_open=window_open):
                continue
            plan_miss += 1
            items = "、".join(
                (i.get("name") or "") for i in (plan.items or []) if i.get("name")
            ) or plan.title
            alerts.raise_alerts(
                kf, uid, [PLAN_MISS_FLAG],
                [f"有补充方案但当日未确认按时吃：{items}"],
                f"[方案巡检] {uid} 未确认按时吃（{items}）")
            raised += 1
            continue
        if records.checked_in_today(c.id):
            continue
        missing += 1
        alerts.raise_alerts(
            kf, uid, [MISSING_CHECKIN_FLAG],
            [f"客户 {uid} 当日（北京时间）未打卡"],
            f"[断录巡检] 客户 {uid} 当日未打卡")
        raised += 1
    return {"checked": checked, "missing": missing,
            "plan_miss": plan_miss, "raised": raised}


# S11 柔性唤醒：与早间巡检同一逻辑，晚间再扫一遍（已打卡不打扰；同类 open 告警去重）
run_evening_soft_wake = run_daily_checks


def run_knowledge_push(session, send_fn: Optional[Callable] = None,
                       now: Optional[datetime] = None) -> dict:
    """按方案产品匹配知识库文字（尊重小知识推送开关；不进定时、不自动直发）。

    开关关 → skipped_off。须显式传入 send_fn 才会调企微。
    返回 {candidates, sent, skipped_off, skipped_window, skipped_no_kb, skipped_dup}。
    """
    now = now or datetime.now(tz(timedelta(hours=8)))
    week_idx = now.isocalendar()[1]
    clients = ClientRepository(session).list_all()
    plans = PlanRepository(session)
    kb = KnowledgeRepository(session)
    push_log = KnowledgePushRepository(session)
    msglog = MessageLogRepository(session)
    active = {p.client_id: p for p in plans.list_active_clients()}

    candidates = sent = skipped_off = skipped_window = 0
    skipped_no_kb = skipped_dup = skipped_no_plan = 0

    for c in clients:
        if not ClientRepository.accepts_outreach(c):
            skipped_off += 1
            continue
        plan = active.get(c.id)
        if plan is None or not PlanRepository.supervising_on(plan, now.date()):
            skipped_no_plan += 1
            continue
        products = [
            (i.get("name") or "").strip()
            for i in (plan.items or []) if (i.get("name") or "").strip()]
        if not products:
            skipped_no_plan += 1
            continue
        candidates += 1
        product = products[week_idx % len(products)]
        last = msglog.last_inbound_at(c.external_userid)
        if not _in_48h_window(last):
            skipped_window += 1
            continue
        exclude = push_log.sent_knowledge_ids(c.id)
        item = kb.match_for_product(product, exclude_ids=exclude)
        if item is None:
            # 本产品无新条目时，尝试方案内其它产品
            item = None
            for alt in products:
                if alt == product:
                    continue
                item = kb.match_for_product(alt, exclude_ids=exclude)
                if item is not None:
                    product = alt
                    break
        if item is None:
            skipped_no_kb += 1
            continue
        if push_log.already_sent(c.id, item.id):
            skipped_dup += 1
            continue
        text = _format_knowledge_msg(product, item.title, item.content)
        okfid = c.open_kfid or ""
        uid = c.external_userid
        if send_fn is not None:
            try:
                send_fn(uid, okfid, text)
            except Exception:
                skipped_no_kb += 1  # 发送失败计入跳过
                continue
        msglog.log(okfid, uid, "out", text, gate_action="knowledge_push")
        push_log.log_sent(c.id, item.id, product_name=product)
        sent += 1

    return {
        "candidates": candidates, "sent": sent,
        "skipped_off": skipped_off, "skipped_window": skipped_window,
        "skipped_no_kb": skipped_no_kb, "skipped_dup": skipped_dup,
        "skipped_no_plan": skipped_no_plan,
    }


def run_monthly_reports(session, period: Optional[str] = None,
                        reviewer: str = "scheduler") -> dict:
    """为在册客户生成上月（或指定 period）月报草稿，幂等跳过已存在。

    返回 {clients, generated, skipped}。
    """
    period = period or _prev_month_period()
    clients = ClientRepository(session).list_all()
    mrepo = MonthlyReportRepository(session)
    clients_n = generated = skipped = 0
    for c in clients:
        clients_n += 1
        if mrepo.exists_for(c.id, period):
            skipped += 1
            continue
        try:
            mrepo.generate(c.id, period, reviewer=reviewer)
            generated += 1
        except ValueError:
            skipped += 1
    return {"clients": clients_n, "generated": generated, "skipped": skipped,
            "period": period}


def run_weekly_reports(session, period: Optional[str] = None,
                       reviewer: str = "scheduler") -> dict:
    """为上周有打卡的客户生成周报短草稿；无打卡 / 已存在则跳过。"""
    period = period or _prev_week_period()
    clients = ClientRepository(session).list_all()
    wrepo = WeeklyReportRepository(session)
    clients_n = generated = skipped = 0
    for c in clients:
        clients_n += 1
        if wrepo.exists_for(c.id, period):
            skipped += 1
            continue
        try:
            draft = wrepo.generate(c.id, period, reviewer=reviewer)
            if draft is None:
                skipped += 1
            else:
                generated += 1
        except ValueError:
            skipped += 1
    return {"clients": clients_n, "generated": generated, "skipped": skipped,
            "period": period}


def run_due_plan_reminders(session, send_fn: Optional[Callable] = None,
                           now: Optional[datetime] = None) -> dict:
    """到点的方案打卡提醒。send_fn 负责真正发微信客服。

    不传 send_fn 时只计入 due，不改下次触发，方便干跑。
    send_fn(dispatch) 抛错视为这次没发出，下一分钟再试；超过钟点 6 小时仍没发出
    就放弃当天，改排明天。dispatch 含 mode=menu|text、external_userid、open_kfid、
    head、tail、clicks、visible。
    """
    from persistence.repositories import (
        HandoffRepository, MessageLogRepository, PlanReminderRepository,
        PlanRepository, RecordRepository,
    )
    from ai_platform.shadow.today_queue import (
        plan_outreach_reason, refuse_new_plan_checkin, resolve_checkin_copy,
        mark_plan_checkin_sent,
    )
    from shared.utils.adherence import adherence_menu_clicks

    now_local = _shanghai(now)
    now_utc = _naive_utc(now_local)
    today = now_local.date().isoformat()
    repo = PlanReminderRepository(session)
    plans = PlanRepository(session)
    records = RecordRepository(session)
    msglog = MessageLogRepository(session)
    handoff = HandoffRepository(session)
    sent = skipped = failed = waiting = due = 0
    for row in repo.list_active():
        today_slot = now_local.replace(
            hour=row.hour, minute=row.minute, second=0, microsecond=0)
        today_slot_utc = _naive_utc(today_slot)
        if now_local < today_slot:
            if row.next_fire_at is None or row.next_fire_at < today_slot_utc:
                row.next_fire_at = today_slot_utc
                session.commit()
            waiting += 1
            continue
        if row.next_fire_at is None or row.next_fire_at > now_utc:
            waiting += 1
            continue
        if row.last_sent_on == today or row.last_skip_on == today:
            row.next_fire_at = _next_daily_slot(row.hour, row.minute, now_local)
            session.commit()
            skipped += 1
            continue
        if now_local > today_slot + timedelta(hours=6):
            repo.mark_skipped(
                row, skip_on=today, reason="too_late",
                next_fire_at=_next_daily_slot(row.hour, row.minute, now_local))
            skipped += 1
            continue
        outcome = _dispatch_one_reminder(
            session, row, send_fn=send_fn, now_local=now_local, today=today,
            plans=plans, records=records, msglog=msglog, handoff=handoff,
            plan_outreach_reason=plan_outreach_reason,
            refuse_new_plan_checkin=refuse_new_plan_checkin,
            resolve_checkin_copy=resolve_checkin_copy,
            mark_plan_checkin_sent=mark_plan_checkin_sent,
            adherence_menu_clicks=adherence_menu_clicks,
            repo=repo,
        )
        if outcome == "sent":
            sent += 1
        elif outcome == "failed":
            failed += 1
        elif outcome == "waiting":
            waiting += 1
        elif outcome == "due":
            due += 1
        else:
            skipped += 1
    return {"sent": sent, "skipped": skipped, "failed": failed,
            "waiting": waiting, "due": due}


def _dispatch_one_reminder(session, row, *, send_fn, now_local, today, plans,
                           records, msglog, handoff, plan_outreach_reason,
                           refuse_new_plan_checkin, resolve_checkin_copy,
                           mark_plan_checkin_sent, adherence_menu_clicks,
                           repo) -> str:
    nxt = _next_daily_slot(row.hour, row.minute, now_local)
    if handoff.is_human(row.external_userid):
        repo.mark_skipped(row, skip_on=today, reason="human_takeover",
                          next_fire_at=nxt)
        return "skipped"
    plan = plans.get_active(row.client_id)
    client = ClientRepository(session).get_by_external_userid(row.external_userid)
    if client is None:
        repo.mark_skipped(row, skip_on=today, reason="no_client", next_fire_at=nxt)
        return "skipped"
    last = msglog.last_inbound_at(row.external_userid)
    closed = plan_outreach_reason(last, now_local.astimezone(tz.utc))
    if closed:
        repo.mark_skipped(row, skip_on=today, reason="outside_48h",
                          next_fire_at=nxt)
        return "skipped"
    blocked = refuse_new_plan_checkin(session, client, plan) if plan else "no_plan"
    if plan is not None and not blocked:
        copy = resolve_checkin_copy(plan)
        if not copy.get("ok"):
            repo.mark_skipped(row, skip_on=today, reason="bad_copy",
                              next_fire_at=nxt)
            return "skipped"
        dispatch = {
            "mode": "menu",
            "external_userid": row.external_userid,
            "open_kfid": row.open_kfid or client.open_kfid or "",
            "head": copy["head"],
            "tail": copy["tail"],
            "clicks": adherence_menu_clicks(),
            "visible": copy["visible"],
        }
        if send_fn is None:
            return "due"
        try:
            send_fn(dispatch)
        except Exception:
            return "failed"
        mark_plan_checkin_sent(
            session, open_kfid=dispatch["open_kfid"],
            external_userid=row.external_userid, client_id=client.id,
            plan=plan, visible=copy["visible"])
        repo.mark_sent(row, sent_on=today, next_fire_at=nxt)
        return "sent"
    if blocked not in ("no_plan",) and plan is not None:
        reason = "already_checked_in" if records.today_adherence(client.id) else "not_due"
        if "监督" in (blocked or ""):
            reason = "not_supervising"
        elif "窗" in (blocked or ""):
            reason = "window_open"
        repo.mark_skipped(row, skip_on=today, reason=reason, next_fire_at=nxt)
        return "skipped"
    visible = "到点提醒：今天方便跟我说一声吗？我帮你记上。"
    dispatch = {
        "mode": "text",
        "external_userid": row.external_userid,
        "open_kfid": row.open_kfid or client.open_kfid or "",
        "head": visible,
        "tail": "",
        "clicks": [],
        "visible": visible,
    }
    if send_fn is None:
        return "due"
    try:
        send_fn(dispatch)
    except Exception:
        return "failed"
    msglog.log(dispatch["open_kfid"], row.external_userid, "out", visible,
               gate_action="plan_reminder")
    repo.mark_sent(row, sent_on=today, next_fire_at=nxt)
    return "sent"


def _shanghai(now: Optional[datetime] = None) -> datetime:
    zone = tz(timedelta(hours=8))
    if now is None:
        return datetime.now(zone)
    if now.tzinfo is None:
        return now.replace(tzinfo=zone)
    return now.astimezone(zone)


def _naive_utc(local: datetime) -> datetime:
    return local.astimezone(tz.utc).replace(tzinfo=None)


def _next_daily_slot(hour: int, minute: int, now_local: datetime) -> datetime:
    slot = now_local.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if slot <= now_local:
        slot = slot + timedelta(days=1)
    return _naive_utc(slot)


def next_plan_reminder_fire(hour: int, minute: int,
                            now: Optional[datetime] = None) -> datetime:
    """下一次应发时刻（naive UTC）。今天这个钟点已过，就排到明天。"""
    return _next_daily_slot(hour, minute, _shanghai(now))


def make_kf_sender(kf) -> Callable:
    """生产发送钩子：先把会话接回智能助手，再发菜单或文本。

    不在这里判断 48h；调用方（run_due_plan_reminders）已经拦过窗外。
    企微密钥只在真实 KfClient 上用，单测传入假 send_fn 即可。
    """
    import logging
    log = logging.getLogger("scheduler")

    def send(dispatch: dict) -> None:
        open_kfid = dispatch.get("open_kfid") or ""
        userid = dispatch.get("external_userid") or ""
        try:
            kf.trans_service_state(open_kfid, userid, service_state=1)
        except Exception as exc:  # noqa: BLE001
            if getattr(exc, "errcode", None) != 95017:
                log.warning("定时提醒接管会话失败 %s: %s", userid[:8], exc)
        if dispatch.get("mode") == "menu":
            kf.send_msgmenu(
                userid, open_kfid,
                head_content=dispatch.get("head") or "",
                clicks=list(dispatch.get("clicks") or []),
                tail_content=dispatch.get("tail") or "",
            )
        else:
            kf.send_text(userid, open_kfid, dispatch.get("visible") or "")

    return send


def install_plan_reminder_scheduler(app, kf) -> None:
    """挂到网关 lifespan：只启动客户定时提醒这一条，不顺手打开其他巡检。

    未安装 APScheduler 时服务照常起来，提醒要等装上后重启，或由外部调用
    run_due_plan_reminders。
    """
    import contextlib
    import logging
    log = logging.getLogger("scheduler")
    inner = app.router.lifespan_context

    @contextlib.asynccontextmanager
    async def lifespan(a):
        sched = None
        try:
            from persistence.db import get_session
            sched = Scheduler(get_session, send_fn=make_kf_sender(kf))
            sched.start_plan_reminders()
            log.info("方案定时提醒已挂上（每分钟检查，时区 Asia/Shanghai）")
        except ImportError:
            log.warning(
                "未安装 APScheduler，方案定时提醒不会自动发出。"
                "安装 apscheduler 后重启；单测走 run_due_plan_reminders。")
        except Exception:
            log.exception("方案定时提醒调度未启动")
        try:
            async with inner(a) as state:
                yield state
        finally:
            if sched is not None:
                sched.shutdown()

    app.router.lifespan_context = lifespan


class Scheduler:
    """APScheduler 封装：生产环境按需启动后台周期任务。"""

    def __init__(self, session_factory: Callable[[], object],
                 send_fn: Optional[Callable] = None):
        self.session_factory = session_factory
        self.send_fn = send_fn
        self._scheduler = None

    def start(self) -> None:
        try:
            from apscheduler.schedulers.background import BackgroundScheduler
        except ImportError as e:  # pragma: no cover
            raise ImportError(
                "S18 周期任务引擎需要 APScheduler：pip install apscheduler") from e

        sched = BackgroundScheduler(timezone="Asia/Shanghai")
        sched.add_job(self._daily, "cron", hour=9, minute=0,
                      id="daily_checkin_check")
        self._add_plan_reminder_job(sched)
        sched.add_job(self._advisor_tasks, "cron", hour=9, minute=15,
                      id="daily_advisor_tasks")
        # 企微 Bot：巡检生成任务后推送给营养师（需 ADVISOR_USERIDS）
        sched.add_job(self._advisor_bot, "cron", hour=9, minute=20,
                      id="daily_advisor_bot_push")
        sched.add_job(self._evening, "cron", hour=20, minute=0,
                      id="evening_soft_wake")
        sched.add_job(self._monthly, "cron", day=1, hour=3, minute=0,
                      id="monthly_report_gen")
        sched.add_job(self._weekly, "cron", day_of_week="mon", hour=3, minute=30,
                      id="weekly_report_gen")
        sched.add_job(self._profile_summary, "cron", hour=4, minute=15,
                      id="profile_summary_refresh")
        sched.add_job(self._advice_strategy, "cron", hour=10, minute=0,
                      id="advice_strategy_gen")
        sched.start()
        self._scheduler = sched

    def start_plan_reminders(self) -> None:
        """只挂客户定时提醒。网关用这个，避免把未在跑的巡检一并打开。"""
        try:
            from apscheduler.schedulers.background import BackgroundScheduler
        except ImportError as e:  # pragma: no cover
            raise ImportError(
                "方案定时提醒需要 APScheduler：pip install apscheduler") from e
        sched = BackgroundScheduler(timezone="Asia/Shanghai")
        self._add_plan_reminder_job(sched)
        sched.start()
        self._scheduler = sched

    def _add_plan_reminder_job(self, sched) -> None:
        sched.add_job(self._plan_reminders, "cron", minute="*", second=5,
                      id="plan_reminder_dispatch")

    def shutdown(self) -> None:
        if self._scheduler is not None:
            self._scheduler.shutdown(wait=False)

    def _daily(self) -> None:
        s = self.session_factory()
        try:
            run_daily_checks(s)
        finally:
            s.close()

    def _plan_reminders(self) -> None:
        if self.send_fn is None:
            return
        s = self.session_factory()
        try:
            run_due_plan_reminders(s, send_fn=self.send_fn)
        finally:
            s.close()

    def _advisor_tasks(self) -> None:
        s = self.session_factory()
        try:
            run_daily_advisor_tasks(s)
        finally:
            s.close()

    def _advisor_bot(self) -> None:
        s = self.session_factory()
        try:
            run_advisor_bot_push(s)
        finally:
            s.close()

    def _evening(self) -> None:
        s = self.session_factory()
        try:
            run_evening_soft_wake(s)
            run_daily_advisor_tasks(s)
        finally:
            s.close()

    def _monthly(self) -> None:
        s = self.session_factory()
        try:
            run_monthly_reports(s)
        finally:
            s.close()

    def _weekly(self) -> None:
        s = self.session_factory()
        try:
            run_weekly_reports(s)
        finally:
            s.close()

    def _profile_summary(self) -> None:
        from ai_platform.shadow.summary import run_profile_summary_batch
        s = self.session_factory()
        try:
            run_profile_summary_batch(s)
        finally:
            s.close()

    def _advice_strategy(self) -> None:
        s = self.session_factory()
        try:
            run_advice_strategies(s)
            run_daily_advisor_tasks(s)
        finally:
            s.close()

if __name__ == "__main__":  # pragma: no cover
    from persistence.db import get_session
    s = get_session()
    try:
        print("断录巡检:", run_daily_checks(s))
        print("今日任务:", run_daily_advisor_tasks(s))
        print("月报生成:", run_monthly_reports(s))
        print("周报生成:", run_weekly_reports(s))
        print("沟通策略:", run_advice_strategies(s))
    finally:
        s.close()
