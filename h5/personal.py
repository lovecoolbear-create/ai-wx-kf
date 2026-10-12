"""个人健康本 + 挂顾问（ADR-005 Phase 1.5）

- GET  /h5/me?u=&sig=     个人只读一屏（曲线/饮食/运动/禁忌；无待确认操作）
- POST /h5/me/howami      生成「我最近怎么样」个人摘要（不过微信，仅本页）
- GET  /h5/bind?u=&sig=&advisor=   确认挂顾问
- POST /h5/bind           执行绑定
- POST /h5/unbind         解绑（需签名）
"""
from __future__ import annotations

import html
from urllib.parse import quote

from fastapi import APIRouter, Form, HTTPException, Query
from fastapi.responses import HTMLResponse, RedirectResponse

from ai_platform.shadow.howami import generate_howami
from h5.sign import me_url, profile_url, verify_uid
from persistence.db import get_session, init_db
from persistence.repositories import (
    AdviceDraftRepository, ClientRepository, RecordRepository, ShadowRepository,
)
from shared.constants import service_messages as sm
from shared.constants.service_mode import MODE_ADVISOR_BOUND, normalize_service_mode
from shared.utils.health_book import (
    WINDOW_DAYS, build_health_book, draft_is_stale, merge_shadow, records_as_shadow,
)
from shared.utils.shadow_trend import LABELS, render_shadow_trend_charts

router = APIRouter(prefix="/h5", tags=["h5-personal"])


def _check(u: str, sig: str) -> None:
    if not u or not verify_uid(u, sig):
        raise HTTPException(
            status_code=403, detail="链接无效或已过期，请在对话中重新获取")


