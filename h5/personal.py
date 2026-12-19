"""个人健康本 + 挂顾问（ADR-005 Phase 1.5）

- GET  /h5/me?u=&sig=&who=  只读一屏。who=self（默认）或 who=r1 切本人名下亲属档
- POST /h5/me/howami         生成「我最近怎么样」个人摘要（不过微信，仅本页）
- GET  /h5/bind?u=&sig=&advisor=   确认挂顾问（sig 覆盖 u 与 advisor）
- POST /h5/bind           执行绑定（顾问须与签名一致，且在已配置的白名单内）
- POST /h5/unbind         解绑（需签名）

饮食、方案打卡、档案事实只在企微对话里写。本页不提供第二套录入。
"""
from __future__ import annotations

import html
from datetime import datetime, timedelta, timezone
from urllib.parse import quote

from fastapi import APIRouter, Form, HTTPException, Query
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse

from ai_platform.shadow.howami import generate_howami
from gateway.auth.wecom_oauth import whitelist_allows
from h5.sign import export_url, me_url, profile_url, sign_uid, verify_bind, verify_uid
from persistence.db import get_session, init_db
from persistence.report_repository import ReportRepository
from persistence.repositories import (
    AdviceDraftRepository, ClientRepository, PlanRepository, RecordRepository,
    ShadowRepository,
)
from shared.constants import service_messages as sm
from shared.constants.service_mode import MODE_ADVISOR_BOUND, normalize_service_mode
from shared.utils.health_book import (
    WINDOW_DAYS, build_health_book, draft_is_stale, group_meals_by_day,
    merge_relative_slots, merge_shadow, records_as_shadow, resolve_book_person,
    shadow_meals_as_entries, today_eat_status,
)
from shared.utils.shadow_trend import LABELS, render_shadow_trend_charts

router = APIRouter(prefix="/h5", tags=["h5-personal"])


def _check(u: str, sig: str) -> None:
    if not u or not verify_uid(u, sig):
        raise HTTPException(
            status_code=403, detail="链接无效或已过期，请在对话中重新获取")


def _check_bind(u: str, advisor: str, sig: str) -> tuple[str, str]:
    """客户确认链接：签名必须盖住顾问，白名单已配置时名单外一律拒绝。

    返回签名里的客户 id 和顾问 id（去掉首尾空白）。未配置 ADVISOR_USERIDS
    时与其它入口一样不隔离（开发期）。签名不符时不先看白名单，避免用不同错误区分名单内外。
    """
    user = (u or "").strip()
    advisor = (advisor or "").strip()
    if not advisor:
        raise HTTPException(status_code=400, detail="缺少顾问标识 advisor")
    if not verify_bind(user, advisor, sig):
        raise HTTPException(
            status_code=403, detail="链接无效或已过期，请在对话中重新获取")
    if not whitelist_allows(advisor):
        raise HTTPException(status_code=403, detail="该顾问不可绑定")
    return user, advisor


