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
今日跟进在同一屏：催办先给预览，打开发送窗后再确认；结果留在这扇窗里。
多位客户可以一起打开、一次确认。某一位失败不影响已经打开或已经发出的；
失败原因单独列出，重试只含失败的那几位。
未吃跟进同样先看文案。打开发送窗不会发给客户，确认后才发回访，不进批量。
成功后工作台今日未吃一行留下时间和摘要。
不在这里自动发给客户。队列只含当前登录顾问名下的客户。
"""
from __future__ import annotations

import logging

import html
import secrets
from urllib.parse import quote, urlencode

from fastapi import APIRouter, Depends, Form, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from ai_platform.shadow.howami import generate_howami
from h5.sign import bind_url, me_url
from persistence.db import get_session, init_db
from persistence.models import ProfilePending
from persistence.repositories import (
    AdviceDraftRepository, ClientRepository, PlanReminderRepository,
    PlanRepository, ShadowRepository,
)
from shared.constants.service_mode import MODE_ADVISOR_BOUND, normalize_service_mode
from shared.utils.advisor_scope import client_in_advisor_scope
from shared.utils.safety_conflict import find_safety_conflicts
from shared.utils.shadow_trend import LABELS, render_shadow_trend_charts
import os

logger = logging.getLogger("sidebar")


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


def create_sidebar_router(token: str, kf=None) -> APIRouter:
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
        nudge_u: str = Query(""),
        nudge_ok: str = Query(""),
        nudge_err: str = Query(""),
        open_u: list[str] = Query(default=[]),
        sent_u: list[str] = Query(default=[]),
        fail_u: list[str] = Query(default=[]),
        batch: str = Query(""),
        batch_err: str = Query(""),
        fu_u: str = Query(""),
        fu_ok: str = Query(""),
        fu_err: str = Query(""),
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
            from shared.solar.apply import copilot_offer, render_copilot_card
            solar_html = ""
            try:
                offer = copilot_offer(
                    session, external_userid=u, client_id=client.id)
                solar_html = render_copilot_card(t, u, adv, offer)
            except Exception:
                logger.exception("节气草稿卡未生成")
            followup_html = _followup_section(
                session, t, u, adv,
                nudge_u=(nudge_u or "").strip(),
                nudge_ok=(nudge_ok or "").strip() == "1",
                nudge_err=(nudge_err or "").strip(),
                open_uids=_dedupe_ids(open_u),
                sent_uids=_dedupe_ids(sent_u),
                fail_pairs=_parse_fail_params(fail_u),
                batch_mode=(batch or "").strip(),
                batch_err=(batch_err or "").strip(),
                fu_u=(fu_u or "").strip(),
                fu_ok=(fu_ok or "").strip() == "1",
                fu_err=(fu_err or "").strip(),
            )
            body = _render_panels(
                t, u, shadow, pending, howami,
                flash=ok, conflicts=conflicts,
                meds=list(client.meds or []),
                service_mode=getattr(client, "service_mode", None),
                bound_advisor=getattr(client, "bound_advisor_userid", None),
                advisor=adv,
                followup_html=followup_html,
                solar_html=solar_html,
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

    @router.post("/solar-tip")
    def solar_tip_choice(
        request: Request,
        t: str = Form(...),
        u: str = Form(...),
        choice: str = Form(...),
        template_id: str = Form(""),
        term: str = Form(""),
        theme: str = Form(""),
        sentence: str = Form(""),
        advisor: str = Query(""),
    ):
        """副驾驶点「带上」或「不用」。不向客户发送。"""
        _auth(t)
        adv = _require_advisor(request, advisor)
        init_db()
        session = get_session()
        message = "未记录"
        try:
            client = _owned_client_or_none(session, u, adv)
            from shared.solar.apply import copilot_choose
            if client is None:
                message = "客户不存在"
            else:
                result = copilot_choose(
                    session, external_userid=u, client_id=client.id,
                    open_kfid=client.open_kfid or "", choice=choice,
                    template_id=template_id, term=term, theme=theme,
                    sentence=sentence)
                message = result.get("message") or message
        finally:
            session.close()
        return RedirectResponse(
            url=_back_url(t, u, adv, ok=message), status_code=303)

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
            _client, outcome = ClientRepository(session).claim_walk_in(
                u, "", target, create=True)
            if outcome == "kept_other":
                raise HTTPException(
                    status_code=403, detail="该客户已挂其他顾问")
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

    @router.post("/nudge/send")
    def nudge_send(
        request: Request,
        t: str = Form(...),
        u: str = Form(""),
        target: str = Form(""),
        draft: str = Form(""),
    ):
        """发送窗里的确认。预览和打开窗口都不走这里，因此不会自动发给客户。"""
        _auth(t)
        adv = _require_advisor(request, "")
        page_uid = (u or "").strip()
        target_uid = (target or "").strip() or page_uid
        if not page_uid:
            page_uid = target_uid
        init_db()
        session = get_session()
        try:
            if page_uid:
                _owned_client_or_none(session, page_uid, adv)
            client = _owned_client_or_none(session, target_uid, adv)
            if client is None:
                result = {"ok": False, "reason": "客户不存在"}
            else:
                from ai_platform.shadow.today_queue import send_plan_checkin
                plan = PlanRepository(session).get_active(client.id)
                result = send_plan_checkin(
                    session, client, plan, kf, draft=draft)
        finally:
            session.close()
        back = _nudge_back(
            t, page_uid, nudge_u=target_uid,
            ok=bool(result.get("ok")),
            err="" if result.get("ok") else (result.get("reason") or "未发出"))
        return RedirectResponse(url=back, status_code=303)

    @router.post("/nudge/open")
    def nudge_open(
        request: Request,
        t: str = Form(...),
        u: str = Form(""),
        target: list[str] = Form(default=[]),
        keep_open: list[str] = Form(default=[]),
    ):
        """批量打开发送窗。不调用客服，因此不会发给客户。"""
        _auth(t)
        adv = _require_advisor(request, "")
        targets = _dedupe_ids(target)
        keeps = [x for x in _dedupe_ids(keep_open) if x not in set(targets)]
        page_uid = (u or "").strip()
        if not page_uid:
            raise HTTPException(status_code=400, detail="缺少客户")
        init_db()
        session = get_session()
        opened: list[str] = []
        fails: list[tuple[str, str]] = []
        try:
            _owned_client_or_none(session, page_uid, adv)
            if not targets and not keeps:
                return RedirectResponse(
                    _batch_redirect(t, page_uid, mode="open",
                                    err="未勾选任何待催客户"),
                    status_code=303)
            for uid in targets:
                client, reason = _batch_client(session, uid, adv, page_uid)
                if reason:
                    fails.append((uid, reason))
                    continue
                blocked = _open_block(session, client)
                if blocked:
                    fails.append((uid, blocked))
                    continue
                opened.append(uid)
            for uid in keeps:
                client, reason = _batch_client(session, uid, adv, page_uid)
                if reason or client is None:
                    continue
                if _open_block(session, client):
                    continue
                opened.append(uid)
        finally:
            session.close()
        return RedirectResponse(
            _batch_redirect(t, page_uid, mode="open", opened=opened, fails=fails),
            status_code=303)

    @router.post("/nudge/batch")
    def nudge_batch(
        request: Request,
        t: str = Form(...),
        u: str = Form(""),
        target: list[str] = Form(default=[]),
        keep_sent: list[str] = Form(default=[]),
    ):
        """批量确认发出。只发 target；keep_sent 是上一轮已经成功的，不再发。"""
        _auth(t)
        adv = _require_advisor(request, "")
        targets = _dedupe_ids(target)
        keep_ids = set(targets)
        keeps = [x for x in _dedupe_ids(keep_sent) if x not in keep_ids]
        page_uid = (u or "").strip()
        if not page_uid:
            raise HTTPException(status_code=400, detail="缺少客户")
        init_db()
        session = get_session()
        sent: list[str] = []
        fails: list[tuple[str, str]] = []
        try:
            _owned_client_or_none(session, page_uid, adv)
            if not targets and not keeps:
                return RedirectResponse(
                    _batch_redirect(t, page_uid, mode="send",
                                    err="未勾选任何待催客户"),
                    status_code=303)
            from ai_platform.shadow.today_queue import send_plan_checkin_batch
            jobs = []
            for uid in targets:
                client, reason = _batch_client(session, uid, adv, page_uid)
                if reason:
                    fails.append((uid, reason))
                    continue
                plan = PlanRepository(session).get_active(client.id)
                jobs.append({"client": client, "plan": plan, "uid": uid})
            for result in send_plan_checkin_batch(session, jobs, kf):
                uid = result.get("external_userid") or ""
                if result.get("ok"):
                    sent.append(uid)
                else:
                    fails.append((uid, result.get("reason") or "未发出"))
            sent = keeps + sent
        finally:
            session.close()
        return RedirectResponse(
            _batch_redirect(t, page_uid, mode="send", sent=sent, fails=fails),
            status_code=303)

    @router.post("/followup/send")
    def followup_send(
        request: Request,
        t: str = Form(...),
        u: str = Form(""),
        target: str = Form(""),
        draft: str = Form(""),
    ):
        """未吃回访的确认。预览和打开窗口都不走这里，因此不会自动发给客户。"""
        _auth(t)
        adv = _require_advisor(request, "")
        page_uid = (u or "").strip()
        target_uid = (target or "").strip() or page_uid
        if not page_uid:
            page_uid = target_uid
        init_db()
        session = get_session()
        try:
            if page_uid:
                _owned_client_or_none(session, page_uid, adv)
            client = _owned_client_or_none(session, target_uid, adv)
            if client is None:
                result = {"ok": False, "reason": "客户不存在"}
            else:
                from ai_platform.shadow.today_queue import send_missed_followup
                result = send_missed_followup(
                    session, client, kf, draft=draft)
        finally:
            session.close()
        back = _followup_back(
            t, page_uid, fu_u=target_uid,
            ok=bool(result.get("ok")),
            err="" if result.get("ok") else (result.get("reason") or "未发出"))
        return RedirectResponse(url=back, status_code=303)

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
.qsum {{ display:flex; flex-wrap:wrap; gap:8px 12px; font-size:13px; }}
.qkey {{ font-size:11px; color:var(--muted); margin-left:4px; }}
.qrow {{ border:1px solid var(--line); border-radius:8px; padding:10px 12px; margin:8px 0; }}
.qrow[data-current="1"] {{ border-color:var(--accent); }}
.qstate {{ font-size:12px; font-weight:600; }}
.nudge-preview {{ white-space:pre-wrap; background:#faf9f7; border:1px solid var(--line);
  border-radius:8px; padding:10px; font-size:14px; margin:8px 0; }}
.nudge-window {{ margin-top:8px; border:1px solid var(--accent); border-radius:8px;
  padding:8px 10px; background:#f3f8f5; }}
.nudge-window summary {{ cursor:pointer; font-weight:600; min-height:var(--tap);
  display:flex; align-items:center; }}
.okline {{ color:var(--accent); font-weight:600; }}
.badline {{ color:var(--warn); font-weight:600; }}
.batch-box {{ border:1px solid var(--line); border-radius:8px; padding:10px 12px;
  background:#fff; }}
.batch-box ul {{ margin:6px 0 0; padding-left:18px; }}
textarea.nudge-draft {{ width:100%; padding:8px; font-size:14px; border:1px solid var(--line);
  border-radius:8px; }}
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
                   advisor: str = "",
                   followup_html: str = "",
                   solar_html: str = "") -> str:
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

    # 今日跟进放在禁忌之后：催办预览先看见，发送结果留在同一扇窗里
    if followup_html:
        parts.append(followup_html)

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
    if solar_html:
        parts.append(solar_html)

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


_REMINDER_SKIP = {
    "too_late": "过了钟点太久",
    "human_takeover": "会话在人工接待",
    "no_client": "找不到客户",
    "outside_48h": "超过 48 小时",
    "bad_copy": "文案不完整",
    "already_checked_in": "今天已经打过卡",
    "not_due": "今天不必催",
    "not_supervising": "不在监督期",
    "window_open": "打卡窗还开着",
}


def _nudge_back(t: str, u: str, *, nudge_u: str = "", ok: bool = False,
                err: str = "") -> str:
    """回到侧边栏。不附带 ?advisor=，身份只认登录会话。"""
    q = {"t": t, "u": u}
    if nudge_u:
        q["nudge_u"] = nudge_u
    if ok:
        q["nudge_ok"] = "1"
    elif err:
        q["nudge_err"] = (err or "未发出").replace("\n", " ")[:180]
    # 锚点把顾问带回刚确认的那一扇发送窗
    return "/sidebar?" + urlencode(q) + "#nudge-window"


def _dedupe_ids(values) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for raw in values or []:
        uid = str(raw or "").strip()
        if uid and uid not in seen:
            seen.add(uid)
            out.append(uid)
    return out


def _parse_fail_params(values) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    seen: set[str] = set()
    for raw in values or []:
        text = str(raw or "")
        if "\n" in text:
            uid, reason = text.split("\n", 1)
        else:
            uid, reason = text, "未发出"
        uid = uid.strip()
        if not uid or uid in seen:
            continue
        seen.add(uid)
        out.append((uid, (reason or "未发出").strip() or "未发出"))
    return out


def _clean_reason(reason: str) -> str:
    return (reason or "未发出").replace("\n", " ").replace("\r", " ").strip()[:180] or "未发出"


def _batch_redirect(t: str, u: str, *, mode: str, opened=(), sent=(),
                    fails=(), err: str = "") -> str:
    """回到侧边栏。不附带 ?advisor=。"""
    q = [("t", t), ("u", u), ("batch", mode)]
    for uid in opened:
        q.append(("open_u", uid))
    for uid in sent:
        q.append(("sent_u", uid))
    for uid, reason in fails:
        q.append(("fail_u", f"{uid}\n{_clean_reason(reason)}"))
    if err:
        q.append(("batch_err", _clean_reason(err)))
    return "/sidebar?" + urlencode(q) + "#batch-nudge"


def _batch_allowed(client, adv: str, page_uid: str) -> bool:
    """与今日跟进同一范围：当前顾问名下，或正在打开且仍在范围内的这一位。"""
    if client is None:
        return False
    if not (adv or "").strip():
        return True
    bound = (getattr(client, "bound_advisor_userid", None) or "").strip()
    if bound == adv:
        return True
    cuid = client.external_userid or ""
    return cuid == (page_uid or "").strip() and client_in_advisor_scope(client, adv)


def _batch_client(session, uid: str, adv: str, page_uid: str):
    """范围内返回 (client, "")。不存在或不在范围内不返回档案，避免带出别人的昵称。"""
    client = ClientRepository(session).get_by_external_userid((uid or "").strip())
    if client is None:
        return None, "客户不存在"
    if not _batch_allowed(client, adv, page_uid):
        return None, "不在当前顾问名下"
    return client, ""


def _batch_label(client, uid: str, allowed: bool) -> str:
    if allowed and client is not None:
        nick = (getattr(client, "nickname", None) or "").strip()
        if nick:
            return nick
    text = uid or ""
    if len(text) > 12:
        return f"{text[:6]}…{text[-4:]}"
    return text or "（未知客户）"


def _open_block(session, client) -> str | None:
    """打开发送窗之前的事实闸。48h 留到确认发出时再拦，和单条一致。"""
    from ai_platform.shadow.today_queue import refuse_new_plan_checkin
    plan = PlanRepository(session).get_active(client.id) if client is not None else None
    return refuse_new_plan_checkin(session, client, plan)


def _batch_state(session, adv: str, page_uid: str, *, open_uids, sent_uids,
                 fail_pairs) -> dict:
    """核对地址上的批量结果。声称已发出但没有流水的，改记成失败。"""
    from ai_platform.shadow.today_queue import (
        nudge_attempt_view, refuse_new_plan_checkin,
    )
    outcomes: dict[str, dict] = {}
    sent_ok: list[str] = []
    failed: list[tuple[str, str, str]] = []
    seen_fail: set[str] = set()

    def add_fail(uid: str, reason: str, client, allowed: bool) -> None:
        if not uid or uid in seen_fail:
            return
        seen_fail.add(uid)
        label_client = client if allowed else None
        failed.append((
            uid, _batch_label(label_client, uid, allowed), reason or "未发出"))

    for uid in sent_uids:
        client, reason = _batch_client(session, uid, adv, page_uid)
        if reason:
            outcomes[uid] = {"ok": False, "text": "", "reason": reason}
            add_fail(uid, reason, None, False)
            continue
        view = nudge_attempt_view(session, uid, claim_ok=True)
        outcomes[uid] = view
        if view.get("ok"):
            sent_ok.append(uid)
        else:
            add_fail(uid, view.get("reason") or "未发出", client, True)

    for uid, reason in fail_pairs:
        if uid in outcomes and outcomes[uid].get("ok"):
            continue
        client, scope_reason = _batch_client(session, uid, adv, page_uid)
        if scope_reason:
            outcomes[uid] = {"ok": False, "text": "", "reason": scope_reason}
            add_fail(uid, scope_reason, None, False)
            continue
        view = nudge_attempt_view(
            session, uid, claim_ok=False, claim_err=reason)
        outcomes[uid] = view
        add_fail(uid, view.get("reason") or reason, client, True)

    opened: list[str] = []
    for uid in open_uids:
        if uid in seen_fail or (uid in outcomes and outcomes[uid].get("ok")):
            continue
        client, reason = _batch_client(session, uid, adv, page_uid)
        if reason or client is None:
            continue
        plan = PlanRepository(session).get_active(client.id)
        if refuse_new_plan_checkin(session, client, plan):
            continue
        opened.append(uid)
    return {"outcomes": outcomes, "sent_ok": sent_ok, "failed": failed,
            "opened": opened}


def _hidden_ids(name: str, uids) -> str:
    esc = html.escape
    return "".join(
        f'<input type="hidden" name="{esc(name)}" value="{esc(uid)}">'
        for uid in uids)


def _fail_list(failed) -> str:
    esc = html.escape
    items = "".join(
        f'<li data-uid="{esc(uid)}">{esc(label)}：{esc(reason)}</li>'
        for uid, label, reason in failed)
    return f'<ul id="batch-fails">{items}</ul>'


def _batch_box(t: str, page_uid: str, *, mode: str, batch_err: str, state: dict,
               show_open_form: bool) -> str:
    esc = html.escape
    opened = state["opened"]
    sent_ok = state["sent_ok"]
    failed = state["failed"]
    if mode not in ("open", "send"):
        mode = ""
    if not (batch_err or mode or opened or sent_ok or failed or show_open_form):
        return ""
    parts = [f'<div id="batch-nudge" class="batch-box" data-batch="{esc(mode)}">']
    if batch_err:
        parts.append(f'<p class="badline">{esc(batch_err)}</p>')
    if mode == "open" and opened:
        parts.append(
            f'<p class="okline">已打开 {len(opened)} 位。发送窗已展开，还没有发给客户。</p>'
            '<form id="batch-send-form" method="post" action="/sidebar/nudge/batch">'
            f'<input type="hidden" name="t" value="{esc(t)}">'
            f'<input type="hidden" name="u" value="{esc(page_uid)}">'
            f'{_hidden_ids("target", opened)}'
            '<p class="hint">确认后才发给这些已打开的客户，按各自预览的文案。</p>'
            '<div class="row"><button class="primary" type="submit">批量确认发出</button></div>'
            '</form>')
    if mode == "send" and sent_ok:
        parts.append(f'<p class="okline">已发出 {len(sent_ok)} 位。打卡窗已开。</p>')
    if failed and mode == "open":
        parts.append(
            f'<p class="badline">未打开 {len(failed)} 位。</p>'
            f'{_fail_list(failed)}'
            '<form id="batch-retry-form" method="post" action="/sidebar/nudge/open">'
            f'<input type="hidden" name="t" value="{esc(t)}">'
            f'<input type="hidden" name="u" value="{esc(page_uid)}">'
            f'{_hidden_ids("keep_open", opened)}'
            f'{_hidden_ids("target", [uid for uid, _label, _reason in failed])}'
            '<p class="hint">只重试未打开的。已经打开的不会重做。</p>'
            '<div class="row"><button type="submit">重试未打开的</button></div>'
            '</form>')
    if failed and mode == "send":
        parts.append(
            f'<p class="badline">未发出 {len(failed)} 位。</p>'
            f'{_fail_list(failed)}'
            '<form id="batch-retry-form" method="post" action="/sidebar/nudge/batch">'
            f'<input type="hidden" name="t" value="{esc(t)}">'
            f'<input type="hidden" name="u" value="{esc(page_uid)}">'
            f'{_hidden_ids("keep_sent", sent_ok)}'
            f'{_hidden_ids("target", [uid for uid, _label, _reason in failed])}'
            '<p class="hint">只重试未发出的。已经发出的不会再发。</p>'
            '<div class="row"><button class="primary" type="submit">重试未发出的</button></div>'
            '</form>')
    if show_open_form:
        parts.append(
            '<form id="batch-nudge-form" method="post" action="/sidebar/nudge/open">'
            f'<input type="hidden" name="t" value="{esc(t)}">'
            f'<input type="hidden" name="u" value="{esc(page_uid)}">'
            '<p class="hint">勾选下面的待催客户，再点「批量打开」。这一步不会发给客户。'
            '要改某一位的头句，请在那一扇窗里单独确认。</p>'
            '<div class="row"><button type="submit">批量打开</button></div>'
            '</form>')
    parts.append("</div>")
    return "".join(parts)


def _queue_clients(clients, adv: str, current_uid: str) -> list:
    """侧边栏队列只含当前顾问名下的客户。未登录隔离时只看正在打开的这一位。

    正在聊天、且仍在范围内的未绑定客户会带上，避免整本未绑定客户都摊开。
    """
    uid = (current_uid or "").strip()
    if not (adv or "").strip():
        return [c for c in clients if (c.external_userid or "") == uid]
    out = []
    seen: set[int] = set()
    for c in clients:
        bound = (getattr(c, "bound_advisor_userid", None) or "").strip()
        cuid = c.external_userid or ""
        take = bound == adv or (
            cuid == uid and client_in_advisor_scope(c, adv))
        if take and c.id not in seen:
            seen.add(c.id)
            out.append(c)
    return out


def _reminder_line(row, today: str) -> str:
    """客户自定钟点的结果。只展示今天已发生的发出或未发出，不在这里触发发送。"""
    if row is None:
        return ""
    if (row.last_sent_on or "") == today:
        return "今日定时提醒已发出"
    if (row.last_skip_on or "") == today:
        why = _REMINDER_SKIP.get((row.last_skip_reason or "").strip(), "")
        if not why:
            why = (row.last_skip_reason or "").strip() or "未发出"
        return f"今日定时提醒未发出：{why}"
    return ""


def _outcome_block(outcome: dict | None) -> str:
    if not outcome:
        return ""
    if outcome.get("ok"):
        return (
            '<p class="okline">已发出。客户会看到下面这段。</p>'
            f'<pre class="nudge-preview">{html.escape(outcome.get("text") or "")}</pre>'
            '<p class="hint">打卡窗已开。这一页不会再自动发。</p>'
        )
    return (
        '<p class="badline">未发出。</p>'
        f'<p>原因：{html.escape(outcome.get("reason") or "未发出")}</p>'
    )


def _send_form(t: str, page_uid: str, target: str, head: str) -> str:
    esc = html.escape
    return (
        '<form method="post" action="/sidebar/nudge/send">'
        f'<input type="hidden" name="t" value="{esc(t)}">'
        f'<input type="hidden" name="u" value="{esc(page_uid)}">'
        f'<input type="hidden" name="target" value="{esc(target)}">'
        '<p class="hint">可改头句。不改就按上面的预览发出。菜单含「已吃 / 未吃」。</p>'
        f'<textarea class="nudge-draft" name="draft" rows="2">{esc(head)}</textarea>'
        '<div class="row"><button class="primary" type="submit">确认发出</button></div>'
        '</form>'
    )


def _followup_back(t: str, u: str, *, fu_u: str = "", ok: bool = False,
                   err: str = "") -> str:
    """回到侧边栏。不附带 ?advisor=，身份只认登录会话。"""
    q = {"t": t, "u": u}
    if fu_u:
        q["fu_u"] = fu_u
    if ok:
        q["fu_ok"] = "1"
    elif err:
        q["fu_err"] = (err or "未发出").replace("\n", " ")[:180]
    return "/sidebar?" + urlencode(q) + "#followup-window"


def _followup_outcome_block(outcome: dict | None) -> str:
    if not outcome:
        return ""
    if outcome.get("ok"):
        return (
            '<p class="okline">已发出。客户会看到下面这段。</p>'
            f'<pre class="nudge-preview">{html.escape(outcome.get("text") or "")}</pre>'
            '<p class="hint">工作台今日未吃会留下已跟进的时间和摘要。这一页不会再自动发。</p>'
        )
    return (
        '<p class="badline">未发出。</p>'
        f'<p>原因：{html.escape(outcome.get("reason") or "未发出")}</p>'
    )


def _followup_send_form(t: str, page_uid: str, target: str, draft: str) -> str:
    esc = html.escape
    return (
        '<form method="post" action="/sidebar/followup/send">'
        f'<input type="hidden" name="t" value="{esc(t)}">'
        f'<input type="hidden" name="u" value="{esc(page_uid)}">'
        f'<input type="hidden" name="target" value="{esc(target)}">'
        '<p class="hint">可改文案。不改就按上面的预览发出。这是未吃回访，不是方案打卡。'
        '不点确认不会发给客户。</p>'
        f'<textarea class="nudge-draft" name="draft" rows="3">{esc(draft)}</textarea>'
        '<div class="row"><button class="primary" type="submit">确认发出</button></div>'
        '</form>'
    )


def _followup_trail_html(item) -> str:
    if not (item.followup_text or "").strip():
        return ""
    from ai_platform.shadow.today_queue import followup_trail_text, format_bj
    line = followup_trail_text(
        item.followup_kind, format_bj(item.followup_at), item.followup_text)
    return f'<p class="hint followup-trail">{html.escape(line)}</p>'


def _send_window(uid: str, *, opened: bool, preview: str, inner: str,
                 unsent_hint: bool | None = None, sole: bool | None = None,
                 kind: str = "nudge") -> str:
    esc = html.escape
    open_attr = ' data-open="1" open' if opened else ""
    if sole is None:
        sole = opened
    wid = f"{kind}-window" if opened and sole else f"{kind}-window-{uid}"
    # 还没确认时写明「打开不等于发出」；有结果后只留结果，避免和「已发出」打架。
    if unsent_hint is None:
        unsent_hint = not opened
    hint = '<p class="hint">打开这个窗口还没有发给客户。</p>' if unsent_hint else ""
    return (
        f'<details class="nudge-window" id="{esc(wid)}"{open_attr}>'
        '<summary>打开发送窗</summary>'
        f'{hint}'
        f'<pre class="nudge-preview">{esc(preview)}</pre>'
        f'{inner}</details>'
    )


def _followup_row(t: str, page_uid: str, item, outcome, reminder, today: str, *,
                  opened: bool = False, pick: bool = False,
                  sole: bool = False, followup_outcome=None) -> str:
    from ai_platform.shadow.today_queue import missed_revisit_draft, row_state
    esc = html.escape
    uid = item.external_userid or ""
    state_key, state_label = row_state(item.group)
    current = ' data-current="1"' if uid == page_uid else ""
    chip = (f'<span class="qstate" data-state="{esc(state_key)}">'
            f'{esc(state_label)} <span class="qkey">{esc(state_key)}</span></span>')
    link = ""
    if uid and uid != page_uid:
        href = "/sidebar?" + urlencode({"t": t, "u": uid})
        link = f'<a class="btn" href="{esc(href)}">打开这位客户</a>'
    meta = f'方案：{esc(item.plan_title)}'
    if item.window_label:
        meta += f' · {esc(item.window_label)}'
    remind = _reminder_line(reminder, today)
    remind_html = f'<p class="hint">{esc(remind)}</p>' if remind else ""
    preview = ""
    window = ""
    trail = ""
    pick_html = ""
    if pick and uid:
        pick_html = (
            f'<label class="hint"><input form="batch-nudge-form" type="checkbox" '
            f'name="target" value="{esc(uid)}"> 选入批量</label>'
        )
    if item.group == "due":
        preview = (
            '<div class="hint">将发出的文案</div>'
            f'<pre class="nudge-preview">{esc(item.visible)}</pre>'
        )
        inner = _outcome_block(outcome)
        if not (outcome and outcome.get("ok")):
            inner += _send_form(t, page_uid, uid, item.head)
        window = _send_window(
            uid, opened=bool(outcome) or opened, preview=item.visible, inner=inner,
            unsent_hint=outcome is None, sole=sole and outcome is not None)
    elif item.group == "missed":
        draft = missed_revisit_draft(item.plan_title, item.item_names)
        preview = (
            '<div class="hint">将发出的跟进</div>'
            f'<pre class="nudge-preview">{esc(draft)}</pre>'
            '<p class="hint">跟进草稿不会自动发给客户。</p>'
        )
        trail = _followup_trail_html(item)
        inner = _followup_outcome_block(followup_outcome)
        if not (followup_outcome and followup_outcome.get("ok")):
            inner += _followup_send_form(t, page_uid, uid, draft)
        window = _send_window(
            uid, opened=followup_outcome is not None, preview=draft, inner=inner,
            unsent_hint=followup_outcome is None, sole=True, kind="followup")
    elif outcome is not None:
        window = _send_window(
            uid, opened=True, preview=outcome.get("text") or item.visible,
            inner=_outcome_block(outcome), sole=sole)
    elif item.group == "awaiting" and item.last_nudge_text:
        preview = (
            '<div class="hint">已发出的催办</div>'
            f'<pre class="nudge-preview">{esc(item.last_nudge_text)}</pre>'
        )
    return (
        f'<article class="qrow" id="qrow-{esc(uid)}" data-state="{esc(state_key)}"'
        f'{current}><div class="row"><b>{esc(item.name)}</b> {chip} {pick_html}</div>'
        f'<p class="hint">{meta}</p>{remind_html}{trail}{preview}{window}'
        f'{link}</article>'
    )


def _followup_section(session, t: str, page_uid: str, adv: str, *,
                      nudge_u: str, nudge_ok: bool, nudge_err: str,
                      open_uids=(), sent_uids=(), fail_pairs=(),
                      batch_mode: str = "", batch_err: str = "",
                      fu_u: str = "", fu_ok: bool = False, fu_err: str = "") -> str:
    from ai_platform.shadow.today_queue import (
        GROUPS, beijing_day, build_today_queue, followup_attempt_view,
        nudge_attempt_view, row_state,
    )
    esc = html.escape
    clients = _queue_clients(ClientRepository(session).list_all(), adv, page_uid)
    queue = build_today_queue(session, clients)
    batch = _batch_state(
        session, adv, page_uid,
        open_uids=open_uids, sent_uids=sent_uids, fail_pairs=fail_pairs)
    outcome = None
    outcome_uid = (nudge_u or "").strip()
    if outcome_uid and (nudge_ok or nudge_err) and outcome_uid not in batch["outcomes"]:
        owner = _owned_client_or_none(session, outcome_uid, adv)
        if owner is None:
            outcome = {"ok": False, "text": "", "reason": nudge_err or "客户不存在"}
        else:
            outcome = nudge_attempt_view(
                session, outcome_uid, claim_ok=nudge_ok, claim_err=nudge_err)
    followup_outcome = None
    followup_uid = (fu_u or "").strip()
    if followup_uid and (fu_ok or fu_err):
        owner = _owned_client_or_none(session, followup_uid, adv)
        if owner is None:
            followup_outcome = {
                "ok": False, "text": "", "reason": fu_err or "客户不存在",
            }
        else:
            followup_outcome = followup_attempt_view(
                session, followup_uid, claim_ok=fu_ok, claim_err=fu_err)
    today = beijing_day().isoformat()
    scoped_ids = {c.id for c in clients}
    reminders = {}
    for row in PlanReminderRepository(session).list_active():
        if row.client_id in scoped_ids and row.client_id not in reminders:
            reminders[row.client_id] = row
    bits = []
    for key, _full, _short in GROUPS:
        state_key, state_label = row_state(key)
        n = queue.count(key)
        bits.append(
            f'<span data-state="{esc(state_key)}">{esc(state_label)} <b>{n}</b>'
            f'<span class="qkey">{esc(state_key)}</span></span>')
    opened_set = set(batch["opened"])
    outcomes = batch["outcomes"]
    due_left = any(
        item.group == "due" and not (outcomes.get(item.external_userid) or {}).get("ok")
        for item in queue.iter_items())
    matched = False
    fu_matched = False
    first = []
    rest = []
    hot_count = 0
    for item in queue.iter_items():
        uid = item.external_userid or ""
        this = outcomes.get(uid)
        if this is None and uid == outcome_uid:
            this = outcome
        fu_this = followup_outcome if uid == followup_uid else None
        if this is not None:
            matched = True
        if fu_this is not None:
            fu_matched = True
        hot = this is not None or uid in opened_set or fu_this is not None
        if hot:
            hot_count += 1
    sole_hot = hot_count == 1
    for item in queue.iter_items():
        uid = item.external_userid or ""
        this = outcomes.get(uid)
        if this is None and uid == outcome_uid:
            this = outcome
        fu_this = followup_outcome if uid == followup_uid else None
        hot = this is not None or uid in opened_set or fu_this is not None
        html_row = _followup_row(
            t, page_uid, item, this, reminders.get(item.client_id), today,
            opened=uid in opened_set,
            pick=due_left and item.group == "due" and not (this and this.get("ok")),
            sole=sole_hot and hot,
            followup_outcome=fu_this)
        (first if hot else rest).append(html_row)
    rows = first + rest
    if outcome and not matched:
        rows.insert(0, _send_window(
            outcome_uid, opened=True, preview=outcome.get("text") or "",
            inner=_outcome_block(outcome)))
    if followup_outcome and not fu_matched:
        rows.insert(0, _send_window(
            followup_uid, opened=True,
            preview=followup_outcome.get("text") or "",
            inner=_followup_outcome_block(followup_outcome),
            sole=True, kind="followup"))
    body = "".join(rows) or '<p class="empty">今天没有要跟进的客户。</p>'
    box = _batch_box(
        t, page_uid, mode=batch_mode, batch_err=batch_err, state=batch,
        show_open_form=due_left)
    return (
        '<section id="followup-queue"><h2>今日跟进</h2>'
        '<p class="hint">催办先看下面的文案。发送窗打开后还要再点一次确认，'
        '不会自动发给客户。多位可以勾选后一起打开；没成功的单独重试，'
        '已经成功的不会重做。未吃跟进不进批量，确认后才发。</p>'
        f'<p class="qsum" id="followup-states">{"".join(bits)}</p>'
        f'{box}{body}</section>'
    )
