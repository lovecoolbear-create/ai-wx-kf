"""把节气决定落库，并给出这一轮要发给客户的正文。

客服号才会自动把贴士接在回复末尾。副驾驶只记「带上 / 不用」，不发送。
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from persistence.models import AlertLog, MessageLog, SolarTipEvent, SolarTipState
from persistence.repositories import (
    SESSION_SUMMARY_MINUTES, AdvisorTaskRepository, AlertRepository,
)
from shared.solar.policy import CustomerTipState, decide_tip, register_removal
from shared.solar.table import load_table

logger = logging.getLogger("solar_tip")

_BJ = timezone(timedelta(hours=8))
_YELLOW_KIND = "solar_yellow"
_YELLOW_PRIORITY = 25


def _as_utc(moment: datetime | None) -> datetime | None:
    if moment is None:
        return None
    if moment.tzinfo is None:
        return moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc)


def _state_of(row: SolarTipState | None, cooldown_days: int) -> CustomerTipState:
    if row is None:
        return CustomerTipState(cooldown_days=cooldown_days)
    return CustomerTipState(
        enabled=bool(row.enabled),
        cooldown_days=int(row.cooldown_days or cooldown_days),
        removal_count=int(row.removal_count or 0),
        last_appended_at=_as_utc(row.last_appended_at),
        last_template_id=row.last_template_id or "",
        closed_at=_as_utc(row.closed_at),
        close_note=row.close_note or "",
    )


def _load_row(session: Session, external_userid: str) -> SolarTipState | None:
    return session.get(SolarTipState, external_userid)


def _save_row(session: Session, external_userid: str, client_id: int | None,
              state: CustomerTipState) -> SolarTipState:
    row = _load_row(session, external_userid)
    if row is None:
        row = SolarTipState(external_userid=external_userid)
        session.add(row)
    row.client_id = client_id
    row.enabled = bool(state.enabled)
    row.cooldown_days = int(state.cooldown_days)
    row.removal_count = int(state.removal_count)
    row.last_appended_at = _as_utc(state.last_appended_at)
    row.last_template_id = state.last_template_id or ""
    row.closed_at = _as_utc(state.closed_at)
    row.close_note = state.close_note or ""
    session.commit()
    return row


def count_inbound(session: Session, external_userid: str) -> int:
    return session.scalar(
        select(func.count()).select_from(MessageLog).where(
            MessageLog.external_userid == external_userid,
            MessageLog.direction == "in")) or 0


def self_reports(session: Session, external_userid: str,
                 client_id: int | None) -> list[str]:
    """客户自己说过的话。模型抽的标签不算自述，除非原文里真有这段。"""
    rows = session.scalars(
        select(MessageLog.content).where(
            MessageLog.external_userid == external_userid,
            MessageLog.direction == "in")
        .order_by(MessageLog.id.desc()).limit(20)).all()
    texts = [str(item) for item in rows if item]
    if client_id is not None:
        from persistence.models import HealthRecord
        raws = session.scalars(
            select(HealthRecord.raw_text).where(HealthRecord.client_id == client_id)
            .order_by(HealthRecord.id.desc()).limit(20)).all()
        texts.extend(str(item) for item in raws if item)
    return texts


def prior_mood_texts(session: Session, external_userid: str, now: datetime,
                     window_days: int, current_text: str) -> list[str]:
    """窗口内更早的客户原话。当前这句若已经写入入站日志，只去掉最新的那一条。"""
    days = window_days if window_days >= 1 else 1
    start = _as_utc(now) - timedelta(days=days)
    rows = session.scalars(
        select(MessageLog).where(
            MessageLog.external_userid == external_userid,
            MessageLog.direction == "in")
        .order_by(MessageLog.id.desc()).limit(300)).all()
    current = (current_text or "").strip()
    skipped_current = False
    kept: list[str] = []
    for row in rows:
        created = _as_utc(row.created_at) if row.created_at is not None else None
        if created is None or created < start:
            continue
        content = (row.content or "").strip()
        if not skipped_current and content == current:
            skipped_current = True
            continue
        kept.append(row.content or "")
    return kept


def latest_inbound(session: Session, external_userid: str) -> str:
    row = _latest_inbound_row(session, external_userid)
    return str(row.content or "") if row is not None else ""


def _latest_inbound_row(session: Session, external_userid: str) -> MessageLog | None:
    return session.scalar(
        select(MessageLog).where(
            MessageLog.external_userid == external_userid,
            MessageLog.direction == "in")
        .order_by(MessageLog.id.desc()).limit(1))


def previous_customer_text(session: Session, external_userid: str, *,
                           open_kfid: str, current_text: str,
                           now: datetime) -> str:
    """同一会话里紧邻的上一句客户原话。没有就返回空串。

    会话指同一客户、同一客服号，且该句落在理解层 session_summary 的时间窗内
    （SESSION_SUMMARY_MINUTES，默认 4 小时）。只读 direction=in。
    出站回复不取，也不把上一句客户原话隔断。当前句若已经入库，只跳过最新一条相同原文。
    再早的客户原话不看。窗口外的那一条算上一会话，不取。
    """
    moment = _as_utc(now)
    start = moment - timedelta(minutes=SESSION_SUMMARY_MINUTES)
    rows = session.scalars(
        select(MessageLog).where(
            MessageLog.external_userid == external_userid,
            MessageLog.open_kfid == open_kfid,
            MessageLog.direction == "in",
        ).order_by(MessageLog.id.desc()).limit(6)).all()
    skip = (current_text or "").strip()
    for row in rows:
        content = (row.content or "").strip()
        if skip and content == skip:
            skip = ""
            continue
        created = _as_utc(row.created_at) if row.created_at is not None else None
        if created is None or created < start:
            return ""
        return row.content or ""
    return ""


def _alert_bundle(reason: str, customer_text: str, reply: str) -> str:
    return (
        f"触发原因：{reason}\n"
        f"客户原话：{customer_text}\n"
        f"AI已回复：{reply}"
    )


def _stamp_alerts(session: Session, external_userid: str,
                  flags: list[str], reply: str, customer_text: str) -> None:
    if not flags:
        return
    for flag in flags:
        row = session.scalar(
            select(AlertLog).where(
                AlertLog.external_userid == external_userid,
                AlertLog.flag == flag,
                AlertLog.status == "open"))
        if row is None:
            continue
        row.reply_text = reply or ""
        if customer_text and not (row.raw_text or "").strip():
            row.raw_text = customer_text
    session.commit()


def _write_event(session: Session, *, external_userid: str, client_id: int | None,
                 open_kfid: str, channel: str, action: str, term: str,
                 theme: str, template_id: str, appended: bool,
                 suppress_reason: str, alert_level: str, trigger_reason: str,
                 customer_text: str, reply_text: str, cited: str,
                 now: datetime) -> SolarTipEvent:
    row = SolarTipEvent(
        external_userid=external_userid,
        client_id=client_id,
        open_kfid=open_kfid or "",
        channel=channel,
        action=action,
        solar_term=term,
        theme=theme or "",
        template_id=template_id or "",
        appended=bool(appended),
        suppress_reason=suppress_reason or "",
        alert_level=alert_level or "green",
        trigger_reason=trigger_reason or "",
        customer_text=customer_text or "",
        reply_text=reply_text or "",
        cited_fact=cited or "",
        created_at=_as_utc(now),
    )
    session.add(row)
    session.commit()
    return row


def apply_kf_turn(session: Session, *, external_userid: str, open_kfid: str,
                  client_id: int | None, user_text: str, reply: str,
                  gate_action: str | None, alerts: list[str] | None,
                  extracted_symptoms: list | None,
                  extracted_metrics: list | None,
                  advisor_userid: str | None,
                  alerts_persisted: bool,
                  prior_inbound_count: int | None = None,
                  now: datetime | None = None,
                  reports: list[str] | None = None) -> str:
    """客服号一轮。先落告警再决定能不能说「顾问会联系」，最后才接贴士。"""
    book = load_table()
    moment = now or datetime.now(timezone.utc)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    state = _state_of(_load_row(session, external_userid), book.cooldown_days)
    inbound = (prior_inbound_count if prior_inbound_count is not None
               else count_inbound(session, external_userid))
    quotes = reports if reports is not None else self_reports(
        session, external_userid, client_id)
    moods = prior_mood_texts(
        session, external_userid, moment, book.low_mood_window_days, user_text)
    previous = previous_customer_text(
        session, external_userid, open_kfid=open_kfid or "",
        current_text=user_text, now=moment)
    flags = list(alerts or [])
    plan = decide_tip(
        user_text=user_text, reply=reply, now=moment,
        previous_customer_text=previous,
        gate_action=gate_action, alerts=flags,
        extracted_symptoms=extracted_symptoms,
        extracted_metrics=extracted_metrics,
        prior_inbound_count=inbound, state=state,
        advisor_bound=bool((advisor_userid or "").strip()),
        alerts_persisted=alerts_persisted,
        customer_initiated=True, self_reports=quotes,
        table=book, customer_key=external_userid,
        prior_mood_texts=moods)
    persisted = bool(alerts_persisted)
    if plan.needs_red_alert:
        AlertRepository(session).raise_alerts(
            open_kfid, external_userid, ["REDLINE_EMERGENCY"],
            [plan.trigger_reason or "急症词"], user_text or "",
            reply_text=plan.reply)
        persisted = True
        if "REDLINE_EMERGENCY" not in flags:
            flags.append("REDLINE_EMERGENCY")
    task = None
    if plan.needs_yellow_task and client_id is not None:
        day = moment.astimezone(_BJ).date().isoformat()
        task = AdvisorTaskRepository(session).upsert(
            task_date=day, client_id=client_id,
            external_userid=external_userid, open_kfid=open_kfid or "",
            kind=_YELLOW_KIND, priority=_YELLOW_PRIORITY,
            title=f"节气层跟进：{plan.trigger_reason or '需顾问看一眼'}",
            detail=_alert_bundle(plan.trigger_reason, user_text, plan.reply),
            draft_text="", can_nudge=False,
            ref_type="solar_tip", ref_id=None)
        persisted = task is not None or persisted
    if persisted != alerts_persisted:
        plan = decide_tip(
            user_text=user_text, reply=reply, now=moment,
            previous_customer_text=previous,
            gate_action=gate_action, alerts=flags,
            extracted_symptoms=extracted_symptoms,
            extracted_metrics=extracted_metrics,
            prior_inbound_count=inbound, state=state,
            advisor_bound=bool((advisor_userid or "").strip()),
            alerts_persisted=persisted,
            customer_initiated=True, self_reports=quotes,
            table=book, customer_key=external_userid,
            prior_mood_texts=moods)
    _stamp_alerts(session, external_userid, flags, plan.reply, user_text)
    if task is not None:
        task.detail = _alert_bundle(plan.trigger_reason, user_text, plan.reply)
        session.commit()
    if plan.append:
        state.last_appended_at = moment
        state.last_template_id = plan.template_id
        _save_row(session, external_userid, client_id, state)
    action = "appended" if plan.append else "suppressed"
    _write_event(
        session, external_userid=external_userid, client_id=client_id,
        open_kfid=open_kfid, channel="kf", action=action, term=plan.term,
        theme=plan.theme, template_id=plan.template_id, appended=plan.append,
        suppress_reason=plan.suppress_reason, alert_level=plan.alert_level,
        trigger_reason=plan.trigger_reason, customer_text=user_text,
        reply_text=plan.reply, cited=plan.cited, now=moment)
    return plan.reply


def copilot_offer(session: Session, *, external_userid: str,
                  client_id: int | None, user_text: str = "",
                  now: datetime | None = None) -> dict:
    """副驾驶草稿。无桥、冷却中或已关闭则不给可带上的句子，也不发送。"""
    book = load_table()
    moment = now or datetime.now(timezone.utc)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    state = _state_of(_load_row(session, external_userid), book.cooldown_days)
    row = _latest_inbound_row(session, external_userid)
    text = user_text or (str(row.content or "") if row is not None else "")
    kf = (row.open_kfid if row is not None else "") or ""
    previous = previous_customer_text(
        session, external_userid, open_kfid=kf, current_text=text, now=moment)
    plan = decide_tip(
        user_text=text, reply="（顾问草稿，不自动发送）", now=moment,
        previous_customer_text=previous,
        prior_inbound_count=99, state=state, customer_initiated=True,
        alerts_persisted=False, advisor_bound=False,
        self_reports=self_reports(session, external_userid, client_id),
        table=book, customer_key=external_userid)
    return {
        "show_card": bool(plan.append and plan.sentence),
        "closed": not state.enabled,
        "sentence": plan.sentence if plan.append else "",
        "template_id": plan.template_id if plan.append else "",
        "term": plan.term,
        "theme": plan.theme,
        "reason": plan.suppress_reason,
        "close_note": state.close_note,
    }


def copilot_choose(session: Session, *, external_userid: str,
                   client_id: int | None, open_kfid: str, choice: str,
                   template_id: str, term: str, theme: str, sentence: str,
                   now: datetime | None = None) -> dict:
    """记下带上或不用。不写客户出站消息。"""
    book = load_table()
    moment = now or datetime.now(timezone.utc)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    state = _state_of(_load_row(session, external_userid), book.cooldown_days)
    choice = (choice or "").strip()
    line = book.ids.get(template_id)
    if choice == "attach":
        if line is None:
            return {"ok": False, "message": "这句不在映射表里"}
        state.last_appended_at = moment
        state.last_template_id = line.id
        _save_row(session, external_userid, client_id, state)
        _write_event(
            session, external_userid=external_userid, client_id=client_id,
            open_kfid=open_kfid, channel="copilot", action="copilot_attach",
            term=term or "", theme=line.theme, template_id=line.id,
            appended=False, suppress_reason="", alert_level="green",
            trigger_reason="", customer_text="", reply_text=line.text,
            cited="", now=moment)
        return {"ok": True, "message": "已记下「带上」。请由您本人发给客户，系统不会代发。"}
    if choice == "skip":
        outcome = register_removal(state, moment, book.cooldown_days)
        _save_row(session, external_userid, client_id, state)
        action = "removal_closed" if outcome == "closed" else "removal_doubled"
        if outcome == "already_closed":
            action = "removal_closed"
        _write_event(
            session, external_userid=external_userid, client_id=client_id,
            open_kfid=open_kfid, channel="copilot", action=action,
            term=term or "", theme=theme or "", template_id=template_id or "",
            appended=False, suppress_reason=outcome, alert_level="green",
            trigger_reason=state.close_note, customer_text="",
            reply_text=sentence or "", cited="", now=moment)
        if outcome == "closed":
            return {"ok": True, "message": "已移除。累计 2 次，该客户节气贴士已关闭。"}
        if outcome == "already_closed":
            return {"ok": True, "message": "该客户节气贴士已经关闭。"}
        return {"ok": True, "message": "已移除。该客户冷却期已翻倍。"}
    return {"ok": False, "message": "未知操作"}


def render_copilot_card(t: str, u: str, advisor: str, offer: dict) -> str:
    """草稿卡。只有「带上 / 不用」，没有发送按钮。"""
    import html
    from urllib.parse import quote

    if offer.get("closed"):
        note = offer.get("close_note") or "该客户节气贴士已关闭"
        return (
            "<section id='solar-tip'><h2>节气贴士</h2>"
            f"<p class='hint'>{html.escape(note)}</p></section>"
        )
    if not offer.get("show_card"):
        return ""
    adv_q = f"?advisor={quote(advisor)}" if advisor else ""
    sentence = html.escape(offer.get("sentence") or "")
    fields = (
        f"<input type='hidden' name='t' value='{html.escape(t)}'>"
        f"<input type='hidden' name='u' value='{html.escape(u)}'>"
        f"<input type='hidden' name='template_id' value='{html.escape(offer.get('template_id') or '')}'>"
        f"<input type='hidden' name='term' value='{html.escape(offer.get('term') or '')}'>"
        f"<input type='hidden' name='theme' value='{html.escape(offer.get('theme') or '')}'>"
        f"<input type='hidden' name='sentence' value='{sentence}'>"
    )
    return (
        "<section id='solar-tip'><h2>节气贴士</h2>"
        "<p class='hint'>草稿卡，不自动发给客户。带上后请您自己发出。</p>"
        f"<div class='draft' id='solar-tip-draft'>{sentence}</div>"
        "<div class='row'>"
        f"<form method='post' action='/sidebar/solar-tip{adv_q}'>"
        f"{fields}<input type='hidden' name='choice' value='attach'>"
        "<button class='primary' type='submit'>带上</button></form>"
        f"<form method='post' action='/sidebar/solar-tip{adv_q}'>"
        f"{fields}<input type='hidden' name='choice' value='skip'>"
        "<button type='submit'>不用</button></form>"
        "</div></section>"
    )


def green_digest(session: Session, day: str | None = None) -> dict:
    """绿级按北京时间的自然日汇总，给今日页做日报，不逐条进待办。"""
    if not day:
        day = datetime.now(_BJ).date().isoformat()
    year, month, dom = (int(part) for part in day.split("-"))
    start = datetime(year, month, dom, tzinfo=_BJ).astimezone(timezone.utc)
    end = start + timedelta(days=1)
    rows = session.scalars(
        select(SolarTipEvent).where(
            SolarTipEvent.created_at >= start,
            SolarTipEvent.created_at < end,
            SolarTipEvent.alert_level == "green",
            SolarTipEvent.channel == "kf")).all()
    appended = sum(1 for row in rows if row.appended)
    return {"date": day, "green": len(rows), "appended": appended}


def adoption_rate(session: Session) -> dict:
    rows = session.scalars(
        select(SolarTipEvent.action).where(
            SolarTipEvent.channel == "copilot",
            SolarTipEvent.action.in_(("copilot_attach", "removal_doubled", "removal_closed")))
    ).all()
    attach = sum(1 for item in rows if item == "copilot_attach")
    skip = sum(1 for item in rows if item in ("removal_doubled", "removal_closed"))
    total = attach + skip
    return {
        "attach": attach,
        "skip": skip,
        "rate": (attach / total) if total else None,
    }


def customer_reply_rate(session: Session) -> dict:
    """带贴士的客服号出站之后，该客户又发来过消息的比例。"""
    events = session.scalars(
        select(SolarTipEvent).where(
            SolarTipEvent.channel == "kf",
            SolarTipEvent.appended.is_(True))).all()
    replied = 0
    for event in events:
        later = session.scalar(
            select(func.count()).select_from(MessageLog).where(
                MessageLog.external_userid == event.external_userid,
                MessageLog.direction == "in",
                MessageLog.created_at > event.created_at))
        if later:
            replied += 1
    total = len(events)
    return {
        "tipped": total,
        "replied": replied,
        "rate": (replied / total) if total else None,
    }