def _shell(title: str, body: str, *, subtitle: str = "不是医疗诊断",
           kind: str = "self") -> str:
    return f"""<!DOCTYPE html>
<html lang="zh-CN"><head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{html.escape(title)}</title>
<style>
:root {{ --bg:#f6f4f1; --ink:#1a1a1a; --muted:#6b6560; --line:#ddd6cc;
  --accent:#2c5f4a; --warn:#8b1a1a; --warn-bg:#f8ecec; --card:#fff; }}
* {{ box-sizing:border-box; }}
body {{ margin:0; font-family:"PingFang SC","Noto Sans SC",sans-serif;
  background:var(--bg); color:var(--ink); font-size:15px; line-height:1.5; }}
header {{ padding:16px 16px 12px; background:#fff; border-bottom:1px solid var(--line); }}
header h1 {{ margin:0; font-size:20px; font-weight:600; }}
header .sub {{ color:var(--muted); font-size:12px; margin-top:4px; }}
main {{ padding:14px 16px 40px; display:flex; flex-direction:column; gap:12px; }}
section {{ background:var(--card); border:1px solid var(--line); border-radius:12px;
  padding:14px; }}
section h2 {{ margin:0 0 8px; font-size:13px; color:var(--muted); letter-spacing:.04em; }}
.badge {{ display:inline-block; font-size:12px; padding:3px 8px; border-radius:4px;
  background:#e8f2ec; color:var(--accent); }}
.badge.warn {{ background:var(--warn-bg); color:var(--warn); }}
.hint {{ color:var(--muted); font-size:13px; }}
.safety {{ background:var(--warn-bg); border:1px solid #e0b4b4; border-left:4px solid var(--warn);
  border-radius:12px; padding:10px 12px; }}
.safety h2 {{ color:var(--warn); margin:0 0 6px; font-size:13px; }}
.safety li {{ color:var(--warn); font-weight:600; }}
ul {{ margin:0; padding-left:18px; }}
li {{ margin:4px 0; }}
.who {{ display:flex; gap:8px; overflow-x:auto; -webkit-overflow-scrolling:touch; }}
.who a {{ text-decoration:none; color:var(--ink); background:#fff;
  border:1px solid var(--line); border-radius:999px; padding:6px 14px;
  font-size:14px; white-space:nowrap; }}
.who a.on {{ background:var(--accent); color:#fff; border-color:var(--accent); }}
.today {{ border-left:4px solid var(--accent); }}
.today .state {{ font-size:22px; font-weight:650; line-height:1.2; margin:0 0 6px; }}
.today ul {{ list-style:none; padding:0; margin:0; }}
.day-h {{ font-size:13px; font-weight:600; color:var(--accent); margin:10px 0 2px; }}
.day:first-child .day-h {{ margin-top:0; }}
.flag {{ color:var(--muted); font-size:12px; }}
.trend-grid {{ display:grid; gap:10px; }}
.trend {{ background:#faf9f7; border:1px solid var(--line); border-radius:8px; padding:10px; }}
.trend .label {{ font-weight:600; color:var(--accent); font-size:13px; }}
.trend .stat {{ font-size:11px; color:var(--muted); margin-top:4px; }}
.trend svg {{ width:100%; height:120px; display:block; }}
.row {{ display:flex; flex-wrap:wrap; gap:8px; margin-top:10px; align-items:center; }}
a.btn, button {{ display:inline-block; text-decoration:none; border:1px solid var(--line);
  background:#fff; color:var(--ink); border-radius:8px; padding:10px 14px; font-size:14px;
  cursor:pointer; }}
a.btn.primary, button.primary {{ background:var(--accent); color:#fff; border-color:var(--accent); }}
a.btn.danger, button.danger {{ color:var(--warn); border-color:#e0b4b4; }}
.draft {{ white-space:pre-wrap; background:#faf9f7; border:1px solid var(--line);
  border-radius:8px; padding:12px; font-size:14px; margin-top:8px; }}
code {{ font-size:12px; background:#eee; padding:1px 4px; border-radius:3px; }}
input[type=text] {{ width:100%; padding:10px; border:1px solid var(--line); border-radius:8px;
  font-size:15px; }}
</style></head><body>
<header><h1>{html.escape(title)}</h1>
<div class="sub">{html.escape(subtitle)}</div></header>
<main data-kind="{html.escape(kind)}">{body}</main>
</body></html>"""


def _load_book(session, client, shadow: dict) -> dict:
    """近 14 天客户自己的打卡记录 → 健康本视图模型。"""
    since = (datetime.now(timezone.utc).replace(tzinfo=None)
             - timedelta(days=WINDOW_DAYS))
    records = RecordRepository(session).list_since(client.id, since)
    return build_health_book(records, shadow)


def _me_href(u: str, sig: str, who_key: str) -> str:
    return f"/h5/me?u={quote(u)}&sig={quote(sig)}&who={quote(who_key)}"


def _fmt_val(value) -> str:
    if value is None or value == "":
        return ""
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value)


def _flag_html(flag: str) -> str:
    f = (flag or "").strip().upper()
    if f == "H":
        return " <span class='flag'>（报告↑）</span>"
    if f == "L":
        return " <span class='flag'>（报告↓）</span>"
    return ""


def _report_views(reports) -> list[dict]:
    out = []
    for rep in reports or []:
        inds = []
        for ind in (getattr(rep, "indicators", None) or []):
            inds.append({
                "name": (getattr(ind, "name", None) or getattr(ind, "raw_name", None) or ""),
                "value": getattr(ind, "value", None),
                "unit": getattr(ind, "unit", "") or "",
                "ref": getattr(ind, "ref_range", "") or "",
                "flag": getattr(ind, "abnormal_flag", "") or "",
            })
        out.append({
            "exam_date": getattr(rep, "exam_date", None) or "",
            "summary": getattr(rep, "summary", None) or "",
            "conclusions": list(getattr(rep, "conclusions", None) or []),
            "indicators": inds,
        })
    return out


