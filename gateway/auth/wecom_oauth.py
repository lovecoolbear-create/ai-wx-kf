"""企业微信 OAuth：用 code 换成员 UserId，并签发短期 HttpOnly 会话。

默认（生产）不把 `?advisor=` 或未签名 Cookie `wb_advisor` 当作授权。
紧急回滚：`ADVISOR_AUTH=legacy` 恢复工作台的参数/Cookie 自报，以及侧边栏的参数自报。

回调必须与企微后台可信域名一致：
https://landmill.com/auth/wecom/callback

两条登录路径共用这个回调，换票接口和 wb_advisor_sess：
- 企业微信内置浏览器（UA 含 wxwork）：snsapi_base 静默授权。
- 系统浏览器（Safari / Chrome，含 Mac 企微把链接丢给 Safari）：
  官方 Web 登录 CorpApp（login.work.weixin.qq.com），用企业微信扫码。
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import os
import time
from typing import Any, Callable
from urllib.parse import quote, urlencode

import httpx
from fastapi import Request

from ai_platform.shadow.advisor_bot import advisor_userids_from_env

logger = logging.getLogger("gateway.auth")

OAUTH_AUTHORIZE = "https://open.weixin.qq.com/connect/oauth2/authorize"
# 官方 Web 登录（自建应用扫码 / 快速登录）。文档 path/98152。
WEB_LOGIN = "https://login.work.weixin.qq.com/wwlogin/sso/login"
GETTOKEN_URL = "https://qyapi.weixin.qq.com/cgi-bin/gettoken"
# 当前文档：获取访问用户身份（path 91023）。旧路径仍可用，仅在新路径 HTTP 404 时再试。
GETUSERINFO_URL = "https://qyapi.weixin.qq.com/cgi-bin/auth/getuserinfo"
GETUSERINFO_URL_LEGACY = "https://qyapi.weixin.qq.com/cgi-bin/user/getuserinfo"

SESSION_COOKIE = "wb_advisor_sess"
STATE_COOKIE = "wb_oauth_state"
LEGACY_ADVISOR_COOKIE = "wb_advisor"

DEFAULT_SESSION_TTL_SEC = 8 * 3600
STATE_TTL_SEC = 600
DEFAULT_PUBLIC_BASE = "https://landmill.com"

GetJson = Callable[[str, dict[str, str]], dict[str, Any]]

# corpid+secret → (access_token, expiry unix)
_token_cache: dict[str, tuple[str, float]] = {}


class WeComOAuthError(Exception):
    """企微换票失败。errcode 仅用于日志，不要把 corpsecret / code / OpenId 放进消息。

    has_openid 只表示响应里有 OpenId/openid、没有成员 userid。不要把 OpenId 值放进来。
    """

    def __init__(
        self,
        message: str,
        errcode: int | None = None,
        *,
        has_openid: bool = False,
    ):
        super().__init__(message)
        self.errcode = errcode
        self.has_openid = bool(has_openid)


def advisor_auth_mode() -> str:
    """`legacy` 为紧急自报开关；其余（含未设置）一律走 OAuth 会话。"""
    raw = (os.environ.get("ADVISOR_AUTH") or "").strip().lower()
    return "legacy" if raw == "legacy" else "oauth"


def clear_token_cache() -> None:
    _token_cache.clear()


def session_ttl_sec() -> int:
    raw = (os.environ.get("ADVISOR_SESSION_TTL_SEC") or "").strip()
    if not raw:
        return DEFAULT_SESSION_TTL_SEC
    try:
        n = int(raw)
    except ValueError:
        return DEFAULT_SESSION_TTL_SEC
    return n if n > 0 else DEFAULT_SESSION_TTL_SEC


def public_base_url() -> str:
    base = (os.environ.get("PUBLIC_BASE_URL") or DEFAULT_PUBLIC_BASE).strip()
    return base.rstrip("/") or DEFAULT_PUBLIC_BASE


def callback_url() -> str:
    return f"{public_base_url()}/auth/wecom/callback"


def oauth_secret() -> str:
    """OAuth 用的应用 secret。单独配置时不复用客服应用 secret。"""
    return (
        (os.environ.get("WEWORK_OAUTH_SECRET") or "").strip()
        or (os.environ.get("WEWORK_SECRET") or "").strip()
    )


def _session_secret() -> bytes:
    raw = (os.environ.get("ADVISOR_SESSION_SECRET") or "").strip()
    if not raw:
        raise WeComOAuthError("未配置 ADVISOR_SESSION_SECRET")
    return raw.encode("utf-8")


def _b64e(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _b64d(text: str) -> bytes:
    pad = "=" * (-len(text) % 4)
    return base64.urlsafe_b64decode(text + pad)


def _now() -> int:
    return int(time.time())


def _sign(payload: dict[str, Any]) -> str:
    body = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    sig = hmac.new(_session_secret(), body, hashlib.sha256).digest()
    return f"v1.{_b64e(body)}.{_b64e(sig)}"


def _unsign(token: str, purpose: str) -> dict[str, Any] | None:
    try:
        secret = _session_secret()
    except WeComOAuthError:
        return None
    parts = (token or "").split(".")
    if len(parts) != 3 or parts[0] != "v1":
        return None
    try:
        body = _b64d(parts[1])
        sig = _b64d(parts[2])
    except Exception:
        return None
    expect = hmac.new(secret, body, hashlib.sha256).digest()
    if not hmac.compare_digest(sig, expect):
        return None
    try:
        payload = json.loads(body.decode("utf-8"))
    except Exception:
        return None
    if not isinstance(payload, dict) or payload.get("p") != purpose:
        return None
    try:
        exp = int(payload.get("exp") or 0)
    except (TypeError, ValueError):
        return None
    if exp < _now():
        return None
    return payload


def issue_session_value(userid: str, *, now: int | None = None) -> str:
    uid = (userid or "").strip()
    if not uid:
        raise WeComOAuthError("空 userid")
    ts = _now() if now is None else int(now)
    return _sign({"p": "sess", "u": uid, "exp": ts + session_ttl_sec()})


def read_session_userid(request: Request) -> str:
    payload = _unsign(request.cookies.get(SESSION_COOKIE) or "", "sess")
    if not payload:
        return ""
    return str(payload.get("u") or "").strip()


def issue_state_value(state: str, next_path: str, *, now: int | None = None) -> str:
    ts = _now() if now is None else int(now)
    return _sign({
        "p": "state",
        "s": state,
        "n": next_path,
        "exp": ts + STATE_TTL_SEC,
    })


def read_state(request: Request) -> dict[str, Any] | None:
    return _unsign(request.cookies.get(STATE_COOKIE) or "", "state")


def safe_next_path(raw: str) -> str:
    """只允许站内相对路径，拒绝开放重定向。"""
    text = (raw or "").strip()
    if not text or len(text) > 500:
        return ""
    if not text.startswith("/") or text.startswith("//") or text.startswith("/\\"):
        return ""
    if "://" in text or "\\" in text:
        return ""
    return text


def in_wecom_client(user_agent: str) -> bool:
    """企业微信内置浏览器的 UA 含 wxwork（手机和桌面 WebView 都有）。

    系统浏览器、以及个人微信（只有 MicroMessenger、没有 wxwork）都不是。
    Mac 企微点链接经常改由 Safari 打开，那种请求没有 wxwork。
    """
    return "wxwork" in (user_agent or "").lower()


def _corp_app_ids() -> tuple[str, str]:
    corpid = (os.environ.get("WEWORK_CORPID") or "").strip()
    agentid = (os.environ.get("WEWORK_AGENTID") or "").strip()
    if not corpid or not agentid:
        raise WeComOAuthError("未配置 WEWORK_CORPID 或 WEWORK_AGENTID")
    return corpid, agentid


def build_authorize_url(*, state: str) -> str:
    """企业微信内打开：snsapi_base 静默授权。"""
    corpid, agentid = _corp_app_ids()
    query = urlencode(
        {
            "appid": corpid,
            "redirect_uri": callback_url(),
            "response_type": "code",
            "scope": "snsapi_base",
            "agentid": agentid,
            "state": state,
        },
        quote_via=quote,
    )
    return f"{OAUTH_AUTHORIZE}?{query}#wechat_redirect"


def build_web_login_url(*, state: str) -> str:
    """系统浏览器：官方自建应用 Web 登录，页面上是企业微信扫码。

    成功后跳回同一个 callback，query 为 code 与 state。
    换成员身份仍走 cgi-bin/auth/getuserinfo（文档 path/98176）。
    """
    corpid, agentid = _corp_app_ids()
    query = urlencode(
        {
            "login_type": "CorpApp",
            "appid": corpid,
            "agentid": agentid,
            "redirect_uri": callback_url(),
            "state": state,
            "lang": "zh",
        },
        quote_via=quote,
    )
    return f"{WEB_LOGIN}?{query}"


def build_login_url(*, state: str, user_agent: str = "") -> str:
    if in_wecom_client(user_agent):
        return build_authorize_url(state=state)
    return build_web_login_url(state=state)


def cookie_secure(request: Request) -> bool:
    """Nginx 已传 X-Forwarded-Proto；本机 http 测试不标 Secure，否则 TestClient 带不上。"""
    forwarded = (request.headers.get("x-forwarded-proto") or "").split(",")[0].strip().lower()
    scheme = forwarded or (request.url.scheme or "")
    return scheme == "https"


def _default_get_json(url: str, params: dict[str, str]) -> dict[str, Any]:
    resp = httpx.get(url, params=params, timeout=10.0)
    resp.raise_for_status()
    data = resp.json()
    if not isinstance(data, dict):
        raise WeComOAuthError("企微返回不是 JSON 对象")
    return data


def _access_token(get_json: GetJson) -> str:
    corpid = (os.environ.get("WEWORK_CORPID") or "").strip()
    secret = oauth_secret()
    if not corpid or not secret:
        raise WeComOAuthError("未配置 WEWORK_CORPID 或 OAuth secret")
    key = corpid + "\0" + secret
    hit = _token_cache.get(key)
    if hit and hit[1] > time.time():
        return hit[0]
    data = get_json(GETTOKEN_URL, {"corpid": corpid, "corpsecret": secret})
    errcode = int(data.get("errcode") or 0)
    if errcode != 0 or not data.get("access_token"):
        raise WeComOAuthError("gettoken 失败", errcode=errcode)
    token = str(data["access_token"])
    try:
        expires = int(data.get("expires_in") or 7200)
    except (TypeError, ValueError):
        expires = 7200
    _token_cache[key] = (token, time.time() + max(60, expires - 300))
    return token


def _identity_field(data: dict[str, Any], *keys: str) -> str:
    for key in keys:
        raw = data.get(key)
        if raw is None:
            continue
        text = str(raw).strip()
        if text:
            return text
    return ""


def _fetch_getuserinfo(fetch: GetJson, token: str, code: str) -> dict[str, Any]:
    """先请求当前文档路径。code 只能使用一次，所以只有 HTTP 404 才改试旧路径。

    业务错误（errcode != 0）和其它 HTTP 状态都不重试，避免把已消费的 code 再打一次。
    """
    params = {"access_token": token, "code": code}
    try:
        return fetch(GETUSERINFO_URL, params)
    except httpx.HTTPStatusError as exc:
        status = exc.response.status_code if exc.response is not None else None
        if status != 404:
            raise
        logger.info("getuserinfo auth path http 404; trying legacy path")
        return fetch(GETUSERINFO_URL_LEGACY, params)


def exchange_code_for_userid(code: str, *, get_json: GetJson | None = None) -> str:
    """用 code 换成员 userid。

    优先 GET /cgi-bin/auth/getuserinfo。新路径 HTTP 404 时再试
    /cgi-bin/user/getuserinfo。兼容 UserId / userid。
    只有 OpenId / openid、没有 userid 时拒绝（不是企业成员），不授予会话。
    """
    text = (code or "").strip()
    if not text:
        raise WeComOAuthError("缺少 code")
    fetch = get_json or _default_get_json
    token = _access_token(fetch)
    data = _fetch_getuserinfo(fetch, token, text)
    errcode = int(data.get("errcode") or 0)
    if errcode != 0:
        raise WeComOAuthError("getuserinfo 失败", errcode=errcode)
    uid = _identity_field(data, "UserId", "userid")
    if not uid:
        # 只保留「有没有 OpenId」，不把 OpenId / external_userid 放进异常。
        has_openid = bool(_identity_field(data, "OpenId", "openid"))
        raise WeComOAuthError("不是企业成员", has_openid=has_openid)
    return uid


def whitelist_allows(userid: str) -> bool:
    """白名单未配置时不拦截（开发期不隔离）。已配置则必须命中。"""
    allowed = advisor_userids_from_env()
    if not allowed:
        return True
    return (userid or "").strip() in allowed


def resolve_advisor_userid(
    request: Request,
    advisor_query: str = "",
    *,
    legacy_cookie: bool = True,
) -> str:
    """返回本请求应使用的顾问 userid。

    - 未配置 ADVISOR_USERIDS：返回空，调用方不隔离（与旧开发行为一致）。
    - legacy：工作台可用来自 `?advisor=` 或 Cookie `wb_advisor` 的自报；
      侧边栏传 legacy_cookie=False，只认查询参数（旧行为）。
    - oauth：只认签名会话。查询参数里的 advisor 不能授权；
      仅当它与会话 userid 相同才无影响，不一致则忽略，仍用会话。
    白名单已配置但身份缺失或不在名单内时返回空。调用方必须把「空 + 已配置白名单」
    当成未登录（403），不能当成「看全部客户」。
    """
    allowed = advisor_userids_from_env()
    if not allowed:
        return ""
    if advisor_auth_mode() == "legacy":
        cand = (advisor_query or "").strip()
        if not cand and legacy_cookie:
            cand = (request.cookies.get(LEGACY_ADVISOR_COOKIE) or "").strip()
        return cand if cand in allowed else ""
    uid = read_session_userid(request)
    if not uid or uid not in allowed:
        return ""
    return uid
