"""营养师工作台（N1 告警队列 / N2 客户列表 / 360 档案）

- GET  /workbench/alerts              告警队列（60s 自动刷新）
- POST /workbench/alerts/{id}/status  标记处理
- GET  /workbench/clients             客户列表
- GET  /workbench/client?u=           360 档案
- 访问控制（默认）：企业微信 OAuth 会话 Cookie wb_advisor_sess。
  白名单已配置时，有效会话即可打开 HTML 页面，不必再贴 WORKBENCH_TOKEN。
  没有会话时展示「通过企业微信登录」，不展示访问令牌表单，也不返回客户数据。
  ?advisor= 与未签名 Cookie wb_advisor 不能授权；与会话不一致时忽略。
  须在 ADVISOR_USERIDS 白名单内，否则停在登录页。未绑定客户对已登录顾问可见。
- 未配置 ADVISOR_USERIDS 时仍要求 ?t=<WORKBENCH_TOKEN>（开发期不隔离）。
  侧边栏 SIDEBAR_TOKEN、存档 dev ingest 等非页面调用仍要各自的令牌。
- 紧急回滚：ADVISOR_AUTH=legacy 恢复访问令牌，以及 ?advisor= 或
  Cookie wb_advisor 自报和身份点选页。

统一外壳 _layout：顶部品牌栏 + 主导航（当前页高亮、告警红点徽标），
所有页面共用，营养师在桌面端操作。
"""
from __future__ import annotations

import html
import logging
import re
import secrets
from contextvars import ContextVar
from urllib.parse import quote as _url_escape
from urllib.parse import urlencode as _urlencode

from fastapi import APIRouter, Depends, File, HTTPException, Query, Form, Request, UploadFile
from fastapi.routing import APIRoute
from fastapi.responses import HTMLResponse, JSONResponse
from sqlalchemy import select

from h5.sign import me_url
from persistence.db import get_session
from persistence.models import AlertLog, ClientProfile, MessageLog
from persistence.repositories import (
    AdviceDraftRepository, AdvisorTaskRepository, AlertRepository, ClientRepository,
    HandoffRepository, KnowledgeRepository, MessageLogRepository,
    MonthlyReportRepository, PlanRepository, ProductDraftRepository,
    ProductRepository, QualityReviewRepository, RecordRepository,
    WeeklyReportRepository)
from datetime import datetime, timezone, timedelta
from shared.utils.advisor_scope import (
    client_in_advisor_scope, filter_by_client_id, filter_by_external_userid,
    filter_clients, uid_in_advisor_scope,
)
from shared.utils.selfquery import _METRIC_LABEL as _METRIC_CN
from shared.utils.workbench_foundation import (
    alert_status_counts, client_facts, draft_overdue_payload,
    pending_advice_drafts, pending_alerts, pending_monthly_drafts,
    pending_weekly_drafts, phase2_counts, scoped_alerts, workbench_counts,
)
from workbench.phase2_view import render_alerts as render_phase2_alerts
from workbench.phase2_view import render_dashboard as render_phase2_dashboard
from shared.utils.workbench_labels import (
    advice_kind_label, advice_status_label, alert_flag_label,
    alert_status_label, canonical_alert_status, label_catalog,
    report_draft_status_label, task_kind_label,
)

logger = logging.getLogger("workbench")

# 当前请求的营养师身份（企微 userid）；空=未隔离
_wb_advisor: ContextVar[str] = ContextVar("wb_advisor", default="")
# 路由包装写入，供 _check / 链接生成在线程池里读到同一个请求。
_wb_request: ContextVar[Request | None] = ContextVar("wb_request", default=None)
_wb_session_ok: ContextVar[bool] = ContextVar("wb_session_ok", default=False)
_ADVISOR_COOKIE = "wb_advisor"

# 库内时间按 UTC 存（SQLite naive）；后台展示统一转北京时间，避免比本地慢 8 小时
_BJ = timezone(timedelta(hours=8))


def _fmt_bj(dt, fmt: str = "%m-%d %H:%M") -> str:
    """UTC（naive 或 aware）→ 北京时间字符串；空值返回 —。"""
    if dt is None:
        return "—"
    if getattr(dt, "tzinfo", None) is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(_BJ).strftime(fmt)

def _live_workbench_counts() -> dict | None:
    """顶栏角标与各页标题共用。读失败时退回调用方传入的数字。"""
    try:
        session = get_session()
    except Exception:
        return None
    try:
        return workbench_counts(session, _wb_advisor.get())
    except Exception:
        logger.warning("工作台统一计数读取失败", exc_info=True)
        return None
    finally:
        session.close()

# 工作台主导航：常用前置，其余进「更多」
# 「AI回复库」= 顾问把觉得不对的助手回复收进样本库，供以后改提示词/黄金集
NAV_PRIMARY = [
    ("dashboard", "今日任务"), ("alerts", "告警"), ("clients", "客户"),
    ("sessions", "会话"),
]
NAV_MORE = [
    ("my-qr", "专属码"),
    ("products", "产品库"), ("report-reviews", "报告建议"),
    ("reports", "月报"), ("weekly", "周报"), ("advice", "话术"),
    ("kb", "知识库"), ("quality", "AI回复库"), ("outreach", "随访"),
]
# 同一进程里同一场景值只向企微要一次联系我链接。
_CONTACT_WAY_URL: dict[str, str] = {}
NAV = NAV_PRIMARY + NAV_MORE


def new_token() -> str:
    return secrets.token_urlsafe(12)


# ---------- 统一外壳 ----------

_CSS = """
:root{--blue:#164a70;--blue2:#1f5f93;--bg:#eef1f5;--card:#fff;
--green:#1a7f37;--amber:#c47f00;--red:#d4380d;--line:#e3e8ee;
--text:#1f2937;--muted:#8a94a6}
*{box-sizing:border-box}
body{margin:0;font-family:-apple-system,BlinkMacSystemFont,"PingFang SC",
"Microsoft YaHei",sans-serif;background:var(--bg);color:var(--text);
font-size:14px;line-height:1.5}
.topbar{display:flex;align-items:center;justify-content:space-between;
background:linear-gradient(90deg,var(--blue),var(--blue2));
padding:0 22px;height:56px;color:#fff;position:sticky;top:0;z-index:10;
box-shadow:0 2px 8px rgba(0,0,0,.12)}
.brand{display:flex;align-items:center;gap:11px}
.logo{width:28px;height:28px;border-radius:8px;background:#fff;position:relative;
flex:0 0 auto}
.logo::before,.logo::after{content:"";position:absolute;background:var(--green)}
.logo::before{left:12px;top:7px;width:4px;height:14px;border-radius:1px}
.logo::after{top:12px;left:7px;height:4px;width:14px;border-radius:1px}
.brand .b1{font-size:15px;font-weight:700;letter-spacing:.5px}
.brand .b2{font-size:11px;opacity:.82;margin-top:-2px}
.nav{display:flex;gap:4px}
.navitem{color:#dceaf6;text-decoration:none;font-size:14px;padding:7px 14px;
border-radius:8px;transition:.15s;white-space:nowrap}
.navitem:hover{background:rgba(255,255,255,.14);color:#fff}
.navitem.active{background:#fff;color:var(--blue);font-weight:600}
.navitem .badge{display:inline-block;min-width:18px;height:18px;line-height:18px;
padding:0 5px;background:var(--red);color:#fff;border-radius:10px;font-size:11px;
font-weight:700;margin-left:6px;text-align:center}
.container{max-width:1180px;margin:20px auto;padding:0 20px}
.pagetitle{font-size:20px;font-weight:700;margin:4px 0 16px;display:flex;
align-items:baseline;gap:12px;flex-wrap:wrap}
.pagetitle .sub{font-size:13px;font-weight:400;color:var(--muted)}
.card{background:var(--card);border:1px solid var(--line);border-radius:12px;
padding:16px 18px;margin-bottom:16px;box-shadow:0 1px 3px rgba(16,24,40,.04)}
.card.flush{padding:0;overflow:hidden}
.card h2{font-size:15px;margin:0 0 12px;color:var(--blue);
display:flex;align-items:center;gap:8px}
.card h2::before{content:"";width:4px;height:15px;background:var(--blue);border-radius:2px}
table{width:100%;border-collapse:collapse;font-size:13px}
th,td{border-bottom:1px solid var(--line);padding:9px 11px;text-align:left;vertical-align:top}
th{background:#f3f6fa;color:#44506a;font-weight:600;font-size:12px}
tbody tr:hover{background:#f8fbff}
tr.crit{background:#fff2f0}
tr.crit:hover{background:#ffece8}
.badge.red{background:var(--red);color:#fff;border-radius:10px;padding:1px 7px;
font-weight:700;font-size:11px}
.badge.green{background:var(--green);color:#fff;border-radius:10px;padding:1px 7px;
font-weight:700;font-size:11px}
.badge{background:var(--amber);color:#fff;border-radius:10px;padding:1px 7px;
font-weight:700;font-size:11px}
label.f{display:block;font-size:13px;font-weight:600;margin:10px 0 4px;color:#334}
.tag{display:inline-block;background:#eef4fb;color:var(--blue);border-radius:6px;
padding:2px 9px;font-size:12px;margin:2px 4px 2px 0}
.comp{font-weight:700;padding:2px 8px;border-radius:6px;font-size:12px}
.comp.good{background:#e7f6ec;color:var(--green)}
.comp.warn{background:#fdf3e0;color:var(--amber)}
.comp.bad{background:#fdece8;color:var(--red)}
.flag{font-weight:600}
.crit .flag{color:var(--red)}
.btn{border:1px solid var(--line);background:#fff;border-radius:7px;padding:5px 12px;
font-size:12px;cursor:pointer;color:var(--text);transition:.12s;
text-decoration:none;display:inline-block;line-height:1.4}
.btn:hover{border-color:var(--blue);color:var(--blue)}
.btn.primary{background:var(--blue);color:#fff;border-color:var(--blue)}
.btn.primary:hover{background:var(--blue2);color:#fff}
.btn.danger{background:#fff;border:1px solid var(--red);color:var(--red)}
.btn.danger:hover{background:var(--red);color:#fff}
.inline{display:inline-block;margin-right:5px}
.tabs{display:flex;gap:8px;margin-bottom:14px;flex-wrap:wrap}
.tab{text-decoration:none;font-size:13px;padding:6px 14px;border-radius:20px;
background:#e9eef5;color:#52617a}
.tab.on{background:var(--blue);color:#fff;font-weight:600}
.kv{display:flex;flex-wrap:wrap;gap:10px 28px}
.kv .it{min-width:110px}
.kv .it b{display:block;color:var(--muted);font-size:12px;font-weight:500;margin-bottom:3px}
.kv .it span{font-size:14px;font-weight:600}
.rec{border-left:3px solid var(--blue);background:#f7fafd;padding:8px 12px;
margin:8px 0;border-radius:0 8px 8px 0;font-size:13px}
.rec.revoke{border-color:var(--red);background:#fff2f0}
.rec.edited{border-color:var(--amber);background:#fff8ec}
.rtop{display:flex;align-items:baseline;gap:8px;flex-wrap:wrap}
.rtime{color:var(--muted);font-size:12px}
.rraw{color:#1a1a1a}
.rmets{color:#52617a;font-size:12px}
.revoke{color:var(--red);font-weight:600;font-size:12px;margin-left:6px}
.edited{color:var(--amber);font-weight:600;font-size:12px;margin-left:6px}
.view{color:var(--blue);font-weight:600;text-decoration:none}
.empty{text-align:center;color:var(--muted);padding:28px 0}
.meta{color:var(--muted);font-size:12px;margin-top:8px}
.trend-grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(280px,1fr));gap:16px}
.trend{background:#f8fbff;border:1px solid var(--line);border-radius:10px;padding:12px 14px}
.trend .label{font-size:13px;font-weight:600;color:var(--blue);margin-bottom:8px}
.trend .range{font-size:11px;color:var(--muted);margin-left:auto}
.trend .stat{font-size:11px;color:var(--muted);margin-top:6px}
.trend svg{width:100%;height:120px}
.more-recs{margin-top:10px}
.more-recs summary{cursor:pointer;color:var(--blue);font-size:13px;font-weight:600;
background:#eef4fb;border-radius:8px;padding:8px 12px;list-style:none}
.more-recs summary::-webkit-details-marker{display:none}
.more-recs summary::before{content:"▶";margin-right:6px;font-size:10px}
.more-recs[open] summary::before{content:"▼"}
.more-recs summary:hover{background:#e3eef7}
.ai-report{background:#f0f7ff;border:1px solid #d4e6f7}
.ai-report .rtext{font-size:13px;color:#3b4f61;line-height:1.7}
.ai-report .rtext p{margin:0 0 6px}
.ai-report .when{font-size:12px;color:var(--muted);margin-top:10px}
.scards{display:grid;grid-template-columns:repeat(auto-fill,minmax(340px,1fr));gap:14px}
.scard{border:1px solid var(--line);border-radius:12px;padding:14px 16px;background:#fff;
box-shadow:0 1px 3px rgba(16,24,40,.04)}
.scard.taken{border-color:var(--green);box-shadow:0 0 0 2px rgba(26,127,55,.12)}
.scard.active{border-color:var(--blue);box-shadow:0 0 0 2px rgba(22,74,112,.15)}
.shead{display:flex;align-items:center;gap:8px;flex-wrap:wrap;margin-bottom:6px}
.shead .wait{color:var(--amber);font-size:12px;font-weight:600}
.scard .badge.human{background:var(--green);color:#fff;border-radius:10px;padding:1px 8px;
font-size:11px;font-weight:700}
.scard .badge.ai{background:#e9eef5;color:#52617a;border-radius:10px;padding:1px 8px;font-size:11px}
.sprev{color:#3b4f61;font-size:13px;background:#f6f9fc;border-radius:8px;padding:8px 10px;
margin:6px 0 10px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.sact{display:flex;gap:8px;flex-wrap:wrap;align-items:flex-start}
.sendform{display:flex;gap:6px;flex:1;min-width:200px;align-items:stretch}
.sendform textarea{flex:1;border:1px solid var(--line);border-radius:7px;padding:6px 9px;
font-size:13px;font-family:inherit;resize:vertical}
.sendform .btn{white-space:nowrap}
.session-layout{display:grid;grid-template-columns:320px 1fr;gap:14px;min-height:520px;
align-items:stretch}
.session-list{background:#fff;border:1px solid var(--line);border-radius:12px;overflow:auto;
max-height:70vh}
.session-list a.item{display:block;padding:12px 14px;border-bottom:1px solid var(--line);
text-decoration:none;color:inherit}
.session-list a.item:hover{background:#f6f9fc}
.session-list a.item.on{background:#eaf2f9;border-left:3px solid var(--blue)}
.session-list .item .row1{display:flex;gap:8px;align-items:center;margin-bottom:4px}
.session-chat{background:#fff;border:1px solid var(--line);border-radius:12px;display:flex;
flex-direction:column;min-height:520px;max-height:70vh}
.session-chat .chat-head{padding:12px 16px;border-bottom:1px solid var(--line);
display:flex;gap:8px;align-items:center;flex-wrap:wrap}
.session-chat .chat-body{flex:1;overflow:auto;padding:14px 16px;background:#f6f8fb}
.bubble{max-width:78%;margin:0 0 10px;padding:8px 12px;border-radius:12px;font-size:13px;
line-height:1.5;white-space:pre-wrap;word-break:break-word}
.bubble.in{background:#fff;border:1px solid var(--line);margin-right:auto}
.bubble.out{background:#d9f0d9;margin-left:auto}
.bubble .when{display:block;font-size:11px;color:var(--muted);margin-top:4px}
.session-chat .chat-compose{padding:12px 16px;border-top:1px solid var(--line);background:#fff}
.session-chat .chat-compose textarea{width:100%;min-height:72px;box-sizing:border-box;
border:1px solid var(--line);border-radius:8px;padding:8px 10px;font:inherit;resize:vertical}
.session-chat .chat-compose .row{display:flex;gap:8px;margin-top:8px;align-items:center}
@media(max-width:900px){.session-layout{grid-template-columns:1fr}}
.errbox{background:#fff2f0;border:1px solid #f5c2c0;color:var(--red);border-radius:8px;
padding:9px 13px;margin-bottom:12px;font-size:13px}
.st{display:inline-block;padding:1px 9px;border-radius:10px;font-size:12px;font-weight:600}
.st.green{background:#e6f4ea;color:var(--green)}
.st.amber{background:#fef3e0;color:var(--amber)}
.st.red{background:#fdecea;color:var(--red)}
.st.muted{background:#eef1f5;color:#667085}
.quick-links a{margin-right:10px}
.quick-links a.on{font-weight:700;color:var(--blue);text-decoration:none}
@media(max-width:640px){.topbar{padding:0 12px;height:50px}
.navitem{padding:6px 9px;font-size:13px}.container{padding:0 12px}
.trend-grid{grid-template-columns:1fr}}
.nav-more{position:relative}
.nav-more>summary{list-style:none;cursor:pointer;color:#dceaf6;font-size:13px;
padding:6px 11px;border-radius:7px;user-select:none}
.nav-more>summary::-webkit-details-marker{display:none}
.nav-more>summary:hover,.nav-more[open]>summary{background:rgba(255,255,255,.14);color:#fff}
.nav-more.hot>summary{background:#fff;color:var(--blue);font-weight:600}
.nav-more .menu{position:absolute;right:0;top:calc(100% + 6px);min-width:148px;
background:#fff;border:1px solid var(--line);border-radius:10px;
box-shadow:0 8px 24px rgba(16,24,40,.14);padding:6px;z-index:30}
.nav-more .menu a{display:block;padding:8px 12px;border-radius:7px;color:var(--text);
text-decoration:none;font-size:13px}
.nav-more .menu a:hover{background:#f3f7fb;color:var(--blue)}
.nav-more .menu a.on{background:#eaf2f9;color:var(--blue);font-weight:600}
.jump{position:sticky;top:56px;z-index:15;display:flex;gap:6px;flex-wrap:wrap;
padding:8px 0 10px;margin:0 0 4px;background:linear-gradient(var(--bg) 72%,transparent)}
.jump a{font-size:12px;padding:5px 10px;border-radius:999px;background:#fff;
border:1px solid var(--line);color:#44506a;text-decoration:none}
.jump a:hover{border-color:var(--blue);color:var(--blue)}
.hero .facts{display:flex;flex-wrap:wrap;gap:6px 14px;margin-top:4px}
.hero .fact{font-size:12px;color:var(--muted)}
.hero .fact b{color:var(--text);font-weight:600}
.backlink{font-size:13px;margin:0 0 8px}
.backlink a{color:var(--muted);text-decoration:none}
.backlink a:hover{color:var(--blue)}
details.settings>summary,details.fold>summary{cursor:pointer;font-weight:600;
color:var(--blue);font-size:14px;list-style:none;display:flex;align-items:center;gap:8px}
details.settings>summary::-webkit-details-marker,
details.fold>summary::-webkit-details-marker{display:none}
details.settings>summary::before,details.fold>summary::before{
content:"";width:3px;height:14px;background:var(--blue);border-radius:2px}
details.settings .body,details.fold .body{margin-top:10px}
.msg-row .act{opacity:.4}
.msg-row:hover .act{opacity:1}
"""


def _render_login(t: str = "", err: str = "") -> str:
    esc = html.escape
    err_box = (
        f'<div class="errbox">{esc(err)}</div>' if err else "")
    return f"""<!DOCTYPE html>
<html lang="zh"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>登录 · 营养师工作台</title>
<style>{_CSS}
.login-wrap{{max-width:360px;margin:80px auto}}
.login-wrap .brand{{justify-content:center;margin-bottom:24px}}
.login-wrap .b1{{color:var(--blue);font-size:18px}}
.login-wrap .b2{{color:var(--muted);font-size:12px}}
.login-wrap input[type="text"]{{width:100%;padding:10px 12px;border:1px solid var(--line);
border-radius:8px;font-size:14px}}
.login-wrap button{{width:100%;margin-top:14px}}
</style></head>
<body>
<div class="container login-wrap">
  <div class="brand">
    <span class="logo"></span>
    <div><div class="b1">AI 健康助理</div><div class="b2">营养师工作台</div></div>
  </div>
  <div class="card">
    {err_box}
    <form method="get" action="/workbench/dashboard">
      <label style="display:block;font-size:13px;color:var(--muted);margin-bottom:6px">
        访问令牌</label>
      <input type="text" name="t" value="{esc(t)}" placeholder="请输入工作台令牌" autofocus>
      <button class="btn primary" type="submit">进入工作台</button>
    </form>
  </div>
</div>
</body></html>"""


def _followup_redir(t: str, *, uid: str = "", ok: bool = False,
                    err: str = "", msg: str = ""):
    """回到今日。不附带 ?advisor=，身份只认登录会话。"""
    from fastapi.responses import RedirectResponse
    q: dict[str, str] = {}
    if t and not _wb_session_ok.get():
        q["t"] = t
    if msg:
        q["msg"] = msg.replace("\n", " ")[:180]
    if err:
        q["err"] = err.replace("\n", " ")[:180]
    if uid and (ok or err):
        q["fu_u"] = uid
        if ok:
            q["fu_ok"] = "1"
        else:
            q["fu_err"] = q["err"]
    url = _with_q("/workbench/dashboard", _urlencode(q))
    if uid and (ok or err):
        url += "#followup-window"
    return RedirectResponse(url=url, status_code=303)


def _adv_q(t: str, advisor: str = "", **extra: str) -> str:
    """拼工作台查询串，自动带上当前营养师。会话已够用时不再带共享令牌。"""
    adv = (advisor or _wb_advisor.get() or "").strip()
    parts: list[str] = []
    if t and not _wb_session_ok.get():
        parts.append(f"t={_url_escape(t)}")
    if adv:
        parts.append(f"advisor={_url_escape(adv)}")
    for k, v in extra.items():
        if v is None or v == "":
            continue
        parts.append(f"{k}={_url_escape(str(v))}")
    return "&".join(parts)


def _layout(t: str, title: str, sub: str, active: str,
            content: str, alert_badge: int = 0, refresh: int = 0,
            report_badge: int = 0, quality_badge: int = 0,
            review_badge: int = 0) -> str:
    esc = html.escape
    adv = (_wb_advisor.get() or "").strip()
    q = _adv_q(t, adv)
    live = _live_workbench_counts()
    if live is not None:
        alert_badge = int(live["alerts_pending"])
        # 顶栏报告角标：周报待审 + 月报待审。原先只数月报。
        report_badge = int(live["weekly_pending"]) + int(live["monthly_pending"])

    def _badge_for(key: str) -> str:
        if key == "alerts" and alert_badge > 0:
            return f'<span class="badge">{alert_badge}</span>'
        if key == "reports" and report_badge > 0:
            return f'<span class="badge">{report_badge}</span>'
        if key == "report-reviews" and review_badge > 0:
            return f'<span class="badge">{review_badge}</span>'
        if key == "quality" and quality_badge > 0:
            return f'<span class="badge">{quality_badge}</span>'
        return ""

    nav_html = ""
    for key, label in NAV_PRIMARY:
        nav_html += (
            f'<a class="navitem{" active" if key == active else ""}" '
            f'href="{_with_q(f"/workbench/{key}", q)}">{label}{_badge_for(key)}</a>')
    more_hot = active in {k for k, _ in NAV_MORE}
    more_items = "".join(
        f'<a class="{"on" if key == active else ""}" '
        f'href="{_with_q(f"/workbench/{key}", q)}">{label}{_badge_for(key)}</a>'
        for key, label in NAV_MORE)
    nav_html += (
        f'<details class="nav-more{" hot" if more_hot else ""}">'
        f'<summary>更多 ▾</summary>'
        f'<div class="menu">{more_items}</div></details>')
    refresh_meta = (f'<meta http-equiv="refresh" content="{refresh}">' if refresh else "")
    from gateway.auth.wecom_oauth import advisor_auth_mode
    who_link = "切换" if advisor_auth_mode() == "legacy" else "身份"
    who_href = "/workbench/whoami"
    if t and not _wb_session_ok.get():
        who_href += f"?t={esc(t)}"
    who = (f'<div class="b2">营养师 · {esc(adv)} · '
           f'<a href="{who_href}">{who_link}</a></div>' if adv
           else '<div class="b2">营养师工作台</div>')
    return f"""<!DOCTYPE html>
<html lang="zh"><head><meta charset="utf-8">
{refresh_meta}<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{esc(title)} · 营养师工作台</title>
<style>{_CSS}</style></head>
<body>
<header class="topbar">
  <div class="brand">
    <span class="logo"></span>
    <div><div class="b1">AI 健康助理</div>{who}</div>
  </div>
  <nav class="nav">{nav_html}</nav>
</header>
<main class="container">
  <h1 class="pagetitle">{esc(title)}<span class="sub">{esc(sub)}</span></h1>
  {content}
</main>
</body></html>"""


def _render_advisor_pick(t: str, users: list[str], err: str = "") -> str:
    """令牌通过后选营养师身份（无密码，白名单即权限）。"""
    esc = html.escape
    err_box = f'<div class="errbox">{esc(err)}</div>' if err else ""
    links = "".join(
        f'<a class="btn primary" style="display:block;text-align:center;'
        f'margin:8px 0;text-decoration:none" '
        f'href="/workbench/dashboard?t={esc(t)}&advisor={esc(u)}">{esc(u)}</a>'
        for u in users)
    return f"""<!DOCTYPE html>
<html lang="zh"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>选择身份 · 营养师工作台</title>
<style>{_CSS}
.login-wrap{{max-width:360px;margin:80px auto}}
.login-wrap .b1{{color:var(--blue);font-size:18px}}
.login-wrap .b2{{color:var(--muted);font-size:12px}}
</style></head>
<body>
<div class="container login-wrap">
  <div class="brand" style="justify-content:center;margin-bottom:24px">
    <span class="logo"></span>
    <div><div class="b1">AI 健康助理</div>
      <div class="b2">请选择你的营养师身份</div></div>
  </div>
  <div class="card">
    {err_box}
    <div class="meta" style="margin-bottom:12px">
      只看自己的客户和散户；其他顾问名下的客户看不到。没有注册。
    </div>
    {links or '<p class="empty">未配置 ADVISOR_USERIDS</p>'}
  </div>
</div>
</body></html>"""


def _render_oauth_gate(t: str, request: Request) -> str:
    """生产入口：不列出白名单、不能点选他人身份。"""
    from urllib.parse import urlencode
    esc = html.escape
    path = request.url.path or "/workbench/dashboard"
    pairs = [
        (k, v) for k, v in request.query_params.multi_items()
        if k != "advisor" and v is not None
    ]
    if t and not any(k == "t" for k, _ in pairs):
        pairs.insert(0, ("t", t))
    nxt = path + (("?" + urlencode(pairs)) if pairs else "")
    from gateway.auth.wecom_oauth import in_wecom_client
    if in_wecom_client(request.headers.get("user-agent") or ""):
        hint = "将在企业微信内完成登录。不能通过地址栏的 advisor 参数切换身份。"
    else:
        hint = ("电脑浏览器会打开企业微信官方扫码页，请用手机企业微信扫码。"
                "不能通过地址栏的 advisor 参数切换身份。")
    return f"""<!DOCTYPE html>
<html lang="zh"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>企业微信登录 · 营养师工作台</title>
<style>{_CSS}
.login-wrap{{max-width:420px;margin:80px auto}}
.login-wrap .b1{{color:var(--blue);font-size:18px}}
.login-wrap .b2{{color:var(--muted);font-size:12px}}
</style></head>
<body>
<div class="container login-wrap">
  <div class="brand" style="justify-content:center;margin-bottom:24px">
    <span class="logo"></span>
    <div><div class="b1">AI 健康助理</div>
      <div class="b2">请使用企业微信登录</div></div>
  </div>
  <div class="card">
    <div class="meta" style="margin-bottom:12px">
      {esc(hint)}平台只在企业微信给顾问用，不做注册。
    </div>
    <form method="post" action="/auth/wecom/login">
      <input type="hidden" name="next" value="{esc(nxt)}">
      <button class="btn primary" style="width:100%" type="submit">通过企业微信登录</button>
    </form>
  </div>
</div>
</body></html>"""


_DEFAULT_CHECKIN_NUDGE = "今天方便打个卡吗？记一下指标或吃没吃就好～"
_ROUTINE_FLAGS = frozenset({"PLAN_MISS", "MISSING_CHECKIN"})


def _is_routine_flag(flag: str) -> bool:
    return flag in _ROUTINE_FLAGS


def _is_redline_or_critical(flag: str) -> bool:
    return (flag.startswith("CRITICAL_") or flag.startswith("REDLINE_")
            or flag == "DRUG_CONFLICT_TRANSFER")


# ---------- 会话门禁（HTML） ----------

class WorkbenchOAuthGate(Exception):
    """未登录的 OAuth 页面。路由包装把它换成企业微信登录页，而不是 JSON 403。"""

    def __init__(self, response: HTMLResponse):
        super().__init__("wecom login required")
        self.response = response


_ATTR_URL = re.compile(r"""\b(href|action|formaction)=("|')([^"']*)\2""")


def _advisor_whitelist() -> list[str]:
    from ai_platform.shadow.advisor_bot import advisor_userids_from_env
    return advisor_userids_from_env()


def _session_opens(request: Request) -> bool:
    """白名单已配置，且签名会话命中时，HTML 工作台不再要求共享令牌。"""
    from gateway.auth.wecom_oauth import advisor_auth_mode, read_session_userid
    if advisor_auth_mode() == "legacy":
        return False
    allowed = _advisor_whitelist()
    if not allowed:
        return False
    uid = read_session_userid(request)
    return bool(uid) and uid in allowed


def _oauth_gate_applies(request: Request | None) -> bool:
    """默认 OAuth 且白名单已配置、但当前没有有效会话。"""
    from gateway.auth.wecom_oauth import advisor_auth_mode
    if request is None or advisor_auth_mode() == "legacy":
        return False
    if not _advisor_whitelist():
        return False
    return not _session_opens(request)


def _drop_token_query(url: str) -> str:
    """从一条 URL 去掉共享令牌参数，保留其余查询。"""
    def repl(match: re.Match[str]) -> str:
        return "?" if match.group(1) == "?" else ""

    cleaned = re.sub(r"([?&])t=[^&#]*", repl, url)
    cleaned = cleaned.replace("?&", "?").replace("?#", "#")
    if cleaned.endswith("?"):
        cleaned = cleaned[:-1]
    return cleaned