def _switcher_html(u: str, sig: str, person: dict) -> str:
    if not person.get("has_relatives"):
        return ""
    selected = person["selected"]["key"]
    links = []
    for opt in person["options"]:
        cls = " class='on'" if opt["key"] == selected else ""
        links.append(
            f"<a{cls} href='{html.escape(_me_href(u, sig, opt['key']))}'>"
            f"{html.escape(opt['label'])}</a>"
        )
    return (
        f"<nav class='who' id='me-who' aria-label='切换档案'>"
        f"{''.join(links)}</nav>"
    )


def _today_html(status: dict) -> str:
    """大字是方案展示名。依从只作次要提示；not_yet 不写「还没说」。"""
    code = status["code"]
    name = str(status.get("display_name") or "").strip()
    bits = [
        f"<section id='me-today' class='today' data-status='{html.escape(code)}'>",
        "<h2>今日该吃</h2>",
    ]
    if name and code != "no_plan":
        bits.append(f"<div class='state'>{html.escape(name)}</div>")
    label = str(status.get("label") or "").strip()
    if label and code != "not_yet":
        bits.append(f"<p class='hint'>{html.escape(label)}</p>")
    if status.get("show_items") and status.get("items"):
        rows = []
        for it in status["items"]:
            extra = " · ".join(x for x in (it.get("dose"), it.get("timing")) if x)
            extra_html = f" <span class='hint'>{html.escape(extra)}</span>" if extra else ""
            rows.append(f"<li>{html.escape(it['name'])}{extra_html}</li>")
        bits.append(f"<ul>{''.join(rows)}</ul>")
    bits.append("</section>")
    return "".join(bits)


def _metric_rows(metrics: list) -> str:
    rows = []
    for m in metrics:
        if not isinstance(m, dict):
            continue
        name = str(m.get("name") or m.get("label") or m.get("type") or "").strip()
        if not name and m.get("value") is None:
            continue
        val = _fmt_val(m.get("value"))
        unit = str(m.get("unit") or "")
        ref = str(m.get("ref_range") or m.get("ref") or "").strip()
        ref_html = f" <span class='hint'>{html.escape(ref)}</span>" if ref else ""
        rows.append(
            f"<li>{html.escape(name)} <b>{html.escape(val)}</b> "
            f"{html.escape(unit)}{_flag_html(str(m.get('flag') or ''))}{ref_html}</li>"
        )
    return "".join(rows)


