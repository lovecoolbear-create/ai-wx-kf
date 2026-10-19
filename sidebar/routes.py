"""企微聊天侧边栏（主路径 Phase 1）

顾问在客户对话框旁打开：
  /sidebar?t=<SIDEBAR_TOKEN>&u=<external_userid>

鉴权：
- 独立 SIDEBAR_TOKEN，不再与工作台共用 WORKBENCH_TOKEN；
- 默认身份来自企业微信 OAuth 会话 Cookie `wb_advisor_sess`（见 /auth/wecom/login）。
  `?advisor=` 不能授权。白名单（ADVISOR_USERIDS）启用时，会话 userid 不在名单内 → 403；
  只能读写自己绑定客户的档案（查 ClientProfile.bound_advisor_userid）；
- bind/unbind 只能操作调用者自己的绑定。
- 紧急回滚：ADVISOR_AUTH=legacy 恢复 `?advisor=` 自报。
未配置白名单时为开发期行为（不隔离），与工作台一致。
当前客户 external_userid 仍由 `u=` 传入（getCurExternalContact 属 B-PR2，本模块不做）。

一屏：有数据才显示——禁忌红条、体征曲线、最近饮食/运动、待确认；
「我最近怎么样」草稿区始终保留（操作面）。
"""
from __future__ import annotations

import html
import secrets
from urllib.parse import quote

from fastapi import APIRouter, Depends, Form, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from ai_platform.shadow.howami import generate_howami
from h5.sign import bind_url, me_url
from persistence.db import get_session, init_db
from persistence.models import ProfilePending
from persistence.repositories import (
    AdviceDraftRepository, ClientRepository, ShadowRepository,
)
from shared.constants.service_mode import MODE_ADVISOR_BOUND, normalize_service_mode
from shared.utils.advisor_scope import client_in_advisor_scope
from shared.utils.safety_conflict import find_safety_conflicts
from shared.utils.shadow_trend import LABELS, render_shadow_trend_charts
import os


def _allowed_advisors() -> list[str]:
    from ai_platform.shadow.advisor_bot import advisor_userids_from_env
    return advisor_userids_from_env()


def _resolve_advisor(request: Request, advisor_q: str) -> str:
    """OAuth 会话 userid；legacy 时只认 ?advisor=。未配置白名单则返回空（不隔离）。"""
    from gateway.auth.wecom_oauth import resolve_advisor_userid
    return resolve_advisor_userid(request, advisor_q, legacy_cookie=False)


def _require_advisor(request: Request, advisor_q: str) -> str:
    """白名单启用时必须已有合法顾问身份，否则 403。查询参数不能代替会话。"""
    adv = _resolve_advisor(request, advisor_q)
    if _allowed_advisors() and not adv:
        raise HTTPException(
            status_code=403, detail="缺少顾问身份，请通过企业微信登录")
    return adv


def _owned_client_or_none(session, u: str, adv: str):
    """只读查客户并校验归属；客户已挂其他顾问时 403。不存在返回 None。"""
    client = ClientRepository(session).get_by_external_userid(u)
    if client is not None and adv and not client_in_advisor_scope(client, adv):
        raise HTTPException(status_code=403, detail="该客户属于其他顾问")
    return client