def _scrub_html_token(text: str) -> str:
    """只改 href / action / formaction，不动页面正文。"""
    def repl(match: re.Match[str]) -> str:
        quote = match.group(2)
        return f"{match.group(1)}={quote}{_drop_token_query(match.group(3))}{quote}"

    return _ATTR_URL.sub(repl, text)


def _scrub_workbench_token(response: object) -> None:
    headers = getattr(response, "headers", None)
    if headers is not None:
        loc = headers.get("location")
        if loc:
            cleaned = _drop_token_query(loc)
            if cleaned != loc:
                headers["location"] = cleaned
    body = getattr(response, "body", b"") or b""
    if isinstance(body, memoryview):
        body = body.tobytes()
    if not isinstance(body, (bytes, bytearray)) or b"t=" not in body:
        return
    text = bytes(body).decode("utf-8", "surrogateescape")
    cleaned_text = _scrub_html_token(text)
    if cleaned_text == text:
        return
    raw = cleaned_text.encode("utf-8", "surrogateescape")
    setattr(response, "body", raw)
    if headers is not None:
        headers["content-length"] = str(len(raw))


def _with_q(path: str, query: str) -> str:
    return f"{path}?{query}" if query else path


class _WorkbenchRoute(APIRoute):
    """在端点之前记下会话，并在会话足够时从 HTML 链接里去掉共享令牌。"""

    def get_route_handler(self):
        original = super().get_route_handler()

        async def custom(request: Request):
            opened = _session_opens(request)
            ctx_ok = _wb_session_ok.set(opened)
            ctx_req = _wb_request.set(request)
            try:
                try:
                    response = await original(request)
                except WorkbenchOAuthGate as exc:
                    return exc.response
                if opened:
                    _scrub_workbench_token(response)
                return response
            finally:
                _wb_session_ok.reset(ctx_ok)
                _wb_request.reset(ctx_req)

        return custom


# ---------- 路由 ----------