def _reports_html(reports: list[dict], shadow_metrics: list | None = None,
                  findings: list | None = None, summary: str = "",
                  exam_date: str = "") -> str:
    """体检数字只列出原文。不写诊断，也不画结论图。"""
    def _ind(m: dict) -> dict:
        return {
            "name": m.get("name") or m.get("type") or "",
            "value": m.get("value"),
            "unit": m.get("unit") or "",
            "ref": m.get("ref_range") or m.get("ref") or "",
            "flag": m.get("flag") or "",
        }

    parts: list[str] = []
    blocks = [dict(b) for b in (reports or [])]
    for b in blocks:
        b["indicators"] = list(b.get("indicators") or [])
        b["conclusions"] = list(b.get("conclusions") or [])
    if not blocks and (shadow_metrics or findings or summary or exam_date):
        blocks = [{
            "exam_date": exam_date,
            "summary": summary,
            "conclusions": list(findings or []),
            "indicators": [_ind(m) for m in (shadow_metrics or []) if isinstance(m, dict)],
        }]
    elif blocks:
        seen = {
            str(i.get("name") or "")
            for b in blocks for i in b["indicators"]
        }
        extra = []
        for m in shadow_metrics or []:
            if not isinstance(m, dict):
                continue
            name = str(m.get("name") or m.get("type") or "")
            if name and name not in seen:
                extra.append(_ind(m))
                seen.add(name)
        if extra:
            blocks.append({
                "exam_date": exam_date, "summary": "",
                "conclusions": [], "indicators": extra,
            })
        seen_c = {str(c).strip() for b in blocks for c in b["conclusions"]}
        extra_c = [c for c in (findings or []) if str(c).strip() and str(c).strip() not in seen_c]
        if extra_c and blocks:
            blocks[0]["conclusions"] = list(blocks[0]["conclusions"]) + extra_c
    if not blocks:
        return ""
    chunks = []
    for b in blocks:
        head = " · ".join(x for x in (
            str(b.get("exam_date") or "").strip(),
        ) if x)
        body = []
        if head:
            body.append(f"<p class='hint'>{html.escape(head)}</p>")
        summ = str(b.get("summary") or "").strip()
        if summ:
            body.append(f"<p>{html.escape(summ)}</p>")
        inds = _metric_rows([
            {"name": i.get("name"), "value": i.get("value"), "unit": i.get("unit"),
             "ref": i.get("ref"), "flag": i.get("flag")}
            for i in (b.get("indicators") or [])
        ])
        if inds:
            body.append(f"<ul>{inds}</ul>")
        cons = [str(c).strip() for c in (b.get("conclusions") or []) if str(c).strip()]
        if cons:
            items = "".join(f"<li>{html.escape(c)}</li>" for c in cons[:20])
            body.append(f"<p class='hint'>报告原文</p><ul>{items}</ul>")
        if body:
            chunks.append("".join(body))
    if not chunks:
        return ""
    parts.append(
        "<section id='me-reports'><h2>体检</h2>"
        "<p class='hint'>照报告原文列出，不是医疗诊断。</p>"
        + "".join(chunks) + "</section>"
    )
    return "".join(parts)


def _meal_li(m: dict) -> str:
    clock = ""
    raw_time = str(m.get("time") or "")
    if " " in raw_time:
        clock = raw_time.split(" ", 1)[1]
    elif raw_time and not raw_time[:1].isdigit():
        clock = raw_time
    head = " ".join(x for x in (m.get("meal") or "", clock) if x)
    note = ""
    if m.get("note"):
        note = f"<br><span class='hint'>{html.escape(str(m['note']))}</span>"
    prefix = f"{html.escape(head)} · " if head else ""
    return f"<li>{prefix}{html.escape(str(m.get('text') or ''))}{note}</li>"


def _meals_html(book: dict, shadow_meals: list) -> str:
    entries = list(book.get("meals") or [])
    entries.extend(shadow_meals_as_entries(
        shadow_meals, [m.get("text") or "" for m in entries]))
    # 健康本只展示近窗里排好的条目；分组不再截断到 20 条把某一天拆散
    groups = group_meals_by_day(entries[:40])
    if not groups:
        return ""
    blocks = []
    for g in groups:
        items = "".join(_meal_li(m) for m in g["items"])
        blocks.append(
            f"<div class='day' data-day='{html.escape(g['day'])}'>"
            f"<div class='day-h'>{html.escape(g['label'])}</div>"
            f"<ul>{items}</ul></div>"
        )
    return (
        f"<section id='me-meals'><h2>饮食</h2>"
        f"<p class='hint'>近 {WINDOW_DAYS} 天</p>"
        f"{''.join(blocks)}</section>"
    )


