"""GET /auth/wecom/login 与 GET /auth/wecom/callback。

不实现聊天工具栏 JS-SDK / getCurExternalContact（那是 B-PR2）。
"""
from __future__ import annotations

import html
import logging
import secrets

from fastapi import APIRouter, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from gateway.auth.wecom_oauth import (
    SESSION_COOKIE,
    STATE_COOKIE,
    STATE_TTL_SEC,
    WeComOAuthError,
    build_login_url,
    callback_url,
    cookie_secure,
    exchange_code_for_userid,
    issue_session_value,
    issue_state_value,
    read_state,
    safe_next_path,
    session_ttl_sec,
    whitelist_allows,
)

logger = logging.getLogger("gateway.auth")


def _same(left: str, right: str) -> bool:
    if not left or not right:
        return False
    try:
        return secrets.compare_digest(left, right)
    except Exception:
        return False


def _login_error(status: int, message: str) -> HTMLResponse:
    body = html.escape(message)
    page = (
        "<!DOCTYPE html><html lang=\"zh-CN\"><head><meta charset=\"utf-8\">"
        "<title>企业微信登录</title></head><body>"
        f"<p>{body}</p></body></html>"
    )
    return HTMLResponse(page, status_code=status)


def create_wecom_auth_router() -> APIRouter:
    router = APIRouter(prefix="/auth/wecom", tags=["wecom-oauth"])

    @router.get("/login")
    @router.post("/login")
    async def wecom_login(request: Request):
        # next 放 POST 正文，避免工作台令牌出现在 /auth/wecom/login 的访问日志里。
        # GET 仍接受不含令牌的站内路径（测试与手工打开登录入口）。
        nxt_raw = request.query_params.get("next") or ""
        if request.method == "POST":
            form = await request.form()
            nxt_raw = str(form.get("next") or nxt_raw)
        nxt = safe_next_path(nxt_raw)
        state = secrets.token_urlsafe(24)
        try:
            # 企微内置浏览器走 snsapi_base；Safari/Chrome 走官方扫码登录。
            url = build_login_url(
                state=state,
                user_agent=request.headers.get("user-agent") or "",
            )
            state_cookie = issue_state_value(state, nxt)
        except WeComOAuthError as exc:
            logger.info("oauth login rejected: %s", exc)
            return _login_error(503, str(exc))
        resp = RedirectResponse(url, status_code=302)
        resp.set_cookie(
            STATE_COOKIE,
            state_cookie,
            httponly=True,
            samesite="lax",
            max_age=STATE_TTL_SEC,
            secure=cookie_secure(request),
            path="/",
        )
        return resp

    @router.get("/callback")
    def wecom_callback(
        request: Request,
        code: str = Query(""),
        state: str = Query(""),
    ):
        saved = read_state(request)
        saved_state = str((saved or {}).get("s") or "")
        if not saved or not state or not _same(saved_state, state):
            return _login_error(403, "登录状态已失效，请重新从企业微信打开")
        try:
            userid = exchange_code_for_userid(code)
        except WeComOAuthError as exc:
            # 只记失败原因和是否带了 OpenId。不要记 code、token、OpenId 值。
            logger.info(
                "oauth callback exchange failed errcode=%s msg=%s has_openid=%s",
                exc.errcode,
                exc,
                exc.has_openid,
            )
            if exc.has_openid:
                return _login_error(502, "请在企业微信内打开并登录，不要使用微信")
            return _login_error(502, "企微授权失败，请重试")
        if not whitelist_allows(userid):
            logger.info("oauth callback userid not in ADVISOR_USERIDS")
            return _login_error(403, "该企业成员不在顾问白名单")
        try:
            sess = issue_session_value(userid)
        except WeComOAuthError as exc:
            logger.info("oauth session issue failed: %s", exc)
            return _login_error(503, str(exc))
        nxt = safe_next_path(str(saved.get("n") or ""))
        if nxt:
            resp = RedirectResponse(nxt, status_code=302)
        else:
            who = html.escape(userid)
            cb = html.escape(callback_url())
            resp = HTMLResponse(
                "<!DOCTYPE html><html lang=\"zh-CN\"><head><meta charset=\"utf-8\">"
                "<title>已登录</title></head><body>"
                f"<p>已通过企业微信登录（{who}）。请回到原来的工作台或侧边栏链接。</p>"
                f"<p>回调地址：<code>{cb}</code></p>"
                "</body></html>"
            )
        resp.set_cookie(
            SESSION_COOKIE,
            sess,
            httponly=True,
            samesite="lax",
            max_age=session_ttl_sec(),
            secure=cookie_secure(request),
            path="/",
        )
        resp.delete_cookie(
            STATE_COOKIE,
            path="/",
            secure=cookie_secure(request),
            httponly=True,
            samesite="lax",
        )
        return resp

    return router