def create_sidebar_router(token: str) -> APIRouter:
    def _oauth_write_guard(request: Request) -> None:
        """默认模式下，写操作只认 OAuth 会话，不认 ?advisor=。"""
        from gateway.auth.wecom_oauth import advisor_auth_mode
        if request.method not in {"POST", "PUT", "PATCH", "DELETE"}:
            return
        if advisor_auth_mode() == "legacy":
            return
        if not _allowed_advisors():
            return
        if not _resolve_advisor(request, ""):
            raise HTTPException(
                status_code=403, detail="缺少顾问身份，请通过企业微信登录")

    router = APIRouter(
        prefix="/sidebar",
        tags=["sidebar"],
        dependencies=[Depends(_oauth_write_guard)],
    )

    def _auth(t: str) -> None:
        if not t or not secrets.compare_digest(t, token):
            raise HTTPException(status_code=403, detail="无效令牌")

    @router.get("", response_class=HTMLResponse)
    def sidebar_home(
        request: Request,
        t: str = Query(""),
        u: str = Query("", description="external_userid"),
        ok: str = Query(""),
        advisor: str = Query("", description="legacy 模式下的顾问 userid"),
    ):
        _auth(t)
        adv = _require_advisor(request, advisor)
        if not u:
            return HTMLResponse(_shell(
                t, "",
                "<p class='hint'>请带上客户 external_userid："
                f"<code>/sidebar?t=…&amp;u=客户ID&amp;advisor=顾问ID</code></p>"
                "<p class='hint'>开发可用 "
                "<code>POST /wecom/archive/dev/ingest</code> 写入演示数据。</p>",
            ))
        init_db()
        session = get_session()
        try:
            # P0-1：先只读校验归属，归属他人直接 403（不建档）
            _owned_client_or_none(session, u, adv)
            repo = ShadowRepository(session)
            client = repo.get_or_create_client(u)
            shadow = repo.get_shadow(u)
            pending = repo.list_pending(u)
            howami = AdviceDraftRepository(session).latest_howami(u)
            recent = repo.list_recent_contents(u, limit=20)
            conflicts = find_safety_conflicts(
                shadow=shadow,
                meds=list(client.meds or []),
                draft_text=(howami.draft_text if howami else "") or "",
                pending=pending,
                extra_texts=recent,
            )
            body = _render_panels(
                t, u, shadow, pending, howami,
                flash=ok, conflicts=conflicts,
                meds=list(client.meds or []),
                service_mode=getattr(client, "service_mode", None),
                bound_advisor=getattr(client, "bound_advisor_userid", None),
                advisor=adv,
            )
        finally:
            session.close()
        return HTMLResponse(_shell(t, u, body))

    def _back_url(t: str, u: str, adv: str, ok: str = "") -> str:
        base = f"/sidebar?t={quote(t)}&u={quote(u)}"
        if adv:
            base += f"&advisor={quote(adv)}"
        if ok:
            base += f"&ok={quote(ok)}"
        return base

    @router.post("/pending/{pending_id}/resolve")
    def resolve_pending(
        request: Request,
        pending_id: int,
        t: str = Form(...),
        u: str = Form(...),
        action: str = Form(...),
        advisor: str = Query("", description="legacy 模式下的顾问 userid"),
    ):
        _auth(t)
        adv = _require_advisor(request, advisor)
        init_db()
        session = get_session()
        try:
            # P0-1：归属校验 + 待确认项必须属于请求的客户（防 pending_id 遍历）
            _owned_client_or_none(session, u, adv)
            row = session.get(ProfilePending, pending_id)
            if row is None or (row.external_userid or "") != u:
                raise HTTPException(status_code=404, detail="待确认项不存在")
            ok = ShadowRepository(session).resolve_pending(pending_id, action)
        finally:
            session.close()
        if not ok:
            raise HTTPException(status_code=400, detail="无法处理该待确认项")
        return RedirectResponse(url=_back_url(t, u, adv), status_code=303)

    @router.post("/howami")
    def gen_howami(
        request: Request,
        t: str = Form(...),
        u: str = Form(...),
        advisor: str = Query("", description="legacy 模式下的顾问 userid"),
    ):
        """生成「我最近怎么样」草稿并落库；不向客户发送。"""
        _auth(t)
        adv = _require_advisor(request, advisor)
        init_db()
        session = get_session()
        try:
            _owned_client_or_none(session, u, adv)
            srepo = ShadowRepository(session)
            client = srepo.get_or_create_client(u)
            shadow = srepo.get_shadow(u)
            result = generate_howami(
                shadow,
                meds=list(client.meds or []),
                completeness=float(client.profile_completeness or 0.0),
                profile_summary=dict(client.profile_summary or {}),
            )
            AdviceDraftRepository(session).save(
                client_id=client.id,
                external_userid=u,
                open_kfid=client.open_kfid or "",
                kind="howami",
                user_text="我最近怎么样",
                draft_text=result["draft"],
            )
        finally:
            session.close()
        return RedirectResponse(
            url=_back_url(t, u, adv, ok="草稿已生成"),
            status_code=303)

    @router.post("/bind")
    def sidebar_bind(
        request: Request,
        t: str = Form(...),
        u: str = Form(...),
        target_advisor: str = Form("", description="开发期手动指定绑定目标"),
        legacy_advisor: str = Form("", alias="advisor",
                                   description="兼容旧版表单字段名"),
        advisor: str = Query("", description="legacy 模式下的调用者顾问身份"),
    ):
        """顾问侧一键把当前客户标为已挂顾问（亦可让客户点签名链接自助确认）。

        P0-1：已鉴权身份的调用者只能把客户绑定到自己名下；
        客户已挂其他顾问时拒绝改写。未配置白名单时保留旧行为（表单指定目标，
        兼容旧字段名 advisor）。
        """
        _auth(t)
        adv = _resolve_advisor(request, advisor)
        if _allowed_advisors() and not adv:
            raise HTTPException(
                status_code=403, detail="缺少顾问身份，请通过企业微信登录")
        init_db()
        session = get_session()
        try:
            client = _owned_client_or_none(session, u, adv)
            if adv:
                target = adv
            else:
                target = (target_advisor or legacy_advisor or "").strip()
                if client is not None:
                    bound = (client.bound_advisor_userid or "").strip()
                    if bound and bound != target:
                        raise HTTPException(
                            status_code=403, detail="该客户已挂其他顾问")
            if not target:
                raise HTTPException(status_code=400, detail="缺少顾问 ID")
            ClientRepository(session).bind_advisor(u, "", target)
        finally:
            session.close()
        return RedirectResponse(
            url=_back_url(t, u, adv, ok="已标记挂顾问"),
            status_code=303)

    @router.post("/unbind")
    def sidebar_unbind(
        request: Request,
        t: str = Form(...),
        u: str = Form(...),
        advisor: str = Query("", description="legacy 模式下的调用者顾问身份"),
    ):
        """P0-1：只能解除自己名下的绑定，他人的绑定拒绝操作。"""
        _auth(t)
        adv = _resolve_advisor(request, advisor)
        if _allowed_advisors() and not adv:
            raise HTTPException(
                status_code=403, detail="缺少顾问身份，请通过企业微信登录")
        init_db()
        session = get_session()
        try:
            client = _owned_client_or_none(session, u, adv)
            if adv and client is not None:
                bound = (client.bound_advisor_userid or "").strip()
                if bound and bound != adv:
                    raise HTTPException(
                        status_code=403, detail="该客户属于其他顾问，无权解绑")
            ClientRepository(session).unbind_advisor(u, "")
        finally:
            session.close()
        return RedirectResponse(
            url=_back_url(t, u, adv, ok="已解除绑定"),
            status_code=303)

    return router