@router.get("/me", response_class=HTMLResponse)
def my_health_book(u: str = Query(""), sig: str = Query(""),
                   ok: str = Query(""), who: str = Query("")):
    """个人健康本：只读。who 只在本人已有的亲属档里切换，默认本人。"""
    _check(u, sig)
    init_db()
    session = get_session()
    try:
        crepo = ClientRepository(session)
        client = crepo.get_or_create(u, "")
        shadow = ShadowRepository(session).get_shadow(u)
        howami = AdviceDraftRepository(session).latest_howami_self(u)
        howami_text = (howami.draft_text if howami else "") or ""
        howami_at = getattr(howami, "created_at", None) if howami else None
        book = _load_book(session, client, shadow)
        rrepo = ReportRepository(session)
        relatives = merge_relative_slots(
            crepo.list_relatives(u), rrepo.list_relatives(client.id))
        person = resolve_book_person(who, relatives)
        selected = person["selected"]
        if selected["kind"] == "relative":
            pid = (selected.get("relative") or {}).get("profile_id")
            raw_reports = (
                rrepo.list_reports(client.id, subject_type="relative", relative_id=pid)
                if pid else [])
        else:
            raw_reports = rrepo.list_reports(client.id, subject_type="self")
        reports = _report_views(raw_reports)
        plan = PlanRepository(session).get_current(client.id)
        adherence = RecordRepository(session).today_adherence(client.id)
        status = today_eat_status(plan, adherence)
    finally:
        session.close()

    kind = selected["kind"]
    parts: list[str] = [_switcher_html(u, sig, person)]
    if ok:
        parts.append(f"<div class='badge'>{html.escape(ok)}</div>")

    if kind == "relative":
        rel = selected.get("relative") or {}
        who_bits = " ".join(x for x in (
            f"{rel.get('age')}岁" if rel.get("age") not in (None, "") else "",
            str(rel.get("gender") or ""),
        ) if x)
        if who_bits:
            parts.append(f"<p class='hint'>{html.escape(who_bits)}</p>")
        report_html = _reports_html(
            reports,
            shadow_metrics=list(rel.get("metrics") or []),
            findings=list(rel.get("findings") or []),
            summary=str(rel.get("summary") or ""),
            exam_date=str(rel.get("exam_date") or ""),
        )
        if report_html:
            parts.append(report_html)
        else:
            parts.append(
                "<section id='me-reports'><p class='hint'>"
                "这位亲属还没有体检记录。</p></section>")
        title = selected["label"]
        subtitle = "亲属档 · 不是医疗诊断"
        return HTMLResponse(_shell(title, "".join(parts), subtitle=subtitle, kind="relative"))

    parts.append(_today_html(status))
    parts.extend(_self_archive_html(
        u, sig, client, shadow, book, howami_text, howami_at, reports))
    return HTMLResponse(_shell("我的健康本", "".join(parts), kind="self"))