def create_workbench_router(token: str, kf=None) -> APIRouter:
    def _oauth_write_guard(request: Request) -> None:
        """默认模式下写操作只认 OAuth 会话。legacy 时不拦截，交给各路由自报逻辑。"""
        from gateway.auth.wecom_oauth import advisor_auth_mode, resolve_advisor_userid
        from ai_platform.shadow.advisor_bot import advisor_userids_from_env
        if request.method not in {"POST", "PUT", "PATCH", "DELETE"}:
            return
        if advisor_auth_mode() == "legacy":
            return
        if not advisor_userids_from_env():
            return
        uid = resolve_advisor_userid(request, "")
        if not uid:
            raise HTTPException(
                status_code=403, detail="缺少顾问身份，请通过企业微信登录")
        _wb_advisor.set(uid)

    router = APIRouter(
        prefix="/workbench",
        route_class=_WorkbenchRoute,
        dependencies=[Depends(_oauth_write_guard)],
    )

    def _token_ok(got: str) -> bool:
        if not got or not token:
            return False
        try:
            return secrets.compare_digest(got, token)
        except (TypeError, ValueError):
            return False

    def _check(t: str) -> None:
        """默认 OAuth 且白名单已配置：有效会话即可进入。

        没有会话则展示企业微信登录，不把共享令牌当通行证。
        legacy，或未配置白名单：仍要求 t 与工作台令牌一致。
        """
        request = _wb_request.get()
        if _wb_session_ok.get() or (
                request is not None and _session_opens(request)):
            return
        if request is not None and _oauth_gate_applies(request):
            raise WorkbenchOAuthGate(
                HTMLResponse(_render_oauth_gate(t, request), status_code=403))
        if not _token_ok(t):
            raise HTTPException(status_code=403, detail="无效访问令牌")

    def _allowed_advisors() -> list[str]:
        return _advisor_whitelist()

    def _resolve_advisor(request: Request, advisor_q: str = "") -> str:
        """OAuth 会话或（仅 legacy）自报身份。未配置白名单时返回空（不隔离）。"""
        from gateway.auth.wecom_oauth import resolve_advisor_userid
        uid = resolve_advisor_userid(request, advisor_q, legacy_cookie=True)
        _wb_advisor.set(uid)
        return uid

    def _picker_or_none(t: str, request: Request,
                        advisor_q: str = "") -> HTMLResponse | None:
        from gateway.auth.wecom_oauth import advisor_auth_mode
        allowed = _allowed_advisors()
        if not allowed:
            _wb_advisor.set("")
            return None
        if _resolve_advisor(request, advisor_q):
            return None
        if advisor_auth_mode() == "legacy":
            return HTMLResponse(_render_advisor_pick(t, allowed))
        return HTMLResponse(_render_oauth_gate(t, request), status_code=403)

    def _legacy_self_assert() -> bool:
        from gateway.auth.wecom_oauth import advisor_auth_mode
        return advisor_auth_mode() == "legacy"

    def _html(body: str, advisor: str = "",
              set_cookie: bool = False) -> HTMLResponse:
        resp = HTMLResponse(body)
        if set_cookie and advisor and _legacy_self_assert():
            resp.set_cookie(
                _ADVISOR_COOKIE, advisor,
                httponly=True, samesite="lax", max_age=90 * 86400)
        return resp

    def _redir(path: str, t: str, advisor: str = "", **extra) -> "RedirectResponse":
        from fastapi.responses import RedirectResponse
        adv = advisor or _wb_advisor.get() or ""
        q = _adv_q(t, adv, **extra)
        resp = RedirectResponse(url=_with_q(f"/workbench/{path}", q), status_code=303)
        if adv and _legacy_self_assert():
            resp.set_cookie(
                _ADVISOR_COOKIE, adv,
                httponly=True, samesite="lax", max_age=90 * 86400)
        return resp

    def _assert_client_scope(client: ClientProfile | None) -> None:
        from gateway.auth.wecom_oauth import advisor_auth_mode
        adv = (_wb_advisor.get() or "").strip()
        if advisor_auth_mode() != "legacy" and _allowed_advisors() and not adv:
            raise HTTPException(status_code=403, detail="缺少顾问身份，请通过企业微信登录")
        if not adv or client is None:
            return
        if not client_in_advisor_scope(client, adv):
            raise HTTPException(status_code=403, detail="该客户属于其他营养师")

    def _load_scoped_clients(session):
        """返回 (scoped_list, by_id_all, by_uid_all)。

        列表/下拉用 scoped；filter_by_* 必须用全量 by_*，
        否则「别人的客户」不在 map 里会被当成未绑定而误显示。
        """
        adv = (_wb_advisor.get() or "").strip()
        all_clients = ClientRepository(session).list_all()
        by_id = {c.id: c for c in all_clients}
        by_uid = {c.external_userid: c for c in all_clients}
        scoped = filter_clients(all_clients, adv)
        return scoped, by_id, by_uid

    def _require_uid_scope(session, uid: str) -> ClientProfile | None:
        """校验 external_userid 在范围内；不存在返回 None，越权抛 403。"""
        client = session.scalar(
            select(ClientProfile).where(ClientProfile.external_userid == uid))
        if client is None:
            return None
        _assert_client_scope(client)
        return client

    def _require_client_id_scope(session, client_id: int) -> ClientProfile | None:
        client = session.get(ClientProfile, client_id)
        if client is None:
            return None
        _assert_client_scope(client)
        return client

    @router.get("/whoami", response_class=HTMLResponse)
    def whoami_page(request: Request, t: str = Query("")):
        _check(t)
        allowed = _allowed_advisors()
        if not _legacy_self_assert():
            uid = _resolve_advisor(request, "")
            if not uid:
                resp = HTMLResponse(_render_oauth_gate(t, request), status_code=403)
                resp.delete_cookie(_ADVISOR_COOKIE)
                return resp
            from urllib.parse import urlencode
            esc = html.escape
            back = "/workbench/dashboard"
            if t and not _wb_session_ok.get():
                back += "?" + urlencode([("t", t)])
            page = f"""<!DOCTYPE html>
<html lang="zh"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>当前身份 · 营养师工作台</title>
<style>{_CSS}</style></head>
<body><main class="container">
<h1 class="pagetitle">当前身份</h1>
<p>企业微信登录身份：<code>{esc(uid)}</code></p>
<p class="meta">不能在这里改成其他顾问。如需重新登录，请从企业微信再次打开授权链接。</p>
<form method="post" action="/auth/wecom/login">
  <input type="hidden" name="next" value="{esc(back)}">
  <button class="btn" type="submit">通过企业微信重新登录</button>
</form>
</main></body></html>"""
            resp = HTMLResponse(page)
            resp.delete_cookie(_ADVISOR_COOKIE)
            return resp
        resp = HTMLResponse(_render_advisor_pick(
            t, allowed, err="请重新选择身份" if allowed else "未配置 ADVISOR_USERIDS"))
        resp.delete_cookie(_ADVISOR_COOKIE)
        _wb_advisor.set("")
        return resp

    @router.get("/alerts", response_class=HTMLResponse)
    def alerts_page(request: Request, t: str = Query(""),
                    advisor: str = Query(""), status: str = Query("open")):
        _check(t)
        pick = _picker_or_none(t, request, advisor)
        if pick is not None:
            return pick
        adv = _wb_advisor.get()
        chip = (request.query_params.get("f") or "all").strip() or "all"
        if chip not in ("all", "red", "watch", "stale"):
            chip = "all"
        if status not in ("open", "acked", "closed", "all"):
            status = "open"
        sel_raw = (request.query_params.get("sel") or "").strip()
        selected = int(sel_raw) if sel_raw.isdigit() else None
        session = get_session()
        try:
            from shared.utils.workbench_phase2 import build_alert_page
            page = build_alert_page(
                session, adv, status=status, chip=chip, selected=selected)
        finally:
            session.close()
        body = render_phase2_alerts(
            page, css=_CSS, q=_adv_q(t, adv),
            msg=(request.query_params.get("msg") or ""),
            err=(request.query_params.get("err") or ""),
            advisor=adv, refresh=60)
        return _html(body, adv, set_cookie=bool(advisor and adv))

    @router.post("/alerts/{alert_id}/status")
    def set_status(request: Request, alert_id: int, t: str = Query(""),
                   advisor: str = Query(""),
                   status: str = Query(...), back: str = Query("open"),
                   outcome: str = Form("")):
        _check(t)
        _resolve_advisor(request, advisor)
        if status not in ("acked", "closed"):
            raise HTTPException(status_code=400, detail="非法状态")
        from shared.utils.workbench_phase2 import (
            close_alert_with_outcome, sorted_open_ids, successor_id,
        )
        session = get_session()
        try:
            adv = _wb_advisor.get()
            nxt = successor_id(sorted_open_ids(session, adv), alert_id)
            err = close_alert_with_outcome(session, alert_id, (outcome or "").strip())
            if err is None and status == "closed":
                row = session.get(AlertLog, alert_id)
                if row is not None and row.status == "acked":
                    row.status = "closed"
                    session.commit()
        finally:
            session.close()
        if err:
            return _redir("alerts", t, status=back, sel=str(alert_id), err=err)
        extra = {"status": back, "msg": "已记下处置，这条从待办和告警队列去掉"}
        if nxt:
            extra["sel"] = str(nxt)
        return _redir("alerts", t, **extra)

    @router.post("/alerts/{alert_id}/transfer")
    def alert_transfer(request: Request, alert_id: int, t: str = Query(""),
                       advisor: str = Query(""), back: str = Query("open"),
                       note: str = Form("")):
        _check(t)
        _resolve_advisor(request, advisor)
        from shared.utils.workbench_phase2 import record_transfer
        session = get_session()
        try:
            err = record_transfer(session, alert_id, note)
        finally:
            session.close()
        if err:
            return _redir("alerts", t, status=back, sel=str(alert_id), err=err)
        return _redir("alerts", t, status=back, sel=str(alert_id),
                      msg="建议转医生或上级（已留痕）")

    @router.get("/clients", response_class=HTMLResponse)
    def clients_page(request: Request, t: str = Query(""),
                     advisor: str = Query(""), mode: str = Query("all"),
                     msg: str = Query(""), err: str = Query("")):
        _check(t)
        pick = _picker_or_none(t, request, advisor)
        if pick is not None:
            return pick
        adv = _wb_advisor.get()
        mode_f = (mode or "all").strip().lower()
        if mode_f not in ("all", "self", "bound"):
            mode_f = "all"
        session = get_session()
        try:
            # 打开列表时补拉缺失的微信昵称（近 48h 活跃客户才能取到）
            if kf is not None:
                from shared.utils.wecom_nickname import sync_nicknames
                sync_nicknames(kf, session, only_missing=True)
            from shared.constants.service_mode import (
                MODE_ADVISOR_BOUND, normalize_service_mode,
            )
            clients = filter_clients(
                ClientRepository(session).list_all(), adv)
            rows = []
            open_total = 0
            for c in clients:
                smode = normalize_service_mode(getattr(c, "service_mode", None))
                if mode_f == "self" and smode == MODE_ADVISOR_BOUND:
                    continue
                if mode_f == "bound" and smode != MODE_ADVISOR_BOUND:
                    continue
                n_records = RecordRepository(session).count_for_client(c.id)
                n_alerts = AlertRepository(session).count_open_for_client(
                    c.external_userid)
                open_total += n_alerts
                rows.append((c, n_records, n_alerts))
        finally:
            session.close()
        return _html(
            _render_clients(t, rows, open_total, mode=mode_f, msg=msg, err=err),
            adv, set_cookie=bool(advisor and adv))

    @router.post("/clients/claim")
    def clients_claim(request: Request, t: str = Query(""),
                      advisor: str = Query(""), u: str = Form("")):
        """未绑定客户 → 挂到当前营养师名下。"""
        _check(t)
        _resolve_advisor(request, advisor)
        adv = (_wb_advisor.get() or "").strip()
        if not adv:
            return _redir("clients", t, err="请先选择营养师身份")
        uid = (u or "").strip()
        if not uid:
            return _redir("clients", t, err="未指定客户")
        session = get_session()
        try:
            _client, outcome = ClientRepository(session).claim_walk_in(
                uid, "", adv, create=False)
        finally:
            session.close()
        if outcome == "missing":
            return _redir("clients", t, err="客户不存在")
        if outcome == "kept_other":
            return _redir("clients", t, err="该客户已属于其他营养师")
        if outcome == "already_mine":
            return _redir("clients", t, msg="已在你名下")
        return _redir("clients", t, msg="已挂到你名下")

    @router.get("/my-qr", response_class=HTMLResponse)
    def my_qr(request: Request, t: str = Query(""), advisor: str = Query("")):
        """当前顾问的专属场景值。只有一个客服账号时才向企微要联系我链接。"""
        _check(t)
        pick = _picker_or_none(t, request, advisor)
        if pick is not None:
            return pick
        adv = (_wb_advisor.get() or "").strip()
        if not adv:
            return _html(
                _layout(t, "顾问专属二维码", "请先选择营养师身份", "my-qr",
                        "<div class='card'><p>请先选择营养师身份，再查看专属码。</p></div>"),
                adv)
        from shared.utils.customer_entry import advisor_scene
        scene = advisor_scene(adv)
        url = _contact_way_url(kf, scene) if scene else ""
        return _html(
            _render_my_qr(t, adv, scene or "", url),
            adv, set_cookie=bool(advisor and adv))

    @router.get("/client", response_class=HTMLResponse)
    def client_page(request: Request, t: str = Query(""),
                    advisor: str = Query(""), u: str = Query(""),
                    err: str = Query(""), ok: str = Query(""),
                    adh_day: str = Query(""), adh_slot: str = Query(""),
                    adh_st: str = Query(""), adh_plan: str = Query(""),
                    log_day: str = Query(""), log_type: str = Query(""),
                    log_span: str = Query("")):
        _check(t)
        pick = _picker_or_none(t, request, advisor)
        if pick is not None:
            return pick
        adv = _wb_advisor.get()
        session = get_session()
        try:
            client = session.scalar(
                select(ClientProfile).where(ClientProfile.external_userid == u))
            if client is None:
                raise HTTPException(status_code=404, detail="客户不存在")
            _assert_client_scope(client)
            records = RecordRepository(session).list_for_client(client.id)
            alerts = AlertRepository(session).list_for_client(client.external_userid)
            messages = MessageLogRepository(session).list_for_client(
                client.external_userid, direction="in")
            plan = PlanRepository(session).get_current(client.id)
            today_adh = RecordRepository(session).today_adherence(client.id)
            products = ProductRepository(session).list_all(include_off=False)
            from ai_platform.shadow.today_queue import (
                FOLLOWUP_KINDS, PLAN_CHECKIN_GATE,
            )
            drafts = AdviceDraftRepository(session).list_for_client(
                client.external_userid)
            plan_followups = [
                d for d in drafts
                if d.kind in FOLLOWUP_KINDS and d.status == "used"]
            checkin_logs = MessageLogRepository(session).list_gate(
                client.external_userid, PLAN_CHECKIN_GATE)
        finally:
            session.close()
        return _html(
            _render_client(
                t, client, records, alerts, messages,
                plan=plan, today_adh=today_adh, products=products,
                err=err, ok=ok,
                plan_followups=plan_followups,
                checkin_logs=checkin_logs,
                filters={
                    "adh_day": (adh_day or "").strip(),
                    "adh_slot": (adh_slot or "").strip(),
                    "adh_st": (adh_st or "").strip(),
                    "adh_plan": (adh_plan or "").strip() or "all",
                    "log_day": (log_day or "").strip(),
                    "log_type": (log_type or "").strip(),
                    "log_span": (log_span or "").strip(),
                }),
            adv, set_cookie=bool(advisor and adv))

    @router.post("/client/service")
    def save_client_service(request: Request, t: str = Query(""),
                            u: str = Form(""), enabled: str = Form("1")):
        """顾问端停用 / 恢复该客户的服务入口。停用即撤回授权，数据仍留在平台。"""
        _check(t)
        adv = _resolve_advisor(request, "")
        session = get_session()
        try:
            client = _require_uid_scope(session, u)
            if client is None:
                raise HTTPException(status_code=404, detail="客户不存在")
            from persistence.compliance import withdraw_consent, write_audit
            on = enabled in ("1", "true", "on", "yes")
            if on:
                client.service_disabled_at = None
                session.commit()
                write_audit(
                    session, actor=adv or "advisor", action="service_enable",
                    target=u, detail="advisor_entry")
                tip = "已恢复服务入口，客户需重新回复「同意」后才会继续记录"
            else:
                withdraw_consent(
                    session, u, client.open_kfid or "",
                    channel="advisor_workbench", reason="advisor_disable",
                    actor=adv or "advisor")
                tip = "已停用该客户的服务入口"
        finally:
            session.close()
        return _redir("client", t, u=u, ok=tip)

    @router.post("/client/outreach")
    def save_client_outreach(request: Request, t: str = Query(""),
                             u: str = Form(""), accept: str = Form("1")):
        """360：小知识推送开关（不影响方案打卡催办）"""
        _check(t)
        _resolve_advisor(request, "")
        session = get_session()
        try:
            client = _require_uid_scope(session, u)
            if client is None:
                raise HTTPException(status_code=404, detail="客户不存在")
            on = accept in ("1", "true", "on", "yes")
            ClientRepository(session).set_accept_outreach(client.id, on)
            tip = ("已开启小知识推送（当前不自动直发）" if on
                   else "已关闭小知识推送")
        finally:
            session.close()
        return _redir("client", t, u=u, ok=tip)

    @router.post("/client/advisor")
    def save_client_advisor(request: Request, t: str = Query(""),
                            u: str = Form(""),
                            advisor: str = Form("0")):
        """360：标记顾问账号（微信产品入库识图）。Form advisor=0/1，身份靠 Cookie。"""
        _check(t)
        _resolve_advisor(request, "")
        session = get_session()
        try:
            client = _require_uid_scope(session, u)
            if client is None:
                raise HTTPException(status_code=404, detail="客户不存在")
            on = advisor in ("1", "true", "on", "yes")
            ClientRepository(session).set_is_advisor(client.id, on)
            tip = ("已标记为顾问账号（可微信发产品照入库）" if on
                   else "已取消顾问标记")
        finally:
            session.close()
        return _redir("client", t, u=u, ok=tip)

    @router.post("/client/plan")
    async def save_client_plan(request: Request, t: str = Query("")):
        """保存/暂停补充方案。优先勾选产品库；items_text 为额外手填行。"""
        _check(t)
        _resolve_advisor(request, "")
        from datetime import date as _date, timedelta as _td, timezone as _tz
        from fastapi.responses import RedirectResponse
        form = await request.form()
        u = (form.get("u") or "").strip()
        action = (form.get("action") or "save").strip()
        title = (form.get("title") or "营养素补充方案").strip()
        reminder_script = (form.get("reminder_script") or "").strip()
        notes = (form.get("notes") or "").strip()
        items_text = (form.get("items_text") or "")
        starts_raw = (form.get("starts_on") or "").strip()
        ends_raw = (form.get("ends_on") or "").strip()

        def _parse_day(raw: str):
            if not raw:
                return None
            try:
                return _date.fromisoformat(raw)
            except ValueError:
                return None

        session = get_session()
        try:
            client = _require_uid_scope(session, u)
            if client is None:
                raise HTTPException(status_code=404, detail="客户不存在")
            plans = PlanRepository(session)
            if action == "pause":
                plans.pause(client.id)
                return RedirectResponse(
                    url=f"/workbench/client?t={t}&u={_url_escape(u)}&ok=已暂停方案",
                    status_code=303)
            if action == "resume":
                if plans.resume(client.id):
                    return RedirectResponse(
                        url=f"/workbench/client?t={t}&u={_url_escape(u)}"
                            f"&ok=已重新启用方案",
                        status_code=303)
                return RedirectResponse(
                    url=f"/workbench/client?t={t}&u={_url_escape(u)}"
                        f"&err=没有可启用的方案",
                    status_code=303)
            if action == "delete":
                if plans.delete(client.id):
                    return RedirectResponse(
                        url=f"/workbench/client?t={t}&u={_url_escape(u)}"
                            f"&ok=已删除方案",
                        status_code=303)
                return RedirectResponse(
                    url=f"/workbench/client?t={t}&u={_url_escape(u)}"
                        f"&err=没有可删除的方案",
                    status_code=303)
            items = []
            seen_names = set()
            prod_ids = []
            for raw in form.getlist("product_ids"):
                try:
                    prod_ids.append(int(raw))
                except (TypeError, ValueError):
                    continue
            prepo = ProductRepository(session)
            for pid in prod_ids:
                p = prepo.get(pid)
                if p is None or p.status != "on":
                    continue
                dose = (form.get(f"dose_{pid}") or p.default_dose or "").strip()
                timing = (form.get(f"timing_{pid}") or p.default_timing or "").strip()
                note = (form.get(f"note_{pid}") or p.note or "").strip()
                key = p.name.strip()
                if key in seen_names:
                    continue
                seen_names.add(key)
                items.append({
                    "product_id": p.id,
                    "name": p.name[:40],
                    "dose": dose[:40],
                    "timing": timing[:40],
                    "note": note[:80],
                })
            for line in items_text.splitlines():
                line = line.strip()
                if not line:
                    continue
                parts = [p.strip() for p in line.split("|")]
                while len(parts) < 4:
                    parts.append("")
                name = parts[0]
                if not name or name in seen_names:
                    continue
                seen_names.add(name)
                items.append({
                    "name": name[:40],
                    "dose": (parts[1] or "")[:40],
                    "timing": (parts[2] or "")[:40],
                    "note": (parts[3] or "")[:80],
                })
            if not items:
                return RedirectResponse(
                    url=f"/workbench/client?t={t}&u={_url_escape(u)}"
                        f"&err=请至少勾选一个产品，或手填一行补充剂",
                    status_code=303)
            starts_on = _parse_day(starts_raw)
            ends_on = _parse_day(ends_raw)
            if starts_on is None:
                starts_on = (
                    datetime.now(_tz(_td(hours=8))).date() + _td(days=1))
            if ends_on is not None and ends_on < starts_on:
                return RedirectResponse(
                    url=f"/workbench/client?t={t}&u={_url_escape(u)}"
                        f"&err=结束日期不能早于开始日期",
                    status_code=303)
            plans.upsert_active(
                client.id, title=title or "营养素补充方案", items=items,
                reminder_script=reminder_script, notes=notes,
                starts_on=starts_on, ends_on=ends_on)
        finally:
            session.close()
        return RedirectResponse(
            url=f"/workbench/client?t={t}&u={_url_escape(u)}&ok=方案已保存",
            status_code=303)

    # ---------- 产品库 ----------
    @router.get("/products", response_class=HTMLResponse)
    def products_page(t: str = Query(""), err: str = Query(""),
                      ok: str = Query("")):
        _check(t)
        session = get_session()
        try:
            items = ProductRepository(session).list_all(include_off=True)
            drafts = ProductDraftRepository(session).list_pending()
        finally:
            session.close()
        return _render_products(t, items, drafts=drafts, err=err, ok=ok)

    @router.post("/products/add")
    def products_add(t: str = Query(""), name: str = Form(""),
                     brand: str = Form(""), sku_code: str = Form(""),
                     spec: str = Form(""), price: str = Form(""),
                     category: str = Form(""), health_function: str = Form(""),
                     default_dose: str = Form(""),
                     default_timing: str = Form(""),
                     note: str = Form("")):
        _check(t)
        from fastapi.responses import RedirectResponse
        if not name.strip():
            return RedirectResponse(
                url=f"/workbench/products?t={t}&err=产品名称必填", status_code=303)
        session = get_session()
        try:
            ProductRepository(session).add(
                name, default_dose, default_timing, note,
                brand=brand, sku_code=sku_code, spec=spec, price=price,
                category=category, health_function=health_function)
        finally:
            session.close()
        return RedirectResponse(
            url=f"/workbench/products?t={t}&ok=已添加", status_code=303)

    @router.post("/products/upload")
    async def products_upload(t: str = Query(""),
                              image: UploadFile = File(...)):
        """工作台上传商品图/包装照 → 识图进待确认（主入库路径）"""
        _check(t)
        from fastapi.responses import RedirectResponse
        from ai_platform.understand.product_ocr import ProductExtractor

        ctype = (image.content_type or "").lower()
        if ctype and not ctype.startswith("image/"):
            return RedirectResponse(
                url=f"/workbench/products?t={t}&err=请上传图片文件",
                status_code=303)
        raw = await image.read()
        if not raw:
            return RedirectResponse(
                url=f"/workbench/products?t={t}&err=图片为空", status_code=303)
        if len(raw) > 8 * 1024 * 1024:
            return RedirectResponse(
                url=f"/workbench/products?t={t}&err=图片过大（上限 8MB）",
                status_code=303)

        extractor = ProductExtractor()
        if not extractor.available:
            return RedirectResponse(
                url=f"/workbench/products?t={t}&err=识图未配置（缺 DASHSCOPE_API_KEY）",
                status_code=303)
        try:
            extraction = extractor.extract(raw)
        except Exception as e:
            logger.warning("工作台产品识图异常: %s", e)
            extraction = None
        if extraction is None:
            return RedirectResponse(
                url=f"/workbench/products?t={t}&err=识图失败，请换图或手工录入",
                status_code=303)
        if extraction.doc_kind != "product" or not (extraction.name or "").strip():
            tip = _url_escape(
                (extraction.summary or "未识别为商品图")[:40])
            return RedirectResponse(
                url=f"/workbench/products?t={t}&err={tip}", status_code=303)

        session = get_session()
        try:
            ProductDraftRepository(session).add(
                name=extraction.name,
                brand=extraction.brand,
                sku_code=extraction.sku_code,
                spec=extraction.spec,
                price=extraction.price,
                category=extraction.category,
                health_function=extraction.health_function,
                default_dose=extraction.default_dose,
                default_timing=extraction.default_timing,
                note=extraction.note,
                summary=extraction.summary or "工作台上传识图",
                source_text=f"workbench_upload:{image.filename or 'image'}",
                external_userid="workbench",
                open_kfid="")
        finally:
            session.close()
        return RedirectResponse(
            url=(f"/workbench/products?t={t}&ok="
                 f"已识别「{_url_escape(extraction.name)}」，请确认入库"),
            status_code=303)

    @router.post("/products/draft/confirm")
    def products_draft_confirm(t: str = Query(""), did: str = Form(""),
                               name: str = Form(""),
                               brand: str = Form(""), sku_code: str = Form(""),
                               spec: str = Form(""), price: str = Form(""),
                               category: str = Form(""),
                               health_function: str = Form(""),
                               default_dose: str = Form(""),
                               default_timing: str = Form(""),
                               note: str = Form("")):
        _check(t)
        from fastapi.responses import RedirectResponse
        try:
            draft_id = int(did)
        except (TypeError, ValueError):
            return RedirectResponse(
                url=f"/workbench/products?t={t}&err=无效草稿", status_code=303)
        if not name.strip():
            return RedirectResponse(
                url=f"/workbench/products?t={t}&err=产品名称必填", status_code=303)
        session = get_session()
        try:
            repo = ProductDraftRepository(session)
            repo.update_fields(
                draft_id, name=name, brand=brand, sku_code=sku_code,
                spec=spec, price=price, category=category,
                health_function=health_function,
                default_dose=default_dose, default_timing=default_timing,
                note=note)
            p = repo.confirm(draft_id)
        finally:
            session.close()
        if p is None:
            return RedirectResponse(
                url=f"/workbench/products?t={t}&err=确认失败（可能已处理）",
                status_code=303)
        return RedirectResponse(
            url=f"/workbench/products?t={t}&ok=已入库「{_url_escape(p.name)}」",
            status_code=303)

    @router.post("/products/draft/discard")
    def products_draft_discard(t: str = Query(""), did: str = Form("")):
        _check(t)
        from fastapi.responses import RedirectResponse
        try:
            draft_id = int(did)
        except (TypeError, ValueError):
            return RedirectResponse(
                url=f"/workbench/products?t={t}&err=无效草稿", status_code=303)
        session = get_session()
        try:
            ok = ProductDraftRepository(session).discard(draft_id)
        finally:
            session.close()
        tip = "已丢弃" if ok else "丢弃失败"
        q = "ok" if ok else "err"
        return RedirectResponse(
            url=f"/workbench/products?t={t}&{q}={tip}", status_code=303)

    @router.post("/products/edit")
    def products_edit(t: str = Query(""), pid: str = Form(""),
                      name: str = Form(""), brand: str = Form(""),
                      sku_code: str = Form(""), spec: str = Form(""),
                      price: str = Form(""), category: str = Form(""),
                      health_function: str = Form(""),
                      default_dose: str = Form(""),
                      default_timing: str = Form(""), note: str = Form("")):
        _check(t)
        from fastapi.responses import RedirectResponse
        try:
            product_id = int(pid)
        except (TypeError, ValueError):
            return RedirectResponse(
                url=f"/workbench/products?t={t}&err=无效产品", status_code=303)
        if not name.strip():
            return RedirectResponse(
                url=f"/workbench/products?t={t}&err=产品名称必填", status_code=303)
        session = get_session()
        try:
            ProductRepository(session).update(
                product_id, name=name, brand=brand, sku_code=sku_code,
                spec=spec, price=price, category=category,
                health_function=health_function,
                default_dose=default_dose, default_timing=default_timing,
                note=note)
        finally:
            session.close()
        return RedirectResponse(
            url=f"/workbench/products?t={t}&ok=已更新", status_code=303)

    @router.post("/products/toggle")
    def products_toggle(t: str = Query(""), pid: str = Form(""),
                        status: str = Form("off")):
        _check(t)
        from fastapi.responses import RedirectResponse
        try:
            product_id = int(pid)
        except (TypeError, ValueError):
            return RedirectResponse(
                url=f"/workbench/products?t={t}&err=无效产品", status_code=303)
        session = get_session()
        try:
            ProductRepository(session).set_status(product_id, status)
        finally:
            session.close()
        return RedirectResponse(url=f"/workbench/products?t={t}", status_code=303)

    @router.post("/products/delete")
    def products_delete(t: str = Query(""), pid: str = Form("")):
        _check(t)
        from fastapi.responses import RedirectResponse
        try:
            product_id = int(pid)
        except (TypeError, ValueError):
            return RedirectResponse(
                url=f"/workbench/products?t={t}&err=无效产品", status_code=303)
        session = get_session()
        try:
            ProductRepository(session).delete(product_id)
        finally:
            session.close()
        return RedirectResponse(
            url=f"/workbench/products?t={t}&ok=已删除", status_code=303)

    @router.get("/sessions", response_class=HTMLResponse)
    def sessions_page(request: Request, t: str = Query(""),
                      advisor: str = Query(""), u: str = Query(""),
                      err: str = Query(""), msg: str = Query("")):
        _check(t)
        pick = _picker_or_none(t, request, advisor)
        if pick is not None:
            return pick
        adv = _wb_advisor.get()
        session = get_session()
        try:
            clients_by_uid = {
                c.external_userid: c for c in ClientRepository(session).list_all()}
            convs = [
                cv for cv in MessageLogRepository(session).recent_conversations(
                    limit=40)
                if uid_in_advisor_scope(
                    cv.get("external_userid") or "", clients_by_uid, adv)
            ]
            handoff = {
                h.external_userid: h
                for h in HandoffRepository(session).list_human()
                if uid_in_advisor_scope(h.external_userid, clients_by_uid, adv)
            }
            uids = list({cv["external_userid"] for cv in convs
                         if cv.get("external_userid")})
            if kf is not None and uids:
                from shared.utils.wecom_nickname import sync_nicknames
                sync_nicknames(kf, session, uids, only_missing=True)
            nicknames = {
                uid: (clients_by_uid[uid].nickname or "")
                for uid in uids if uid in clients_by_uid
            }
            active_u = u
            if active_u and not uid_in_advisor_scope(
                    active_u, clients_by_uid, adv):
                raise HTTPException(status_code=403, detail="该客户属于其他营养师")
            if not active_u:
                if handoff:
                    active_u = next(iter(handoff.keys()))
                elif convs:
                    active_u = convs[0]["external_userid"]
            dialog = []
            active_kf = ""
            if active_u:
                dialog = list(reversed(
                    MessageLogRepository(session).list_for_client(
                        active_u, limit=80)))
                client = clients_by_uid.get(active_u)
                if client:
                    active_kf = client.open_kfid or ""
                    if client.nickname:
                        nicknames[active_u] = client.nickname
                if not active_kf:
                    for cv in convs:
                        if cv["external_userid"] == active_u:
                            active_kf = cv.get("open_kfid") or ""
                            break
        finally:
            session.close()
        taken_n = len(handoff)
        return _html(
            _render_sessions(
                t, convs, handoff, taken_n,
                active_u=active_u or "", active_kf=active_kf,
                dialog=dialog, err=err, ok=msg, nicknames=nicknames),
            adv, set_cookie=bool(advisor and adv))

    @router.post("/sessions/take")
    def take_session(request: Request, t: str = Query(""),
                     u: str = Form(""), open_kfid: str = Form("")):
        _check(t)
        _resolve_advisor(request, "")
        if not u:
            return _redir("sessions", t, err="未指定客户")
        session = get_session()
        try:
            client = session.scalar(
                select(ClientProfile).where(ClientProfile.external_userid == u))
            if client is not None:
                _assert_client_scope(client)
            HandoffRepository(session).take(u, open_kfid or "")
        finally:
            session.close()
        return _redir("sessions", t, u=u)

    @router.post("/sessions/release")
    def release_session(request: Request, t: str = Query(""),
                        u: str = Form("")):
        _check(t)
        _resolve_advisor(request, "")
        session = get_session()
        try:
            if u:
                client = session.scalar(
                    select(ClientProfile).where(
                        ClientProfile.external_userid == u))
                if client is not None:
                    _assert_client_scope(client)
                HandoffRepository(session).release(u)
        finally:
            session.close()
        return _redir("sessions", t, u=u) if u else _redir("sessions", t)

    @router.post("/sessions/send")
    def send_session(request: Request, t: str = Query(""),
                     u: str = Form(""), open_kfid: str = Form(""),
                     msg: str = Form("")):
        _check(t)
        _resolve_advisor(request, "")
        if not u:
            return _redir("sessions", t, err="未指定客户")
        if not msg or not msg.strip():
            return _redir("sessions", t, u=u, err="请输入要发送的内容")
        session = get_session()
        try:
            client = session.scalar(
                select(ClientProfile).where(ClientProfile.external_userid == u))
            if client is not None:
                _assert_client_scope(client)
            okfid = open_kfid or ((client.open_kfid if client else "") or "")
            if not HandoffRepository(session).is_human(u):
                HandoffRepository(session).take(u, okfid)
            MessageLogRepository(session).log(
                okfid, u, "out", msg.strip(), gate_action="handoff_send")
        finally:
            session.close()
        tip = ""
        err = ""
        if kf is not None:
            try:
                kf.send_text(u, okfid, msg.strip())
                tip = "已发送"
            except Exception as e:  # noqa: BLE001
                err = f"发送失败：{e}"
                logger.warning("工作台发消息失败 %s: %s", u[:8], e)
        else:
            tip = "已记出发言（当前未接企微客户端，客户侧可能收不到）"
        if err:
            return _redir("sessions", t, u=u, err=err)
        return _redir("sessions", t, u=u, msg=tip)

    @router.get("/manual", response_class=HTMLResponse)
    def manual_page(request: Request, t: str = Query(""),
                    advisor: str = Query(""), u: str = Query(""),
                    mid: str = Query(""), err: str = Query("")):
        _check(t)
        pick = _picker_or_none(t, request, advisor)
        if pick is not None:
            return pick
        adv = _wb_advisor.get()
        session = get_session()
        try:
            client = _require_uid_scope(session, u)
            if client is None:
                raise HTTPException(status_code=404, detail="客户不存在")
            msg = (session.get(MessageLog, int(mid))
                   if mid and mid.isdigit() else None)
        finally:
            session.close()
        if msg is None:
            raise HTTPException(status_code=404, detail="消息不存在")
        return _html(_render_manual(t, u, msg, err=err),
                     adv, set_cookie=bool(advisor and adv))

    @router.post("/manual")
    def manual_submit(request: Request, t: str = Query(""),
                      u: str = Form(""), mid: str = Form(""),
                      metric_type: str = Form(""),
                      value1: str = Form(""), value2: str = Form(""),
                      unit: str = Form(""), context: str = Form(""),
                      measured_at: str = Form("")):
        _check(t)
        _resolve_advisor(request, "")
        session = get_session()
        try:
            client = _require_uid_scope(session, u)
            if client is None:
                raise HTTPException(status_code=404, detail="客户不存在")
            msg = (session.get(MessageLog, int(mid))
                   if mid and mid.isdigit() else None)
            metrics = _build_manual_metrics(metric_type, value1, value2,
                                           unit, context, measured_at)
            if metrics is None:
                err = "数值无效，请检查后重新填写"
                if msg is not None:
                    return HTMLResponse(_render_manual(t, u, msg, err=err))
                raise HTTPException(status_code=400, detail=err)
            raw_text = "[手动补录] " + (msg.content if msg else "(无关联消息)")
            RecordRepository(session).manual_record(
                client.id, raw_text, metrics,
                msgid=(f"manual_{mid}" if (mid and mid.isdigit()) else None))
        finally:
            session.close()
        return _redir("client", t, u=u)

    # ---------- N5 月报草稿审核（HITL） ----------

    @router.get("/reports", response_class=HTMLResponse)
    def reports_page(request: Request, t: str = Query(""),
                     advisor: str = Query(""), err: str = Query("")):
        _check(t)
        pick = _picker_or_none(t, request, advisor)
        if pick is not None:
            return pick
        adv = _wb_advisor.get()
        session = get_session()
        try:
            scoped, _by_id, _ = _load_scoped_clients(session)
            drafts = pending_monthly_drafts(session, adv)
            pending_n = len(drafts)
            client_map = {c.id: c for c in scoped}
        finally:
            session.close()
        return _html(
            _render_reports(t, drafts, client_map, pending_n, err=err),
            adv, set_cookie=bool(advisor and adv))

    @router.post("/reports/generate")
    def reports_generate(request: Request, t: str = Query(""),
                         client_id: str = Form(""), period: str = Form("")):
        _check(t)
        _resolve_advisor(request, "")
        try:
            cid = int(client_id)
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail="客户参数无效")
        if not period or len(period) != 7 or period[4] != "-":
            raise HTTPException(status_code=400, detail="月份格式应为 YYYY-MM")
        session = get_session()
        try:
            if _require_client_id_scope(session, cid) is None:
                raise HTTPException(status_code=404, detail="客户不存在")
            repo = MonthlyReportRepository(session)
            repo.generate(cid, period, reviewer="wb")
            outcome = repo.last_outcome
        finally:
            session.close()
        if outcome == "duplicate":
            return _redir("reports", t, err="同一客户同一周期已有待审草稿，未再生成")
        return _redir("reports", t)

    @router.get("/report", response_class=HTMLResponse)
    def report_page(request: Request, t: str = Query(""),
                    advisor: str = Query(""), rid: str = Query(""),
                    err: str = Query("")):
        _check(t)
        pick = _picker_or_none(t, request, advisor)
        if pick is not None:
            return pick
        adv = _wb_advisor.get()
        try:
            did = int(rid)
        except (TypeError, ValueError):
            raise HTTPException(status_code=404, detail="草稿不存在")
        session = get_session()
        try:
            draft = MonthlyReportRepository(session).get(did)
            if draft is None:
                raise HTTPException(status_code=404, detail="草稿不存在")
            client = _require_client_id_scope(session, draft.client_id)
        finally:
            session.close()
        return _html(_render_report(t, draft, client, err=err),
                     adv, set_cookie=bool(advisor and adv))

    @router.post("/report/approve")
    def report_approve(request: Request, t: str = Query(""),
                       rid: str = Form(""), summary_text: str = Form("")):
        _check(t)
        _resolve_advisor(request, "")
        try:
            did = int(rid)
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail="草稿参数无效")
        session = get_session()
        try:
            draft = MonthlyReportRepository(session).get(did)
            if draft is None:
                raise HTTPException(status_code=404, detail="草稿不存在")
            _require_client_id_scope(session, draft.client_id)
            content = dict(draft.content)
            content["summary_text"] = summary_text
            ok = MonthlyReportRepository(session).approve(
                did, reviewer="wb", edited_content=content)
        finally:
            session.close()
        if not ok:
            raise HTTPException(status_code=404, detail="草稿不存在")
        return _redir("reports", t)

    @router.post("/report/reject")
    def report_reject(request: Request, t: str = Query(""),
                      rid: str = Form(""), reason: str = Form("")):
        _check(t)
        _resolve_advisor(request, "")
        try:
            did = int(rid)
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail="草稿参数无效")
        if not reason.strip():
            session = get_session()
            try:
                draft = MonthlyReportRepository(session).get(did)
                client = (_require_client_id_scope(session, draft.client_id)
                          if draft else None)
            finally:
                session.close()
            return HTMLResponse(_render_report(t, draft, client,
                                               err="驳回需填写原因"))
        session = get_session()
        try:
            draft = MonthlyReportRepository(session).get(did)
            if draft is None:
                raise HTTPException(status_code=404, detail="草稿不存在")
            _require_client_id_scope(session, draft.client_id)
            ok = MonthlyReportRepository(session).reject(
                did, reviewer="wb", reason=reason.strip())
        finally:
            session.close()
        if not ok:
            raise HTTPException(status_code=404, detail="草稿不存在")
        return _redir("reports", t)

    # ---------- 周报短草稿（有打卡才生成，扫一眼再发） ----------

    @router.get("/weekly", response_class=HTMLResponse)
    def weekly_page(request: Request, t: str = Query(""),
                    advisor: str = Query(""), err: str = Query("")):
        _check(t)
        pick = _picker_or_none(t, request, advisor)
        if pick is not None:
            return pick
        adv = _wb_advisor.get()
        session = get_session()
        try:
            scoped, _by_id, _ = _load_scoped_clients(session)
            drafts = pending_weekly_drafts(session, adv)
            pending_n = len(drafts)
            client_map = {c.id: c for c in scoped}
        finally:
            session.close()
        return _html(
            _render_weekly(t, drafts, client_map, pending_n, err=err),
            adv, set_cookie=bool(advisor and adv))

    @router.post("/weekly/generate")
    def weekly_generate(request: Request, t: str = Query(""),
                        client_id: str = Form(""), period: str = Form("")):
        _check(t)
        _resolve_advisor(request, "")
        try:
            cid = int(client_id)
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail="客户参数无效")
        if not period or len(period) != 10:
            raise HTTPException(status_code=400, detail="周期应为周一日期 YYYY-MM-DD")
        session = get_session()
        try:
            if _require_client_id_scope(session, cid) is None:
                raise HTTPException(status_code=404, detail="客户不存在")
            repo = WeeklyReportRepository(session)
            repo.generate(cid, period, reviewer="wb")
            outcome = repo.last_outcome
        finally:
            session.close()
        if outcome == "no_checkin":
            err = "该客户本周无打卡，未生成草稿"
        elif outcome == "duplicate":
            err = "同一客户同一周期已有待审草稿，未再生成"
        else:
            err = ""
        return _redir("weekly", t, err=err) if err else _redir("weekly", t)

    @router.get("/weekly/view", response_class=HTMLResponse)
    def weekly_view(request: Request, t: str = Query(""),
                    advisor: str = Query(""), rid: str = Query(""),
                    err: str = Query("")):
        _check(t)
        pick = _picker_or_none(t, request, advisor)
        if pick is not None:
            return pick
        adv = _wb_advisor.get()
        try:
            did = int(rid)
        except (TypeError, ValueError):
            raise HTTPException(status_code=404, detail="草稿不存在")
        session = get_session()
        try:
            draft = WeeklyReportRepository(session).get(did)
            if draft is None:
                raise HTTPException(status_code=404, detail="草稿不存在")
            client = _require_client_id_scope(session, draft.client_id)
        finally:
            session.close()
        return _html(_render_weekly_view(t, draft, client, err=err),
                     adv, set_cookie=bool(advisor and adv))

    @router.post("/weekly/approve")
    def weekly_approve(request: Request, t: str = Query(""),
                       rid: str = Form(""), summary: str = Form("")):
        _check(t)
        _resolve_advisor(request, "")
        try:
            did = int(rid)
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail="草稿参数无效")
        session = get_session()
        try:
            draft = WeeklyReportRepository(session).get(did)
            if draft is None:
                raise HTTPException(status_code=404, detail="草稿不存在")
            _require_client_id_scope(session, draft.client_id)
            ok = WeeklyReportRepository(session).approve(
                did, reviewer="wb", edited_summary=summary)
        finally:
            session.close()
        if not ok:
            raise HTTPException(status_code=404, detail="草稿不存在")
        return _redir("weekly", t)

    @router.post("/weekly/reject")
    def weekly_reject(request: Request, t: str = Query(""),
                      rid: str = Form(""), reason: str = Form("")):
        _check(t)
        _resolve_advisor(request, "")
        try:
            did = int(rid)
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail="草稿参数无效")
        if not reason.strip():
            session = get_session()
            try:
                draft = WeeklyReportRepository(session).get(did)
                client = (_require_client_id_scope(session, draft.client_id)
                          if draft else None)
            finally:
                session.close()
            return HTMLResponse(
                _render_weekly_view(t, draft, client, err="驳回需填写原因"))
        session = get_session()
        try:
            draft = WeeklyReportRepository(session).get(did)
            if draft is None:
                raise HTTPException(status_code=404, detail="草稿不存在")
            _require_client_id_scope(session, draft.client_id)
            ok = WeeklyReportRepository(session).reject(
                did, reviewer="wb", reason=reason.strip())
        finally:
            session.close()
        if not ok:
            raise HTTPException(status_code=404, detail="草稿不存在")
        return _redir("weekly", t)

    # ---------- 话术 / 沟通策略草稿（备查，不进必须处理待办；默认不发送） ----------

    @router.get("/advice", response_class=HTMLResponse)
    def advice_page(request: Request, t: str = Query(""),
                    advisor: str = Query(""), err: str = Query(""),
                    ok: str = Query("")):
        _check(t)
        pick = _picker_or_none(t, request, advisor)
        if pick is not None:
            return pick
        adv = _wb_advisor.get()
        session = get_session()
        try:
            scoped, _by_id, by_uid = _load_scoped_clients(session)
            drafts = pending_advice_drafts(session, adv)
            client_by_id = {c.id: c for c in scoped}
        finally:
            session.close()
        return _html(
            _render_advice(t, drafts, by_uid, client_by_id, err=err, ok=ok),
            adv, set_cookie=bool(advisor and adv))

    @router.post("/advice/generate")
    def advice_generate(request: Request, t: str = Query(""),
                        client_id: str = Form(""),
                        trigger: str = Form("manual")):
        _check(t)
        _resolve_advisor(request, "")
        try:
            cid = int(client_id)
        except (TypeError, ValueError):
            return _redir("advice", t, err="请选择客户")
        allowed = {"manual", "missed_dose", "abnormal_vital", "new_data",
                   "interval_care", "report_ready"}
        trig = trigger if trigger in allowed else "manual"
        session = get_session()
        try:
            client = _require_client_id_scope(session, cid)
            if client is None:
                return _redir("advice", t, err="客户不存在")
            from ai_platform.shadow.advice_strategy_run import create_followup_draft
            out = create_followup_draft(
                session, client, trigger=trig, force=True)
        finally:
            session.close()
        if out.get("ok"):
            return _redir(
                "advice/view", t, rid=str(out["draft_id"]),
                ok="策略草稿已生成（未发送）")
        return _redir("advice", t, err=out.get("reason") or "未生成")

    @router.get("/advice/view", response_class=HTMLResponse)
    def advice_view(request: Request, t: str = Query(""),
                    advisor: str = Query(""), rid: str = Query(""),
                    ok: str = Query(""), err: str = Query("")):
        _check(t)
        pick = _picker_or_none(t, request, advisor)
        if pick is not None:
            return pick
        adv = _wb_advisor.get()
        try:
            did = int(rid)
        except (TypeError, ValueError):
            raise HTTPException(status_code=404, detail="草稿不存在")
        session = get_session()
        try:
            draft = AdviceDraftRepository(session).get(did)
            if draft is None:
                raise HTTPException(status_code=404, detail="草稿不存在")
            client = _require_client_id_scope(session, draft.client_id)
        finally:
            session.close()
        return _html(
            _render_advice_view(t, draft, client, ok=ok, err=err),
            adv, set_cookie=bool(advisor and adv))

    def _advice_draft_scoped(session, did: int):
        draft = AdviceDraftRepository(session).get(did)
        if draft is None:
            raise HTTPException(status_code=404, detail="草稿不存在")
        _require_client_id_scope(session, draft.client_id)
        return draft

    @router.post("/advice/used")
    def advice_used(request: Request, t: str = Query(""), rid: str = Form("")):
        _check(t)
        _resolve_advisor(request, "")
        try:
            did = int(rid)
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail="参数无效")
        session = get_session()
        try:
            _advice_draft_scoped(session, did)
            AdviceDraftRepository(session).mark_used(did)
        finally:
            session.close()
        return _redir("advice", t)

    @router.post("/advice/discard")
    def advice_discard(request: Request, t: str = Query(""),
                       rid: str = Form("")):
        _check(t)
        _resolve_advisor(request, "")
        try:
            did = int(rid)
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail="参数无效")
        session = get_session()
        try:
            _advice_draft_scoped(session, did)
            AdviceDraftRepository(session).discard(did)
        finally:
            session.close()
        return _redir("advice", t)

    @router.post("/advice/later")
    def advice_later(request: Request, t: str = Query(""), rid: str = Form("")):
        _check(t)
        _resolve_advisor(request, "")
        try:
            did = int(rid)
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail="参数无效")
        session = get_session()
        try:
            _advice_draft_scoped(session, did)
            AdviceDraftRepository(session).mark_later(did)
        finally:
            session.close()
        return _redir("advice", t)

    # ---------- 体检报告 AI 建议复核（顾问确认后才算正式落档） ----------
    @router.get("/report-reviews", response_class=HTMLResponse)
    def report_reviews_page(request: Request, t: str = Query(""),
                            advisor: str = Query(""), err: str = Query("")):
        _check(t)
        pick = _picker_or_none(t, request, advisor)
        if pick is not None:
            return pick
        adv = _wb_advisor.get()
        session = get_session()
        try:
            scoped, by_id, _ = _load_scoped_clients(session)
            pending = filter_by_client_id(
                RecordRepository(session).list_pending_ai_comments(),
                by_id, adv)
            pending_n = len(pending)
            client_map = {c.id: c for c in scoped}
        finally:
            session.close()
        return _html(
            _render_report_reviews(t, pending, client_map, pending_n, err=err),
            adv, set_cookie=bool(advisor and adv))

    @router.post("/report-reviews/confirm")
    def report_review_confirm(request: Request, t: str = Query(""),
                              rid: str = Form(""), comment: str = Form("")):
        _check(t)
        _resolve_advisor(request, "")
        try:
            record_id = int(rid)
        except (TypeError, ValueError):
            return _redir("report-reviews", t, err="无效记录")
        session = get_session()
        try:
            from persistence.models import HealthRecord
            rec = session.get(HealthRecord, record_id)
            if rec is None:
                return _redir("report-reviews", t, err="无效记录")
            _require_client_id_scope(session, rec.client_id)
            ok = RecordRepository(session).confirm_ai_comment(
                record_id, text=comment)
        finally:
            session.close()
        if ok is None:
            return _redir("report-reviews", t, err="确认失败（正文不能为空）")
        return _redir("report-reviews", t)

    @router.post("/report-reviews/reject")
    def report_review_reject(request: Request, t: str = Query(""),
                             rid: str = Form("")):
        _check(t)
        _resolve_advisor(request, "")
        try:
            record_id = int(rid)
        except (TypeError, ValueError):
            return _redir("report-reviews", t, err="无效记录")
        session = get_session()
        try:
            from persistence.models import HealthRecord
            rec = session.get(HealthRecord, record_id)
            if rec is None:
                return _redir("report-reviews", t, err="无效记录")
            _require_client_id_scope(session, rec.client_id)
            RecordRepository(session).reject_ai_comment(record_id)
        finally:
            session.close()
        return _redir("report-reviews", t)

    # ---------- 今日任务（AI 汇总 · 营养师只做决定） ----------
    @router.get("/", response_class=HTMLResponse)
    @router.get("/dashboard", response_class=HTMLResponse)
    def dashboard_page(request: Request, t: str = Query(""),
                       advisor: str = Query(""),
                       msg: str = Query(""), err: str = Query(""),
                       fu_u: str = Query(""), fu_ok: str = Query(""),
                       fu_err: str = Query("")):
        if _session_opens(request):
            pass
        elif _oauth_gate_applies(request):
            return HTMLResponse(_render_oauth_gate(t, request), status_code=403)
        elif not _token_ok(t):
            return HTMLResponse(
                _render_login(t, err="请输入访问令牌" if not t else "令牌无效"),
                status_code=401 if t else 200)
        pick = _picker_or_none(t, request, advisor)
        if pick is not None:
            return pick
        adv = _wb_advisor.get()
        session = get_session()
        try:
            from ai_platform.shadow.daily_tasks import run_daily_advisor_tasks
            run_daily_advisor_tasks(session)
            clients = {c.external_userid: c
                       for c in ClientRepository(session).list_all()}
            from ai_platform.shadow.today_queue import build_today_queue
            scoped = filter_clients(list(clients.values()), adv)
            today_queue = build_today_queue(session, scoped)
            for item in today_queue.iter_items():
                item.name = _display_name(
                    clients.get(item.external_userid), item.external_userid)
            fu_uid = (fu_u or "").strip()
            fu_outcome = None
            if fu_uid and ((fu_ok or "").strip() == "1" or (fu_err or "").strip()):
                from ai_platform.shadow.today_queue import followup_attempt_view
                owner = clients.get(fu_uid)
                # 别人的客户不读出发记录，避免 ?fu_u= 把摘要带出来。
                if owner is not None and client_in_advisor_scope(owner, adv):
                    fu_outcome = followup_attempt_view(
                        session, fu_uid,
                        claim_ok=(fu_ok or "").strip() == "1",
                        claim_err=(fu_err or "").strip())
                elif owner is None:
                    fu_outcome = {
                        "ok": False, "text": "",
                        "reason": (fu_err or "").strip() or "客户不存在",
                    }
            follow_html = _render_today_followup(
                t, today_queue, followup_uid=fu_uid, followup_outcome=fu_outcome)
            from shared.utils.workbench_foundation import account_excluded_from_phase2
            from shared.utils.workbench_phase2 import build_phase2_model
            clients_by_id = {c.id: c for c in clients.values()}
            materials = {"weekly": [], "monthly": []}
            for draft in WeeklyReportRepository(session).list_approved():
                owner = clients_by_id.get(draft.client_id)
                if owner is None or not client_in_advisor_scope(owner, adv):
                    continue
                if account_excluded_from_phase2(owner):
                    continue
                materials["weekly"].append({
                    "id": draft.id,
                    "name": _display_name(owner, getattr(owner, "external_userid", "")),
                    "period": draft.period,
                })
            for draft in MonthlyReportRepository(session).list_approved():
                owner = clients_by_id.get(draft.client_id)
                if owner is None or not client_in_advisor_scope(owner, adv):
                    continue
                if account_excluded_from_phase2(owner):
                    continue
                materials["monthly"].append({
                    "id": draft.id,
                    "name": _display_name(owner, getattr(owner, "external_userid", "")),
                    "period": draft.period,
                })
            model = build_phase2_model(session, adv)
        finally:
            session.close()
        body = render_phase2_dashboard(
            model, css=_CSS, q=_adv_q(t, adv), legacy=follow_html,
            materials=materials, msg=msg, err=err, advisor=adv, refresh=120)
        return _html(body, adv, set_cookie=bool(advisor and adv))

    @router.post("/dashboard/refresh")
    def dashboard_refresh(request: Request, t: str = Query(""),
                          advisor: str = Query("")):
        _check(t)
        _resolve_advisor(request, advisor)
        session = get_session()
        try:
            from ai_platform.shadow.daily_tasks import run_daily_advisor_tasks
            rep = run_daily_advisor_tasks(session)
        finally:
            session.close()
        tip = (f"已刷新：新建 {rep.get('created', 0)}，更新 {rep.get('updated', 0)}，"
               f"待处理 {rep.get('open', 0)}")
        return _redir("dashboard", t, msg=tip)

    @router.post("/dashboard/push-bot")
    def dashboard_push_bot(request: Request, t: str = Query(""),
                           advisor: str = Query("")):
        """立刻按营养师分别推今日任务到企微。"""
        _check(t)
        _resolve_advisor(request, advisor)
        session = get_session()
        try:
            from ai_platform.scheduler.engine import run_advisor_bot_push
            rep = run_advisor_bot_push(session)
        finally:
            session.close()
        if rep.get("ok"):
            n = len(rep.get("per_advisor") or [])
            tip = f"已分别推送给 {n} 位营养师（合计待处理 {rep.get('open', 0)} 条）"
            return _redir("dashboard", t, msg=tip)
        reason = rep.get("reason") or "unknown"
        if reason in ("no_ADVISOR_USERIDS", "no_app_client"):
            tip = "未配置 ADVISOR_USERIDS（企微成员账号），无法推送"
        else:
            tip = f"推送失败：{reason}"
        return _redir("dashboard", t, err=tip)

    def _task_in_scope(session, task) -> bool:
        adv = (_wb_advisor.get() or "").strip()
        if not adv or task is None:
            return True
        c = session.scalar(
            select(ClientProfile).where(
                ClientProfile.external_userid == task.external_userid))
        return client_in_advisor_scope(c, adv) if c else True

    def _send_plan_checkin(session, client, plan, *, draft: str = "",
                           rewrite: str = "") -> dict:
        """确认后才发方案打卡菜单。失败不写流水、不开 24h 窗。"""
        from ai_platform.shadow.today_queue import send_plan_checkin
        return send_plan_checkin(
            session, client, plan, kf, draft=draft, rewrite=rewrite)

    @router.post("/dashboard/task-confirm")
    def dashboard_task_confirm(request: Request, t: str = Query(""),
                               advisor: str = Query(""),
                               rid: str = Form(""), draft: str = Form(""),
                               outcome: str = Form("")):
        _check(t)
        _resolve_advisor(request, advisor)
        try:
            tid = int(rid)
        except (TypeError, ValueError):
            return _redir("dashboard", t, err="无效任务")
        session = get_session()
        try:
            trepo = AdvisorTaskRepository(session)
            task = trepo.get(tid)
            if task is None or task.status not in ("pending", "later"):
                return _redir("dashboard", t, err="任务不存在或已处理")
            if not _task_in_scope(session, task):
                return _redir("dashboard", t, err="该任务属于其他营养师")
            script = (draft or task.draft_text or "").strip()
            tip = "已标记完成"
            plan_menu = task.kind == "plan_adherence" and task.can_nudge
            if task.can_nudge and (script or plan_menu):
                last = MessageLogRepository(session).last_inbound_at(
                    task.external_userid)
                eligible, reason = _outreach_eligible(last)
                if not eligible:
                    prefix = "窗外不可发：" if plan_menu else ""
                    return _redir("dashboard", t, err=f"{prefix}{reason}")
                okfid = task.open_kfid or ""
                if plan_menu:
                    client = session.scalar(
                        select(ClientProfile).where(
                            ClientProfile.external_userid == task.external_userid))
                    if client is None:
                        return _redir("dashboard", t, err="客户不存在")
                    plan = PlanRepository(session).get_active(task.client_id)
                    result = _send_plan_checkin(
                        session, client, plan, draft=script)
                    if not result["ok"]:
                        return _redir("dashboard", t, err=result["reason"])
                    tip = f"已由客服发出：{result['head'][:80]}"
                else:
                    MessageLogRepository(session).log(
                        okfid, task.external_userid, "out", script,
                        gate_action="task_nudge")
                    if kf is not None:
                        try:
                            kf.send_text(task.external_userid, okfid, script)
                        except Exception as e:  # noqa: BLE001
                            logger.warning("任务催办失败 %s: %s",
                                           task.external_userid[:8], e)
                            return _redir("dashboard", t, err=f"客服接口错误：{e}")
                    tip = "已由客服发出"
                if task.ref_type == "alert" and task.ref_id:
                    from shared.utils.workbench_phase2 import close_alert_from_send
                    close_alert_from_send(session, task.ref_id)
            else:
                tip = "已标记完成（今日不再提醒）"
                if task.ref_type == "alert" and task.ref_id:
                    from shared.utils.workbench_phase2 import close_alert_with_outcome
                    err = close_alert_with_outcome(
                        session, task.ref_id, (outcome or "").strip())
                    if err:
                        return _redir("dashboard", t, err=err)
                    tip = f"已记下处置：{(outcome or '').strip()}"
                elif task.ref_type == "advice_draft" and task.ref_id:
                    AdviceDraftRepository(session).mark_used(task.ref_id)
                    tip = "已标记完成（沟通策略草稿记为已用）"
                elif task.kind == "safety_pending":
                    tip = "已标记完成；请稍后到侧边栏确认安全信息写入档案"
                elif task.kind == "draft_review":
                    tip = "已标记完成；报告正文请到周报/月报页继续审核"
            trepo.set_status(tid, "done")
        finally:
            session.close()
        return _redir("dashboard", t, msg=tip)

    @router.post("/dashboard/task-later")
    def dashboard_task_later(request: Request, t: str = Query(""),
                             advisor: str = Query(""), rid: str = Form(""),
                             defer_hours: str = Form(""),
                             defer_reason: str = Form("")):
        _check(t)
        _resolve_advisor(request, advisor)
        try:
            tid = int(rid)
            hours = int(defer_hours)
        except (TypeError, ValueError):
            return _redir("dashboard", t, err="必须选择延期时长")
        from shared.utils.workbench_phase2 import defer_task
        session = get_session()
        try:
            task = AdvisorTaskRepository(session).get(tid)
            if task and not _task_in_scope(session, task):
                return _redir("dashboard", t, err="该任务属于其他营养师")
            err = defer_task(session, task, hours=hours, reason=defer_reason)
        finally:
            session.close()
        if err:
            return _redir("dashboard", t, err=err)
        return _redir("dashboard", t, msg="已延期并留下记录")

    @router.post("/dashboard/task-skip")
    def dashboard_task_skip(request: Request, t: str = Query(""),
                            advisor: str = Query(""), rid: str = Form("")):
        _check(t)
        _resolve_advisor(request, advisor)
        try:
            tid = int(rid)
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail="参数无效")
        session = get_session()
        try:
            task = AdvisorTaskRepository(session).get(tid)
            if task and not _task_in_scope(session, task):
                return _redir("dashboard", t, err="该任务属于其他营养师")
            from shared.utils.workbench_phase2 import skip_task
            err = skip_task(session, task)
        finally:
            session.close()
        if err:
            return _redir("dashboard", t, err=err)
        return _redir("dashboard", t, msg="已略过")

    @router.post("/dashboard/batch-nudge")
    def dashboard_batch_nudge(t: str = Query(""),
                              aid: list[str] = Form(default=[])):
        """例行催办：勾选后一次发送（仅 PLAN_MISS / MISSING_CHECKIN）"""
        _check(t)
        aids = [x for x in (aid or []) if str(x).isdigit()]
        from fastapi.responses import RedirectResponse
        if not aids:
            return RedirectResponse(
                url=f"/workbench/dashboard?t={t}&err={_url_escape('未勾选任何例行催办')}",
                status_code=303)
        sent = skipped = 0
        skip_reasons = []
        session = get_session()
        try:
            alerts = AlertRepository(session)
            msglog = MessageLogRepository(session)
            plans = {p.client_id: p
                     for p in PlanRepository(session).list_active_clients()}
            for aid_s in aids:
                aid_i = int(aid_s)
                alert = session.get(AlertLog, aid_i)
                if alert is None or alert.status != "open":
                    skipped += 1
                    continue
                if not _is_routine_flag(alert.flag):
                    skipped += 1
                    skip_reasons.append(f"#{aid_i}非例行（红线/例外不可批量）")
                    continue
                client = session.scalar(
                    select(ClientProfile).where(
                        ClientProfile.external_userid == alert.external_userid))
                last = msglog.last_inbound_at(alert.external_userid)
                eligible, reason = _outreach_eligible(last)
                if not eligible:
                    skipped += 1
                    skip_reasons.append(
                        f"{_mask_uid(alert.external_userid)}：窗外不可发：{reason}")
                    continue
                if alert.flag == "PLAN_MISS":
                    plan = plans.get(client.id) if client is not None else None
                    result = _send_plan_checkin(session, client, plan, draft="")
                    if not result["ok"]:
                        skipped += 1
                        skip_reasons.append(
                            f"{_mask_uid(alert.external_userid)}：{result['reason']}")
                        continue
                    from shared.utils.workbench_phase2 import close_alert_from_send
                    close_alert_from_send(session, aid_i)
                    sent += 1
                    continue
                script = _DEFAULT_CHECKIN_NUDGE
                okfid = (client.open_kfid if client else "") or alert.open_kfid
                msglog.log(okfid, alert.external_userid, "out", script,
                           gate_action="batch_nudge")
                if kf is not None:
                    try:
                        kf.send_text(alert.external_userid, okfid, script)
                    except Exception as e:  # noqa: BLE001
                        skipped += 1
                        skip_reasons.append(
                            f"{_mask_uid(alert.external_userid)}：发送失败 {e}")
                        logger.warning("批量催办失败 %s: %s",
                                       alert.external_userid[:8], e)
                        continue
                from shared.utils.workbench_phase2 import close_alert_from_send
                close_alert_from_send(session, aid_i)
                sent += 1
        finally:
            session.close()
        tip = f"已发送 {sent} 条"
        if skipped:
            tip += f"，跳过 {skipped}"
            if skip_reasons:
                tip += "（" + "；".join(skip_reasons[:3]) + ("…" if len(skip_reasons) > 3 else "") + "）"
        q = "msg" if sent else "err"
        return RedirectResponse(
            url=f"/workbench/dashboard?t={t}&{q}={_url_escape(tip)}",
            status_code=303)

    @router.post("/dashboard/plan-confirm")
    def dashboard_plan_confirm(request: Request, t: str = Query(""),
                               advisor: str = Query(""),
                               u: str = Form(""), draft: str = Form("")):
        """今日队列单条方案打卡：顾问确认后才发菜单。"""
        _check(t)
        _resolve_advisor(request, advisor)
        session = get_session()
        try:
            client = _require_uid_scope(session, (u or "").strip())
            if client is None:
                return _redir("dashboard", t, err="客户不存在")
            plan = PlanRepository(session).get_active(client.id)
            result = _send_plan_checkin(session, client, plan, draft=draft)
        finally:
            session.close()
        if not result["ok"]:
            return _redir("dashboard", t, err=result["reason"])
        return _redir(
            "dashboard", t, msg=f"已由客服发出：{result['head'][:80]}")

    @router.post("/dashboard/batch-plan-confirm")
    def dashboard_batch_plan_confirm(request: Request, t: str = Query(""),
                                     advisor: str = Query(""),
                                     u: list[str] = Form(default=[]),
                                     rewrite: str = Form("")):
        """同质方案打卡一次确认。某人窗外或发送失败不拖死其他人。"""
        _check(t)
        _resolve_advisor(request, advisor)
        uids = []
        for raw in u or []:
            text = str(raw or "").strip()
            if text and text not in uids:
                uids.append(text)
        if not uids:
            return _redir("dashboard", t, err="未勾选任何方案打卡")
        adv = (_wb_advisor.get() or "").strip()
        sent_names: list[str] = []
        fails: list[str] = []
        session = get_session()
        try:
            for uid in uids:
                try:
                    client = session.scalar(
                        select(ClientProfile).where(
                            ClientProfile.external_userid == uid))
                    label = _display_name(client, uid)
                    if client is None:
                        fails.append(f"{label}：客户不存在")
                        continue
                    if adv and not client_in_advisor_scope(client, adv):
                        fails.append(f"{label}：不在当前营养师名下")
                        continue
                    plan = PlanRepository(session).get_active(client.id)
                    result = _send_plan_checkin(
                        session, client, plan, rewrite=rewrite)
                    if result["ok"]:
                        sent_names.append(label)
                    else:
                        fails.append(f"{label}：{result['reason']}")
                except Exception as e:  # noqa: BLE001
                    session.rollback()
                    logger.warning("批量方案打卡失败 %s: %s", uid[:8], e)
                    fails.append(f"{_mask_uid(uid)}：客服接口错误：{e}")
        finally:
            session.close()
        if sent_names:
            tip = f"已由客服发出 {len(sent_names)} 条"
            if fails:
                tip += "；失败 " + str(len(fails)) + "：" + "；".join(fails[:8])
            return _redir("dashboard", t, msg=tip)
        detail = "；".join(fails[:8]) if fails else "没有可发的方案打卡"
        return _redir("dashboard", t, err=f"未发出。失败 {len(fails)}：{detail}")

    @router.post("/dashboard/followup-note")
    def dashboard_followup_note(request: Request, t: str = Query(""),
                                advisor: str = Query(""),
                                u: str = Form(""), draft: str = Form("")):
        """未吃跟进备注。只落工作台痕迹，不调用客服。?advisor= 不能换身份。"""
        _check(t)
        _resolve_advisor(request, "")
        text = (draft or "").strip()
        uid = (u or "").strip()
        if not text:
            return _followup_redir(t, err="跟进内容为空")
        from ai_platform.shadow.today_queue import PLAN_NOTE_KIND, record_followup
        session = get_session()
        try:
            client = _require_uid_scope(session, uid)
            if client is None:
                return _followup_redir(t, err="客户不存在")
            record_followup(session, client, kind=PLAN_NOTE_KIND, text=text)
        finally:
            session.close()
        return _followup_redir(t, msg="已记下跟进，未发给客户")

    @router.post("/dashboard/followup-send")
    def dashboard_followup_send(request: Request, t: str = Query(""),
                                advisor: str = Query(""),
                                u: str = Form(""), draft: str = Form("")):
        """未吃回访。只有发送窗里的确认会进到这里。

        预览和打开窗口不会调用客服。不打开方案打卡窗，也不改依从。
        地址上的 ?advisor= 不能换成别人的身份。
        """
        _check(t)
        _resolve_advisor(request, "")
        uid = (u or "").strip()
        text = (draft or "").strip()
        if not text:
            return _followup_redir(t, uid=uid, err="回访文案为空")
        from ai_platform.shadow.today_queue import send_missed_followup
        session = get_session()
        try:
            client = _require_uid_scope(session, uid)
            if client is None:
                return _followup_redir(t, uid=uid, err="客户不存在")
            result = send_missed_followup(session, client, kf, draft=text)
        finally:
            session.close()
        if result["ok"]:
            return _followup_redir(
                t, uid=uid, ok=True, msg="已由客服发出回访")
        return _followup_redir(
            t, uid=uid, err=result.get("reason") or "未发出")

    @router.post("/dashboard/batch-weekly")
    def dashboard_batch_weekly(t: str = Query(""),
                               rid: list[str] = Form(default=[])):
        """已确认周报：勾选后一次发给客户"""
        _check(t)
        rids = [x for x in (rid or []) if str(x).isdigit()]
        from fastapi.responses import RedirectResponse
        if not rids:
            return RedirectResponse(
                url=f"/workbench/dashboard?t={t}&err={_url_escape('未勾选任何周报')}",
                status_code=303)
        sent = skipped = 0
        skip_reasons = []
        session = get_session()
        try:
            wrepo = WeeklyReportRepository(session)
            msglog = MessageLogRepository(session)
            for rid_s in rids:
                rid_i = int(rid_s)
                draft = wrepo.get(rid_i)
                if draft is None or draft.status != "approved":
                    skipped += 1
                    continue
                client = session.get(ClientProfile, draft.client_id)
                if client is None:
                    skipped += 1
                    continue
                last = msglog.last_inbound_at(client.external_userid)
                eligible, reason = _outreach_eligible(last)
                if not eligible:
                    skipped += 1
                    skip_reasons.append(f"{_mask_uid(client.external_userid)}：{reason}")
                    continue
                text = (draft.summary or "").strip()
                if not text:
                    skipped += 1
                    continue
                msglog.log(client.open_kfid, client.external_userid, "out", text,
                           gate_action="weekly_send")
                if kf is not None:
                    try:
                        kf.send_text(client.external_userid, client.open_kfid, text)
                    except Exception as e:  # noqa: BLE001
                        skipped += 1
                        skip_reasons.append(
                            f"{_mask_uid(client.external_userid)}：发送失败 {e}")
                        continue
                wrepo.mark_sent(rid_i)
                sent += 1
        finally:
            session.close()
        tip = f"周报已发送 {sent} 份"
        if skipped:
            tip += f"，跳过 {skipped}"
            if skip_reasons:
                tip += "（" + "；".join(skip_reasons[:3]) + ("…" if len(skip_reasons) > 3 else "") + "）"
        q = "msg" if sent else "err"
        return RedirectResponse(
            url=f"/workbench/dashboard?t={t}&{q}={_url_escape(tip)}",
            status_code=303)

    @router.post("/dashboard/batch-monthly")
    def dashboard_batch_monthly(t: str = Query(""),
                                rid: list[str] = Form(default=[])):
        """已确认月报：勾选后一次发给客户（S12）"""
        _check(t)
        rids = [x for x in (rid or []) if str(x).isdigit()]
        from fastapi.responses import RedirectResponse
        if not rids:
            return RedirectResponse(
                url=f"/workbench/dashboard?t={t}&err={_url_escape('未勾选任何月报')}",
                status_code=303)
        sent = skipped = 0
        skip_reasons = []
        session = get_session()
        try:
            mrepo = MonthlyReportRepository(session)
            msglog = MessageLogRepository(session)
            for rid_s in rids:
                rid_i = int(rid_s)
                draft = mrepo.get(rid_i)
                if draft is None or draft.status != "approved":
                    skipped += 1
                    continue
                client = session.get(ClientProfile, draft.client_id)
                if client is None:
                    skipped += 1
                    continue
                last = msglog.last_inbound_at(client.external_userid)
                eligible, reason = _outreach_eligible(last)
                if not eligible:
                    skipped += 1
                    skip_reasons.append(f"{_mask_uid(client.external_userid)}：{reason}")
                    continue
                text = ((draft.content or {}).get("summary_text") or "").strip()
                if not text:
                    skipped += 1
                    continue
                msglog.log(client.open_kfid, client.external_userid, "out", text,
                           gate_action="monthly_send")
                if kf is not None:
                    try:
                        kf.send_text(client.external_userid, client.open_kfid, text)
                    except Exception as e:  # noqa: BLE001
                        skipped += 1
                        skip_reasons.append(
                            f"{_mask_uid(client.external_userid)}：发送失败 {e}")
                        continue
                mrepo.mark_sent(rid_i)
                sent += 1
        finally:
            session.close()
        tip = f"月报已发送 {sent} 份"
        if skipped:
            tip += f"，跳过 {skipped}"
            if skip_reasons:
                tip += "（" + "；".join(skip_reasons[:3]) + ("…" if len(skip_reasons) > 3 else "") + "）"
        q = "msg" if sent else "err"
        return RedirectResponse(
            url=f"/workbench/dashboard?t={t}&{q}={_url_escape(tip)}",
            status_code=303)

    # ---------- N6 知识库管理 ----------
    @router.get("/kb", response_class=HTMLResponse)
    def kb_page(t: str = Query(""), err: str = Query("")):
        _check(t)
        session = get_session()
        try:
            items = KnowledgeRepository(session).list_all()
        finally:
            session.close()
        return _render_kb(t, items, err=err)

    @router.post("/kb/add")
    def kb_add(t: str = Query(""), title: str = Form(""),
               content: str = Form(""), category: str = Form("general"),
               tags: str = Form("")):
        _check(t)
        if not title.strip() or not content.strip():
            session = get_session()
            try:
                items = KnowledgeRepository(session).list_all()
            finally:
                session.close()
            return HTMLResponse(_render_kb(t, items, err="标题与内容均必填"))
        session = get_session()
        try:
            KnowledgeRepository(session).add(
                title.strip(), content.strip(), category=category or "general",
                tags=tags.strip())
        finally:
            session.close()
        from fastapi.responses import RedirectResponse
        return RedirectResponse(url=f"/workbench/kb?t={t}", status_code=303)

    @router.post("/kb/edit")
    def kb_edit(t: str = Query(""), kid: str = Form(""),
                title: str = Form(""), content: str = Form(""),
                category: str = Form("general"), tags: str = Form("")):
        _check(t)
        try:
            kid_i = int(kid)
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail="条目参数无效")
        if not title.strip() or not content.strip():
            raise HTTPException(status_code=400, detail="标题与内容均必填")
        session = get_session()
        try:
            ok = KnowledgeRepository(session).edit(
                kid_i, title.strip(), content.strip(),
                category=category or "general", tags=tags.strip())
        finally:
            session.close()
        if not ok:
            raise HTTPException(status_code=404, detail="条目不存在")
        from fastapi.responses import RedirectResponse
        return RedirectResponse(url=f"/workbench/kb?t={t}", status_code=303)

    @router.post("/kb/delete")
    def kb_delete(t: str = Query(""), kid: str = Form("")):
        _check(t)
        try:
            kid_i = int(kid)
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail="条目参数无效")
        session = get_session()
        try:
            ok = KnowledgeRepository(session).delete(kid_i)
        finally:
            session.close()
        if not ok:
            raise HTTPException(status_code=404, detail="条目不存在")
        from fastapi.responses import RedirectResponse
        return RedirectResponse(url=f"/workbench/kb?t={t}", status_code=303)

    # ---------- N8 主动随访（48h 窗口） ----------
    @router.get("/outreach", response_class=HTMLResponse)
    def outreach_page(request: Request, t: str = Query(""),
                      advisor: str = Query(""), err: str = Query("")):
        _check(t)
        pick = _picker_or_none(t, request, advisor)
        if pick is not None:
            return pick
        adv = _wb_advisor.get()
        session = get_session()
        try:
            clients = filter_clients(
                ClientRepository(session).list_all(), adv)
            rows = []
            for c in clients:
                last = MessageLogRepository(session).last_inbound_at(
                    c.external_userid)
                rows.append((c, last))
        finally:
            session.close()
        return _html(
            _render_outreach(t, rows, err=err),
            adv, set_cookie=bool(advisor and adv))

    @router.post("/outreach/send")
    def outreach_send(request: Request, t: str = Query(""),
                      u: str = Form(""), open_kfid: str = Form(""),
                      msg: str = Form("")):
        _check(t)
        _resolve_advisor(request, "")
        if not msg or not msg.strip():
            return _redir("outreach", t)
        session = get_session()
        try:
            client = _require_uid_scope(session, u)
            if client is None:
                return _redir("outreach", t, err="客户不存在")
            last = MessageLogRepository(session).last_inbound_at(u)
            eligible, reason = _outreach_eligible(last)
            if not eligible:
                return _redir("outreach", t, err=reason)
            okfid = open_kfid or (client.open_kfid or "")
            MessageLogRepository(session).log(
                okfid, u, "out", msg, gate_action="outreach_send")
        finally:
            session.close()
        err = ""
        if kf is not None:
            try:
                kf.send_text(u, okfid, msg.strip())
            except Exception as e:  # noqa: BLE001
                err = f"发送失败：{e}"
                logger.warning("主动随访发送失败 %s: %s", u[:8], e)
        else:
            err = "未配置企微客户端（开发测试环境）"
        return _redir("outreach", t, err=err) if err else _redir("outreach", t)

    # ---------- N9 回复质量标记（回流黄金集） ----------
    @router.get("/quality", response_class=HTMLResponse)
    def quality_page(request: Request, t: str = Query(""),
                     advisor: str = Query(""), err: str = Query("")):
        _check(t)
        pick = _picker_or_none(t, request, advisor)
        if pick is not None:
            return pick
        adv = _wb_advisor.get()
        session = get_session()
        try:
            _, _, by_uid = _load_scoped_clients(session)
            pending = filter_by_external_userid(
                QualityReviewRepository(session).list_all("draft"),
                by_uid, adv)
            resolved = filter_by_external_userid(
                QualityReviewRepository(session).list_all("resolved"),
                by_uid, adv)
            ai_replies = filter_by_external_userid(
                list(session.scalars(
                    select(MessageLog).where(MessageLog.direction == "out")
                    .order_by(MessageLog.created_at.desc()).limit(120))),
                by_uid, adv)[:60]
        finally:
            session.close()
        return _html(
            _render_quality(t, pending, resolved, ai_replies, err=err),
            adv, set_cookie=bool(advisor and adv))

    @router.post("/quality/flag")
    def quality_flag(request: Request, t: str = Query(""),
                     mid: str = Form(""), reason: str = Form("")):
        _check(t)
        _resolve_advisor(request, "")
        try:
            mid_i = int(mid)
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail="消息参数无效")
        session = get_session()
        try:
            msg = session.get(MessageLog, mid_i)
            if msg is not None:
                _require_uid_scope(session, msg.external_userid or "")
            qr = QualityReviewRepository(session).flag(
                mid_i, (reason or "未填写原因").strip())
        finally:
            session.close()
        if qr is None:
            return _redir(
                "quality", t,
                err="该消息不可标记（不存在或非 AI 回复）")
        return _redir("quality", t)

    @router.post("/quality/resolve")
    def quality_resolve(request: Request, t: str = Query(""),
                        qid: str = Form("")):
        _check(t)
        _resolve_advisor(request, "")
        try:
            qid_i = int(qid)
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail="标记参数无效")
        session = get_session()
        try:
            from persistence.models import QualityReview
            qr = session.get(QualityReview, qid_i)
            if qr is not None:
                _require_uid_scope(session, qr.external_userid or "")
            QualityReviewRepository(session).resolve(qid_i)
        finally:
            session.close()
        return _redir("quality", t)

    # ---------- 数据地基接口（阶段一，不改页面） ----------

    @router.get("/api/foundation/counts")
    def foundation_counts(request: Request, t: str = Query(""),
                          advisor: str = Query(""),
                          exclude_marked: int = Query(0)):
        _check(t)
        _resolve_advisor(request, advisor)
        adv = _wb_advisor.get()
        session = get_session()
        try:
            if int(exclude_marked or 0) == 1:
                payload = phase2_counts(session, adv)
            else:
                payload = workbench_counts(session, adv)
                payload.pop("window_open_userids", None)
        finally:
            session.close()
        return JSONResponse(payload)

    @router.get("/api/foundation/labels")
    def foundation_labels(t: str = Query("")):
        _check(t)
        return JSONResponse(label_catalog())

    @router.get("/api/foundation/client")
    def foundation_client(request: Request, t: str = Query(""),
                          advisor: str = Query(""), u: str = Query("")):
        _check(t)
        _resolve_advisor(request, advisor)
        session = get_session()
        try:
            client = _require_uid_scope(session, (u or "").strip())
            if client is None:
                raise HTTPException(status_code=404, detail="客户不存在")
            payload = client_facts(session, client)
        finally:
            session.close()
        return JSONResponse(payload)

    @router.get("/api/foundation/alerts")
    def foundation_alerts(request: Request, t: str = Query(""),
                          advisor: str = Query("")):
        _check(t)
        _resolve_advisor(request, advisor)
        from shared.utils.workbench_foundation import alert_payload
        adv = _wb_advisor.get()
        session = get_session()
        try:
            rows = scoped_alerts(session, adv)
            payload = {
                "pending": len([
                    row for row in rows
                    if canonical_alert_status(row.status) == "open"
                ]),
                "items": [alert_payload(row) for row in rows],
            }
        finally:
            session.close()
        return JSONResponse(payload)

    @router.get("/api/foundation/drafts")
    def foundation_drafts(request: Request, t: str = Query(""),
                          advisor: str = Query("")):
        _check(t)
        _resolve_advisor(request, advisor)
        adv = _wb_advisor.get()
        session = get_session()
        try:
            weekly = [
                draft_overdue_payload(row, kind="weekly")
                for row in pending_weekly_drafts(session, adv)
            ]
            monthly = [
                draft_overdue_payload(row, kind="monthly")
                for row in pending_monthly_drafts(session, adv)
            ]
            advice = [
                draft_overdue_payload(row, kind="advice")
                for row in pending_advice_drafts(session, adv)
            ]
        finally:
            session.close()
        return JSONResponse({
            "weekly_pending": len(weekly),
            "monthly_pending": len(monthly),
            "advice_pending": len(advice),
            "weekly": weekly,
            "monthly": monthly,
            "advice": advice,
        })

    return router