def _shell(t: str, u: str, content: str) -> str:
    uid = html.escape(u or "（未指定客户）")
    return f"""<!DOCTYPE html>
<html lang="zh-CN"><head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<meta name="color-scheme" content="light">
<title>健康档案副驾驶</title>
<style>
:root {{ --bg:#f6f4f1; --ink:#1a1a1a; --muted:#6b6560; --line:#ddd6cc;
  --warn:#8b1a1a; --warn-bg:#f8ecec; --card:#fff; --accent:#2c5f4a;
  --tap:44px; --pad:max(12px, env(safe-area-inset-left));
  --padr:max(12px, env(safe-area-inset-right));
  --padb:max(16px, env(safe-area-inset-bottom)); }}
* {{ box-sizing:border-box; }}
html {{ -webkit-text-size-adjust:100%; }}
body {{ margin:0; font-family:"PingFang SC","Noto Sans SC",sans-serif;
  background:var(--bg); color:var(--ink); font-size:15px; line-height:1.5;
  overflow-x:hidden; }}
header {{ padding:12px var(--padr) 10px var(--pad); border-bottom:1px solid var(--line);
  background:#fff; position:sticky; top:0; z-index:20;
  padding-top:max(12px, env(safe-area-inset-top)); }}
header h1 {{ margin:0; font-size:16px; font-weight:600; letter-spacing:.02em; }}
header .sub {{ color:var(--muted); font-size:12px; margin-top:4px;
  word-break:break-all; }}
main {{ padding:12px var(--padr) calc(72px + var(--padb)) var(--pad);
  display:flex; flex-direction:column; gap:12px; max-width:560px; margin:0 auto; }}
section {{ background:var(--card); border:1px solid var(--line); border-radius:10px;
  padding:14px; }}
section h2 {{ margin:0 0 8px; font-size:13px; font-weight:600; color:var(--muted);
  text-transform:none; letter-spacing:.04em; }}
.safety-bar {{ background:var(--warn-bg); border:1px solid #e0b4b4; border-left:4px solid var(--warn);
  border-radius:10px; padding:12px 14px; position:sticky; top:56px; z-index:15; }}
.safety-bar h2 {{ color:var(--warn); margin:0 0 6px; font-size:14px; }}
.safety-bar ul {{ margin:0; padding-left:18px; }}
.safety-bar li {{ color:var(--warn); font-weight:600; margin:3px 0; font-size:14px; }}
.conflict-bar {{ background:#fff5f0; border:1px solid #efc4b0; border-left:4px solid #c45c26;
  border-radius:10px; padding:12px 14px; }}
.conflict-bar h2 {{ color:#c45c26; margin:0 0 6px; font-size:14px; }}
.conflict-bar .item {{ margin:6px 0; font-size:14px; }}
.conflict-bar .item b {{ color:#9a3b12; }}
.conflict-bar .only {{ font-size:12px; color:var(--muted); margin-top:6px; }}
.meds-chip {{ display:inline-block; background:#f0e6df; color:#6b3a22; font-size:12px;
  padding:4px 10px; border-radius:4px; margin:2px 4px 2px 0; }}
.empty {{ color:var(--muted); font-size:14px; }}
.hint {{ color:var(--muted); font-size:13px; }}
.flash {{ background:#e8f2ec; color:var(--accent); padding:10px 12px; border-radius:8px;
  font-size:14px; }}
details.service-mode {{ background:var(--card); border:1px solid var(--line); border-radius:10px;
  padding:12px 14px; }}
details.service-mode > summary {{ cursor:pointer; color:var(--muted); font-size:14px;
  font-weight:600; list-style:none; min-height:var(--tap); display:flex; align-items:center; }}
details.service-mode > summary::-webkit-details-marker {{ display:none; }}
details.service-mode[open] > summary {{ margin-bottom:8px; }}
ul {{ margin:0; padding-left:18px; }}
li {{ margin:6px 0; }}
.pending {{ border-left:3px solid var(--warn); padding-left:10px; margin:10px 0; }}
.pending .red {{ color:var(--warn); font-weight:600; font-size:14px; }}
.pending form {{ display:flex; flex-wrap:wrap; gap:8px; margin-top:8px; }}
.draft {{ white-space:pre-wrap; background:#faf9f7; border:1px solid var(--line);
  border-radius:8px; padding:12px; font-size:14px; margin:8px 0;
  max-height:40vh; overflow:auto; -webkit-overflow-scrolling:touch; }}
.row {{ display:flex; flex-wrap:wrap; gap:8px; align-items:stretch; margin-top:8px; }}
button, a.btn {{ border:1px solid var(--line); background:#fff; border-radius:8px;
  padding:10px 14px; font-size:14px; cursor:pointer; min-height:var(--tap);
  display:inline-flex; align-items:center; justify-content:center;
  text-decoration:none; color:inherit; touch-action:manipulation;
  -webkit-tap-highlight-color:transparent; }}
.pending form button, .row button, .row a.btn {{ flex:1 1 140px; }}
button.ok {{ border-color:var(--accent); color:var(--accent); }}
button.no {{ color:var(--warn); }}
button.primary, a.btn.primary {{ background:var(--accent); color:#fff; border-color:var(--accent); }}
code {{ font-size:12px; background:#eee; padding:2px 5px; border-radius:3px;
  word-break:break-all; }}
.trend-grid {{ display:grid; grid-template-columns:1fr; gap:10px; margin-bottom:8px; }}
.trend {{ background:#faf9f7; border:1px solid var(--line); border-radius:8px; padding:10px 12px; }}
.trend-head {{ display:flex; align-items:center; gap:8px; flex-wrap:wrap; margin-bottom:4px; }}
.trend .label {{ font-size:14px; font-weight:600; color:var(--accent); }}
.trend .stat {{ font-size:12px; color:var(--muted); margin-top:4px; }}
.trend svg {{ width:100%; height:auto; max-height:140px; display:block; }}
.recent {{ margin:0; padding-left:18px; font-size:14px; }}
.dock {{ position:fixed; left:0; right:0; bottom:0; z-index:30;
  background:rgba(255,255,255,.96); border-top:1px solid var(--line);
  padding:8px var(--padr) var(--padb) var(--pad);
  display:flex; gap:8px; max-width:560px; margin:0 auto; }}
.dock button, .dock a.btn {{ flex:1; }}
@media (min-width:480px) {{
  body {{ font-size:14px; }}
  main {{ padding-bottom:32px; }}
  .dock {{ display:none; }}
  .pending form button, .row button {{ flex:0 1 auto; }}
}}
</style></head><body>
<header>
  <h1>健康档案 · 副驾驶</h1>
  <div class="sub">客户 {uid} · 草稿默认不发送 · 仅顾问可见</div>
</header>
<main>{content}</main>
<script>
function copyPlain(id, tipId) {{
  const el = document.getElementById(id);
  if (!el) return;
  const done = () => {{
    const tip = document.getElementById(tipId);
    if (tip) {{ tip.textContent = '已复制，贴到对话发给客户'; tip.style.display = 'block'; }}
  }};
  if (navigator.clipboard && navigator.clipboard.writeText) {{
    navigator.clipboard.writeText(el.innerText.trim()).then(done).catch(() => fallbackCopy(el, done));
  }} else {{
    fallbackCopy(el, done);
  }}
}}
function copyDraft(id) {{
  const el = document.getElementById(id);
  if (!el) return;
  const done = () => {{
    const tip = document.getElementById('copy-tip');
    if (tip) {{ tip.textContent = '已复制，请粘贴到企微对话后发送'; tip.style.display='block'; }}
    const dtip = document.getElementById('dock-copy-tip');
    if (dtip) {{ dtip.textContent = '已复制'; dtip.style.display='block'; }}
  }};
  if (navigator.clipboard && navigator.clipboard.writeText) {{
    navigator.clipboard.writeText(el.innerText).then(done).catch(() => fallbackCopy(el, done));
  }} else {{
    fallbackCopy(el, done);
  }}
}}
function fallbackCopy(el, done) {{
  const range = document.createRange();
  range.selectNodeContents(el);
  const sel = window.getSelection();
  sel.removeAllRanges();
  sel.addRange(range);
  try {{ document.execCommand('copy'); }} catch (e) {{}}
  sel.removeAllRanges();
  done();
}}
function scrollHowami() {{
  const el = document.getElementById('howami-section');
  if (el) el.scrollIntoView({{ behavior:'smooth', block:'start' }});
}}
</script>
</body></html>"""