def _self_archive_html(u, sig, client, shadow, book, howami_text, howami_at,
                       reports) -> list[str]:
    """本人档：饮食按天、指标/体征只取本人。不渲染亲属体检。"""
    mode = normalize_service_mode(getattr(client, "service_mode", None))
    vitals = shadow.get("vitals") or []
    meals = shadow.get("meals") or []
    exercise = shadow.get("exercise") or []
    safety = shadow.get("safety") or []
    emotion = shadow.get("emotion") or []
    lifestyle = shadow.get("lifestyle") or []
    meds = list(client.meds or [])
    parts: list[str] = []

    if safety or meds:
        items = "".join(
            f"<li>{html.escape(str(s.get('kind','')))}： "
            f"{html.escape(str(s.get('text','')))}</li>"
            for s in safety[-8:][::-1]
        )
        meds_html = ""
        if meds:
            meds_html = "<p class='hint'>在服药：" + html.escape("、".join(meds[:12])) + "</p>"
        ul = f"<ul>{items}</ul>" if items else ""
        parts.append(
            f"<div class='safety'><h2>需留意</h2>{ul}{meds_html}</div>")

    meals_html = _meals_html(book, meals)
    if meals_html:
        parts.append(meals_html)

    report_html = _reports_html(reports)
    if report_html:
        parts.append(report_html)

    if vitals:
        charts = render_shadow_trend_charts(vitals)

        def _lab(v: dict) -> str:
            name = (v.get("name") or "").strip()
            ty = str(v.get("type") or "")
            if ty == "other" and name:
                return name
            if name:
                return name
            return LABELS.get(ty, ty)

        items = "".join(
            f"<li>{html.escape(_lab(v))} "
            f"<b>{html.escape(str(v.get('value','')))}</b> "
            f"{html.escape(str(v.get('unit') or ''))}</li>"
            for v in vitals[-8:][::-1]
        )
        parts.append(
            f"<section><h2>体征</h2>{charts or ''}<ul>{items}</ul></section>")

    if book["metrics"]:
        items = "".join(
            f"<li>{html.escape(v['time'])} · {html.escape(str(v['label']))} "
            f"<b>{html.escape(str(v['value']))}</b> {html.escape(str(v['unit']))}</li>"
            for v in book["metrics"][:12]
        )
        parts.append(
            f"<section id='me-metrics'><h2>最近指标</h2>"
            f"<p class='hint'>近 {WINDOW_DAYS} 天</p><ul>{items}</ul></section>")

    if book["exercise"] or exercise:
        rows = [
            f"<li>{html.escape(e['time'])} · {html.escape(e['text'])}</li>"
            for e in book["exercise"][:12]
        ]
        rows += [
            f"<li>{html.escape(str(e.get('activity') or ''))}"
            f"{(' · ' + html.escape(str(e['distance_text']))) if e.get('distance_text') else ''}"
            f"{(' · ' + html.escape(str(e['duration_text']))) if e.get('duration_text') else ''}"
            f"</li>"
            for e in exercise[-8:][::-1]
        ]
        parts.append(
            f"<section id='me-exercise'><h2>最近运动</h2><ul>{''.join(rows)}</ul></section>")

    if emotion:
        chips = " ".join(
            f"<span class='badge'>{html.escape(str(e.get('label') or ''))}</span>"
            for e in emotion[-8:][::-1] if e.get("label")
        )
        if chips:
            parts.append(
                f"<section><h2>情绪与状态</h2>"
                f"<div class='row'>{chips}</div></section>"
            )
    if lifestyle:
        chips = " ".join(
            f"<span class='badge'>{html.escape(str(e.get('label') or ''))}</span>"
            for e in lifestyle[-8:][::-1] if e.get("label")
        )
        if chips:
            parts.append(
                f"<section><h2>生活场景</h2>"
                f"<div class='row'>{chips}</div></section>"
            )

    if not (vitals or meals or exercise or safety or meds or emotion or lifestyle
            or book["meals"] or book["metrics"] or book["exercise"] or reports):
        parts.append(
            "<section><p class='hint'>还没有记录。在微信里跟助手说："
            "「空腹血糖 6.8」「中午吃了沙拉」「骑车半小时」即可记上。</p></section>"
        )

    # 摘要和账号状态放在记录后面，避免说明书挡在今日状态和饮食前面。
    howami_block = (
        f"<section><h2>我最近怎么样</h2>"
        f"<p class='hint'>近两周 · 仅本页 · 不是医疗诊断</p>"
        f"<form method='post' action='/h5/me/howami' class='row'>"
        f"<input type='hidden' name='u' value='{html.escape(u)}'>"
        f"<input type='hidden' name='sig' value='{html.escape(sig)}'>"
        f"<button class='primary' type='submit'>生成摘要</button></form>"
    )
    if howami_text:
        if draft_is_stale(howami_at, book["newest_record_at"]):
            howami_block += (
                "<p class='hint' id='me-howami-stale'>摘要之后又有新记录。</p>")
        howami_block += (
            f"<div class='draft' id='me-howami'>{html.escape(howami_text)}</div>")
    howami_block += "</section>"
    parts.append(howami_block)

    if mode == MODE_ADVISOR_BOUND:
        adv = html.escape(client.bound_advisor_userid or "")
        parts.append(
            f"<section><span class='badge'>已挂顾问</span>"
            f"<span class='hint'> · <code>{adv}</code></span>"
            f"<form method='post' action='/h5/unbind' class='row'>"
            f"<input type='hidden' name='u' value='{html.escape(u)}'>"
            f"<input type='hidden' name='sig' value='{html.escape(sig)}'>"
            f"<button type='submit' class='danger'>解除顾问绑定</button>"
            f"</form></section>"
        )
    else:
        parts.append(
            "<section><span class='badge'>自用模式</span>"
            f"<div class='row'><a class='btn' href='{html.escape(profile_url(u))}'>"
            f"完善档案</a></div></section>"
        )
    parts.append(
        "<section><h2>我的数据</h2>"
        "<p class='hint'>可导出本人数据。删除请在微信客服发送「删除我的数据」，"
        "核实身份后 7 天内完成。停止服务请发送「停止服务」。</p>"
        f"<div class='row'><a class='btn' href='{html.escape(export_url(u))}'>"
        "导出我的数据</a></div></section>"
    )
    return parts