# ---------- 渲染：告警队列 ----------

def _render_alerts(t: str, status: str, counts: dict, alerts,
                   nicknames: dict | None = None,
                   total: int | None = None) -> str:
    esc = html.escape
    nicknames = nicknames or {}
    if total is None:
        total = sum(counts.values())
    open_n = counts.get("open", 0)
    tabs = "".join(
        f'<a class="tab{" on" if status == s else ""}" href="?t={esc(t)}&status={s}">'
        f'{label}({counts.get(s, 0) if s != "all" else total})</a>'
        for s, label in [("open", "待处理"), ("acked", "已处理"),
                         ("closed", "已关闭"), ("all", "全部")])
    rows = []
    for a in alerts:
        flag = alert_flag_label(a.flag)
        critical = a.flag.startswith("CRITICAL") or a.flag == "REDLINE_EMERGENCY"
        nick = (nicknames.get(a.external_userid) or "").strip()
        uid = esc(nick if nick else _mask_uid(a.external_userid))
        actions = ""
        if a.status == "open":
            actions = (
                f'<form method="post" class="inline" action="/workbench/alerts/'
                f'{a.id}/status?t={t}&status=acked&back={status}">'
                f'<button class="btn primary">标已处理</button></form> '
                f'<form method="post" class="inline" action="/workbench/alerts/'
                f'{a.id}/status?t={t}&status=closed&back={status}">'
                f'<button class="btn">关闭</button></form>')
        rows.append(
            f'<tr class="{"crit" if critical and a.status == "open" else ""}">'
            f"<td>{a.id}</td><td>{_fmt_bj(a.created_at)}</td>"
            f'<td><span class="flag">{esc(flag)}</span>'
            f'{f" <b>×{a.times}</b>" if (a.times or 1) > 1 else ""}</td>'
            f"<td>{uid}</td>"
            f"<td>{esc(a.detail[:120])}</td>"
            f"<td>{esc(a.raw_text[:80])}</td>"
            f"<td>{esc(alert_status_label(a.status))}</td>"
            f"<td>{actions}</td></tr>")
    body = "".join(rows) or '<tr><td colspan="8" class="empty">暂无告警</td></tr>'
    content = f"""
    <div class="tabs">{tabs}</div>
    <div class="card flush">
      <table><thead><tr><th>#</th><th>时间</th><th>类型</th><th>客户</th>
      <th>触发原因</th><th>原始消息</th><th>状态</th><th>操作</th></tr></thead>
      <tbody>{body}</tbody></table>
    </div>
    <div class="meta">每 60 秒自动刷新 · 共 {total} 条告警</div>
    """
    return _layout(t, "告警队列", f"待处理 {open_n} 条", "alerts",
                   content, alert_badge=open_n, refresh=60)


# ---------- 渲染：客户列表 + 360 档案 ----------

_LABEL = dict(_METRIC_CN)
_LABEL.update({"blood_pressure_sys": "收缩压", "blood_pressure_dia": "舒张压"})


def _fmt_num(v) -> str:
    if v is None:
        return ""
    if isinstance(v, float):
        r = round(v, 2)
        if r.is_integer():
            return str(int(r))
        return f"{r:.2f}".rstrip("0").rstrip(".")
    return str(v)


def _mask_uid(u: str) -> str:
    return f"{u[:6]}…{u[-4:]}" if len(u) > 12 else u


def _display_name(c: ClientProfile | None = None, uid: str = "") -> str:
    """工作台展示名：优先微信昵称，否则脱敏 external_userid。"""
    if c is not None and (c.nickname or "").strip():
        return (c.nickname or "").strip()
    u = (c.external_userid if c is not None else "") or uid
    return _mask_uid(u) if u else "（未知客户）"


def _comp_color(c: float) -> str:
    return "good" if c >= 0.8 else ("warn" if c >= 0.5 else "bad")


def _bj_parts(dt) -> tuple[str, int]:
    """返回 (YYYY-MM-DD 北京, 小时)。"""
    if dt is None:
        return "", 12
    if getattr(dt, "tzinfo", None) is None:
        dt = dt.replace(tzinfo=timezone.utc)
    local = dt.astimezone(_BJ)
    return local.strftime("%Y-%m-%d"), local.hour


