"""营养师企微 Bot：把「今日任务」推成对话摘要（默认不代发客户）

配置：
  ADVISOR_USERIDS=userid1|userid2   # 企微成员账号，必填才推送
  PUBLIC_BASE_URL                   # 工作台链接。默认不带共享令牌；legacy 仍带 ?t=

每人只收到自己名下客户任务；未绑定营养师的客户任务会出现在每位营养师摘要中。
"""
from __future__ import annotations

import logging
import os
from typing import Any, Optional
from urllib.parse import quote

from ai_platform.shadow.daily_tasks import (
    KIND_LABEL, beijing_today, pick_next, run_daily_advisor_tasks,
)
from persistence.repositories import AdvisorTaskRepository, ClientRepository
from shared.utils.advisor_scope import filter_by_external_userid

logger = logging.getLogger("advisor_bot")

_KIND_ORDER = (
    "critical", "need_human", "plan_adherence", "vital_gap",
    "safety_pending", "draft_review", "reengage",
)


def advisor_userids_from_env() -> list[str]:
    raw = (os.environ.get("ADVISOR_USERIDS") or "").strip()
    if not raw:
        return []
    parts = []
    for chunk in raw.replace(",", "|").split("|"):
        u = chunk.strip()
        if u:
            parts.append(u)
    return parts


def workbench_dashboard_url(advisor_userid: str = "") -> str:
    base = (os.environ.get("PUBLIC_BASE_URL") or "").rstrip("/")
    if not base:
        return ""
    adv = (advisor_userid or "").strip()
    from gateway.auth.wecom_oauth import advisor_auth_mode
    if advisor_auth_mode() != "legacy":
        # 顾问在企业微信里用会话进入，推送链接不再携带共享令牌。
        url = f"{base}/workbench/dashboard"
        if adv:
            url += f"?advisor={quote(adv)}"
        return url
    token = os.environ.get("WORKBENCH_TOKEN") or ""
    if not token:
        return ""
    url = f"{base}/workbench/dashboard?t={quote(token)}"
    if adv:
        url += f"&advisor={quote(adv)}"
    return url


def build_digest(session, *, task_date: str | None = None,
                 refresh: bool = True,
                 advisor_userid: str | None = None) -> dict[str, Any]:
    """生成今日任务摘要文案；可按营养师过滤。"""
    if refresh:
        stats = run_daily_advisor_tasks(session, task_date=task_date)
        task_date = stats["task_date"]
    else:
        task_date = task_date or beijing_today()
        stats = {"task_date": task_date}

    tasks = AdvisorTaskRepository(session).list_open(task_date)
    clients = {c.external_userid: c for c in ClientRepository(session).list_all()}
    adv = (advisor_userid or "").strip()
    if adv:
        tasks = filter_by_external_userid(tasks, clients, adv)

    by_kind: dict[str, list] = {k: [] for k in _KIND_ORDER}
    for t in tasks:
        by_kind.setdefault(t.kind, []).append(t)

    who = f" · {adv}" if adv else ""
    lines = [f"【今日任务{who}】{task_date}",
             f"待处理 {len(tasks)} 条（确认后客服才催客户）"]
    now, why = pick_next(tasks)
    if now is not None:
        c = clients.get(now.external_userid)
        name = ((c.nickname if c else None) or "").strip() or (
            (now.external_userid or "")[:10] + "…")
        lines.append(f"现在先做：{name} — {now.title}")
        if why:
            lines.append(why)
    if not tasks:
        lines.append("今日暂无待决任务，辛苦了。")
    else:
        n = 0
        for kind in _KIND_ORDER:
            items = by_kind.get(kind) or []
            if not items:
                continue
            lines.append(f"\n· {KIND_LABEL.get(kind, kind)}（{len(items)}）")
            for t in items[:5]:
                n += 1
                c = clients.get(t.external_userid)
                name = ((c.nickname if c else None) or "").strip() or (
                    (t.external_userid or "")[:10] + "…")
                lines.append(f"  {n}. {name} — {t.title}")
            if len(items) > 5:
                lines.append(f"  …另有 {len(items) - 5} 条")

    url = workbench_dashboard_url(adv)
    if url:
        lines.append(f"\n打开工作台处理：{url}")

    text = "\n".join(lines)
    if len(text) > 1800:
        text = text[:1780].rstrip() + "\n…（完整列表见工作台）"
        if url:
            text += f"\n{url}"

    card_desc = (
        f"待处理 <div class=\"highlight\">{len(tasks)}</div> 条<br>"
        f"仅你名下客户 + 未绑定客户"
    )
    return {
        "task_date": task_date,
        "open": len(tasks),
        "text": text,
        "card_title": f"今日任务 · {task_date}",
        "card_description": card_desc,
        "url": url,
        "stats": stats,
        "advisor_userid": adv,
    }


def push_daily_digest(session, app_client, *,
                      userids: Optional[list[str]] = None,
                      use_textcard: bool = True) -> dict[str, Any]:
    """按营养师分别推送；每人只看自己范围内的任务。"""
    users = userids if userids is not None else advisor_userids_from_env()
    if not users:
        return {"ok": False, "skipped": True, "reason": "no_ADVISOR_USERIDS"}

    # 只刷新一次任务，再按人拆摘要
    run_daily_advisor_tasks(session)
    task_date = beijing_today()
    per: list[dict[str, Any]] = []
    errors: list[str] = []
    open_total = 0

    for uid in users:
        digest = build_digest(
            session, task_date=task_date, refresh=False, advisor_userid=uid)
        open_total += digest["open"]
        sent_as = "text"
        try:
            if use_textcard and digest.get("url"):
                app_client.send_textcard(
                    uid,
                    title=digest["card_title"],
                    description=digest["card_description"],
                    url=digest["url"],
                    btntxt="去处理",
                )
                sent_as = "textcard"
                try:
                    app_client.send_text(uid, digest["text"])
                except Exception as e:  # noqa: BLE001
                    logger.warning("企微任务明细文本发送失败 %s: %s", uid, e)
            else:
                app_client.send_text(uid, digest["text"])
            per.append({
                "userid": uid, "open": digest["open"], "sent_as": sent_as,
            })
        except Exception as e:  # noqa: BLE001
            logger.exception("企微今日任务推送失败 userid=%s", uid)
            errors.append(f"{uid}:{e}")
            per.append({
                "userid": uid, "open": digest["open"], "error": str(e),
            })

    ok = bool(per) and not errors
    return {
        "ok": ok or (bool(per) and len(errors) < len(users)),
        "skipped": False,
        "open": open_total,
        "task_date": task_date,
        "touser": "|".join(users),
        "per_advisor": per,
        "errors": errors,
        "sent_as": "per_advisor",
    }