@router.post("/me/howami")
def me_howami(u: str = Form(...), sig: str = Form(...)):
    """个人健康本生成摘要：落库 kind=howami_self，不向微信发送。"""
    _check(u, sig)
    init_db()
    session = get_session()
    try:
        client = ClientRepository(session).get_or_create(u, "")
        shadow = ShadowRepository(session).get_shadow(u)
        book = _load_book(session, client, shadow)
        result = generate_howami(
            merge_shadow(shadow, records_as_shadow(book)),
            meds=list(client.meds or []),
            completeness=float(client.profile_completeness or 0.0),
            profile_summary=dict(client.profile_summary or {}),
            newest_record_at=book["newest_record_at"],
        )
        AdviceDraftRepository(session).save(
            client_id=client.id,
            external_userid=u,
            open_kfid=client.open_kfid or "",
            kind="howami_self",
            user_text="我最近怎么样",
            draft_text=result["draft"],
        )
    finally:
        session.close()
    return RedirectResponse(
        url=f"/h5/me?u={quote(u)}&sig={quote(sig)}&ok={quote('摘要已生成')}",
        status_code=303,
    )


@router.get("/bind", response_class=HTMLResponse)
def bind_confirm(
    u: str = Query(""),
    sig: str = Query(""),
    advisor: str = Query(""),
):
    u, advisor = _check_bind(u, advisor, sig)

    init_db()
    session = get_session()
    try:
        client = ClientRepository(session).get_or_create(u, "")
        mode = normalize_service_mode(getattr(client, "service_mode", None))
        already = client.bound_advisor_userid if mode == MODE_ADVISOR_BOUND else None
    finally:
        session.close()

    if already:
        body = (
            f"<section><p>你已绑定顾问 <code>{html.escape(already)}</code>。</p>"
            f"<p class='hint'>{html.escape(sm.ADVISOR_BOUND_HINT)}</p>"
            f"<div class='row'><a class='btn primary' href='{html.escape(me_url(u))}'>"
            f"打开我的健康本</a></div></section>"
        )
        return HTMLResponse(_shell("挂顾问", body))

    body = (
        f"<section><h2>确认挂顾问</h2>"
        f"<p>顾问标识：<code>{html.escape(advisor)}</code></p>"
        f"<p class='hint'>{html.escape(sm.ADVISOR_BOUND_HINT)}</p>"
        f"<form method='post' action='/h5/bind' class='row'>"
        f"<input type='hidden' name='u' value='{html.escape(u)}'>"
        f"<input type='hidden' name='sig' value='{html.escape(sig)}'>"
        f"<input type='hidden' name='advisor' value='{html.escape(advisor)}'>"
        f"<button class='primary' type='submit'>确认绑定</button>"
        f"<a class='btn' href='{html.escape(me_url(u))}'>先看看健康本</a>"
        f"</form></section>"
    )
    return HTMLResponse(_shell("挂顾问", body))


@router.post("/bind")
def bind_submit(
    u: str = Form(...),
    sig: str = Form(...),
    advisor: str = Form(...),
):
    u, advisor = _check_bind(u, advisor, sig)
    init_db()
    session = get_session()
    try:
        _client, outcome = ClientRepository(session).claim_walk_in(
            u, "", advisor, create=True)
        if outcome == "kept_other":
            hint = "你已绑定顾问，这次不会改绑。"
        else:
            hint = sm.ADVISOR_BOUND_HINT
    finally:
        session.close()
    return RedirectResponse(
        url=(f"/h5/me?u={quote(u)}&sig={quote(sign_uid(u))}"
             f"&ok={quote(hint)}"),
        status_code=303,
    )


@router.get("/export")
def export_my_data(u: str = Query(""), sig: str = Query("")):
    """客户导出本人数据。签名链接即身份核实。"""
    _check(u, sig)
    init_db()
    session = get_session()
    try:
        from persistence.compliance import export_client_data
        payload = export_client_data(session, u)
    finally:
        session.close()
    return JSONResponse(
        payload,
        headers={"Content-Disposition": "attachment; filename=my-health-data.json"},
    )


@router.post("/unbind")
def unbind_submit(u: str = Form(...), sig: str = Form(...)):
    _check(u, sig)
    init_db()
    session = get_session()
    try:
        ClientRepository(session).unbind_advisor(u, "")
        from persistence.compliance import write_audit
        write_audit(
            session, actor=u, action="advisor_unbind",
            target=u, detail="data_stays_on_platform")
    finally:
        session.close()
    return RedirectResponse(
        url=f"/h5/me?u={quote(u)}&sig={quote(sig)}&ok={quote('已解除顾问绑定')}",
        status_code=303,
    )