def _record_slot(r) -> str:
    """早/中/晚/其他：优先三餐 meal 字段，否则按北京时间。"""
    for d in (getattr(r, "diet", None) or []):
        if not isinstance(d, dict):
            continue
        meal = (d.get("meal") or "").strip().lower()
        if meal in ("breakfast", "早", "早饭", "早餐", "晨"):
            return "morning"
        if meal in ("lunch", "中", "午", "午饭", "午餐"):
            return "noon"
        if meal in ("dinner", "晚", "晚饭", "晚餐", "夜"):
            return "evening"
        if meal in ("snack", "加餐"):
            return "other"
    _, hour = _bj_parts(getattr(r, "created_at", None))
    if 5 <= hour < 11:
        return "morning"
    if 11 <= hour < 14:
        return "noon"
    if 14 <= hour < 22:
        return "evening"
    return "other"


_SLOT_LABEL = {
    "morning": "早", "noon": "中", "evening": "晚", "other": "其他",
}
_ADH_LABEL = {
    "yes": "已吃", "no": "未吃", "unknown": "不明", "missed": "未打卡",
}
_LOG_TYPE_LABEL = {
    "meal": "三餐", "exercise": "运动", "vital": "指标",
    "symptom": "症状/心情", "other": "其他",
}
_LOG_SPAN_LABEL = {
    "today": "今天", "week": "本周",
}


def _plan_supervising_day(plan, day) -> bool:
    """有 active 方案且该北京日在监督窗口内。"""
    if plan is None:
        return False
    return PlanRepository.supervising_on(plan, day)


def _missed_checkin_days(plan, day_status: dict[str, str],
                         today, *, lookback: int = 7) -> list[str]:
    """近 N 日：方案监督中但无「吃了/没吃」记录 → 未打卡日期列表（新→旧）。"""
    out: list[str] = []
    if plan is None:
        return out
    for i in range(lookback):
        d = today - timedelta(days=i)
        if not _plan_supervising_day(plan, d):
            continue
        key = d.isoformat()
        if key not in day_status:
            out.append(key)
    return out


def _record_log_types(r) -> list[str]:
    types: list[str] = []
    if getattr(r, "diet", None):
        types.append("meal")
    if getattr(r, "exercise", None):
        types.append("exercise")
    if getattr(r, "metrics", None):
        types.append("vital")
    if getattr(r, "symptoms", None):
        types.append("symptom")
    raw = (getattr(r, "raw_text", None) or "")
    if any(k in raw for k in ("心情", "情绪", "焦虑", "开心", "郁闷", "压力")):
        if "symptom" not in types:
            types.append("symptom")
    return types or (["other"] if raw and not getattr(r, "adherence", None) else [])


def _in_plan_window(r, plan) -> bool:
    if plan is None:
        return False
    day, _ = _bj_parts(getattr(r, "created_at", None))
    if not day:
        return False
    try:
        d = datetime.strptime(day, "%Y-%m-%d").date()
    except ValueError:
        return False
    if plan.starts_on and d < plan.starts_on:
        return False
    if plan.ends_on and d > plan.ends_on:
        return False
    return True


def _fmt_metrics(metrics) -> list[str]:
    """打卡指标展示：血压 sys/dia 合并为高/低压一行"""
    out: list[str] = []
    bp = {}
    for m in (metrics or []):
        ty, v, u = m.get("type"), m.get("value"), m.get("unit", "")
        if ty == "blood_pressure_sys":
            bp["sys"] = (v, u)
            continue
        if ty == "blood_pressure_dia":
            bp["dia"] = (v, u)
            continue
        out.append(f"{_LABEL.get(ty, ty)} {_fmt_num(v)}{u}")
    if bp:
        s, d = bp.get("sys"), bp.get("dia")
        if s and d:
            out.append(f"血压 {_fmt_num(s[0])}/{_fmt_num(d[0])}{s[1]}")
        elif s:
            out.append(f"收缩 {_fmt_num(s[0])}{s[1]}")
        elif d:
            out.append(f"舒张 {_fmt_num(d[0])}{d[1]}")
    return out


def _nl2p(text: str) -> str:
    """把换行文本拆成 HTML 段落，并转义"""
    esc = html.escape
    return "".join(f"<p>{esc(p.strip())}</p>"
                   for p in text.strip().split("\n") if p.strip())


def _build_trend_series(records: list) -> dict[str, list[tuple[datetime, float]]]:
    """把打卡记录聚合成按指标的时间序列（升序），血压拆成 sys/dia 两个系列。"""
    from datetime import datetime
    series: dict[str, list[tuple[datetime, float]]] = {}
    for rec in reversed(records):  # records 是倒序，从老到新遍历
        bp_queue: list[float] = []  # 旧格式 blood_pressure 单值，按出现顺序配对 sys/dia
        for m in (rec.metrics or []):
            ty = m.get("type")
            v = m.get("value")
            if ty in ("blood_pressure_sys", "blood_pressure_dia"):
                # 新格式：血压按 sys/dia 拆两个系列
                series.setdefault(ty, []).append((rec.created_at, float(v)))
            elif ty == "blood_pressure":
                # 旧格式兼容：一条打卡里 sys/dia 各存一条同 type，按序配对
                bp_queue.append(float(v))
            elif ty == "other":
                # 无语义兜底类型，含脏数据，不进趋势图
                continue
            elif v is not None:
                series.setdefault(ty, []).append((rec.created_at, float(v)))
        for i, val in enumerate(bp_queue):
            key = "blood_pressure_sys" if i % 2 == 0 else "blood_pressure_dia"
            series.setdefault(key, []).append((rec.created_at, val))
    for k in series:
        series[k].sort(key=lambda x: x[0])
    return series


def _render_trend_svg(points: list, label: str, extra: list | None = None) -> str:
    """纯 SVG 折线卡片。extra=[(label, points, color)] 同图多线。"""
    import math
    if not points:
        return ""
    all_series = [(label, points, "#164a70")] + (extra or [])
    all_vals = [v for _, pts, _ in all_series for _, v in pts
                if v is not None and math.isfinite(v)]
    if not all_vals:
        return ""
    min_v, max_v = min(all_vals), max(all_vals)
    pad = (max_v - min_v) * 0.12 or max(abs(max_v) * 0.1, 1)
    min_y, max_y = min_v - pad, max_v + pad
    if min_y == max_y:
        min_y, max_y = min_y - 1, max_y + 1

    w, h = 260, 110
    ml, mr, mt, mb = 34, 12, 14, 20
    gw, gh = w - ml - mr, h - mt - mb
    t0, t1 = points[0][0], points[-1][0]
    dt = max((t1 - t0).total_seconds(), 1)

    def sx(ts):
        return ml + ((ts - t0).total_seconds() / dt) * gw

    def sy(v):
        return mt + gh - ((v - min_y) / (max_y - min_y)) * gh

    grid = "".join(
        f'<line x1="{ml}" y1="{mt+gh*i/4}" x2="{w-mr}" y2="{mt+gh*i/4}" '
        f'stroke="#e3e8ee" stroke-width="1"/>' for i in range(5))
    axis = (f'<line x1="{ml}" y1="{mt}" x2="{ml}" y2="{h-mb}" stroke="#889"/>'
            f'<line x1="{ml}" y1="{h-mb}" x2="{w-mr}" y2="{h-mb}" stroke="#889"/>')
    y_labs = "".join(
        f'<text x="{ml-4}" y="{mt+gh*i/4+3}" font-size="9" fill="#8a94a6" '
        f'text-anchor="end">{_fmt_num(min_y+(max_y-min_y)*(4-i)/4)}</text>'
        for i in range(5))
    x_labs = (f'<text x="{ml}" y="{h-mb+12}" font-size="9" fill="#8a94a6">{t0:%m-%d}</text>'
              f'<text x="{w-mr}" y="{h-mb+12}" font-size="9" fill="#8a94a6" '
              f'text-anchor="end">{t1:%m-%d}</text>')

    lines = ""
    for idx, (lab, pts, color) in enumerate(all_series):
        if len(pts) == 1:
            x, y = sx(pts[0][0]), sy(pts[0][1])
            lines += f'<circle cx="{x}" cy="{y}" r="3" fill="{color}"/>'
        else:
            pts_svg = " ".join(f"{sx(ts)},{sy(v)}" for ts, v in pts)
            lines += (f'<polyline points="{pts_svg}" fill="none" stroke="{color}" '
                      f'stroke-width="2" stroke-linecap="round" stroke-linejoin="round"/>')
    leg = "".join(f'<span style="color:{c};font-size:12px;margin-right:10px">● {l}</span>'
                  for l, _, c in all_series)
    avg = sum(all_vals) / len(all_vals)
    latest = points[-1][1]
    stats = (f"均值 {_fmt_num(avg)} · 最高 {_fmt_num(max_v)} · "
             f"最低 {_fmt_num(min_v)} · 最近 {_fmt_num(latest)}")
    return (f'<div class="trend"><div style="display:flex;align-items:center;'
            f'gap:8px;margin-bottom:4px"><span class="label">{html.escape(label)}</span>'
            f'<span>{leg}</span></div>'
            f'<svg viewBox="0 0 {w} {h}" preserveAspectRatio="none">{grid}{axis}{lines}'
            f'{y_labs}{x_labs}</svg><div class="stat">{stats}</div></div>')


def _render_trend_charts(series: dict[str, list]) -> str:
    """按指标生成一组趋势卡片。血压 sys/dia 合并。"""
    charts = []
    sys_pts = series.pop("blood_pressure_sys", [])
    dia_pts = series.pop("blood_pressure_dia", [])
    if sys_pts or dia_pts:
        # 以时间对齐较新的点为参考，取 sys/dia 中最近的时间作为卡片统计口径
        base = sys_pts if sys_pts else dia_pts
        extra = [("舒张压", dia_pts, "#164a70")] if dia_pts else []
        charts.append(_render_trend_svg(
            sys_pts, "血压（收缩压）", extra=extra))
    for ty, pts in series.items():
        label = _LABEL.get(ty, ty)
        charts.append(_render_trend_svg(pts, label))
    return f'<div class="trend-grid">{"".join(charts)}</div>' if charts else \
        '<p class="empty">暂无足够数据绘制趋势</p>'


def _render_products(t, items, drafts=None, err: str = "", ok: str = "") -> str:
    esc = html.escape
    drafts = drafts or []
    err_html = f'<div class="errbox">{esc(err)}</div>' if err else ""
    ok_html = (f'<div class="okbox" style="background:#e8f5e9;border:1px solid #a5d6a7;'
               f'padding:8px 12px;border-radius:6px;margin-bottom:10px">{esc(ok)}</div>'
               if ok else "")

    def _prod_fields(prefix: str, obj, *, wide_name: bool = True) -> str:
        nw = "220px" if wide_name else "160px"
        return f"""
          <div style="display:flex;flex-wrap:wrap;gap:6px;align-items:center">
            <input name="{prefix}name" value="{esc(getattr(obj,'name','') or '')}"
                   placeholder="品名 *" required style="width:{nw};padding:5px">
            <input name="{prefix}brand" value="{esc(getattr(obj,'brand','') or '')}"
                   placeholder="品牌" style="width:90px;padding:5px">
            <input name="{prefix}sku_code" value="{esc(getattr(obj,'sku_code','') or '')}"
                   placeholder="编号" style="width:70px;padding:5px">
            <input name="{prefix}spec" value="{esc(getattr(obj,'spec','') or '')}"
                   placeholder="规格 如28片/瓶" style="width:100px;padding:5px">
            <input name="{prefix}price" value="{esc(getattr(obj,'price','') or '')}"
                   placeholder="价格" style="width:70px;padding:5px">
            <input name="{prefix}category" value="{esc(getattr(obj,'category','') or '')}"
                   placeholder="分类 保健食品" style="width:90px;padding:5px">
            <input name="{prefix}health_function" value="{esc(getattr(obj,'health_function','') or '')}"
                   placeholder="保健功能" style="width:120px;padding:5px">
            <input name="{prefix}default_dose" value="{esc(getattr(obj,'default_dose','') or '')}"
                   placeholder="单次剂量" style="width:80px;padding:5px">
            <input name="{prefix}default_timing" value="{esc(getattr(obj,'default_timing','') or '')}"
                   placeholder="服用时段" style="width:90px;padding:5px">
            <input name="{prefix}note" value="{esc(getattr(obj,'note','') or '')}"
                   placeholder="备注" style="width:140px;padding:5px">
          </div>"""

    draft_rows = []
    for d in drafts:
        # draft confirm form uses bare field names (no prefix)
        class _O: pass
        o = _O()
        for k in ("name","brand","sku_code","spec","price","category",
                  "health_function","default_dose","default_timing","note"):
            setattr(o, k, getattr(d, k, "") or "")
        fields = _prod_fields("", o).replace('name="name"', 'name="name"').replace(
            'name="brand"', 'name="brand"')  # already bare
        # _prod_fields with prefix "" gives name="name" etc — good
        draft_rows.append(f"""
        <tr>
          <td>
            <form method="post" action="/workbench/products/draft/confirm?t={esc(t)}">
              <input type="hidden" name="did" value="{d.id}">
              {_prod_fields("", o)}
              <div style="margin-top:8px">
                <button class="btn primary" type="submit">确认入库</button>
              </div>
            </form>
            <div class="meta" style="margin-top:4px">{esc((d.summary or d.source_text or '')[:100])}</div>
          </td>
          <td>{_fmt_bj(d.created_at)}</td>
          <td>
            <form method="post" action="/workbench/products/draft/discard?t={esc(t)}" class="inline"
                  onsubmit="return confirm('丢弃这条识别结果？')">
              <input type="hidden" name="did" value="{d.id}">
              <button class="btn" type="submit">丢弃</button>
            </form>
          </td>
        </tr>""")
    draft_body = "".join(draft_rows) or \
        '<tr><td colspan="3" class="empty">暂无待确认</td></tr>'
    upload_card = f"""
    <div class="card">
      <h2>上传图片入库（推荐）</h2>
      <div class="meta">上传商城商品详情截图或包装瓶照片，自动识别品名/编号/规格/价格等，
        结果进入下方「待确认」，核对后入库。</div>
      <form method="post" action="/workbench/products/upload?t={esc(t)}"
            enctype="multipart/form-data"
            style="margin-top:12px;display:flex;gap:10px;align-items:center;flex-wrap:wrap">
        <input type="file" name="image" accept="image/*" required
               style="padding:6px;max-width:100%">
        <button class="btn primary" type="submit">识图提取</button>
      </form>
    </div>"""
    draft_card = f"""
    <div class="card flush"><h2>识别待确认（{len(drafts)}）</h2>
      <div class="meta" style="padding:10px 16px 0">
        模版：品名、品牌、编号、规格、价格、分类、保健功能、剂量时段。
        主路径为上方工作台上传；也可微信发「产品入库」+ 图（备用）。须确认后才进产品列表。
      </div>
      <table><thead><tr><th>识别结果（可改）</th><th>时间</th><th>操作</th></tr></thead>
      <tbody>{draft_body}</tbody></table>
    </div>"""

    rows = []
    for p in items:
        st = "启用" if p.status == "on" else "停用"
        toggle_to = "off" if p.status == "on" else "on"
        toggle_lbl = "停用" if p.status == "on" else "启用"
        meta_bits = []
        if p.sku_code:
            meta_bits.append(f"编号 {esc(p.sku_code)}")
        if p.spec:
            meta_bits.append(esc(p.spec))
        if p.price:
            meta_bits.append(f"¥{esc(p.price)}")
        if p.health_function:
            meta_bits.append(esc(p.health_function))
        meta = " · ".join(meta_bits)
        rows.append(f"""
        <tr>
          <td>
            <form method="post" action="/workbench/products/edit?t={esc(t)}">
              <input type="hidden" name="pid" value="{p.id}">
              {_prod_fields("", p)}
              <div style="margin-top:8px">
                <button class="btn primary" type="submit">保存</button>
              </div>
            </form>
            {"<div class='meta' style='margin-top:4px'>" + meta + "</div>" if meta else ""}
          </td>
          <td>{esc(st)}</td>
          <td>
            <form method="post" action="/workbench/products/toggle?t={esc(t)}" class="inline">
              <input type="hidden" name="pid" value="{p.id}">
              <input type="hidden" name="status" value="{toggle_to}">
              <button class="btn" type="submit">{toggle_lbl}</button>
            </form>
            <form method="post" action="/workbench/products/delete?t={esc(t)}" class="inline"
                  onsubmit="return confirm('删除后无法恢复，已保存的客户方案不受影响。确认？')">
              <input type="hidden" name="pid" value="{p.id}">
              <button class="btn" type="submit">删除</button>
            </form>
          </td>
        </tr>""")
    body = "".join(rows) or '<tr><td colspan="3" class="empty">暂无产品，请先添加</td></tr>'
    blank = type("B", (), {k: "" for k in (
        "name","brand","sku_code","spec","price","category",
        "health_function","default_dose","default_timing","note")})()
    content = f"""
    {err_html}{ok_html}
    {upload_card}
    {draft_card}
    <div class="card">
      <h2>手工新增</h2>
      <div class="meta">字段模版示例：优莎纳®维生素C片（成人）28片 · 编号130 · 28片/瓶 · ¥58 · 保健食品 · 补充维生素C</div>
      <form method="post" action="/workbench/products/add?t={esc(t)}" style="margin-top:10px">
        {_prod_fields("", blank)}
        <div style="margin-top:10px"><button class="btn primary" type="submit">添加</button></div>
      </form>
    </div>
    <div class="card flush"><h2>产品列表（{len(items)}）</h2>
      <table><thead><tr><th>编辑</th><th>状态</th><th>操作</th></tr></thead>
      <tbody>{body}</tbody></table>
    </div>
    """
    return _layout(t, "产品库", "商城商品页模版 · 配方案时勾选", "products", content)


def _contact_way_url(kf, scene: str) -> str:
    """恰好一个客服账号时，取该顾问场景值的联系我链接。多于一个不代选。"""
    if kf is None or not scene:
        return ""
    cached = _CONTACT_WAY_URL.get(scene)
    if cached:
        return cached
    try:
        accounts = kf.list_kf_accounts()
    except Exception:
        logger.warning("读取客服账号失败", exc_info=True)
        return ""
    ids = []
    for row in accounts or []:
        oid = (row.get("open_kfid") or "").strip()
        if oid and oid not in ids:
            ids.append(oid)
    if len(ids) != 1:
        return ""
    try:
        url = (kf.add_contact_way(ids[0], scene) or "").strip()
    except Exception:
        logger.warning("生成客服联系我链接失败", exc_info=True)
        return ""
    if url:
        _CONTACT_WAY_URL[scene] = url
    return url


def _render_my_qr(t: str, advisor: str, scene: str, url: str) -> str:
    esc = html.escape
    if not scene:
        body = (
            "<div class='card'><p>这个顾问账号不能放进客服场景值。"
            "场景值只支持 1–32 位字母、数字、下划线和短横线，"
            "且必须在顾问白名单内。</p></div>"
        )
    else:
        link = ""
        if url:
            link = (
                f"<p>联系我链接（做成二维码发给客户）：</p>"
                f"<p><code>{esc(url)}</code></p>"
            )
        else:
            link = (
                "<p class='meta'>当前没有唯一的客服账号，或还没取到联系我链接。"
                "把下面的场景值填进企业微信客服「联系我」二维码的 scene。"
                "客服账号多于一个时，这里不代选。</p>"
            )
        body = (
            f"<div class='card'><h2>顾问专属二维码</h2>"
            f"<p>客户扫这个码进入后，会自动建档并绑到 <b>{esc(advisor)}</b>。"
            f"已绑定其他顾问的客户不会改绑。没有这个场景值进来的是散户。</p>"
            f"<p>场景值：<code id='advisor-scene'>{esc(scene)}</code></p>"
            f"{link}</div>"
        )
    return _layout(t, "顾问专属二维码", advisor, "my-qr", body)


def _render_clients(t: str, rows: list, open_total: int,
                    mode: str = "all", msg: str = "", err: str = "") -> str:
    esc = html.escape
    from shared.constants.service_mode import MODE_ADVISOR_BOUND, normalize_service_mode
    me = (_wb_advisor.get() or "").strip()
    msg_html = (f'<div class="okbox" style="background:#e8f5e9;border:1px solid #a5d6a7;'
                f'padding:10px 14px;border-radius:6px;margin-bottom:12px">{esc(msg)}</div>'
                if msg else "")
    err_html = f'<div class="errbox">{esc(err)}</div>' if err else ""
    body_rows = []
    for c, n_records, n_alerts in rows:
        consented = c.consented_at is not None
        comp = int(c.profile_completeness * 100)
        comp_cls = _comp_color(c.profile_completeness)
        alert_badge = (f'<span class="badge red">{n_alerts}</span>' if n_alerts
                       else '<span class="meta">0</span>')
        name = _display_name(c)
        sub = ""
        if (c.nickname or "").strip():
            sub = f'<div class="meta">{esc(_mask_uid(c.external_userid))}</div>'
        smode = normalize_service_mode(getattr(c, "service_mode", None))
        bound = (c.bound_advisor_userid or "").strip()
        if smode == MODE_ADVISOR_BOUND:
            adv = esc(bound[:24])
            mode_cell = (f'<span class="badge" style="background:#e8f2ec;color:#2c5f4a">'
                         f'已挂顾问</span>'
                         f'<div class="meta">{adv or "—"}</div>')
        else:
            mode_cell = (
                '<span class="meta">散户</span>'
                '<div class="meta">自用 · 无顾问归属</div>')
        claim = ""
        if me and not bound:
            claim = (
                f'<form method="post" action="/workbench/clients/claim?{_adv_q(t)}" '
                f'style="display:inline;margin-left:8px">'
                f'<input type="hidden" name="u" value="{esc(c.external_userid)}">'
                f'<button class="btn" type="submit">认领</button></form>')
        elif me and bound == me:
            claim = '<span class="meta" style="margin-left:8px">已在你名下</span>'
        body_rows.append(
            f'<tr>'
            f'<td><b>{esc(name)}</b>{sub}</td>'
            f'<td>{mode_cell}</td>'
            f'<td>{"是" if consented else "否"}</td>'
            f'<td><span class="comp {comp_cls}">{comp}%</span></td>'
            f'<td>{n_records}</td>'
            f'<td>{alert_badge}</td>'
            f'<td><a class="view" href="/workbench/client?{_adv_q(t, u=c.external_userid)}">'
            f'查看 360 →</a>{claim}</td>'
            f'</tr>')
    body = "".join(body_rows) or '<tr><td colspan="7" class="empty">暂无客户</td></tr>'

    def _tab(key: str, label: str) -> str:
        active = ' style="font-weight:700;text-decoration:underline"' if mode == key else ""
        extra = {} if key == "all" else {"mode": key}
        href = f"/workbench/clients?{_adv_q(t, **extra)}"
        return f'<a class="view" href="{href}"{active}>{label}</a>'

    qr_link = ""
    if me:
        qr_link = (
            f'<div class="row" style="margin-bottom:12px">'
            f'<a class="view" href="/workbench/my-qr?{_adv_q(t)}">'
            f'我的专属二维码</a></div>')
    filters = (
        f'{qr_link}'
        f'<div class="row" style="gap:16px;margin-bottom:12px">'
        f'{_tab("all", "全部")}{_tab("self", "仅自用")}{_tab("bound", "仅已挂顾问")}'
        f'</div>'
    )
    labels = {"all": "全部", "self": "仅自用", "bound": "仅已挂顾问"}
    content = f"""
    {msg_html}{err_html}
    <div class="card flush">
      {filters}
      <table><thead><tr><th>客户（微信昵称）</th><th>类型</th><th>已授权</th><th>档案完备度</th><th>打卡数</th>
      <th>未处理告警</th><th>操作</th></tr></thead>
      <tbody>{body}</tbody></table>
    </div>
    """
    return _layout(t, "客户列表",
                   f"{labels.get(mode, '全部')} · 共 {len(rows)} 位客户",
                   "clients", content, alert_badge=open_total)