def _shell(title: str, body: str) -> str:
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
header {{ padding:16px; background:#fff; border-bottom:1px solid var(--line); }}
header h1 {{ margin:0; font-size:18px; font-weight:600; }}
header .sub {{ color:var(--muted); font-size:12px; margin-top:4px; }}
main {{ padding:14px 16px 40px; display:flex; flex-direction:column; gap:12px; }}
section {{ background:var(--card); border:1px solid var(--line); border-radius:10px;
  padding:14px; }}
section h2 {{ margin:0 0 8px; font-size:13px; color:var(--muted); letter-spacing:.04em; }}
.badge {{ display:inline-block; font-size:12px; padding:3px 8px; border-radius:4px;
  background:#e8f2ec; color:var(--accent); }}
.badge.warn {{ background:var(--warn-bg); color:var(--warn); }}
.hint {{ color:var(--muted); font-size:13px; }}
.safety {{ background:var(--warn-bg); border:1px solid #e0b4b4; border-left:4px solid var(--warn);
  border-radius:8px; padding:10px 12px; }}
.safety h2 {{ color:var(--warn); margin:0 0 6px; font-size:13px; }}
.safety li {{ color:var(--warn); font-weight:600; }}
ul {{ margin:0; padding-left:18px; }}
li {{ margin:4px 0; }}
.trend-grid {{ display:grid; gap:10px; }}
.trend {{ background:#faf9f7; border:1px solid var(--line); border-radius:8px; padding:10px; }}
.trend .label {{ font-weight:600; color:var(--accent); font-size:13px; }}
.trend .stat {{ font-size:11px; color:var(--muted); margin-top:4px; }}
.trend svg {{ width:100%; height:120px; display:block; }}
.row {{ display:flex; flex-wrap:wrap; gap:8px; margin-top:10px; }}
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
<div class="sub">数据属于你本人 · 不是医疗诊断</div></header>
<main>{body}</main>
</body></html>"""


def _load_book(session, client, shadow: dict) -> dict:
    """近 14 天客户自己的打卡记录 → 健康本视图模型。"""
    from datetime import datetime, timedelta, timezone
    since = (datetime.now(timezone.utc).replace(tzinfo=None)
             - timedelta(days=WINDOW_DAYS))
    records = RecordRepository(session).list_since(client.id, since)
    return build_health_book(records, shadow)


@router.get("/me", response_class=HTMLResponse)
def my_health_book(u: str = Query(""), sig: str = Query(""),
                   ok: str = Query("")):
    """个人健康本：只读；无顾问待确认操作。可自生成「我最近怎么样」摘要。"""
    _check(u, sig)
    init_db()
    session = get_session()
    try:
        client = ClientRepository(session).get_or_create(u, "")
        shadow = ShadowRepository(session).get_shadow(u)
        howami = AdviceDraftRepository(session).latest_howami_self(u)
        howami_text = (howami.draft_text if howami else "") or ""
        howami_at = getattr(howami, "created_at", None) if howami else None
        book = _load_book(session, client, shadow)
    finally:
        session.close()

    mode = normalize_service_mode(getattr(client, "service_mode", None))
    vitals = shadow.get("vitals") or []
    meals = shadow.get("meals") or []
    exercise = shadow.get("exercise") or []
    safety = shadow.get("safety") or []
    emotion = shadow.get("emotion") or []
    lifestyle = shadow.get("lifestyle") or []
    meds = list(client.meds or [])

    parts: list[str] = []
    if ok:
        parts.append(f"<div class='badge'>{html.escape(ok)}</div>")

    if mode == MODE_ADVISOR_BOUND:
        adv = html.escape(client.bound_advisor_userid or "")
        parts.append(
            f"<section><span class='badge'>已挂顾问</span>"
            f"<p class='hint' style='margin:8px 0 0'>{html.escape(sm.ADVISOR_BOUND_HINT)}"
            f"<br>顾问标识：<code>{adv}</code></p>"
            f"<form method='post' action='/h5/unbind' class='row'>"
            f"<input type='hidden' name='u' value='{html.escape(u)}'>"
            f"<input type='hidden' name='sig' value='{html.escape(sig)}'>"
            f"<button type='submit' class='danger'>解除顾问绑定</button>"
            f"</form></section>"
        )
    else:
        parts.append(
            "<section><span class='badge'>自用模式</span>"
            "<p class='hint' style='margin:8px 0 0'>你可先自己记账。"
            "需要顾问时，打开对方发来的「挂顾问」链接完成绑定。</p>"
            f"<div class='row'><a class='btn' href='{html.escape(profile_url(u))}'>"
            f"完善健康档案</a></div></section>"
        )

    # 个人「我最近怎么样」——过闸门、不发微信
    howami_block = (
        f"<section><h2>我最近怎么样</h2>"
        f"<p class='hint'>根据近两周记录生成摘要，仅本页可见，不是医疗诊断。</p>"
        f"<form method='post' action='/h5/me/howami' class='row'>"
        f"<input type='hidden' name='u' value='{html.escape(u)}'>"
        f"<input type='hidden' name='sig' value='{html.escape(sig)}'>"
        f"<button class='primary' type='submit'>生成摘要</button></form>"
    )
    if howami_text:
        if draft_is_stale(howami_at, book["newest_record_at"]):
            howami_block += (
                "<p class='hint' id='me-howami-stale'>下面这份摘要生成后又有新记录，"
                "点「生成摘要」更新。</p>")
        howami_block += (
            f"<div class='draft' id='me-howami'>{html.escape(howami_text)}</div>")
    howami_block += "</section>"
    parts.append(howami_block)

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

    # 打卡记录（health_record）：客户在微信里记下的，含更正后的菜名
    if book["metrics"]:
        items = "".join(
            f"<li>{html.escape(v['time'])} · {html.escape(str(v['label']))} "
            f"<b>{html.escape(str(v['value']))}</b> {html.escape(str(v['unit']))}</li>"
            for v in book["metrics"][:12]
        )
        parts.append(
            f"<section id='me-metrics'><h2>最近指标（近 {WINDOW_DAYS} 天）</h2>"
            f"<ul>{items}</ul></section>")

    if book["meals"] or meals:
        rows = []
        for m in book["meals"][:20]:
            head = " ".join(x for x in (m["time"], m["meal"]) if x)
            note = ""
            if m["note"]:
                note = f"<br><span class='hint'>{html.escape(m['note'])}</span>"
            rows.append(
                f"<li>{html.escape(head)} · {html.escape(m['text'])}{note}</li>")
        for m in meals[-8:][::-1]:
            rows.append(
                f"<li>{html.escape(str(m.get('time') or '聊天里提到'))} · "
                f"{html.escape(str(m.get('text','')))}</li>")
        parts.append(
            f"<section id='me-meals'><h2>最近饮食（近 {WINDOW_DAYS} 天）</h2>"
            f"<ul>{''.join(rows)}</ul></section>")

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
                f"<p class='hint'>随手记，不是心理诊断。</p>"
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
                f"<p class='hint'>场景标签，方便建议说人话。</p>"
                f"<div class='row'>{chips}</div></section>"
            )

    if not (vitals or meals or exercise or safety or meds or emotion or lifestyle
            or book["meals"] or book["metrics"] or book["exercise"]):
        parts.append(
            "<section><p class='hint'>还没有记录。在微信里跟助手说："
            "「空腹血糖 6.8」「中午吃了沙拉」「骑车半小时」即可记上。</p></section>"
        )

    return HTMLResponse(_shell("我的健康本", "".join(parts)))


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
    _check(u, sig)
    advisor = (advisor or "").strip()
    if not advisor:
        raise HTTPException(status_code=400, detail="缺少顾问标识 advisor")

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
    _check(u, sig)
    advisor = (advisor or "").strip()
    if not advisor:
        raise HTTPException(status_code=400, detail="缺少顾问标识")
    init_db()
    session = get_session()
    try:
        ClientRepository(session).bind_advisor(u, "", advisor)
    finally:
        session.close()
    return RedirectResponse(
        url=(f"/h5/me?u={quote(u)}&sig={quote(sig)}"
             f"&ok={quote(sm.ADVISOR_BOUND_HINT)}"),
        status_code=303,
    )


@router.post("/unbind")
def unbind_submit(u: str = Form(...), sig: str = Form(...)):
    _check(u, sig)
    init_db()
    session = get_session()
    try:
        ClientRepository(session).unbind_advisor(u, "")
    finally:
        session.close()
    return RedirectResponse(
        url=f"/h5/me?u={quote(u)}&sig={quote(sig)}&ok={quote('已解除顾问绑定')}",
        status_code=303,
    )