def _vital_label(ty: str) -> str:
    return LABELS.get(ty, ty)


def _vital_row_label(v: dict) -> str:
    name = (v.get("name") or "").strip()
    ty = str(v.get("type") or "")
    if ty == "other" and name:
        return name
    if name and ty in ("blood_sugar", "blood_glucose", "weight",
                       "heart_rate", "temperature", "blood_pressure"):
        # 报告项目名更具体时优先（如「空腹血糖」）
        return name
    return _vital_label(ty)


def _render_panels(t: str, u: str, shadow: dict, pending: list,
                   howami, flash: str = "", conflicts: list | None = None,
                   meds: list | None = None,
                   service_mode: str | None = None,
                   bound_advisor: str | None = None,
                   advisor: str = "") -> str:
    """有数据才出板块；禁忌置顶红条；冲突仅顾问可见；体征优先曲线。"""
    vitals = shadow.get("vitals") or []
    meals = shadow.get("meals") or []
    exercise = shadow.get("exercise") or []
    safety = shadow.get("safety") or []
    emotion = shadow.get("emotion") or []
    lifestyle = shadow.get("lifestyle") or []
    conflicts = conflicts or []
    meds = meds or []
    # P0-1：调用者身份随表单 action 透传，后端据此做归属校验
    adv_q = f"?advisor={quote(advisor)}" if advisor else ""
    mode = normalize_service_mode(service_mode)
    default_adv = (
        (bound_advisor or "").strip()
        or os.environ.get("ADVISOR_DEFAULT_USERID", "").strip()
        or "advisor1"
    )

    parts: list[str] = []
    if flash:
        parts.append(f"<div class='flash'>{html.escape(flash)}</div>")

    # 一键复制已有签名健康本链接，顾问贴到企微发给客户。不新开登录。
    me_share = me_url(u)
    parts.append(
        "<section id='share-me'><h2>发给客户</h2>"
        "<div class='row'>"
        "<button type='button' class='primary' id='copy-me-link' "
        "onclick=\"copyPlain('me-link','me-copy-tip')\">复制健康本链接</button>"
        f"<a class='btn' href='{html.escape(me_share)}' target='_blank'>预览</a>"
        "</div>"
        f"<p class='hint' id='me-link' style='word-break:break-all;margin-top:8px'>"
        f"{html.escape(me_share)}</p>"
        "<p class='hint' id='me-copy-tip' style='display:none'></p>"
        "</section>"
    )

    # 1) 禁忌红条置顶（P3）+ 画像用药芯片 — 有数据才显示
    if safety or meds:
        items = "".join(
            f"<li>{html.escape(str(s.get('kind', '')))}： "
            f"{html.escape(str(s.get('text', '')))}</li>"
            for s in safety[-8:][::-1]
        )
        meds_html = ""
        if meds:
            chips = "".join(
                f"<span class='meds-chip'>{html.escape(str(m))}</span>"
                for m in meds[:12]
            )
            meds_html = f"<div style='margin-top:6px'>在服药：{chips}</div>"
        ul = f"<ul>{items}</ul>" if items else ""
        parts.append(
            f"<div class='safety-bar' role='alert'>"
            f"<h2>禁忌 · 请先看这里</h2>{ul}{meds_html}</div>"
        )

    # 1b) 冲突提醒（仅顾问；有命中才显示）
    if conflicts:
        items = "".join(
            f"<div class='item'><b>{html.escape(c.title)}</b> — "
            f"{html.escape(c.detail)}</div>"
            for c in conflicts
        )
        parts.append(
            f"<div class='conflict-bar' data-conflicts='{len(conflicts)}'>"
            f"<h2>冲突提醒 · 仅顾问可见</h2>{items}"
            f"<p class='only'>不要把本条提示原文转发给客户；改写后再发。</p></div>"
        )

    # 2) 待确认（有才显示）
    if pending:
        blocks = []
        for p in pending:
            ed = p.extracted_data or {}
            blocks.append(
                f"<div class='pending'>"
                f"<div class='red'>{html.escape(str(ed.get('kind', '')))} · "
                f"{html.escape(str(ed.get('text', '')))}</div>"
                f"<div class='hint'>置信度 {p.confidence:.2f}</div>"
                f"<form method='post' action='/sidebar/pending/{p.id}/resolve{adv_q}'>"
                f"<input type='hidden' name='t' value='{html.escape(t)}'>"
                f"<input type='hidden' name='u' value='{html.escape(u)}'>"
                f"<button class='ok' name='action' value='approve' type='submit'>确认写入</button>"
                f"<button class='no' name='action' value='reject' type='submit'>驳回</button>"
                f"</form></div>"
            )
        parts.append(
            f"<section><h2>待确认</h2>{''.join(blocks)}</section>"
        )

    # 3) 体征：曲线 + 最近几条
    if vitals:
        charts = render_shadow_trend_charts(vitals)
        items = "".join(
            f"<li>{html.escape(_vital_row_label(v))} "
            f"<b>{html.escape(str(v.get('value', '')))}</b> "
            f"{html.escape(str(v.get('unit') or ''))}"
            f"{(' · ' + html.escape(str(v['time']))) if v.get('time') else ''}</li>"
            for v in vitals[-8:][::-1]
        )
        body = (charts or "") + f"<ul class='recent'>{items}</ul>"
        parts.append(f"<section><h2>体征</h2>{body}</section>")

    # 4) 最近饮食
    if meals:
        items = "".join(
            f"<li>{html.escape(str(m.get('time') or '随手'))} · "
            f"{html.escape(str(m.get('text', '')))}"
            f"{('（' + html.escape('、'.join(m.get('features') or [])) + '）') if m.get('features') else ''}"
            f"</li>"
            for m in meals[-8:][::-1]
        )
        parts.append(f"<section><h2>最近饮食</h2><ul>{items}</ul></section>")

    # 5) 最近运动
    if exercise:
        items = "".join(
            f"<li>{html.escape(str(e.get('activity') or ''))}"
            f"{(' · ' + html.escape(str(e['distance_text']))) if e.get('distance_text') else ''}"
            f"{(' · ' + html.escape(str(e['duration_text']))) if e.get('duration_text') else ''}"
            f"{(' · ' + html.escape(str(e['feeling']))) if e.get('feeling') else ''}"
            f"</li>"
            for e in exercise[-8:][::-1]
        )
        parts.append(f"<section><h2>最近运动</h2><ul>{items}</ul></section>")

    # 5b) 情绪 / 生活场景（轻量标签，有才显示）
    if emotion:
        chips = "".join(
            f"<span class='meds-chip'>{html.escape(str(e.get('label') or ''))}</span>"
            for e in emotion[-8:][::-1] if e.get("label")
        )
        if chips:
            parts.append(
                f"<section><h2>情绪与状态</h2>"
                f"<p class='hint'>随手记，不是心理诊断。</p>{chips}</section>"
            )
    if lifestyle:
        chips = "".join(
            f"<span class='meds-chip'>{html.escape(str(e.get('label') or ''))}</span>"
            for e in lifestyle[-8:][::-1] if e.get("label")
        )
        if chips:
            parts.append(
                f"<section><h2>生活场景</h2>"
                f"<p class='hint'>场景标签，方便建议说人话。</p>{chips}</section>"
            )

    # 6) 草稿区始终保留
    gen_form = (
        f"<form method='post' action='/sidebar/howami{adv_q}' class='row' id='howami-form'>"
        f"<input type='hidden' name='t' value='{html.escape(t)}'>"
        f"<input type='hidden' name='u' value='{html.escape(u)}'>"
        f"<button class='primary' type='submit'>生成「我最近怎么样」</button>"
        f"</form>"
        f"<p class='hint'>先读近 14 天档案再写；默认不发送，复制后由您本人发出。</p>"
    )
    if howami and howami.draft_text:
        draft_html = (
            f"<div class='draft' id='howami-draft'>"
            f"{html.escape(howami.draft_text)}</div>"
            f"<div class='row'>"
            f"<button type='button' class='ok' "
            f"onclick=\"copyDraft('howami-draft')\">复制草稿</button>"
            f"</div>"
            f"<p class='hint' id='copy-tip' style='display:none'></p>"
            f"{gen_form}"
        )
    else:
        draft_html = (
            "<p class='empty'>尚未生成草稿。</p>"
            f"{gen_form}"
        )
    parts.append(
        f"<section id='howami-section'><h2>回复草稿</h2>{draft_html}</section>"
    )

    # 7) 服务模式收到底部（不挡禁忌/档案一屏）
    me = me_url(u)
    blink = bind_url(u, default_adv)
    if mode == MODE_ADVISOR_BOUND:
        mode_inner = (
            f"<p><span class='hint'>已挂顾问</span> "
            f"<code>{html.escape(bound_advisor or '')}</code></p>"
            f"<p class='hint'>lifestyle 建议对客户 hold，草稿给你发。</p>"
            f"<div class='row'>"
            f"<a href='{html.escape(me)}' target='_blank'>客户健康本</a>"
            f"<form method='post' action='/sidebar/unbind{adv_q}' style='display:inline'>"
            f"<input type='hidden' name='t' value='{html.escape(t)}'>"
            f"<input type='hidden' name='u' value='{html.escape(u)}'>"
            f"<button class='no' type='submit'>解除绑定</button></form>"
            f"</div>"
        )
        mode_summary = "服务模式 · 已挂顾问"
    else:
        # P0-1：已鉴权身份直接绑定到调用者本人，不再手填目标
        if advisor:
            bind_target_html = (
                f"<p class='hint'>将绑定到您（<code>{html.escape(advisor)}</code>）</p>"
                f"<input type='hidden' name='target_advisor' "
                f"value='{html.escape(advisor)}'>"
            )
        else:
            bind_target_html = (
                f"<input name='target_advisor' value='{html.escape(default_adv)}' "
                f"placeholder='顾问 ID' style='flex:1;min-width:120px;padding:6px'>"
            )
        mode_inner = (
            f"<p class='hint'>当前自用：客户问通识会自动短答。"
            f"挂顾问后改为你本人发建议。</p>"
            f"<p class='hint'>发给客户的确认链接（签名）：</p>"
            f"<p><code style='word-break:break-all'>{html.escape(blink)}</code></p>"
            f"<form method='post' action='/sidebar/bind{adv_q}' class='row'>"
            f"<input type='hidden' name='t' value='{html.escape(t)}'>"
            f"<input type='hidden' name='u' value='{html.escape(u)}'>"
            f"{bind_target_html}"
            f"<button class='ok' type='submit'>一键标记已挂</button>"
            f"</form>"
            f"<div class='row'><a href='{html.escape(me)}' target='_blank'>预览客户健康本</a></div>"
        )
        mode_summary = "服务模式 · 自用"
    parts.append(
        f"<details class='service-mode'><summary>{html.escape(mode_summary)}</summary>"
        f"{mode_inner}</details>"
    )

    # 手机底栏：一键生成 / 复制（宽屏 CSS 隐藏）
    if howami and howami.draft_text:
        dock = (
            f"<div class='dock' role='toolbar' aria-label='手机快捷操作'>"
            f"<button type='button' class='ok' "
            f"onclick=\"copyDraft('howami-draft')\">复制草稿</button>"
            f"<button type='button' class='primary' "
            f"onclick=\"document.getElementById('howami-form').requestSubmit()\">"
            f"重新生成</button>"
            f"</div>"
            f"<p class='hint' id='dock-copy-tip' style='display:none;text-align:center'></p>"
        )
    else:
        dock = (
            f"<div class='dock' role='toolbar' aria-label='手机快捷操作'>"
            f"<button type='button' class='primary' "
            f"onclick=\"document.getElementById('howami-form').requestSubmit()\">"
            f"生成「我最近怎么样」</button>"
            f"</div>"
        )
    parts.append(dock)

    # 仅草稿（+flash）时给一句空档提示，不凑空板块
    has_archive = bool(
        safety or pending or vitals or meals or exercise or meds
        or emotion or lifestyle)
    if not has_archive:
        tip = (
            "<p class='hint'>尚无体征/饮食/运动/禁忌。可用 "
            "<code>POST /wecom/archive/dev/ingest?t=…</code> 写入演示对话。</p>"
        )
        # flash 之后、草稿之前插入
        insert_at = 1 if flash else 0
        parts.insert(insert_at, tip)

    return "".join(parts)