def _render_client(t: str, c: ClientProfile, records: list,
                   alerts: list, messages: list | None = None,
                   plan=None, today_adh: str | None = None,
                   products: list | None = None,
                   err: str = "", ok: str = "",
                   filters: dict | None = None,
                   plan_followups: list | None = None,
                   checkin_logs: list | None = None) -> str:
    esc = html.escape
    consented = c.consented_at is not None
    comp = int(c.profile_completeness * 100)
    comp_cls = _comp_color(c.profile_completeness)
    tags = "".join(f'<span class="tag">{esc(x)}</span>' for x in (c.tags or [])) \
        or '<span class="meta">（未填）</span>'
    meds = "".join(f'<span class="tag">{esc(x)}</span>' for x in (c.meds or [])) \
        or '<span class="meta">（未填）</span>'
    consent_str = (_fmt_bj(c.consented_at, "%Y-%m-%d %H:%M")
                   if consented else "—")
    from shared.constants.service_mode import MODE_ADVISOR_BOUND, normalize_service_mode
    _mode = normalize_service_mode(getattr(c, "service_mode", None))
    if _mode == MODE_ADVISOR_BOUND:
        mode_str = f"已挂顾问（{c.bound_advisor_userid or '—'}）"
    else:
        mode_str = "散户（自用记账，无顾问归属）"

    alert_rows = []
    for a in alerts:
        flag = alert_flag_label(a.flag)
        st = alert_status_label(a.status)
        cls = ' class="crit"' if a.status == "open" else ""
        alert_rows.append(
            f'<tr{cls}><td>{_fmt_bj(a.created_at)}</td>'
            f'<td>{esc(flag)}</td><td>{esc(a.detail[:80])}</td><td>{st}</td></tr>')
    alert_body = "".join(alert_rows) or '<tr><td colspan="4" class="empty">无</td></tr>'

    # 方案中已选产品 id / 手填行
    selected_ids = set()
    custom_lines = []
    if plan and plan.items:
        for it in plan.items:
            pid = it.get("product_id")
            if pid:
                selected_ids.add(int(pid))
            else:
                custom_lines.append("|".join([
                    it.get("name") or "", it.get("dose") or "",
                    it.get("timing") or "", it.get("note") or ""]))
    # 勾选列表：用方案里覆盖后的剂量/时段（若有）
    plan_by_pid = {}
    if plan and plan.items:
        for it in plan.items:
            if it.get("product_id"):
                plan_by_pid[int(it["product_id"])] = it

    prod_rows = []
    for p in (products or []):
        checked = "checked" if p.id in selected_ids else ""
        ov = plan_by_pid.get(p.id) or {}
        dose = esc(ov.get("dose") if ov else p.default_dose or "")
        timing = esc(ov.get("timing") if ov else p.default_timing or "")
        note = esc(ov.get("note") if ov else p.note or "")
        prod_rows.append(
            f'<tr><td><input type="checkbox" name="product_ids" value="{p.id}" '
            f'{checked}></td>'
            f'<td><b>{esc(p.name)}</b></td>'
            f'<td><input name="dose_{p.id}" value="{dose}" '
            f'style="width:72px;padding:4px" placeholder="剂量"></td>'
            f'<td><input name="timing_{p.id}" value="{timing}" '
            f'style="width:88px;padding:4px" placeholder="时段"></td>'
            f'<td><input name="note_{p.id}" value="{note}" '
            f'style="width:100%;padding:4px" placeholder="备注"></td></tr>')
    if prod_rows:
        catalog_html = (
            f'<label class="f">从产品库勾选</label>'
            f'<table class="mt" style="width:100%;margin-bottom:8px">'
            f'<tr><th></th><th>产品</th><th>剂量</th><th>时段</th><th>备注</th></tr>'
            f'{"".join(prod_rows)}</table>'
            f'<div class="meta">可改剂量/时段后再保存。'
            f'<a class="view" href="/workbench/products?{_adv_q(t)}">管理产品库 →</a></div>')
    else:
        catalog_html = (
            f'<div class="meta" style="margin:8px 0">'
            f'产品库为空，请先 '
            f'<a class="view" href="/workbench/products?{_adv_q(t)}">录入产品</a>，'
            f'或下方临时手填。</div>')

    items_text = "\n".join(custom_lines)
    script = (plan.reminder_script if plan
              else "今天补充剂按时吃了吗？吃完回我一声就好～")
    notes = plan.notes if plan else ""
    title = plan.title if plan else "营养素补充方案"
    from datetime import timedelta as _td, timezone as _tz
    _bj = datetime.now(_tz(_td(hours=8))).date()
    if plan and plan.starts_on:
        starts_val = plan.starts_on.isoformat()
    else:
        starts_val = (_bj + _td(days=1)).isoformat()
    ends_val = (plan.ends_on.isoformat()
                if plan and plan.ends_on else "")
    if plan and plan.status == "active" and PlanRepository.supervising_on(plan, _bj):
        window_tip = "今天在监督窗口内：未确认吃会进例行催办（每日 09:00 / 20:00）"
    elif plan and plan.status == "active" and plan.starts_on and _bj < plan.starts_on:
        window_tip = f"尚未开始：从 {plan.starts_on.isoformat()} 起才催「方案未吃」"
    elif plan and plan.status == "active" and plan.ends_on and _bj > plan.ends_on:
        window_tip = f"已过结束日 {plan.ends_on.isoformat()}，不再催方案"
    elif plan and plan.status == "paused":
        window_tip = "方案已暂停，不会催办。点「重新启用」或改完再保存即可恢复。"
    else:
        window_tip = "默认从保存后第二天开始监督；结束日可留空（直到暂停）"
    adh_label = {"yes": "今日已确认按时吃", "no": "今日反馈未吃",
                 "unknown": "今日依从不明"}.get(today_adh or "", "今日尚未确认")
    adh_cls = {"yes": "green", "no": "red"}.get(today_adh or "", "")
    status_badge = ""
    summary_html = ""
    action_btns = ""
    edit_heading = "新建方案"
    save_label = "保存并启用"
    if plan:
        edit_heading = "编辑方案"
        save_label = "保存修改"
        if plan.status == "active":
            status_badge = '<span class="badge green">已启用</span>'
            toggle_btn = f"""
            <form method="post" action="/workbench/client/plan?{_adv_q(t)}"
                  style="display:inline" onsubmit="return confirm('暂停当前方案？')">
              <input type="hidden" name="u" value="{esc(c.external_userid)}">
              <input type="hidden" name="action" value="pause">
              <button class="btn" type="submit">暂停</button>
            </form>"""
        else:
            status_badge = '<span class="badge">已暂停</span>'
            toggle_btn = f"""
            <form method="post" action="/workbench/client/plan?{_adv_q(t)}"
                  style="display:inline">
              <input type="hidden" name="u" value="{esc(c.external_userid)}">
              <input type="hidden" name="action" value="resume">
              <button class="btn primary" type="submit">重新启用</button>
            </form>"""
        action_btns = f"""
            <a class="btn primary" href="#plan-edit">编辑</a>
            {toggle_btn}
            <form method="post" action="/workbench/client/plan?{_adv_q(t)}"
                  style="display:inline"
                  onsubmit="return confirm('确定删除该方案？删除后不可恢复，监督与催办将停止。')">
              <input type="hidden" name="u" value="{esc(c.external_userid)}">
              <input type="hidden" name="action" value="delete">
              <button class="btn danger" type="submit">删除</button>
            </form>"""
        item_lis = "".join(
            f'<li><b>{esc(it.get("name") or "")}</b>'
            f' {esc(it.get("dose") or "")}'
            f' · {esc(it.get("timing") or "")}'
            f'{" · " + esc(it.get("note")) if it.get("note") else ""}</li>'
            for it in (plan.items or [])) or "<li class='meta'>（无明细）</li>"
        period = (f'{plan.starts_on.isoformat() if plan.starts_on else "未设"}'
                  f' ～ {plan.ends_on.isoformat() if plan.ends_on else "不限期"}')
        summary_html = f"""
        <div style="background:#f3f7fb;border:1px solid var(--line);border-radius:8px;
                    padding:12px 14px;margin:8px 0 14px">
          <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap;
                      margin-bottom:6px">
            <b style="font-size:15px">{esc(plan.title)}</b>
            {status_badge}
            <span class="badge {adh_cls}">{esc(adh_label)}</span>
          </div>
          <div class="meta" style="margin-bottom:6px">监督期：{esc(period)}</div>
          <ul style="margin:0;padding-left:18px;line-height:1.7">{item_lis}</ul>
          <div style="margin-top:10px;display:flex;gap:8px;flex-wrap:wrap;
                      align-items:center">{action_btns}</div>
        </div>"""
    err_html = f'<div class="errbox">{esc(err)}</div>' if err else ""
    # 地址栏残留的 ok 可能与当前状态矛盾（如已重新启用仍带「已暂停方案」）
    if ok and plan is not None:
        if "暂停" in ok and plan.status == "active":
            ok = ""
        elif "启用" in ok and plan.status != "active":
            ok = ""
    elif ok and plan is None and ("暂停" in ok or "启用" in ok):
        ok = ""  # 已删除后不应再显示启用/暂停提示
    ok_html = (f'<div class="okbox" style="background:#e8f5e9;border:1px solid #a5d6a7;'
               f'padding:8px 12px;border-radius:6px;margin-bottom:10px">{esc(ok)}</div>'
               if ok else "")
    plan_form = f"""
      <form method="post" action="/workbench/client/plan?{_adv_q(t)}">
        <input type="hidden" name="u" value="{esc(c.external_userid)}">
        <input type="hidden" name="action" value="save">
        <label class="f">方案标题</label>
        <input type="text" name="title" value="{esc(title)}" style="width:100%;padding:8px;margin:4px 0 10px">
        <div style="display:flex;gap:16px;flex-wrap:wrap;margin-bottom:10px">
          <div style="flex:1;min-width:140px">
            <label class="f">开始日期</label>
            <input type="date" name="starts_on" value="{esc(starts_val)}"
                   style="width:100%;padding:8px;margin-top:4px">
          </div>
          <div style="flex:1;min-width:140px">
            <label class="f">结束日期（可空）</label>
            <input type="date" name="ends_on" value="{esc(ends_val)}"
                   style="width:100%;padding:8px;margin-top:4px">
          </div>
        </div>
        {catalog_html}
        <label class="f">额外手填（可选，不进产品库）</label>
        <textarea name="items_text" rows="2" style="width:100%;padding:8px;font-size:13px;
          line-height:1.5;box-sizing:border-box" placeholder="名称|剂量|时段|备注">{esc(items_text)}</textarea>
        <label class="f">催办话术（例行一键发送用）</label>
        <textarea name="reminder_script" rows="2" style="width:100%;padding:8px;font-size:13px;
          box-sizing:border-box">{esc(script)}</textarea>
        <label class="f">内部备注（不对客户直出）</label>
        <input type="text" name="notes" value="{esc(notes)}" style="width:100%;padding:8px;margin:4px 0 10px">
        <div style="display:flex;gap:8px;margin-top:8px">
          <button class="btn primary" type="submit">{esc(save_label)}</button>
        </div>
      </form>"""
    # 有方案时默认收起编辑；无方案时展开新建
    if plan:
        edit_block = f"""
      <details class="fold" id="plan-edit">
        <summary>{esc(edit_heading)}</summary>
        <div class="body">
          <div class="meta" style="margin-bottom:8px">{esc(window_tip)}</div>
          {plan_form}
        </div>
      </details>"""
    else:
        edit_block = f"""
      <h3 id="plan-edit" style="margin:8px 0 6px;font-size:14px">{esc(edit_heading)}</h3>
      <div class="meta" style="margin-bottom:8px">{esc(window_tip)}</div>
      {plan_form}"""
    plan_card = f"""
    <div class="card" id="sec-plan"><h2>营养素补充方案
      {status_badge or '<span class="badge">未建方案</span>'}</h2>
      {err_html}{ok_html}
      {summary_html}
      {edit_block}
    </div>"""

    # 体检报告 AI 解读（仅 confirmed 为正式；pending 提示待复核）
    lab_report = next((r for r in records
                       if r.ai_comment and r.raw_text.startswith(("[体检报告]", "[体检报告:"))), None)
    ai_card = ""
    if lab_report:
        st = lab_report.ai_comment_status or "pending"
        if st == "rejected":
            badge = '<span class="badge">已不采纳</span>'
            note = "顾问未采纳本段 AI 建议，不作为正式档案解读。"
        elif st == "confirmed":
            badge = '<span class="badge green">顾问已确认</span>'
            note = "顾问已复核确认，仍仅供参考，不构成医疗诊断。"
        else:
            badge = '<span class="badge">待顾问复核</span>'
            note = "客户已保存指标；AI 建议须顾问确认后才算正式落档。"
        review_link = (
            f'<a class="view" href="/workbench/report-reviews?t={esc(t)}">'
            f'前往复核 →</a>' if st == "pending" else "")
        ai_card = f"""<div class="card ai-report"><h2>体检报告 AI 解读 {badge}</h2>
          <div class="rtext">{_nl2p(lab_report.ai_comment)}</div>
          <div class="when">{esc(note)} · 来源：{esc(lab_report.raw_text)} · {_fmt_bj(lab_report.created_at)}
          {review_link}</div>
        </div>"""

    # 指标趋势 / 成长曲线（方案期可持续回看）
    from h5.sign import growth_url
    from shared.utils.growth import (
        adherence_summary, build_adherence_by_day, build_metric_series)

    series = build_metric_series(records)
    # 复用工作台 SVG：把 growth series 转成旧接口格式
    trend_body = _render_trend_charts(series) if series else (
        '<p class="empty">暂无足够数据绘制趋势</p>')
    by_day = build_adherence_by_day(records)
    summ = adherence_summary(by_day)
    if summ["rate"] is not None:
        adh_line = (f"依从：按时吃 {summ['yes']} 天 / 有记录 {summ['total']} 天"
                    f"（{summ['rate']}%）")
    else:
        adh_line = "依从：尚无「吃了/没吃」记录"
    growth_link = growth_url(c.external_userid, "plan" if plan else "30d")
    growth_card = f"""
    <div class="card" id="sec-growth"><h2>健康成长曲线</h2>
      <div class="meta">{esc(adh_line)} · 只展示记录到的变化，不做原因解释
        · <a class="view" href="{esc(growth_link)}" target="_blank">打开客户成长曲线页 →</a></div>
      {trend_body}
    </div>"""

    # —— 方案打卡（主线） vs 生活记录（辅线）——
    filt = filters or {}
    adh_day = filt.get("adh_day") or ""
    adh_slot = filt.get("adh_slot") or ""
    adh_st = filt.get("adh_st") or ""
    adh_plan = filt.get("adh_plan") or "all"
    log_day = filt.get("log_day") or ""
    log_type = filt.get("log_type") or ""
    log_span = filt.get("log_span") or ""
    if log_span not in _LOG_SPAN_LABEL:
        log_span = ""

    def _rec_summary(r, *, for_adh: bool) -> str:
        revoked = (r.raw_text or "").startswith("[已撤销]")
        if revoked:
            return "已撤销"
        parts = []
        if for_adh and r.adherence:
            parts.append(_ADH_LABEL.get(r.adherence, r.adherence))
        mets = " · ".join(_fmt_metrics(r.metrics))
        if mets and not for_adh:
            parts.append(mets)
        diets = " · ".join(
            (d.get("item") or "") for d in (r.diet or []) if isinstance(d, dict))
        if diets and not for_adh:
            parts.append(diets)
        if for_adh and diets:
            parts.append(diets)
        exs = []
        for e in (getattr(r, "exercise", None) or []):
            if not isinstance(e, dict):
                continue
            bit = e.get("activity") or ""
            if e.get("distance_text"):
                bit = f"{bit} {e['distance_text']}".strip()
            elif e.get("duration_text"):
                bit = f"{bit} {e['duration_text']}".strip()
            if bit:
                exs.append(bit)
        if exs and not for_adh:
            parts.append(" · ".join(exs))
        sym = " · ".join(
            (str(x) if not isinstance(x, dict) else (x.get("text") or x.get("name") or ""))
            for x in (getattr(r, "symptoms", None) or []))
        if sym and not for_adh:
            parts.append(sym)
        raw = (r.raw_text or "").strip()
        if not parts and raw:
            parts.append(raw[:80])
        elif raw and for_adh:
            parts.append(raw[:60])
        return " · ".join(p for p in parts if p) or "—"

    # 近 7 日依从条（按日聚合，方便扫一眼）
    day_status: dict[str, str] = {}
    for r in records:
        if not r.adherence:
            continue
        day, _ = _bj_parts(r.created_at)
        if not day:
            continue
        cur = day_status.get(day)
        if r.adherence == "yes":
            day_status[day] = "yes"
        elif r.adherence == "no" and cur != "yes":
            day_status[day] = "no"
        elif r.adherence == "unknown" and cur not in ("yes", "no"):
            day_status[day] = "unknown"
    strip_bits = []
    today_bj = datetime.now(_BJ).date()
    for i in range(6, -1, -1):
        d = (today_bj - timedelta(days=i)).isoformat()
        st = day_status.get(d)
        day_obj = today_bj - timedelta(days=i)
        if st == "yes":
            cls, mark = "green", "✓"
        elif st == "no":
            cls, mark = "red", "×"
        elif st == "unknown":
            cls, mark = "amber", "?"
        elif _plan_supervising_day(plan, day_obj):
            cls, mark = "muted", "未"
        else:
            cls, mark = "", "·"
        short = d[5:]  # MM-DD
        strip_bits.append(
            f'<span class="st {cls}" title="{esc(d)}" style="min-width:42px;'
            f'text-align:center;margin:0 2px">{esc(short)} {mark}</span>')
    adh_strip = "".join(strip_bits)

    missed_days = _missed_checkin_days(plan, day_status, today_bj, lookback=7)
    if adh_day:
        missed_days = [d for d in missed_days if d == adh_day]
    if adh_plan == "in_window" and plan is None:
        missed_days = []
    # 时段筛选时不合成未打卡行（未打卡无时段）
    if adh_slot in _SLOT_LABEL:
        missed_days = []

    adh_records = [r for r in records if r.adherence]
    if adh_day:
        adh_records = [r for r in adh_records
                       if _bj_parts(r.created_at)[0] == adh_day]
    if adh_slot in _SLOT_LABEL:
        adh_records = [r for r in adh_records if _record_slot(r) == adh_slot]
    if adh_st == "missed":
        adh_records = []
    elif adh_st in ("yes", "no", "unknown"):
        adh_records = [r for r in adh_records if r.adherence == adh_st]
        missed_days = []
    if adh_plan == "in_window" and plan is not None:
        adh_records = [r for r in adh_records if _in_plan_window(r, plan)]

    def _sel(name: str, cur: str, options: list[tuple[str, str]],
             *, onchange: str = "") -> str:
        opts = "".join(
            f'<option value="{esc(v)}"{" selected" if v == cur else ""}>'
            f'{esc(lab)}</option>'
            for v, lab in options)
        extra = f' onchange="{esc(onchange)}"' if onchange else ""
        return (f'<select name="{esc(name)}"{extra} style="padding:5px 8px;'
                f'border:1px solid var(--line);border-radius:6px;font-size:12px">'
                f'{opts}</select>')

    base_q = _adv_q(t, u=c.external_userid)
    adh_filter_form = f"""
      <form method="get" action="/workbench/client" class="filters"
            style="display:flex;flex-wrap:wrap;gap:8px;align-items:center;
                   margin:0 0 10px;padding:8px 10px;background:#f6f9fc;
                   border-radius:8px">
        <input type="hidden" name="t" value="{esc(t)}">
        <input type="hidden" name="u" value="{esc(c.external_userid)}">
        <input type="hidden" name="advisor" value="{esc(_wb_advisor.get() or '')}">
        <input type="hidden" name="log_day" value="{esc(log_day)}">
        <input type="hidden" name="log_type" value="{esc(log_type)}">
        <input type="hidden" name="log_span" value="{esc(log_span)}">
        <label class="meta" style="margin:0">日期
          <input type="date" name="adh_day" value="{esc(adh_day)}"
                 style="padding:4px 6px;border:1px solid var(--line);border-radius:6px">
        </label>
        {_sel("adh_plan", adh_plan, [
            ("all", "全部方案期"), ("in_window", "当前方案期内")])}
        {_sel("adh_slot", adh_slot, [
            ("", "全部时段"), ("morning", "早"), ("noon", "中"),
            ("evening", "晚"), ("other", "其他")])}
        {_sel("adh_st", adh_st, [
            ("", "全部状态"), ("yes", "已吃"), ("no", "未吃"),
            ("unknown", "不明"), ("missed", "未打卡")])}
        <button class="btn" type="submit">筛选</button>
        <a class="view" href="/workbench/client?{base_q}#sec-adh">清除</a>
      </form>"""

    adh_rows = []
    # 未打卡行优先（新→旧），再接真实打卡记录
    for day in missed_days:
        adh_rows.append(
            f'<tr><td>{esc(day)}</td>'
            f'<td>—</td>'
            f'<td><span class="st muted">未打卡</span></td>'
            f'<td style="max-width:420px">方案监督中，当日未说吃了/没吃</td></tr>')
    for r in adh_records[:40]:
        day, _ = _bj_parts(r.created_at)
        slot = _record_slot(r)
        st = r.adherence or ""
        st_cls = {"yes": "green", "no": "red", "unknown": "amber"}.get(st, "")
        adh_rows.append(
            f'<tr><td>{esc(day)}</td>'
            f'<td>{_SLOT_LABEL.get(slot, slot)}</td>'
            f'<td><span class="st {st_cls}">{_ADH_LABEL.get(st, st)}</span></td>'
            f'<td style="max-width:420px">{esc(_rec_summary(r, for_adh=True))}</td></tr>')
    adh_rows = adh_rows[:40]
    adh_count = len(missed_days) + len(adh_records)
    adh_body = "".join(adh_rows) or (
        '<tr><td colspan="4" class="empty">暂无方案打卡'
        '（有方案时未说话会标「未打卡」；说「吃了/没吃」记入依从）</td></tr>')
    today_supervising = _plan_supervising_day(plan, today_bj)
    if today_adh:
        today_tip = {
            "yes": '<span class="st green">今日已确认按时吃</span>',
            "no": '<span class="st red">今日反馈未吃</span>',
            "unknown": '<span class="st amber">今日依从不明</span>',
        }.get(today_adh, '<span class="st">今日尚未打卡</span>')
    elif today_supervising:
        today_tip = '<span class="st muted">今日尚未打卡</span>'
    else:
        today_tip = '<span class="st">今日尚无依从记录</span>'
    plan_name = esc(plan.title) if plan else "未建方案"
    last_no = next((r for r in records if r.adherence == "no"), None)
    last_no_html = ""
    if last_no is not None:
        last_no_html = (
            f'<div class="meta">最近一次未吃：'
            f'{_fmt_bj(last_no.created_at, "%Y-%m-%d %H:%M")}</div>')
    from ai_platform.shadow.today_queue import followup_trail_text
    fu_bits = []
    for d in (plan_followups or []):
        when = _fmt_bj(getattr(d, "used_at", None) or d.created_at,
                       "%Y-%m-%d %H:%M")
        line = followup_trail_text(d.kind, when, d.draft_text or "")
        fu_bits.append(f'<div class="followup-trail">{esc(line)}</div>')
    fu_html = (
        f'<div class="meta" style="margin:6px 0">{"".join(fu_bits)}</div>'
        if fu_bits else "")
    ck_bits = []
    for m in (checkin_logs or []):
        ck_bits.append(
            f'<div>{_fmt_bj(m.created_at, "%Y-%m-%d %H:%M")} · '
            f'{esc(m.content or "")}</div>')
    ck_html = (
        f'<div class="meta" style="margin:6px 0"><b>催办流水</b>{"".join(ck_bits)}</div>'
        if ck_bits else "")
    adh_card = f"""
    <div class="card" id="sec-adh"><h2>方案打卡
      <span class="badge">{adh_count}</span></h2>
      <div class="meta" style="margin-bottom:8px">盯「吃了没」· 当前方案：{plan_name}
        · {today_tip}</div>
      {last_no_html}{fu_html}{ck_html}
      <div style="margin-bottom:10px;display:flex;flex-wrap:wrap;align-items:center">
        <span class="meta" style="margin:0 8px 0 0">近7日</span>{adh_strip}
      </div>
      {adh_filter_form}
      <table><thead><tr><th>日期</th><th>时段</th><th>状态</th><th>摘要</th></tr></thead>
      <tbody>{adh_body}</tbody></table>
    </div>"""

    # 生活记录：三餐 / 运动 / 指标 / 症状心情（不含纯方案依从）
    log_records = []
    for r in records:
        types = _record_log_types(r)
        if not types:
            continue
        # 若仅有依从、无生活内容，不进此表
        if types == ["other"] and r.adherence and not (
                r.diet or r.exercise or r.metrics or r.symptoms):
            continue
        log_records.append(r)
    week_start = (today_bj - timedelta(days=today_bj.weekday())).isoformat()
    today_s = today_bj.isoformat()
    if log_span == "today":
        log_records = [r for r in log_records
                       if _bj_parts(r.created_at)[0] == today_s]
    elif log_span == "week":
        log_records = [r for r in log_records
                       if (_bj_parts(r.created_at)[0] or "") >= week_start]
    elif log_day:
        log_records = [r for r in log_records
                       if _bj_parts(r.created_at)[0] == log_day]
    if log_type in _LOG_TYPE_LABEL:
        log_records = [r for r in log_records
                       if log_type in _record_log_types(r)]

    def _log_span_link(span: str, label: str) -> str:
        on = " on" if log_span == span else ""
        q = _adv_q(
            t, u=c.external_userid,
            adh_day=adh_day, adh_slot=adh_slot, adh_st=adh_st, adh_plan=adh_plan,
            log_type=log_type, log_span=span)
        return f'<a class="view{on}" href="/workbench/client?{q}#sec-log">{esc(label)}</a>'

    log_all_q = _adv_q(
        t, u=c.external_userid,
        adh_day=adh_day, adh_slot=adh_slot, adh_st=adh_st, adh_plan=adh_plan,
        log_type=log_type)
    log_quick = (
        f'<div class="quick-links meta" style="margin:0 0 8px">'
        f'{_log_span_link("today", "今天")} '
        f'{_log_span_link("week", "本周")} '
        f'<a class="view{"" if log_span else " on"}" '
        f'href="/workbench/client?{log_all_q}#sec-log">全部</a>'
        f'</div>')

    # 类别改动保留今天/本周；选具体日期则改走日期，不再套用时段标签。
    log_filter_form = f"""
      {log_quick}
      <form method="get" action="/workbench/client#sec-log" class="filters"
            style="display:flex;flex-wrap:wrap;gap:8px;align-items:center;
                   margin:0 0 10px;padding:8px 10px;background:#f6f9fc;
                   border-radius:8px">
        <input type="hidden" name="t" value="{esc(t)}">
        <input type="hidden" name="u" value="{esc(c.external_userid)}">
        <input type="hidden" name="advisor" value="{esc(_wb_advisor.get() or '')}">
        <input type="hidden" name="adh_day" value="{esc(adh_day)}">
        <input type="hidden" name="adh_slot" value="{esc(adh_slot)}">
        <input type="hidden" name="adh_st" value="{esc(adh_st)}">
        <input type="hidden" name="adh_plan" value="{esc(adh_plan)}">
        <input type="hidden" name="log_span" value="{esc(log_span)}">
        <label class="meta" style="margin:0">日期
          <input type="date" name="log_day" value="{esc(log_day if not log_span else '')}"
                 onchange="this.form.log_span.value='';this.form.submit()"
                 style="padding:4px 6px;border:1px solid var(--line);border-radius:6px">
        </label>
        {_sel("log_type", log_type, [
            ("", "全部类型"), ("meal", "三餐"), ("exercise", "运动"),
            ("vital", "指标"), ("symptom", "症状/心情"), ("other", "其他")],
            onchange="this.form.submit()")}
        <a class="view" href="/workbench/client?{base_q}#sec-log">清除</a>
      </form>"""

    log_rows = []
    for r in log_records[:50]:
        day, _ = _bj_parts(r.created_at)
        types = _record_log_types(r)
        type_lab = "、".join(_LOG_TYPE_LABEL.get(x, x) for x in types)
        log_rows.append(
            f'<tr><td>{esc(day)}</td>'
            f'<td>{esc(type_lab)}</td>'
            f'<td style="max-width:460px">{esc(_rec_summary(r, for_adh=False))}</td></tr>')
    log_body = "".join(log_rows) or (
        '<tr><td colspan="3" class="empty">暂无生活记录（三餐/运动/指标等）</td></tr>')
    log_card = f"""
    <div class="card" id="sec-log"><h2>生活记录
      <span class="badge">{len(log_records)}</span></h2>
      <div class="meta" style="margin-bottom:8px">三餐、运动、指标、症状/心情 · 与方案打卡分开看</div>
      {log_filter_form}
      <table><thead><tr><th>日期</th><th>类型</th><th>摘要</th></tr></thead>
      <tbody>{log_body}</tbody></table>
    </div>"""

    # 消息：默认最近 8 条，补录按钮默认淡化
    msg_rows = []
    msgs = list(messages or [])
    for m in msgs[:8]:
        msg_rows.append(
            f'<tr class="msg-row"><td>{_fmt_bj(m.created_at)}</td>'
            f'<td class="rraw">{esc(m.content)}</td>'
            f'<td class="act"><a class="view" href="/workbench/manual?{_adv_q(t, u=c.external_userid, mid=str(m.id))}">'
            f'补录</a></td></tr>')
    more_msgs = ""
    if len(msgs) > 8:
        more_body = "".join(
            f'<tr class="msg-row"><td>{_fmt_bj(m.created_at)}</td>'
            f'<td class="rraw">{esc(m.content)}</td>'
            f'<td class="act"><a class="view" href="/workbench/manual?{_adv_q(t, u=c.external_userid, mid=str(m.id))}">'
            f'补录</a></td></tr>'
            for m in msgs[8:])
        more_msgs = (f'<details class="more-recs"><summary>更早的 {len(msgs) - 8} 条消息'
                     f'</summary><table><tbody>{more_body}</tbody></table></details>')
    msg_body = "".join(msg_rows) or (
        '<tr><td colspan="3" class="empty">暂无客户消息</td></tr>')
    msg_card = f"""<div class="card" id="sec-msg"><h2>消息记录（{len(msgs)}）</h2>
      <table><thead><tr><th style="width:110px">时间</th><th>客户消息</th>
      <th style="width:56px">操作</th></tr></thead>
      <tbody>{msg_body}</tbody></table>
      {more_msgs}
      <div class="meta">AI 漏记时可点「补录」手工落库（source=manual）</div>
    </div>"""

    accept_on = ClientRepository.accepts_outreach(c)
    outreach_badge = ('<span class="badge green">开</span>' if accept_on
                      else '<span class="badge">关</span>')
    is_adv = bool(getattr(c, "is_advisor", False))
    adv_badge = ('<span class="badge green">顾问</span>' if is_adv
                 else '<span class="badge">客户</span>')
    settings_card = f"""
    <div class="card" id="sec-settings">
      <details class="settings">
        <summary>高级设置 {adv_badge} · 小知识{outreach_badge}</summary>
        <div class="body">
          <div class="meta" style="margin-bottom:8px">账号角色：顾问可在微信发包装照入库；
            小知识开关不自动直发，也不影响方案催办。</div>
          <form method="post" action="/workbench/client/advisor?{_adv_q(t)}"
                style="display:flex;gap:8px;align-items:center;flex-wrap:wrap;margin-bottom:12px">
            <input type="hidden" name="u" value="{esc(c.external_userid)}">
            <b style="font-size:12px;color:var(--muted)">角色</b>
            <label style="display:flex;align-items:center;gap:6px;cursor:pointer">
              <input type="radio" name="advisor" value="1"
                {"checked" if is_adv else ""}> 顾问账号
            </label>
            <label style="display:flex;align-items:center;gap:6px;cursor:pointer">
              <input type="radio" name="advisor" value="0"
                {"" if is_adv else "checked"}> 普通客户
            </label>
            <button class="btn" type="submit">保存角色</button>
          </form>
          <form method="post" action="/workbench/client/outreach?{_adv_q(t)}"
                style="display:flex;gap:8px;align-items:center;flex-wrap:wrap">
            <input type="hidden" name="u" value="{esc(c.external_userid)}">
            <b style="font-size:12px;color:var(--muted)">小知识</b>
            <label style="display:flex;align-items:center;gap:6px;cursor:pointer">
              <input type="radio" name="accept" value="1"
                {"checked" if accept_on else ""}> 开启
            </label>
            <label style="display:flex;align-items:center;gap:6px;cursor:pointer">
              <input type="radio" name="accept" value="0"
                {"" if accept_on else "checked"}> 关闭
            </label>
            <button class="btn" type="submit">保存开关</button>
          </form>
          <form method="post" action="/workbench/client/service?{_adv_q(t)}"
                style="display:flex;gap:8px;align-items:center;flex-wrap:wrap;margin-top:12px">
            <input type="hidden" name="u" value="{esc(c.external_userid)}">
            <b style="font-size:12px;color:var(--muted)">服务入口</b>
            <label style="display:flex;align-items:center;gap:6px;cursor:pointer">
              <input type="radio" name="enabled" value="1"
                {"checked" if not getattr(c, "service_disabled_at", None) else ""}> 启用
            </label>
            <label style="display:flex;align-items:center;gap:6px;cursor:pointer">
              <input type="radio" name="enabled" value="0"
                {"checked" if getattr(c, "service_disabled_at", None) else ""}> 停用
            </label>
            <button class="btn" type="submit">保存服务入口</button>
          </form>
        </div>
      </details>
    </div>"""

    book_url = me_url(c.external_userid)
    share_html = f"""
      <div style="margin-top:12px;display:flex;flex-wrap:wrap;gap:8px;align-items:center">
        <button type="button" class="btn primary" id="copy-me-link"
          data-url="{esc(book_url)}">复制健康本链接</button>
        <a class="view" href="{esc(book_url)}" target="_blank" rel="noopener">预览客户健康本</a>
        <span class="meta" id="copy-me-tip"></span>
      </div>
      <script>
      (function(){{
        var btn = document.getElementById("copy-me-link");
        if (!btn) return;
        btn.onclick = function(){{
          var url = btn.getAttribute("data-url");
          var tip = document.getElementById("copy-me-tip");
          var done = function(){{ if (tip) tip.textContent = "已复制，贴到对话发给客户"; }};
          var fallback = function(){{
            var ta = document.createElement("textarea");
            ta.value = url;
            document.body.appendChild(ta);
            ta.select();
            try {{ document.execCommand("copy"); }} catch (e) {{}}
            ta.remove();
            done();
          }};
          if (navigator.clipboard && navigator.clipboard.writeText) {{
            navigator.clipboard.writeText(url).then(done).catch(fallback);
          }} else {{
            fallback();
          }}
        }};
      }})();
      </script>"""

    open_alerts = sum(1 for a in alerts if a.status == "open")
    jump = f"""
    <div class="backlink"><a href="/workbench/clients?{_adv_q(t)}">← 客户列表</a></div>
    <nav class="jump">
      <a href="#sec-profile">画像</a>
      <a href="#sec-plan">方案</a>
      <a href="#sec-adh">方案打卡</a>
      <a href="#sec-log">生活记录</a>
      <a href="#sec-growth">曲线</a>
      <a href="#sec-alert">告警{f'·{open_alerts}' if open_alerts else ''}</a>
      <a href="#sec-msg">消息</a>
      <a href="#sec-settings">设置</a>
    </nav>"""

    content = f"""
    {jump}
    <div class="card" id="sec-profile">
      <div class="hero">
        <div>
          <h2 style="margin:0 0 4px">健康画像</h2>
          <div class="facts">
            <span class="fact">模式 <b>{esc(mode_str)}</b></span>
            <span class="fact">年龄 <b>{esc(str(c.age) if c.age is not None else "—")}</b></span>
            <span class="fact">性别 <b>{esc(c.gender or "—")}</b></span>
            <span class="fact">授权 <b>{"是" if consented else "否"}</b></span>
            <span class="fact">完备度 <b class="comp {comp_cls}">{comp}%</b></span>
            <span class="fact">授权时间 <b>{esc(consent_str)}</b></span>
          </div>
        </div>
      </div>
      <div class="kv" style="margin-top:10px">
        <div class="it" style="min-width:100%"><b>慢病标签</b><span>{tags}</span></div>
        <div class="it" style="min-width:100%"><b>用药</b><span>{meds}</span></div>
      </div>
      {share_html}
    </div>
    {plan_card}
    {adh_card}
    {log_card}
    {ai_card}
    {growth_card}
    <div class="card" id="sec-alert"><h2>告警历史（{len(alerts)}）
      {f'<span class="badge red">{open_alerts} 未处理</span>' if open_alerts else ''}</h2>
      <table><thead><tr><th>时间</th><th>类型</th><th>原因</th><th>状态</th></tr></thead>
      <tbody>{alert_body}</tbody></table></div>
    {msg_card}
    {settings_card}
    """
    title = _display_name(c)
    title_sub = (f' · {esc(_mask_uid(c.external_userid))}'
                 if (c.nickname or "").strip() else "")
    return _layout(t, "客户档案", f"{esc(title)}{title_sub}",
                   "clients", content, alert_badge=0)


