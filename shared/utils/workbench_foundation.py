"""工作台数据地基：单一计数、草稿去重、客户聚合、窗口通道。

页面只从这里取数。不改布局。启动迁移不得调用本模块的写库函数。
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from persistence.models import (
    AdviceDraft, AlertLog, ArchiveMessage, ClientProfile, HealthRecord,
    MessageLog, MonthlyReportDraft, WeeklyReportDraft,
)
from shared.utils.advisor_scope import (
    filter_by_client_id, filter_by_external_userid, filter_clients,
)
from shared.utils.workbench_labels import (
    ADVICE_STATUS_PENDING, ALERT_STATUS_PENDING, METRIC_UNIT,
    REPORT_DRAFT_PENDING, account_kind_label, advice_kind_label,
    advice_status_label, alert_flag_label, alert_status_label,
    canonical_alert_status, channel_label, metric_label,
    report_draft_status_label,
)

BJ = timezone(timedelta(hours=8))
# 月报审核页已写明的窗口：生成后 24 小时。周报和话术共用这一截止，天数才算得齐。
REVIEW_WINDOW = timedelta(hours=24)
KF_WINDOW = timedelta(hours=48)
ADHERENCE_DAYS = 7

_PUNCT = re.compile(r"[？?！!。，,、；;：:\.·…~～\"'“”‘’（）()\[\]【】]+")
_WS = re.compile(r"\s+")


def as_utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def isoformat(dt: datetime | None) -> str | None:
    value = as_utc(dt)
    if value is None:
        return None
    return value.isoformat()


def beijing_today(now: datetime | None = None):
    moment = now or datetime.now(BJ)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(BJ).date()


def _newer(left_at, left_id, right_at, right_id) -> bool:
    """left 是否比 right 更新。时间为空的更旧。"""
    lt = as_utc(left_at)
    rt = as_utc(right_at)
    if lt is None and rt is None:
        return (left_id or 0) > (right_id or 0)
    if lt is None:
        return False
    if rt is None:
        return True
    if lt != rt:
        return lt > rt
    return (left_id or 0) > (right_id or 0)


# ---------- 账号标记 ----------

def classify_account_kind(client: Any) -> str | None:
    """按代码里能对上的规则识别。对不上的返回 None（未标记），不猜测。

    测试：external_userid 以 test_ / test- 开头，或 open_kfid 为 kf_test，
    或昵称含「测试」。依据 scripts/advisor_interact_smoke.py。
    演示：external_userid 以 demo_ / demo- 开头，或昵称含「演示」。
    自用：is_advisor 为真（顾问自己的客服身份）。不是 service_mode=self。
    测试优先于演示，演示优先于自用。
    """
    if client is None:
        return None
    uid = (getattr(client, "external_userid", None) or "")
    nick = (getattr(client, "nickname", None) or "")
    kf = (getattr(client, "open_kfid", None) or "")
    uid_l = uid.lower()
    if (uid_l.startswith("test_") or uid_l.startswith("test-")
            or kf == "kf_test" or "测试" in nick):
        return "test"
    if uid_l.startswith("demo_") or uid_l.startswith("demo-") or "演示" in nick:
        return "demo"
    if bool(getattr(client, "is_advisor", False)):
        return "self"
    return None


def effective_account_kind(client: Any) -> dict[str, Any]:
    stored = (getattr(client, "account_kind", None) or "").strip() or None
    ruled = classify_account_kind(client)
    if stored:
        return {
            "code": stored,
            "label": account_kind_label(stored),
            "source": "stored",
            "rule_code": ruled,
            "rule_label": account_kind_label(ruled) if ruled else "未标记",
        }
    if ruled:
        return {
            "code": ruled,
            "label": account_kind_label(ruled),
            "source": "rule",
            "rule_code": ruled,
            "rule_label": account_kind_label(ruled),
        }
    return {
        "code": None,
        "label": "未标记",
        "source": "unmarked",
        "rule_code": None,
        "rule_label": "未标记",
    }


# ---------- 逾期 ----------

def review_deadline(created_at: datetime | None,
                    due_at: datetime | None = None) -> datetime | None:
    if due_at is not None:
        return as_utc(due_at)
    created = as_utc(created_at)
    if created is None:
        return None
    return created + REVIEW_WINDOW


def overdue_days(created_at: datetime | None, *,
                 due_at: datetime | None = None,
                 now: datetime | None = None) -> int | None:
    """未逾期为 0。没有生成时间返回 None。

    截止 = due_at，否则 created_at + 24 小时（与月报倒计时同一截止）。
    逾期天数 = floor((now - 截止) / 24 小时)。
    """
    deadline = review_deadline(created_at, due_at)
    if deadline is None:
        return None
    moment = as_utc(now) or datetime.now(timezone.utc)
    if moment <= deadline:
        return 0
    return int((moment - deadline).total_seconds() // 86400)


def remaining_hours_text(created_at: datetime | None, *,
                         due_at: datetime | None = None,
                         now: datetime | None = None) -> str:
    """月报页原有的小时倒计时文案。截止与 overdue_days 相同。"""
    deadline = review_deadline(created_at, due_at)
    if deadline is None:
        return "—"
    moment = as_utc(now) or datetime.now(timezone.utc)
    left = (deadline - moment).total_seconds()
    if left > 0:
        hours = int(left // 3600)
        minutes = int((left % 3600) // 60)
        return f"剩 {hours}h{minutes:02d}m"
    return f"已超时 {int((-left) // 3600)}h"


# ---------- 草稿去重 ----------

def normalize_question(text: str | None) -> str:
    """同一触发问题：去掉空白、大小写和标点后相同，视为同一问题。

    不做语义相似度。语义上的「近似」见待裁定。
    """
    raw = _PUNCT.sub("", (text or "").strip().lower())
    return _WS.sub("", raw)


def advice_question_key(kind: str | None, user_text: str | None) -> str:
    return f"{(kind or '').strip().lower()}|{normalize_question(user_text)}"


def is_active_report_draft(row: Any) -> bool:
    if (getattr(row, "status", None) or "") not in REPORT_DRAFT_PENDING:
        return False
    return getattr(row, "superseded_at", None) is None


def is_active_advice(row: Any) -> bool:
    if (getattr(row, "status", None) or "") not in ADVICE_STATUS_PENDING:
        return False
    return getattr(row, "superseded_at", None) is None


def _keep_newest(rows: list[Any]) -> Any:
    keeper = rows[0]
    for row in rows[1:]:
        if _newer(getattr(row, "created_at", None), getattr(row, "id", None),
                  getattr(keeper, "created_at", None), getattr(keeper, "id", None)):
            keeper = row
    return keeper


def supersede_plan(session: Session) -> list[dict[str, Any]]:
    """列出将标记为已被替代的行。不写库。

    周报/月报：同一客户同一周期的有效待审里，保留最新一条。
    话术：同一客户、同一问题键的有效待审里，保留最新一条。
    """
    plan: list[dict[str, Any]] = []
    plan.extend(_report_supersede_plan(
        session, WeeklyReportDraft, "weekly_report_draft"))
    plan.extend(_report_supersede_plan(
        session, MonthlyReportDraft, "monthly_report_draft"))
    groups: dict[tuple, list[AdviceDraft]] = {}
    rows = list(session.scalars(select(AdviceDraft)))
    for row in rows:
        if not is_active_advice(row):
            continue
        key = (row.client_id, advice_question_key(row.kind, row.user_text))
        groups.setdefault(key, []).append(row)
    for (client_id, question_key), group in groups.items():
        if len(group) < 2:
            continue
        keeper = _keep_newest(group)
        for row in group:
            if row.id == keeper.id:
                continue
            plan.append({
                "table": "advice_draft",
                "id": row.id,
                "keep_id": keeper.id,
                "client_id": client_id,
                "question_key": question_key,
                "status_before": row.status,
            })
    plan.sort(key=lambda item: (item["table"], item["id"]))
    return plan


def _report_supersede_plan(session: Session, model, table: str) -> list[dict]:
    groups: dict[tuple, list] = {}
    for row in session.scalars(select(model)):
        if not is_active_report_draft(row):
            continue
        groups.setdefault((row.client_id, row.period), []).append(row)
    out = []
    for (client_id, period), group in groups.items():
        if len(group) < 2:
            continue
        keeper = _keep_newest(group)
        for row in group:
            if row.id == keeper.id:
                continue
            out.append({
                "table": table,
                "id": row.id,
                "keep_id": keeper.id,
                "client_id": client_id,
                "period": period,
                "status_before": row.status,
            })
    return out


def apply_supersede_plan(session: Session, plan: list[dict[str, Any]],
                         *, now: datetime | None = None) -> int:
    """把计划中的行标成 superseded。可重复执行：已标记的行不会再次出现在计划里。"""
    moment = now or datetime.now(timezone.utc)
    models = {
        "weekly_report_draft": WeeklyReportDraft,
        "monthly_report_draft": MonthlyReportDraft,
        "advice_draft": AdviceDraft,
    }
    changed = 0
    for item in plan:
        model = models[item["table"]]
        row = session.get(model, item["id"])
        if row is None:
            continue
        if getattr(row, "superseded_at", None) is not None:
            continue
        if (row.status or "") == "superseded":
            continue
        row.status = "superseded"
        row.superseded_at = moment
        row.superseded_by_id = item["keep_id"]
        changed += 1
    if changed:
        session.commit()
    return changed


def find_active_advice_duplicate(session: Session, client_id: int,
                                 kind: str, user_text: str) -> AdviceDraft | None:
    key = advice_question_key(kind, user_text)
    rows = list(session.scalars(
        select(AdviceDraft).where(AdviceDraft.client_id == client_id)))
    found = None
    for row in rows:
        if not is_active_advice(row):
            continue
        if advice_question_key(row.kind, row.user_text) != key:
            continue
        if found is None or _newer(row.created_at, row.id,
                                   found.created_at, found.id):
            found = row
    return found


def find_active_report_draft(session: Session, model, client_id: int,
                             period: str):
    rows = list(session.scalars(
        select(model).where(
            model.client_id == client_id,
            model.period == period,
        )))
    found = None
    for row in rows:
        if not is_active_report_draft(row):
            continue
        if found is None or _newer(row.created_at, row.id,
                                   found.created_at, found.id):
            found = row
    return found


# ---------- 计数（单一信源） ----------

def load_clients(session: Session) -> list[ClientProfile]:
    return list(session.scalars(select(ClientProfile)))


def scoped_client_list(session: Session, advisor: str | None) -> list[ClientProfile]:
    return filter_clients(load_clients(session), advisor)


def scoped_alerts(session: Session, advisor: str | None) -> list[AlertLog]:
    clients = load_clients(session)
    by_uid = {c.external_userid: c for c in clients}
    alerts = list(session.scalars(
        select(AlertLog).order_by(AlertLog.id.desc())))
    return filter_by_external_userid(alerts, by_uid, advisor)


def pending_alerts(session: Session, advisor: str | None) -> list[AlertLog]:
    return [
        row for row in scoped_alerts(session, advisor)
        if canonical_alert_status(row.status) in ALERT_STATUS_PENDING
    ]


def alert_status_counts(alerts: list[AlertLog]) -> dict[str, int]:
    counts = {"open": 0, "acked": 0, "closed": 0}
    for row in alerts:
        key = canonical_alert_status(row.status)
        if key in counts:
            counts[key] += 1
    return counts


def _active_report_rows(session: Session, model, advisor: str | None) -> list:
    clients = load_clients(session)
    by_id = {c.id: c for c in clients}
    rows = [
        row for row in session.scalars(select(model))
        if is_active_report_draft(row)
    ]
    rows.sort(key=lambda row: (
        as_utc(row.created_at) or datetime.min.replace(tzinfo=timezone.utc),
        row.id or 0,
    ), reverse=True)
    return filter_by_client_id(rows, by_id, advisor)


def pending_weekly_drafts(session: Session, advisor: str | None) -> list[WeeklyReportDraft]:
    return _active_report_rows(session, WeeklyReportDraft, advisor)


def pending_monthly_drafts(session: Session,
                           advisor: str | None) -> list[MonthlyReportDraft]:
    return _active_report_rows(session, MonthlyReportDraft, advisor)


def pending_advice_drafts(session: Session, advisor: str | None) -> list[AdviceDraft]:
    clients = load_clients(session)
    by_id = {c.id: c for c in clients}
    rows = [
        row for row in session.scalars(select(AdviceDraft))
        if is_active_advice(row)
    ]
    rows.sort(key=lambda row: row.id or 0, reverse=True)
    return filter_by_client_id(rows, by_id, advisor)


def workbench_counts(session: Session, advisor: str | None,
                     *, now: datetime | None = None) -> dict[str, Any]:
    """顶栏、标题、列表都用这一份。"""
    clients = scoped_client_list(session, advisor)
    alerts = pending_alerts(session, advisor)
    weekly = pending_weekly_drafts(session, advisor)
    monthly = pending_monthly_drafts(session, advisor)
    advice = pending_advice_drafts(session, advisor)
    windows = windows_for_clients(session, clients, now=now)
    window_open = [
        c.external_userid for c in clients
        if windows.get(c.external_userid, {}).get("open") is True
    ]
    return {
        "alerts_pending": len(alerts),
        "weekly_pending": len(weekly),
        "monthly_pending": len(monthly),
        "advice_pending": len(advice),
        "window_open_clients": len(window_open),
        "window_open_userids": window_open,
        "definitions": count_definitions(),
    }


def count_definitions() -> dict[str, str]:
    return {
        "alerts_pending": (
            "顾问可见范围内，alert_log.status 为 open 的行数。"
            "acked 为已处理，closed 为已关闭。"
            "不在这三项里的状态值不算待处理，中文标为未归类状态，原值不改写。"
            "标题、顶栏角标、待处理列表条数都等于这份列表的长度，不做条数上限截断。"
        ),
        "weekly_pending": (
            "顾问可见范围内，weekly_report_draft.status 为 draft 且 superseded_at 为空的行数。"
            "已确认、已驳回、已发送、已被替代不计入，也不出现在待审列表。"
        ),
        "monthly_pending": (
            "顾问可见范围内，monthly_report_draft.status 为 draft 且 superseded_at 为空的行数。"
            "已确认、已驳回、已发送、已被替代不计入，也不出现在待审列表。"
        ),
        "advice_pending": (
            "顾问可见范围内，advice_draft.status 为 pending 或 later，"
            "且 superseded_at 为空的行数。已用、已忽略、已被替代不计入。"
        ),
        "window_open_clients": (
            "顾问可见范围内，通道判定为微信客服、且现在不晚于"
            "最近一条客户入站消息加 48 小时的客户数。"
            "企微客户联系不套用 48 小时，通道判定不了的也不计入。"
            "本阶段各项计数不排除自用/演示/测试标记，标记只供后续阶段过滤。"
        ),
    }


# ---------- 通道与窗口 ----------

def windows_for_clients(session: Session, clients: list,
                        *, now: datetime | None = None) -> dict[str, dict]:
    uids = [c.external_userid for c in clients if getattr(c, "external_userid", None)]
    if not uids:
        return {}
    messages = list(session.execute(
        select(
            MessageLog.external_userid,
            MessageLog.open_kfid,
            MessageLog.direction,
            MessageLog.created_at,
            MessageLog.id,
        ).where(MessageLog.external_userid.in_(uids))
    ))
    archives = list(session.execute(
        select(
            ArchiveMessage.external_userid,
            ArchiveMessage.created_at,
            ArchiveMessage.id,
        ).where(ArchiveMessage.external_userid.in_(uids))
    ))
    by_uid_msg: dict[str, list] = {}
    for row in messages:
        by_uid_msg.setdefault(row.external_userid, []).append(row)
    by_uid_arc: dict[str, list] = {}
    for row in archives:
        by_uid_arc.setdefault(row.external_userid, []).append(row)
    moment = as_utc(now) or datetime.now(timezone.utc)
    out = {}
    for uid in uids:
        out[uid] = _window_from_rows(
            uid, by_uid_msg.get(uid, []), by_uid_arc.get(uid, []), moment)
    return out


def _pick_latest(rows, pred) -> Any | None:
    found = None
    for row in rows:
        if not pred(row):
            continue
        if found is None or _newer(row.created_at, row.id,
                                   found.created_at, found.id):
            found = row
    return found


def _window_from_rows(uid: str, messages: list, archives: list,
                      now: datetime) -> dict[str, Any]:
    kf_in = _pick_latest(
        messages,
        lambda row: (row.direction or "") == "in" and (row.open_kfid or "").strip(),
    )
    any_in = _pick_latest(messages, lambda row: (row.direction or "") == "in")
    any_msg = _pick_latest(messages, lambda row: True)
    arc = _pick_latest(archives, lambda row: True)
    has_kf = kf_in is not None
    has_arc = arc is not None
    tie = False
    if has_kf and not has_arc:
        channel = "wechat_kf"
    elif has_arc and not has_kf:
        channel = "wecom_contact"
    elif has_kf and has_arc:
        kf_at = as_utc(kf_in.created_at)
        arc_at = as_utc(arc.created_at)
        if kf_at is not None and arc_at is not None and kf_at > arc_at:
            channel = "wechat_kf"
        elif kf_at is not None and arc_at is not None and arc_at > kf_at:
            channel = "wecom_contact"
        else:
            channel = "undetermined"
            tie = True
    else:
        channel = "undetermined"

    expires = None
    open_flag: bool | None = None
    if channel == "wechat_kf":
        last = as_utc(kf_in.created_at)
        expires = None if last is None else last + KF_WINDOW
        open_flag = bool(expires is not None and now <= expires)
        source = (
            "微信客服通道。依据 message_log 中该客户最近一条入站消息"
            f"（id={kf_in.id}，open_kfid={kf_in.open_kfid}，"
            f"时间 {isoformat(kf_in.created_at)}）起算 48 小时，"
            f"到期 {isoformat(expires)}。"
            "未套用企微客户联系规则。"
        )
        if open_flag:
            blocked = ""
        elif last is None:
            blocked = "尚无客户来消息，无法主动发起（等客户先发）"
        else:
            blocked = "已超过 48 小时窗口（微信客服通道，需等客户先发消息）"
    elif channel == "wecom_contact":
        source = (
            "企微客户联系通道。依据 archive_message 中该客户最近一条存档"
            f"（id={arc.id}，时间 {isoformat(arc.created_at)}），"
            "且没有更晚的微信客服入站消息。"
            "客户联系的窗口和频次与微信客服不同，不套用 48 小时，到期待裁定。"
        )
        blocked = "企微客户联系通道，不套用 48 小时；窗口规则待裁定"
    else:
        if tie:
            source = (
                "通道判定不了。同一客户同时有微信客服入站"
                f"（message_log id={kf_in.id}，时间 {isoformat(kf_in.created_at)}）"
                f"和会话存档（archive_message id={arc.id}，"
                f"时间 {isoformat(arc.created_at)}），"
                "两条时间相同或无法比较，不猜测哪一条代表当前会话，也不套用 48 小时。"
            )
        elif any_in is not None and not (any_in.open_kfid or "").strip():
            source = (
                "通道判定不了。message_log 有客户入站，但 open_kfid 为空，"
                "不能据此认定微信客服；也没有 archive_message。"
                "不套用 48 小时。"
            )
        else:
            source = (
                "通道判定不了。没有带 open_kfid 的客户入站，"
                "也没有 archive_message。不根据客户档案上的 open_kfid 猜测通道，"
                "也不套用 48 小时。"
            )
        blocked = "通道判定不了，窗口到期待裁定"

    if channel == "wechat_kf":
        last_customer = kf_in.created_at
        customer_source = "message_log direction=in 且 open_kfid 非空的最近一条"
        last_contact = any_msg.created_at if any_msg is not None else None
        contact_source = "message_log 任意方向的最近一条"
    elif channel == "wecom_contact":
        last_customer = arc.created_at
        customer_source = (
            "archive_message 无方向字段，取该客户最近一条存档时间，"
            "不区分客户与顾问"
        )
        last_contact = arc.created_at
        contact_source = customer_source
    else:
        last_customer = None
        customer_source = "通道未裁定，不把观察到的时间当成某一通道的客户消息"
        if any_in is not None:
            last_customer = any_in.created_at
            customer_source = (
                "通道未裁定。观察到 message_log 入站时间，仅作记录，不用于窗口"
            )
        elif arc is not None:
            last_customer = arc.created_at
            customer_source = (
                "通道未裁定。观察到 archive_message 时间，仅作记录，不用于窗口"
            )
        candidates = []
        if any_msg is not None:
            candidates.append(any_msg.created_at)
        if arc is not None:
            candidates.append(arc.created_at)
        last_contact = None
        for item in candidates:
            if last_contact is None or _newer(item, 0, last_contact, 0):
                last_contact = item
        contact_source = "通道未裁定。时间为已观察到的消息时间，不用于窗口"

    return {
        "external_userid": uid,
        "channel": channel,
        "channel_label": channel_label(channel),
        "channel_source": source,
        "expires_at": isoformat(expires),
        "open": open_flag,
        "rule": "wechat_kf_48h" if channel == "wechat_kf" else "pending_ruling",
        "blocked_reason": blocked,
        "last_customer_message_at": isoformat(last_customer),
        "last_customer_message_source": customer_source,
        "last_contact_at": isoformat(last_contact),
        "last_contact_source": contact_source,
    }


def window_for_client(session: Session, client,
                      *, now: datetime | None = None) -> dict[str, Any]:
    found = windows_for_clients(session, [client], now=now)
    uid = getattr(client, "external_userid", "") or ""
    return found.get(uid) or _window_from_rows(uid, [], [], as_utc(now) or datetime.now(timezone.utc))


# ---------- 客户聚合 ----------

def _record_bj_date(record: HealthRecord):
    moment = as_utc(record.created_at)
    if moment is None:
        return None
    return moment.astimezone(BJ).date()


def _metric_value(metric: dict) -> float | None:
    try:
        return float(metric.get("value"))
    except (TypeError, ValueError):
        return None


def client_facts(session: Session, client: ClientProfile,
                 *, now: datetime | None = None) -> dict[str, Any]:
    moment = as_utc(now) or datetime.now(timezone.utc)
    window = window_for_client(session, client, now=moment)
    records = list(session.scalars(
        select(HealthRecord).where(HealthRecord.client_id == client.id)))
    account = effective_account_kind(client)
    return {
        "client_id": client.id,
        "external_userid": client.external_userid,
        "account_kind": account["code"],
        "account_kind_label": account["label"],
        "account_kind_source": account["source"],
        "account_kind_rule": account["rule_code"],
        "last_contact_at": window["last_contact_at"],
        "last_contact_source": window["last_contact_source"],
        "last_customer_message_at": window["last_customer_message_at"],
        "last_customer_message_source": window["last_customer_message_source"],
        "window": {
            "channel": window["channel"],
            "channel_label": window["channel_label"],
            "channel_source": window["channel_source"],
            "expires_at": window["expires_at"],
            "open": window["open"],
            "rule": window["rule"],
        },
        "adherence_7d": adherence_7d(records, now=moment),
        "metrics": metric_snapshots(records, now=moment),
        "consecutive_missed_days": consecutive_missed_days(records, now=moment),
        "last_record_at": isoformat(_latest_record_at(records)),
        "definitions": fact_definitions(),
    }


def fact_definitions() -> dict[str, str]:
    return {
        "last_contact_at": "上次联系：微信客服取 message_log 任意方向最近一条；企微客户联系取 archive_message 最近一条；通道未裁定时只回显观察到的时间，并在 source 里说明。",
        "last_customer_message_at": "上次客户消息：微信客服取 direction=in 且 open_kfid 非空的最近一条。存档表没有方向，客户联系通道取最近一条存档并在 source 里说明。",
        "window": "窗口到期只在微信客服通道计算，为最近一条客户入站加 48 小时。企微客户联系和判定不了的通道 expires_at 为空，rule 为 pending_ruling。存档时间不作 48 小时窗口起点，也不作发送门槛。",
        "adherence_7d": (
            "口径：按记录命中，不按方案里配置的应打卡项。"
            f"近 {ADHERENCE_DAYS} 个北京日历日（含今天）。"
            "某一天有饮食记录记饮食，有 weight 记称重，有 exercise 记运动，"
            "有 blood_glucose 记测糖。分项 = 命中天数 / 7。"
            "总率 = 四个分项命中天数之和 / 28。"
            "这不是营养素方案 adherence 的 yes/no 字段。"
        ),
        "metrics": "每个已有指标取 created_at 最新的一条为最新值。对照值是早于现在 7 天的最近一条。变化 = 最新值减对照值。没有对照值则变化为 null。时间用 health_record.created_at（naive 视为 UTC），不解析 metrics.measured_at。",
        "consecutive_missed_days": "从今天（北京日历）往回数，连续没有 health_record 的天数，含今天。今天有记录则为 0。从未有记录则为 null。",
        "last_record_at": "health_record.created_at 的最大值。",
        "account_kind": "stored 为列上的标记；否则按识别规则现算，source=rule。未命中为未标记。本阶段计数不排除这些客户。",
    }


def adherence_7d(records: list[HealthRecord], *,
                 now: datetime | None = None) -> dict[str, Any]:
    today = beijing_today(now)
    start = today - timedelta(days=ADHERENCE_DAYS - 1)
    diet, weight, exercise, glucose = set(), set(), set(), set()
    for record in records:
        day = _record_bj_date(record)
        if day is None or day < start or day > today:
            continue
        if record.diet:
            diet.add(day)
        if record.exercise:
            exercise.add(day)
        for metric in record.metrics or []:
            if not isinstance(metric, dict):
                continue
            kind = metric.get("type")
            if kind == "weight" and _metric_value(metric) is not None:
                weight.add(day)
            if kind == "blood_glucose" and _metric_value(metric) is not None:
                glucose.add(day)
    def rate(days: set) -> float:
        return round(len(days) / ADHERENCE_DAYS, 4)
    diet_r, weight_r = rate(diet), rate(weight)
    exercise_r, glucose_r = rate(exercise), rate(glucose)
    overall = round(
        (len(diet) + len(weight) + len(exercise) + len(glucose))
        / (ADHERENCE_DAYS * 4), 4)
    return {
        "days": ADHERENCE_DAYS,
        "start_date": start.isoformat(),
        "end_date": today.isoformat(),
        "overall_rate": overall,
        "diet_rate": diet_r,
        "weight_rate": weight_r,
        "exercise_rate": exercise_r,
        "glucose_rate": glucose_r,
        "diet_days": len(diet),
        "weight_days": len(weight),
        "exercise_days": len(exercise),
        "glucose_days": len(glucose),
    }


def _latest_record_at(records: list[HealthRecord]) -> datetime | None:
    found = None
    for record in records:
        if found is None or _newer(record.created_at, record.id, found, 0):
            found = record.created_at
    return found


def consecutive_missed_days(records: list[HealthRecord], *,
                            now: datetime | None = None) -> int | None:
    days = set()
    for record in records:
        day = _record_bj_date(record)
        if day is not None:
            days.add(day)
    if not days:
        return None
    cursor = beijing_today(now)
    missed = 0
    while cursor not in days and missed < 3660:
        missed += 1
        cursor -= timedelta(days=1)
    return missed


def metric_snapshots(records: list[HealthRecord], *,
                     now: datetime | None = None) -> list[dict[str, Any]]:
    moment = as_utc(now) or datetime.now(timezone.utc)
    cutoff = moment - timedelta(days=7)
    series: dict[str, list[tuple[datetime, int, float]]] = {}
    for record in records:
        at = as_utc(record.created_at)
        if at is None:
            continue
        for metric in record.metrics or []:
            if not isinstance(metric, dict):
                continue
            code = (metric.get("type") or "").strip()
            value = _metric_value(metric)
            if not code or value is None:
                continue
            series.setdefault(code, []).append((at, record.id or 0, value))
    out = []
    for code, points in series.items():
        points.sort(key=lambda item: (item[0], item[1]))
        latest_at, _latest_id, latest_value = points[-1]
        baseline = None
        for at, _rid, value in points:
            if at < cutoff:
                baseline = (at, value)
        delta = None if baseline is None else round(latest_value - baseline[1], 4)
        out.append({
            "code": code,
            "label": metric_label(code),
            "unit": METRIC_UNIT.get(code, ""),
            "latest_value": latest_value,
            "latest_at": isoformat(latest_at),
            "previous_week_value": None if baseline is None else baseline[1],
            "previous_week_at": None if baseline is None else isoformat(baseline[0]),
            "delta_vs_last_week": delta,
        })
    out.sort(key=lambda item: item["code"])
    return out


def draft_overdue_payload(row: Any, *, kind: str,
                          now: datetime | None = None) -> dict[str, Any]:
    status = getattr(row, "status", None)
    if kind == "advice":
        status_label = advice_status_label(status)
        type_code = getattr(row, "kind", None)
        type_label = advice_kind_label(type_code)
    else:
        status_label = report_draft_status_label(status)
        type_code = kind
        type_label = {"weekly": "周报", "monthly": "月报"}.get(kind, kind)
    return {
        "id": row.id,
        "kind": type_code,
        "kind_label": type_label,
        "status": status,
        "status_label": status_label,
        "created_at": isoformat(getattr(row, "created_at", None)),
        "deadline_at": isoformat(review_deadline(getattr(row, "created_at", None))),
        "overdue_days": overdue_days(getattr(row, "created_at", None), now=now),
        "superseded": getattr(row, "superseded_at", None) is not None
        or status == "superseded",
    }


EXCLUDED_ACCOUNT_KINDS = frozenset({"self", "demo", "test"})


def account_excluded_from_phase2(client: Any) -> bool:
    """阶段二计数排除的账号。

    列上有 account_kind 用列上的值；列为空则用阶段一同一识别函数。
    service_mode=self 不在此列（阶段一裁定第 5 条）。
    """
    if client is None:
        return False
    code = effective_account_kind(client).get("code")
    return code in EXCLUDED_ACCOUNT_KINDS


def phase2_counts(session: Session, advisor: str | None,
                  *, now: datetime | None = None) -> dict[str, Any]:
    """阶段二今日任务与告警队列的计数。唯一入口。

    口径与 workbench_counts 相同，并排除已标记自用/演示/测试账号。
    页面不得再各算一份。
    """
    from shared.utils.workbench_phase2 import phase2_count_payload
    return phase2_count_payload(session, advisor, now=now)


def alert_payload(row: AlertLog) -> dict[str, Any]:
    status = canonical_alert_status(row.status)
    return {
        "id": row.id,
        "flag": row.flag,
        "flag_label": alert_flag_label(row.flag),
        "status": row.status,
        "status_label": alert_status_label(status),
        "external_userid": row.external_userid,
        "created_at": isoformat(row.created_at),
    }