def _render_sessions(t: str, convs: list, handoff: dict, taken_n: int,
                     active_u: str = "", active_kf: str = "",
                     dialog: list | None = None, err: str = "",
                     ok: str = "",
                     nicknames: dict | None = None) -> str:
    esc = html.escape
    dialog = dialog or []
    nicknames = nicknames or {}

    def _name(uid: str) -> str:
        nick = (nicknames.get(uid) or "").strip()
        return nick if nick else _mask_uid(uid)

    # 左侧会话列表
    items = []
    for cv in convs:
        uid = cv["external_userid"]
        label = esc(_name(uid))
        last = cv["last_at"]
        last_str = last.strftime("%m-%d %H:%M") if last else "—"
        h = handoff.get(uid)
        is_human = h is not None and h.state == "human"
        on = " on" if uid == active_u else ""
        status = ('<span class="badge human">人工</span>' if is_human
                  else '<span class="badge ai">AI</span>')
        wait = ('<span class="wait">待回</span>' if cv.get("last_in")
                else "")
        items.append(
            f'<a class="item{on}" href="/workbench/sessions?t={esc(t)}'
            f'&u={esc(uid)}">'
            f'<div class="row1"><b>{label}</b>{status}{wait}'
            f'<span class="meta" style="margin-left:auto">{last_str}</span></div>'
            f'<div class="meta">{esc(cv["last_preview"])}</div></a>')
    list_html = "".join(items) or '<p class="empty" style="padding:16px">暂无会话</p>'

    # 右侧对话区
    if not active_u:
        chat_html = '<div class="session-chat"><div class="chat-body">' \
                    '<p class="empty">请从左侧选择会话</p></div></div>'
    else:
        is_human = (handoff.get(active_u) is not None
                    and handoff[active_u].state == "human")
        bubbles = []
        for m in dialog:
            side = "in" if m.direction == "in" else "out"
            who = "客户" if m.direction == "in" else "顾问/助手"
            bubbles.append(
                f'<div class="bubble {side}"><b>{who}</b><br>{esc(m.content)}'
                f'<span class="when">{_fmt_bj(m.created_at)}</span></div>')
        body = "".join(bubbles) or '<p class="empty">暂无消息</p>'
        status_badge = ('<span class="badge human">人工接管中 · AI 已静默</span>'
                        if is_human
                        else '<span class="badge ai">AI 接待中</span>')
        if is_human:
            head_actions = f"""
            <form method="post" action="/workbench/sessions/release?t={esc(t)}"
                  style="margin-left:auto">
              <input type="hidden" name="u" value="{esc(active_u)}">
              <button class="btn" type="submit">释放回 AI</button>
            </form>"""
            compose_hint = "以营养师身份回复客户（直接发到微信）"
            compose_btn = "发送给客户"
        else:
            head_actions = f"""
            <form method="post" action="/workbench/sessions/take?t={esc(t)}"
                  style="margin-left:auto">
              <input type="hidden" name="u" value="{esc(active_u)}">
              <input type="hidden" name="open_kfid" value="{esc(active_kf)}">
              <button class="btn primary" type="submit">接管对话</button>
            </form>"""
            compose_hint = "接管后可在此直接回复；也可直接发送（将自动接管）"
            compose_btn = "接管并发送"
        chat_html = f"""
        <div class="session-chat">
          <div class="chat-head">
            <b>{esc(_name(active_u))}</b>{status_badge}
            <a class="view" href="/workbench/client?t={esc(t)}&u={esc(active_u)}">360 档案 →</a>
            {head_actions}
          </div>
          <div class="chat-body" id="chatBody">{body}</div>
          <div class="chat-compose">
            <form method="post" action="/workbench/sessions/send?t={esc(t)}">
              <input type="hidden" name="u" value="{esc(active_u)}">
              <input type="hidden" name="open_kfid" value="{esc(active_kf)}">
              <textarea name="msg" placeholder="{esc(compose_hint)}" required></textarea>
              <div class="row">
                <span class="meta">消息经企微发到客户微信；窗口外可能失败</span>
                <button class="btn primary" type="submit" style="margin-left:auto">
                  {esc(compose_btn)}</button>
              </div>
            </form>
          </div>
        </div>
        <script>var b=document.getElementById('chatBody');
          if(b) b.scrollTop=b.scrollHeight;</script>"""

    err_html = (f'<div class="errbox">{esc(err)}</div>' if err else "")
    ok_html = (f'<div class="okbox" style="background:#e8f5e9;border:1px solid #a5d6a7;'
               f'padding:10px 14px;border-radius:6px;margin-bottom:12px">{esc(ok)}</div>'
               if ok else "")
    content = f"""
    <div class="meta" style="margin-bottom:12px">左侧选会话 · 右侧对话 · 人工接管 {taken_n} 个
      （接管后 AI 静默，由您直接服务客户）</div>
    {err_html}{ok_html}
    <div class="session-layout">
      <div class="session-list">{list_html}</div>
      {chat_html}
    </div>
    """
    return _layout(t, "会话接管", "左侧列表 · 右侧直接对话", "sessions", content,
                   alert_badge=0, refresh=30)


# ---------- N4 手动补录 ----------

def _build_manual_metrics(metric_type: str, value1: str, value2: str,
                         unit: str, context: str,
                         measured_at: str) -> list | None:
    """把工作台手动补录表单构造为归一化指标 dict 列表（结构同 NormalizedMetric.vars()）。

    数值非法返回 None（调用方提示重填）。血压拆 sys/dia 两条。
    """
    try:
        v1 = float(value1)
    except (TypeError, ValueError):
        return None
    u = (unit or "").strip()
    ma = measured_at.strip() if measured_at else None
    if metric_type == "blood_pressure":
        try:
            v2 = float(value2)
        except (TypeError, ValueError):
            return None
        bp = u or "mmHg"
        return [
            {"type": "blood_pressure_sys", "value": v1, "unit": bp,
             "raw_value": v1, "raw_unit": bp, "context": None, "measured_at": ma},
            {"type": "blood_pressure_dia", "value": v2, "unit": bp,
             "raw_value": v2, "raw_unit": bp, "context": None, "measured_at": ma},
        ]
    return [{"type": metric_type, "value": v1, "unit": u,
             "raw_value": v1, "raw_unit": u, "context": (context or None),
             "measured_at": ma}]


def _render_manual(t: str, uid: str, msg, err: str = "") -> str:
    esc = html.escape
    bj = msg.created_at.replace(tzinfo=timezone.utc).astimezone(
        timezone(timedelta(hours=8)))
    default_dt = bj.strftime("%Y-%m-%dT%H:%M")
    err_html = (f'<div class="errbox">{esc(err)}</div>' if err else "")
    content = f"""
    <a class="view" href="/workbench/client?t={esc(t)}&u={esc(uid)}">← 返回档案</a>
    <div class="card"><h2>手动补录</h2>
      <div class="rec"><div class="rtop">
        <span class="rtime">{_fmt_bj(msg.created_at, '%Y-%m-%d %H:%M')}</span>
        <span class="rraw">{esc(msg.content)}</span></div></div>
      {err_html}
      <form method="post" action="/workbench/manual?t={esc(t)}">
        <input type="hidden" name="u" value="{esc(uid)}">
        <input type="hidden" name="mid" value="{msg.id}">
        <div class="kv">
          <div class="it" style="min-width:200px"><b>指标类型</b>
            <select name="metric_type" id="mt" onchange="onType()">
              <option value="blood_glucose">血糖</option>
              <option value="weight">体重</option>
              <option value="heart_rate">心率</option>
              <option value="sleep_duration">睡眠时长</option>
              <option value="body_temperature">体温</option>
              <option value="blood_pressure">血压</option>
              <option value="other">其他</option>
            </select>
          </div>
          <div class="it" style="min-width:120px"><b>单位</b>
            <input name="unit" id="unit" value="mmol/L" size="8"></div>
          <div class="it" id="ctxwrap" style="min-width:140px;display:none"><b>上下文（血糖）</b>
            <select name="context">
              <option value="">—</option>
              <option value="fasting">空腹</option>
              <option value="postprandial">餐后</option>
              <option value="random">随机</option>
            </select>
          </div>
        </div>
        <div class="kv" style="margin-top:10px">
          <div class="it" id="v1wrap" style="min-width:170px"><b>数值</b>
            <input name="value1" id="v1" value="" size="10"> <span id="unit1">mmol/L</span></div>
          <div class="it" id="v2wrap" style="min-width:170px;display:none"><b>舒张压</b>
            <input name="value2" id="v2" value="" size="10"> mmHg</div>
        </div>
        <div class="kv" style="margin-top:10px">
          <div class="it" style="min-width:240px"><b>测量时间（北京时间）</b>
            <input type="datetime-local" name="measured_at" value="{esc(default_dt)}"></div>
        </div>
        <div style="margin-top:14px">
          <button class="btn primary" type="submit">确认补录</button>
        </div>
        <div class="meta" style="margin-top:10px">补录记录将标记 source=manual，与 AI 自动提取区分、可审计</div>
      </form>
    </div>
    <script>
    var UNIT = {{"blood_glucose":"mmol/L","weight":"kg","heart_rate":"次/分","sleep_duration":"小时","body_temperature":"℃","blood_pressure":"mmHg","other":""}};
    function onType() {{
      var mt = document.getElementById("mt").value;
      var u = UNIT[mt] || "";
      document.getElementById("unit").value = u;
      document.getElementById("unit1").textContent = u;
      document.getElementById("v2wrap").style.display = (mt==="blood_pressure") ? "" : "none";
      document.getElementById("ctxwrap").style.display = (mt==="blood_glucose") ? "" : "none";
    }}
    </script>
    """
    return _layout(t, "手动补录", esc(_mask_uid(uid)), "clients", content,
                   alert_badge=0)


# ---------- N5 月报草稿渲染 ----------

def _this_month() -> str:
    from datetime import datetime, timezone, timedelta
    return datetime.now(timezone(timedelta(hours=8))).strftime("%Y-%m")


def _remaining_str(draft) -> str:
    """24h 倒计时剩余文字。截止与逾期天数同一函数（created_at + 24 小时）。"""
    from shared.utils.workbench_foundation import remaining_hours_text
    return remaining_hours_text(getattr(draft, "created_at", None))


def _client_label(client_map: dict, client_id: int) -> str:
    c = client_map.get(client_id)
    if c is None:
        return str(client_id)
    return _display_name(c)


def _render_reports(t, drafts, client_map, pending_n, err: str = "") -> str:
    esc = html.escape
    clients = list(client_map.values())
    opts = "".join(
        f'<option value="{c.id}">{esc(_display_name(c))}</option>'
        for c in clients) or '<option value="">（无客户）</option>'
    err_html = (f'<div class="errbox">{esc(err)}</div>' if err else "")
    gen_form = f"""
    <div class="card"><h2>生成月报草稿</h2>
      <form method="post" action="/workbench/reports/generate?t={esc(t)}" class="kv">
        <div class="it"><b>客户</b><select name="client_id">{opts}</select></div>
        <div class="it"><b>月份</b><input name="period" value="{_this_month()}" size="8"></div>
        <div class="it"><button class="btn primary" type="submit">生成草稿</button></div>
      </form>
      <div class="meta">依据客户当月打卡与告警自动聚合，生成后进入待审队列（24h 内需审核，超时仅提示、不自动处理）</div>
    </div>"""
    if drafts:
        rows = ""
        for d in drafts:
            st_cls = {"draft": "amber", "approved": "green",
                      "rejected": "red", "sent": "green"}.get(d.status, "")
            st_lbl = report_draft_status_label(d.status)
            row_cls = ' class="pending"' if d.status == "draft" else ""
            rows += (f"<tr{row_cls}>"
                     f'<td>{esc(_client_label(client_map, d.client_id))}</td>'
                     f"<td>{esc(d.period)}</td>"
                     f'<td><span class="st {st_cls}">{st_lbl}</span></td>'
                     f"<td>{esc(_remaining_str(d))}</td>"
                     f'<td><a class="view" href="/workbench/report?t={esc(t)}&rid={d.id}">预览/审核</a></td>'
                     f"</tr>")
        table = (f'<table><thead><tr><th>客户</th><th>月份</th><th>状态</th>'
                 f'<th>倒计时</th><th>操作</th></tr></thead><tbody>{rows}</tbody></table>')
    else:
        table = '<p class="empty">暂无月报草稿，先在上方生成</p>'
    content = f"""
    <div class="meta">待审核草稿 <b data-metric="monthly-pending">{pending_n}</b> 份（24h 倒计时内需处理）</div>
    {err_html}
    {gen_form}
    <div class="card"><h2 data-metric="monthly-queue" data-count="{len(drafts)}">草稿队列（{len(drafts)}）</h2>{table}</div>
    """
    return _layout(t, "月报草稿审核", "HITL 闸门：预览/编辑/确认/驳回", "reports",
                   content, alert_badge=0, report_badge=pending_n)


def _render_report(t, draft, client, err: str = "") -> str:
    esc = html.escape
    label = _display_name(client) if client else str(draft.client_id)
    data = draft.content or {}
    stats = data.get("stats", [])
    summary = data.get("summary_text", "")
    degraded = data.get("degraded", False)
    watermark = data.get("watermark", "")
    days_in_month = data.get("days_in_month", 0)
    wm_html = (
        f'<div style="background:#c0392b;color:#fff;padding:12px 16px;'
        f'border-radius:8px;margin:10px 0;font-weight:600">'
        f'{esc(watermark)}</div>') if degraded else ""
    alerts = data.get("alerts_count", 0)
    checkin = data.get("checkin_days", 0)
    total = data.get("total_records", 0)
    advisor_note = ""
    if "monthly_average_high" in (data.get("advisor_flags") or []):
        advisor_note = (
            '<div class="meta" style="margin:10px 0;padding:8px 12px;'
            'background:#fff6e5;border-radius:8px">'
            "顾问标记：月均血糖偏高（monthly_average_high）。"
            "只在审核页显示，不会写进发给客户的摘要。</div>")
    if stats:
        srows = ""
        for s in stats:
            srows += (f"<tr><td>{esc(s.get('label', ''))}</td>"
                      f"<td>{esc(str(s.get('unit', '')))}</td>"
                      f"<td>{s.get('count', 0)}</td>"
                      f"<td>{s.get('avg', 0)}</td>"
                      f"<td>{s.get('min', 0)}</td>"
                      f"<td>{s.get('max', 0)}</td>"
                      f"<td>{esc(s.get('context', ''))}</td></tr>")
        stable = (f'<table><thead><tr><th>指标</th><th>单位</th><th>次数</th>'
                  f'<th>均值</th><th>最小</th><th>最大</th><th>上下文</th></tr></thead>'
                  f'<tbody>{srows}</tbody></table>')
    else:
        stable = '<p class="empty">本月无结构化指标记录</p>'
    st_cls = {"draft": "amber", "approved": "green",
              "rejected": "red", "sent": "green"}.get(draft.status, "")
    st_lbl = report_draft_status_label(draft.status)
    err_html = (f'<div class="errbox">{esc(err)}</div>' if err else "")
    if draft.status == "draft":
        actions = f"""
        <form method="post" action="/workbench/report/approve?t={esc(t)}" style="margin-bottom:14px">
          <input type="hidden" name="rid" value="{draft.id}">
          <div style="margin:6px 0"><b>摘要（可编辑）</b></div>
          <textarea name="summary_text" rows="5" style="width:100%">{esc(summary)}</textarea>
          <div style="margin-top:10px"><button class="btn primary" type="submit">确认月报</button></div>
        </form>
        <form method="post" action="/workbench/report/reject?t={esc(t)}">
          <input type="hidden" name="rid" value="{draft.id}">
          <div style="margin:6px 0"><b>驳回原因</b></div>
          <textarea name="reason" rows="2" style="width:100%" placeholder="请填写驳回原因"></textarea>
          <div style="margin-top:10px"><button class="btn danger" type="submit">驳回</button></div>
        </form>"""
    else:
        extra = (": " + esc(draft.reject_reason)) if draft.reject_reason else ""
        actions = (f'<div class="meta">本草稿已 <b>{st_lbl}</b>{extra}，不可再编辑'
                   f'（确认后进入每日一屏「月报待发」，驳回需重新生成）</div>')
    content = f"""
    {wm_html}
    <a class="view" href="/workbench/reports?t={esc(t)}">← 返回草稿队列</a>
    <div class="card"><h2>月报草稿 · {esc(draft.period)}</h2>
      <div class="kv">
        <div class="it"><b>客户</b><span>{esc(label)}</span></div>
        <div class="it"><b>状态</b><span class="st {st_cls}">{st_lbl}</span></div>
        <div class="it"><b>打卡天数</b><span>{checkin} / {days_in_month} 天</span></div>
        <div class="it"><b>记录数</b><span>{total} 条</span></div>
        <div class="it"><b>告警</b><span>{alerts} 次</span></div>
        <div class="it"><b>倒计时</b><span>{esc(_remaining_str(draft))}</span></div>
      </div>
    </div>
    {err_html}
    {advisor_note}
    <div class="card"><h2>指标统计</h2>{stable}</div>
    <div class="card"><h2>审核与发布</h2>{actions}</div>
    """
    return _layout(t, "月报审核", f"{esc(label)} · {esc(draft.period)}", "reports",
                   content, alert_badge=0, report_badge=0)


def _this_monday() -> str:
    from shared.utils.weekly_report import week_monday
    return week_monday().strftime("%Y-%m-%d")


def _render_weekly(t, drafts, client_map, pending_n, err: str = "") -> str:
    esc = html.escape
    clients = list(client_map.values())
    opts = "".join(
        f'<option value="{c.id}">{esc(_display_name(c))}</option>'
        for c in clients) or '<option value="">（无客户）</option>'
    err_html = (f'<div class="errbox">{esc(err)}</div>' if err else "")
    gen_form = f"""
    <div class="card"><h2>生成周报短草稿</h2>
      <form method="post" action="/workbench/weekly/generate?t={esc(t)}" class="kv">
        <div class="it"><b>客户</b><select name="client_id">{opts}</select></div>
        <div class="it"><b>周一</b><input name="period" value="{_this_monday()}" size="12"></div>
        <div class="it"><button class="btn primary" type="submit">生成草稿</button></div>
      </form>
      <div class="meta">仅当该周有打卡才生成三五行汇总；无打卡不建草稿。确认后进入待推送（发客户放每日一屏）。</div>
    </div>"""
    if drafts:
        rows = ""
        for d in drafts:
            st_cls = {"draft": "amber", "approved": "green",
                      "rejected": "red", "sent": "green"}.get(d.status, "")
            st_lbl = report_draft_status_label(d.status)
            row_cls = ' class="pending"' if d.status == "draft" else ""
            rows += (f"<tr{row_cls}>"
                     f'<td>{esc(_client_label(client_map, d.client_id))}</td>'
                     f"<td>{esc(d.period)}</td>"
                     f'<td><span class="st {st_cls}">{st_lbl}</span></td>'
                     f'<td><a class="view" href="/workbench/weekly/view?t={esc(t)}&rid={d.id}">预览</a></td>'
                     f"</tr>")
        table = (f'<table><thead><tr><th>客户</th><th>周一</th><th>状态</th>'
                 f'<th>操作</th></tr></thead><tbody>{rows}</tbody></table>')
    else:
        table = '<p class="empty">暂无周报草稿</p>'
    content = f"""
    <div class="meta">待审周报 <b data-metric="weekly-pending">{pending_n}</b> 份（有打卡客户才生成）</div>
    {err_html}
    {gen_form}
    <div class="card"><h2 data-metric="weekly-queue" data-count="{len(drafts)}">周报队列（{len(drafts)}）</h2>{table}</div>
    """
    return _layout(t, "周报短草稿", "有打卡才生成 · 扫一眼再发", "weekly",
                   content, alert_badge=0)


def _render_weekly_view(t, draft, client, err: str = "") -> str:
    esc = html.escape
    label = _display_name(client) if client else str(draft.client_id)
    data = draft.content or {}
    st_cls = {"draft": "amber", "approved": "green",
              "rejected": "red"}.get(draft.status, "")
    st_lbl = report_draft_status_label(draft.status)
    err_html = (f'<div class="errbox">{esc(err)}</div>' if err else "")
    if draft.status == "draft":
        actions = f"""
        <form method="post" action="/workbench/weekly/approve?t={esc(t)}" style="margin-bottom:14px">
          <input type="hidden" name="rid" value="{draft.id}">
          <div style="margin:6px 0"><b>短文（可编辑）</b></div>
          <textarea name="summary" rows="6" style="width:100%">{esc(draft.summary or "")}</textarea>
          <div style="margin-top:10px"><button class="btn primary" type="submit">确认周报</button></div>
        </form>
        <form method="post" action="/workbench/weekly/reject?t={esc(t)}">
          <input type="hidden" name="rid" value="{draft.id}">
          <div style="margin:6px 0"><b>驳回原因</b></div>
          <textarea name="reason" rows="2" style="width:100%" placeholder="请填写驳回原因"></textarea>
          <div style="margin-top:10px"><button class="btn danger" type="submit">驳回</button></div>
        </form>"""
    else:
        extra = (": " + esc(draft.reject_reason)) if draft.reject_reason else ""
        actions = (f'<div class="meta">本草稿已 <b>{st_lbl}</b>{extra}</div>'
                   f'<pre style="white-space:pre-wrap">{esc(draft.summary or "")}</pre>')
    content = f"""
    <a class="view" href="/workbench/weekly?t={esc(t)}">← 返回周报队列</a>
    {err_html}
    <div class="card"><h2>周报 · {esc(draft.period)}</h2>
      <div class="kv">
        <div class="it"><b>客户</b><span>{esc(label)}</span></div>
        <div class="it"><b>状态</b><span class="st {st_cls}">{st_lbl}</span></div>
        <div class="it"><b>打卡</b><span>{data.get("checkins", 0)} 次</span></div>
      </div>
    </div>
    <div class="card"><h2>审核</h2>{actions}</div>
    """
    return _layout(t, "周报预览", f"{esc(label)} · {esc(draft.period)}", "weekly",
                   content, alert_badge=0)


def _render_advice(t, drafts, clients, client_by_id=None,
                   err: str = "", ok: str = "") -> str:
    esc = html.escape
    client_by_id = client_by_id or {}
    clients_list = list(clients.values())
    opts = "".join(
        f'<option value="{c.id}">{esc(_display_name(c))}</option>'
        for c in clients_list) or '<option value="">（无客户）</option>'
    err_html = (f'<div class="errbox">{esc(err)}</div>' if err else "")
    ok_html = (f'<div class="okbox" style="background:#e8f5e9;border:1px solid #a5d6a7;'
               f'padding:10px 14px;border-radius:6px;margin-bottom:12px">{esc(ok)}</div>'
               if ok else "")
    gen_form = f"""
    <div class="card"><h2>生成沟通策略草稿</h2>
      <form method="post" action="/workbench/advice/generate?t={esc(t)}" class="kv">
        <div class="it"><b>客户</b><select name="client_id">{opts}</select></div>
        <div class="it"><b>触发</b>
          <select name="trigger">
            <option value="manual">手动</option>
            <option value="new_data">有新数据</option>
            <option value="missed_dose">漏服/依从</option>
            <option value="abnormal_vital">异常反馈</option>
            <option value="interval_care">间隔关怀</option>
            <option value="report_ready">报告待审（不自动发）</option>
          </select>
        </div>
        <div class="it"><button class="btn primary" type="submit">生成草稿</button></div>
      </form>
      <div class="meta">基于近窗真实档案；<b>默认不发送</b>。报告类只提示，由营养师决定是否发、何时发。
        可「已用 / 稍后 / 忽略」。定时任务每日 10:00 也会按优先级补生成。</div>
    </div>"""
    if drafts:
        rows = ""
        for d in drafts:
            c = clients.get(d.external_userid)
            label = _display_name(c, d.external_userid)
            k = advice_kind_label(d.kind)
            st = advice_status_label(d.status)
            preview = (d.draft_text or "")[:180]
            rows += (
                f"<tr>"
                f"<td>{esc(label)}</td>"
                f"<td>{esc(k)}</td>"
                f"<td>{esc(st)}</td>"
                f"<td style='max-width:200px'>{esc((d.user_text or '')[:60])}</td>"
                f"<td style='max-width:280px;white-space:pre-wrap'>{esc(preview)}</td>"
                f"<td>{_fmt_bj(d.created_at)}</td>"
                f"<td>"
                f'<a class="view" href="/workbench/advice/view?t={esc(t)}&rid={d.id}">查看</a> '
                f'<form method="post" action="/workbench/advice/used?t={esc(t)}" '
                f'style="display:inline">'
                f'<input type="hidden" name="rid" value="{d.id}">'
                f'<button class="btn" type="submit">已用</button></form> '
                f'<form method="post" action="/workbench/advice/later?t={esc(t)}" '
                f'style="display:inline">'
                f'<input type="hidden" name="rid" value="{d.id}">'
                f'<button class="btn" type="submit">稍后</button></form> '
                f'<form method="post" action="/workbench/advice/discard?t={esc(t)}" '
                f'style="display:inline">'
                f'<input type="hidden" name="rid" value="{d.id}">'
                f'<button class="btn danger" type="submit">忽略</button></form>'
                f"</td></tr>")
        table = (f'<table><thead><tr><th>客户</th><th>类型</th><th>状态</th>'
                 f'<th>触发/原话</th><th>草稿摘要</th><th>时间</th><th>操作</th>'
                 f'</tr></thead><tbody>{rows}</tbody></table>')
    else:
        table = '<p class="empty">暂无待查阅的话术/策略草稿</p>'
    content = f"""
    <div class="meta">问答备查 + 沟通策略；<b>不进必须处理待办</b>，也不自动发给客户。
      顾问在微信里照常回；需要时打开草稿改完自己发。</div>
    {err_html}{ok_html}
    {gen_form}
    <div class="card"><h2 data-metric="advice-pending" data-count="{len(drafts)}">待查阅（{len(drafts)}）</h2>{table}</div>
    """
    return _layout(t, "话术草稿", "策略 + 备查 · 默认不发送", "advice",
                   content, alert_badge=0)


def _render_advice_view(t, draft, client, ok: str = "", err: str = "") -> str:
    esc = html.escape
    label = _display_name(client) if client else str(draft.client_id)
    kind_lbl = advice_kind_label(draft.kind)
    st_lbl = advice_status_label(draft.status)
    err_html = (f'<div class="errbox">{esc(err)}</div>' if err else "")
    ok_html = (f'<div class="okbox" style="background:#e8f5e9;border:1px solid #a5d6a7;'
               f'padding:10px 14px;border-radius:6px;margin-bottom:12px">{esc(ok)}</div>'
               if ok else "")
    open_actions = ""
    if draft.status in ("pending", "later"):
        open_actions = f"""
        <form method="post" action="/workbench/advice/used?t={esc(t)}" style="display:inline">
          <input type="hidden" name="rid" value="{draft.id}">
          <button class="btn primary" type="submit">已用（改完已发/已参考）</button>
        </form>
        <form method="post" action="/workbench/advice/later?t={esc(t)}" style="display:inline;margin-left:8px">
          <input type="hidden" name="rid" value="{draft.id}">
          <button class="btn" type="submit">稍后</button>
        </form>
        <form method="post" action="/workbench/advice/discard?t={esc(t)}" style="display:inline;margin-left:8px">
          <input type="hidden" name="rid" value="{draft.id}">
          <button class="btn danger" type="submit">忽略</button>
        </form>"""
    content = f"""
    <a class="view" href="/workbench/advice?t={esc(t)}">← 返回列表</a>
    {err_html}{ok_html}
    <div class="card"><h2>{esc(kind_lbl)} · {esc(label)}</h2>
      <div class="kv">
        <div class="it"><b>状态</b><span>{esc(st_lbl)}</span></div>
        <div class="it"><b>触发</b><span>{esc(draft.user_text or '')}</span></div>
        <div class="it"><b>时间</b><span>{_fmt_bj(draft.created_at)}</span></div>
      </div>
      <div class="meta" style="margin:10px 0">默认不发送；报告相关由营养师决定是否发、何时发。</div>
      <pre id="advice-draft" style="white-space:pre-wrap;background:#f7f7f8;padding:12px;
        border-radius:6px">{esc(draft.draft_text or "")}</pre>
      <div style="margin-top:12px">
        <button class="btn" type="button"
          onclick="navigator.clipboard.writeText(document.getElementById('advice-draft').innerText)">复制全文</button>
        {open_actions}
      </div>
    </div>
    """
    return _layout(t, "草稿详情", f"{esc(kind_lbl)} · {esc(label)}", "advice",
                   content, alert_badge=0)


# ---------- 今日跟进（事实五组） ----------

def _followup_outcome_html(outcome) -> str:
    esc = html.escape
    if not outcome:
        return ""
    if outcome.get("ok"):
        return (
            '<p class="meta" style="color:var(--green);font-weight:700">'
            "已发出。客户会看到下面这段。</p>"
            '<pre class="final-copy" style="white-space:pre-wrap;background:#f7f7f8;'
            'padding:8px;border-radius:6px">'
            f'{esc(outcome.get("text") or "")}</pre>'
        )
    return (
        '<p class="meta" style="color:var(--red);font-weight:700">未发出。</p>'
        f'<p class="meta">原因：{esc(outcome.get("reason") or "未发出")}</p>'
    )


def _missed_followup_card(t: str, it, *, outcome, record_href: str,
                          chip: str) -> str:
    """今日未吃一行。文案预览在发送窗外面；打开窗口不发；确认才发。"""
    from ai_platform.shadow.today_queue import (
        format_bj, followup_trail_text, missed_revisit_draft,
    )
    esc = html.escape
    draft = missed_revisit_draft(it.plan_title, it.item_names)
    uid = esc(it.external_userid)
    tok = _url_escape(t)
    opened = outcome is not None
    open_attr = ' data-open="1" open' if opened else ""
    wid = "followup-window" if opened else f"followup-window-{uid}"
    hint = "" if opened else '<p class="meta">打开这个窗口还没有发给客户。</p>'
    send_form = ""
    if not (outcome and outcome.get("ok")):
        send_form = f"""
        <form method="post" action="/workbench/dashboard/followup-send?t={tok}">
          <input type="hidden" name="u" value="{uid}">
          <p class="meta">可改文案。不改就按上面的预览发出。不点确认不会发给客户。</p>
          <textarea name="draft" rows="3" style="width:100%">{esc(draft)}</textarea>
          <div style="margin-top:8px">
            <button class="btn primary" type="submit">确认发出</button>
          </div>
        </form>"""
    if it.followup_text:
        line = followup_trail_text(
            it.followup_kind, format_bj(it.followup_at), it.followup_text)
        trail = f'<div class="meta followup-trail">{esc(line)}</div>'
    else:
        trail = '<div class="meta">尚未跟进</div>'
    missed_at = ""
    if it.last_missed_at:
        missed_at = f'<div class="meta">最近一次未吃：{esc(format_bj(it.last_missed_at))}</div>'
    return f"""
                <div class="scard" id="q-missed-{uid}" data-state="missed"
                     style="border-left:4px solid var(--red)">
                  <div class="shead"><b>{esc(it.name)}</b>
                    <span class="st red">今日未吃</span>
                    {chip}</div>
                  <div class="meta">方案：<b>{esc(it.plan_title)}</b></div>
                  {missed_at}{trail}
                  <div class="meta">跟进草稿（不会自动发给客户）</div>
                  <div class="meta">将发出的文案</div>
                  <pre class="final-copy" style="white-space:pre-wrap;background:#f7f7f8;
                    padding:8px;border-radius:6px">{esc(draft)}</pre>
                  <details class="fold" id="{wid}"{open_attr}>
                    <summary>打开发送窗</summary>
                    <div class="body">
                      {hint}
                      <pre class="final-copy" style="white-space:pre-wrap;background:#f7f7f8;
                        padding:8px;border-radius:6px">{esc(draft)}</pre>
                      {_followup_outcome_html(outcome)}
                      {send_form}
                    </div>
                  </details>
                  <form method="post" action="/workbench/dashboard/followup-note?t={tok}"
                        style="margin-top:8px">
                    <input type="hidden" name="u" value="{uid}">
                    <label class="f">备注（不会发给客户）</label>
                    <textarea name="draft" rows="2" style="width:100%">{esc(draft)}</textarea>
                    <div style="margin-top:8px">
                      <button class="btn" type="submit">留下次跟（不发给客户）</button>
                      <a class="view" href="{esc(record_href)}">看记录</a>
                    </div>
                  </form>
                </div>"""


def _render_today_followup(t, queue, followup_uid: str = "",
                           followup_outcome=None) -> str:
    """一屏五组。空组显示 0。催办和未吃跟进都是先预览，确认后才发。"""
    from ai_platform.shadow.today_queue import (
        GROUPS, empty_today_queue, row_state,
    )
    esc = html.escape
    if queue is None:
        queue = empty_today_queue()

    def _chip(group: str) -> str:
        state_key, state_label = row_state(group)
        return (f'<span class="qstate" data-state="{esc(state_key)}">'
                f'{esc(state_label)} <span class="qkey">{esc(state_key)}</span></span>')

    bits = []
    for key, full, short in GROUPS:
        n = queue.count(key)
        state_key, _state_label = row_state(key)
        bits.append(
            f'<a class="view" data-state="{esc(state_key)}" href="#group-{key}">'
            f'{esc(short)} <b>{n}</b> '
            f'<span class="qkey">{esc(state_key)}</span></a>')
    summary = " · ".join(bits)

    def _record_link(uid: str) -> str:
        return f'/workbench/client?{_adv_q(t, u=uid)}#sec-adh'

    def _when(dt) -> str:
        return _fmt_bj(dt, "%m-%d %H:%M")

    sections = []
    for key, full, _short in GROUPS:
        rows = list(queue.groups.get(key) or [])
        body = ""
        if key == "due" and rows:
            rep = next((it for it in rows if it.in_48h), rows[0])
            cards = []
            for it in rows:
                checked = " checked" if it.in_48h else ""
                win_cls = "green" if it.in_48h else "amber"
                uid = esc(it.external_userid)
                cards.append(f"""
                <div class="scard" id="q-due-{uid}" data-state="pending">
                  <div class="shead">
                    <label style="display:flex;gap:8px;align-items:center">
                      <input form="batch-plan-form" type="checkbox" name="u"
                        value="{uid}"{checked}>
                      <b>{esc(it.name)}</b>
                    </label>
                    <span class="badge">该催办</span>
                    {_chip("due")}
                    <span class="st {win_cls}">{esc(it.window_label)}</span>
                  </div>
                  <div class="meta">方案：<b>{esc(it.plan_title)}</b></div>
                  <div class="meta" style="margin-top:4px">将发出的文案</div>
                  <pre class="final-copy" style="white-space:pre-wrap;background:#f7f7f8;
                    padding:8px;border-radius:6px">{esc(it.visible)}</pre>
                  <form method="post" action="/workbench/dashboard/plan-confirm?{_adv_q(t)}"
                        style="margin-top:8px">
                    <input type="hidden" name="u" value="{uid}">
                    <textarea name="draft" rows="2" style="width:100%">{esc(it.head)}</textarea>
                    <div class="meta">不改头句则按上方文案发出。菜单含「已吃 / 未吃」，尾注：{esc(it.tail)}。不点确认不会发。</div>
                    <div style="margin-top:8px">
                      <button class="btn primary" type="submit">确认催办</button>
                      <a class="view" href="{_record_link(it.external_userid)}">看记录</a>
                    </div>
                  </form>
                </div>""")
            body = f"""
            <form id="batch-plan-form" method="post"
                  action="/workbench/dashboard/batch-plan-confirm?{_adv_q(t)}">
              <div class="meta">勾选同为「方案打卡且该催」的客户，一次确认。
                某人窗外或发送失败不影响其他人，失败原因逐条显示。
                逐条确认是每人一次提交；这里勾选后只提交一次。</div>
              <label class="f">统一改写（可空。填写后每条须含该客户方案名或产品名）</label>
              <textarea name="rewrite" rows="2" style="width:100%"
                placeholder="留空则各用自己的催办话术，空话术兜底方案名"></textarea>
              <div class="meta" style="margin-top:6px">代表预览</div>
              <pre style="white-space:pre-wrap;background:#f7f7f8;padding:8px;
                border-radius:6px">{esc(rep.visible)}</pre>
              <div style="margin-top:8px">
                <button class="btn primary" type="submit">批量确认发出</button>
              </div>
            </form>
            {''.join(cards)}"""
        elif key == "awaiting":
            cards = []
            for it in rows:
                state = "今日依从不明" if it.adherence == "unknown" else "24h 内未打卡"
                until = f" · 窗至 {_when(it.window_until)}" if it.window_until else ""
                sent = ""
                if it.last_nudge_text:
                    sent = (f'<pre style="white-space:pre-wrap;background:#f7f7f8;'
                            f'padding:8px;border-radius:6px">{esc(it.last_nudge_text)}</pre>')
                cards.append(f"""
                <div class="scard" id="q-awaiting-{esc(it.external_userid)}" data-state="awaiting">
                  <div class="shead"><b>{esc(it.name)}</b>
                    <span class="badge">待客户回复</span>
                    {_chip("awaiting")}
                    <span class="st amber">{esc(state)}{until}</span></div>
                  <div class="meta">方案：<b>{esc(it.plan_title)}</b> · {esc(it.window_label)}</div>
                  {sent}
                  <div style="margin-top:8px">
                    <a class="view" href="{_record_link(it.external_userid)}">看记录</a>
                  </div>
                </div>""")
            body = "".join(cards)
        elif key == "expired":
            cards = []
            for it in rows:
                cards.append(f"""
                <div class="scard" id="q-expired-{esc(it.external_userid)}" data-state="timed-out">
                  <div class="shead"><b>{esc(it.name)}</b>
                    <span class="badge">已超时</span>
                    {_chip("expired")}</div>
                  <div class="meta">方案：<b>{esc(it.plan_title)}</b>
                    · 窗已于 {_when(it.window_until)} 关闭，客户未打卡</div>
                  <div style="margin-top:8px">
                    <a class="view" href="{_record_link(it.external_userid)}">看记录</a>
                  </div>
                </div>""")
            body = "".join(cards)
        elif key == "taken":
            cards = []
            for it in rows:
                cards.append(f"""
                <div class="scard" id="q-taken-{esc(it.external_userid)}" data-state="checked-in">
                  <div class="shead"><b>{esc(it.name)}</b>
                    <span class="st green">今日已吃</span>
                    {_chip("taken")}</div>
                  <div class="meta">方案：<b>{esc(it.plan_title)}</b></div>
                  <a class="view" href="{_record_link(it.external_userid)}">看记录</a>
                </div>""")
            body = "".join(cards)
        elif key == "missed":
            cards = []
            matched = False
            for it in rows:
                this = None
                if (followup_outcome is not None
                        and it.external_userid == followup_uid):
                    this = followup_outcome
                    matched = True
                cards.append(_missed_followup_card(
                    t, it, outcome=this, chip=_chip("missed"),
                    record_href=_record_link(it.external_userid)))
            if followup_outcome is not None and not matched:
                cards.insert(0, f"""
                <div class="scard" id="followup-unmatched">
                  <details class="fold" id="followup-window" data-open="1" open>
                    <summary>打开发送窗</summary>
                    <div class="body">{_followup_outcome_html(followup_outcome)}</div>
                  </details>
                </div>""")
            body = "".join(cards)
        if not body:
            body = '<p class="empty">0</p>'
        extra = ""
        if key == "missed":
            extra = ' style="border-left:4px solid var(--red)"'
        sections.append(f"""
        <section id="group-{key}"{extra}>
          <h3 style="margin:14px 0 8px">{esc(full)} <span class="badge">{len(rows)}</span></h3>
          {body}
        </section>""")
    return f"""
    <div class="card" id="today-queue">
      <h2 style="margin-top:0">今日跟进</h2>
      <div class="meta" id="today-queue-summary" style="margin-bottom:8px">{summary}</div>
      <div class="meta">按方案打卡事实分组，打开本页即重算。催办须点确认才发给客户。
        今日已吃不会留在该催；窗未关显示为待回复，不另开一条打卡。</div>
      {''.join(sections)}
    </div>"""


# ---------- 今日任务首屏 ----------

def _render_today_tasks(t, rows, stats, kind_label,
                        weekly_rows, monthly_rows,
                        pending_reports, pending_reviews,
                        routine, exceptions,
                        msg: str = "", err: str = "",
                        now_task=None, now_why: str = "",
                        queue=None, followup_uid: str = "",
                        followup_outcome=None,
                        solar_digest=None) -> str:
    esc = html.escape
    msg_html = (f'<div class="okbox" style="background:#e8f5e9;border:1px solid #a5d6a7;'
                f'padding:10px 14px;border-radius:6px;margin-bottom:12px">{esc(msg)}</div>'
                if msg else "")
    err_html = (f'<div class="errbox">{esc(err)}</div>' if err else "")
    date_s = esc(stats.get("task_date") or "")
    open_n = len(rows)

    # —— 主区：现在先做一条，其余折叠 ——
    def _task_card(task, c, eligible, reason, *, hero: bool) -> str:
        label = _display_name(c, task.external_userid)
        k_lbl = task_kind_label(task.kind)
        st = "稍后" if task.status == "later" else "待决"
        win = ('<span class="st green">可催</span>' if (task.can_nudge and eligible)
               else ('<span class="st amber">窗口外</span>' if task.can_nudge
                     else '<span class="st">仅审批</span>'))
        draft = task.draft_text or ""
        confirm_lbl = "确认催促" if task.can_nudge else "确认已处理"
        disabled = " disabled" if (task.can_nudge and not eligible) else ""
        title_attr = esc(reason) if (task.can_nudge and not eligible) else ""
        head = ""
        if hero:
            head = (f'<h2 style="margin-top:0">现在先做这条</h2>'
                    f'<div class="meta" style="margin-bottom:8px">{esc(now_why)}</div>')
        return f"""
            <div class="card" id="{"now-task" if hero else ""}" style="margin-bottom:10px">
              {head}
              <div class="kv">
                <div class="it"><b>{esc(label)}</b>
                  <span class="badge">{esc(k_lbl)}</span>
                  <span class="meta">{esc(st)}</span> {win}</div>
              </div>
              <div style="margin:6px 0;font-weight:600">{esc(task.title)}</div>
              <div class="meta" style="white-space:pre-wrap">{esc((task.detail or '')[:240])}</div>
              <form method="post" action="/workbench/dashboard/task-confirm?{_adv_q(t)}"
                    style="margin-top:10px">
                <input type="hidden" name="rid" value="{task.id}">
                <textarea name="draft" rows="3" style="width:100%"
                  placeholder="参考话术（可改）">{esc(draft)}</textarea>
                <div style="margin-top:8px">
                  <button class="btn primary" type="submit"{disabled}
                    title="{title_attr}">{confirm_lbl}</button>
                  <button class="btn" type="submit"
                    formaction="/workbench/dashboard/task-later?{_adv_q(t)}">稍后</button>
                  <button class="btn danger" type="submit"
                    formaction="/workbench/dashboard/task-skip?{_adv_q(t)}">略过</button>
                </div>
              </form>
            </div>"""

    now_id = getattr(now_task, "id", None)
    now_row = next((r for r in rows if r[0].id == now_id), None) if now_id else None
    rest_rows = [r for r in rows if r[0].id != now_id]
    if rows and now_row:
        task_block = _task_card(*now_row, hero=True)
        if rest_rows:
            rest_html = "".join(_task_card(*r, hero=False) for r in rest_rows)
            task_block += (
                f'<details class="more-recs"><summary>还有 {len(rest_rows)} 条'
                f'</summary>{rest_html}</details>')
    elif rows:
        # 只剩报告类：不占「现在先做」催办位
        task_block = (
            '<div class="card"><p class="meta">今天没有要先催的事。'
            '下面是待你决定是否发、何时发的材料。</p></div>'
            + "".join(_task_card(*r, hero=False) for r in rows))
    else:
        task_block = '<div class="card"><p class="empty">今日暂无待决任务</p></div>'

    # —— 兼容旧例行/例外（折叠区，满足原验收文案）——
    if routine:
        rrows = ""
        for a, c, script, eligible, reason in routine:
            label = _display_name(c, a.external_userid)
            flag_lbl = alert_flag_label(a.flag)
            win = ('<span class="st green">可发</span>' if eligible
                   else f'<span class="st amber" title="{esc(reason)}">窗口外</span>')
            checked = " checked" if eligible else ""
            disabled = "" if eligible else " disabled"
            rrows += (
                f"<tr><td><input type='checkbox' name='aid' value='{a.id}'"
                f"{checked}{disabled}></td>"
                f"<td>{esc(label)}</td><td>{esc(flag_lbl)}</td><td>{win}</td>"
                f"<td style='max-width:240px;font-size:13px'>{esc(script[:100])}</td></tr>")
        routine_block = f"""
        <form method="post" action="/workbench/dashboard/batch-nudge?{_adv_q(t)}">
          <div class="card flush"><h2>例行催办（勾掉不想发的，其余一次发送）
            <span class="badge">{len(routine)}</span></h2>
            <div class="meta">仅「方案未吃 / 当日未打卡」。优先用上方「今日任务」逐条确认。</div>
            <table><thead><tr><th></th><th>客户</th><th>类型</th><th>窗口</th>
            <th>将发送</th></tr></thead><tbody>{rrows}</tbody></table>
            <div style="padding:12px 16px">
              <button class="btn primary" type="submit">发送所选催办</button>
            </div>
          </div>
        </form>"""
    else:
        routine_block = """
        <div class="card"><h2>例行催办</h2>
          <p class="empty">今日无需例行催办</p></div>"""

    if exceptions:
        erows = ""
        for a, c, eligible, reason in exceptions:
            label = _display_name(c, a.external_userid)
            flag_lbl = alert_flag_label(a.flag)
            crit = _is_redline_or_critical(a.flag)
            badge = ('<span class="badge red">须本人处理</span>' if crit
                     else '<span class="badge">例外</span>')
            erows += (
                f'<tr class="{"crit" if crit else ""}">'
                f"<td>{_fmt_bj(a.created_at)}</td><td>{esc(label)}</td>"
                f"<td>{esc(flag_lbl)} {badge}</td>"
                f'<td style="max-width:240px">{esc((a.detail or "")[:80])}</td>'
                f'<td><a class="view" href="/workbench/alerts?{_adv_q(t, status="open")}">'
                f"逐条处理 →</a></td></tr>")
        except_block = f"""
        <div class="card flush"><h2>例外 / 红线（不可批量）
          <span class="badge red">{len(exceptions)}</span></h2>
          <div class="meta">危急值与红线必须本人逐条看；不得勾选群发。</div>
          <table><thead><tr><th>时间</th><th>客户</th><th>类型</th><th>摘要</th>
          <th>操作</th></tr></thead><tbody>{erows}</tbody></table></div>"""
    else:
        except_block = """
        <div class="card"><h2>例外 / 红线</h2>
          <p class="empty">当前无待处理例外</p></div>"""

    # 材料待发（已确认周/月报）— 次要
    materials = ""
    if weekly_rows or monthly_rows:
        materials = f"""
        <div class="card"><h2>材料待发（可选）</h2>
          <div class="meta">周报 {len(weekly_rows)} · 月报 {len(monthly_rows)} ·
            月报草稿队列 {pending_reports} · 报告建议 {pending_reviews}。
            报告不会自动发，由你决定是否发、何时发。
            <a class="view" href="/workbench/weekly?{_adv_q(t)}">周报</a> ·
            <a class="view" href="/workbench/reports?{_adv_q(t)}">月报</a>
          </div>
        </div>"""

    follow_html = _render_today_followup(
        t, queue, followup_uid=followup_uid, followup_outcome=followup_outcome)
    solar_block = ""
    if solar_digest:
        solar_block = (
            "<div class=\"card\"><h2>节气留痕（绿）</h2>"
            f"<div class=\"meta\">今日 {int(solar_digest.get('green') or 0)} 条，"
            f"其中带贴士 {int(solar_digest.get('appended') or 0)} 条。"
            "只汇总，不逐条进待办。</div></div>"
        )
    content = f"""
    {msg_html}{err_html}
    {solar_block}
    {follow_html}
    <div class="scard" style="margin-bottom:12px">
      <div class="shead"><b>今日任务</b> <span class="badge">{open_n}</span>
        · {date_s}</div>
      <div class="meta">AI 读档案后给出要做什么；你只需<strong>确认催促 / 稍后 / 略过</strong>。
        默认不自动发给客户。曲线与档案在客户列表里核对。
        <form method="post" action="/workbench/dashboard/refresh?{_adv_q(t)}"
              style="display:inline;margin-left:8px">
          <button class="btn" type="submit">刷新任务</button>
        </form>
        <form method="post" action="/workbench/dashboard/push-bot?{_adv_q(t)}"
              style="display:inline;margin-left:8px">
          <button class="btn primary" type="submit">推送到企微</button>
        </form>
      </div>
    </div>
    {task_block}
    {except_block}
    {routine_block}
    {materials}
    """
    return _layout(t, "今日任务",
                   "AI 汇总 · 你做决定 · 确认后客服才催",
                   "dashboard", content, alert_badge=open_n, refresh=120,
                   report_badge=pending_reports, review_badge=pending_reviews)


def _render_dashboard(t, routine, exceptions, weekly_rows, monthly_rows,
                      pending_reports, pending_reviews,
                      msg: str = "", err: str = "") -> str:
    """兼容旧调用：转为空任务列表渲染。"""
    from ai_platform.shadow.daily_tasks import KIND_LABEL, beijing_today
    return _render_today_tasks(
        t, [], {"task_date": beijing_today(), "open": 0}, KIND_LABEL,
        weekly_rows, monthly_rows, pending_reports, pending_reviews,
        routine, exceptions, msg=msg, err=err)


def _render_report_reviews(t, pending, client_map, pending_n, err: str = "") -> str:
    esc = html.escape
    cards = []
    for r in pending:
        client = client_map.get(r.client_id)
        label = (_mask_uid(client.external_userid) if client
                 else f"client#{r.client_id}")
        body = esc(r.ai_comment or "")
        cards.append(f"""
        <div class="card">
          <div class="shead"><b>{esc(label)}</b>
            <span class="meta">{_fmt_bj(r.created_at)}</span></div>
          <div class="meta">{esc(r.raw_text)}</div>
          <form method="post" action="/workbench/report-reviews/confirm?t={esc(t)}">
            <input type="hidden" name="rid" value="{r.id}">
            <label class="f">建议正文（可改）</label>
            <textarea name="comment" rows="6" style="width:100%;font-size:13px;
              line-height:1.6;padding:10px;border:1px solid #ccc;border-radius:6px;
              box-sizing:border-box">{body}</textarea>
            <div style="margin-top:10px;display:flex;gap:8px">
              <button class="btn primary" type="submit">确认落档</button>
            </div>
          </form>
          <form method="post" action="/workbench/report-reviews/reject?t={esc(t)}"
                style="margin-top:8px">
            <input type="hidden" name="rid" value="{r.id}">
            <button class="btn" type="submit">不采纳</button>
          </form>
        </div>""")
    body_html = "".join(cards) or '<p class="empty">暂无待复核的报告建议</p>'
    err_html = f'<div class="errbox">{esc(err)}</div>' if err else ""
    content = f"""
    <div class="meta" style="margin-bottom:12px">
      待复核 {pending_n} 条 · AI 建议须顾问确认后才算正式档案解读
    </div>
    {err_html}
    {body_html}
    """
    return _layout(t, "报告建议复核", "体检报告 AI 建议 · 顾问确认落档",
                   "report-reviews", content, review_badge=pending_n)


# ---------- N6 知识库渲染 ----------

def _render_kb(t, items, err: str = "") -> str:
    from shared.config.settings import KB_CATEGORY_LABELS
    esc = html.escape
    aesc = lambda v: html.escape(v or "", quote=True)
    err_html = (f'<div class="errbox">{esc(err)}</div>' if err else "")
    add_options = "".join(
        f'<option value="{k}">{v}</option>' for k, v in KB_CATEGORY_LABELS.items())
    cards = []
    for it in items:
        cat_label = KB_CATEGORY_LABELS.get(it.category, it.category)
        edit_options = "".join(
            f'<option value="{k}"{" selected" if k == it.category else ""}>{v}</option>'
            for k, v in KB_CATEGORY_LABELS.items())
        cards.append(f"""
        <div class="scard"><div class="shead"><b>{esc(it.title)}</b>
          <span class="tag">{esc(cat_label)}</span>
          <span class="meta" style="margin-left:auto">{_fmt_bj(it.created_at)}</span></div>
          <form method="post" action="/workbench/kb/edit?t={esc(t)}" style="margin-top:8px">
            <input type="hidden" name="kid" value="{it.id}">
            <div class="kv">
              <div class="it" style="min-width:200px"><b>标题</b>
                <input name="title" size="22" value="{aesc(it.title)}"></div>
              <div class="it" style="min-width:200px"><b>分类</b>
                <select name="category">{edit_options}</select></div>
              <div class="it" style="min-width:160px"><b>标签</b>
                <input name="tags" size="16" value="{aesc(it.tags)}"></div>
            </div>
            <textarea name="content" rows="2" style="width:100%;margin-top:6px">{aesc(it.content)}</textarea>
            <div class="sact" style="margin-top:6px">
              <button class="btn" type="submit">保存</button>
              <form method="post" action="/workbench/kb/delete?t={esc(t)}" class="inline">
                <input type="hidden" name="kid" value="{it.id}">
                <button class="btn danger">删除</button></form>
            </div>
          </form></div>""")
    cards_html = "".join(cards) or '<p class="empty">暂无知识条目，先在上方添加</p>'
    content = f"""
    <a class="view" href="/workbench/dashboard?t={esc(t)}">← 返回工作台</a>
    {err_html}
    <div class="card"><h2>新增知识条目</h2>
      <form method="post" action="/workbench/kb/add?t={esc(t)}">
        <div class="kv">
          <div class="it" style="min-width:240px"><b>标题</b>
            <input name="title" size="28" placeholder="如：退费政策"></div>
          <div class="it" style="min-width:220px"><b>分类</b>
            <select name="category">{add_options}</select></div>
        </div>
        <div style="margin-top:10px"><b>内容</b>
          <textarea name="content" rows="4" style="width:100%" placeholder="知识正文…"></textarea></div>
        <div style="margin-top:10px"><b>标签</b>
          <input name="tags" size="40" placeholder="逗号分隔，如：退费,服务流程"></div>
        <div style="margin-top:10px"><button class="btn primary" type="submit">保存并入库</button></div>
        <div class="meta" style="margin-top:8px">受控内容优先：品牌合规/FAQ/高风险立场会优先命中并注入；
          通识类 LLM 自带、不鼓励入库。保存时自动计算本地 embedding 入库（M1 RAG 可复用检索）。
          tags 可填产品名（如 鱼油）备查；<b>当前不自动向客户推小知识</b>。</div>
      </form>
    </div>
    <div class="scards">{cards_html}</div>
    """
    return _layout(t, "知识库管理", "受控内容优先 · 条目 CRUD + 自动 embedding 入库", "kb",
                   content, alert_badge=0)


# ---------- N8 主动随访渲染 ----------

def _outreach_eligible(last) -> tuple[bool, str]:
    """48h 窗口判定（北京时间）：窗口内可主动发，外仅提示「等客户先发」"""
    from datetime import datetime, timezone, timedelta
    if last is None:
        return False, "尚无客户来消息，无法主动发起（等客户先发）"
    now = datetime.now(timezone.utc)
    last_utc = last.replace(tzinfo=timezone.utc)
    if (now - last_utc) > timedelta(hours=48):
        return False, "已超过 48h 窗口（企微限制，需等客户先发消息）"
    return True, ""


def _render_outreach(t, rows, err: str = "") -> str:
    esc = html.escape
    err_html = (f'<div class="errbox">{esc(err)}</div>' if err else "")
    cards = []
    for c, last in rows:
        masked = esc(_display_name(c))
        eligible, reason = _outreach_eligible(last)
        if last is None:
            last_str = "无记录"
        else:
            last_str = _fmt_bj(last)
        if eligible:
            badge = '<span class="badge human">可主动发</span>'
            form = f"""
            <form method="post" action="/workbench/outreach/send?t={esc(t)}" class="sendform">
              <input type="hidden" name="u" value="{esc(c.external_userid)}">
              <input type="hidden" name="open_kfid" value="{esc(c.open_kfid)}">
              <textarea name="msg" rows="2" placeholder="主动随访内容…"></textarea>
              <button class="btn primary" type="submit">发送</button>
            </form>"""
        else:
            badge = '<span class="badge red">窗口外</span>'
            form = f'<div class="meta">{esc(reason)}</div>'
        cards.append(
            f'<div class="scard{" taken" if eligible else ""}"><div class="shead">'
            f'<b>{masked}</b>{badge}<span class="meta" style="margin-left:auto">'
            f'最后来消息 {last_str}</span></div><div class="sact">{form}</div></div>')
    cards_html = "".join(cards) or '<p class="empty">暂无客户</p>'
    content = f"""
    <a class="view" href="/workbench/dashboard?t={esc(t)}">← 返回工作台</a>
    {err_html}
    <div class="meta" style="margin-bottom:12px">仅可在客户最后来消息 <b>48 小时内</b> 主动发起（企微硬性限制）；窗口外只能等客户先发。可发即出现发送框，不可发则明确提示。</div>
    <div class="scards">{cards_html}</div>
    """
    return _layout(t, "主动随访", "48h 窗口内直达客户", "outreach", content,
                   alert_badge=0)


# ---------- N9 回复质量标记渲染 ----------

def _render_quality(t, pending, resolved, ai_replies, err: str = "") -> str:
    esc = html.escape
    err_html = (f'<div class="errbox">{esc(err)}</div>' if err else "")
    pend_rows = []
    for q in pending:
        pend_rows.append(
            f'<tr><td>{esc(_mask_uid(q.external_userid))}</td>'
            f'<td>{esc(q.reason)}</td>'
            f'<td>{_fmt_bj(q.created_at)}</td>'
            f'<td><form method="post" action="/workbench/quality/resolve?t={esc(t)}" class="inline">'
            f'<input type="hidden" name="qid" value="{q.id}">'
            f'<button class="btn primary">已处理</button></form></td></tr>')
    pend_body = "".join(pend_rows) or (
        '<tr><td colspan="4" class="empty">无待复核标记</td></tr>')
    done_rows = []
    for q in resolved[:20]:
        rs = (q.resolved_at.strftime("%m-%d %H:%M")
              if q.resolved_at else "—")
        done_rows.append(
            f'<tr><td>{esc(_mask_uid(q.external_userid))}</td>'
            f'<td>{esc(q.reason)}</td><td>{esc(rs)}</td></tr>')
    done_body = "".join(done_rows) or (
        '<tr><td colspan="3" class="empty">暂无已处理</td></tr>')
    reply_opts = "".join(
        f'<option value="{m.id}">{esc(_mask_uid(m.external_userid))} · '
        f'{esc(m.content[:40])}</option>'
        for m in ai_replies) or '<option value="">（无 AI 回复）</option>'
    content = f"""
    <a class="view" href="/workbench/dashboard?t={esc(t)}">← 返回工作台</a>
    {err_html}
    <div class="meta" style="margin-bottom:12px">
      把觉得不对的助手回复收进这里，以后改提示词、补黄金集时直接用。
      <b>点一下不会立刻让 AI 变好</b>，但样本要靠日常随手记。
    </div>
    <div class="card"><h2>收入回复库</h2>
      <form method="post" action="/workbench/quality/flag?t={esc(t)}" class="kv">
        <div class="it" style="min-width:320px"><b>哪一句助手回复</b>
          <select name="mid">{reply_opts}</select></div>
        <div class="it" style="min-width:240px"><b>哪里不对</b>
          <input name="reason" size="28" placeholder="如：不该给建议 / 漏了转顾问"></div>
        <div class="it"><button class="btn primary" type="submit">收入库</button></div>
      </form>
    </div>
    <div class="card flush"><h2>待看看（{len(pending)}）</h2>
      <table><thead><tr><th>客户</th><th>原因</th><th>标记时间</th><th>操作</th></tr></thead>
      <tbody>{pend_body}</tbody></table></div>
    <div class="card flush"><h2>已看过（{len(resolved)}）</h2>
      <table><thead><tr><th>客户</th><th>原因</th><th>处理时间</th></tr></thead>
      <tbody>{done_body}</tbody></table></div>
    """
    return _layout(t, "AI回复库", "收不对的助手回复 · 供以后改口径 / 补黄金集", "quality",
                   content, alert_badge=0, quality_badge=len(pending))
