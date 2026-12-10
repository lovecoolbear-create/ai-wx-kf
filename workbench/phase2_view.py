"""阶段二今日任务与告警队列的页面。只展示 phase2 模型里的数字。"""
from __future__ import annotations

import html

NAV_PRIMARY = (
    ("dashboard", "今日任务"),
    ("alerts", "告警"),
    ("clients", "客户"),
    ("sessions", "会话"),
)
NAV_MORE = (
    ("products", "产品库"),
    ("report-reviews", "报告建议"),
    ("reports", "月报"),
    ("weekly", "周报"),
    ("advice", "话术"),
    ("kb", "知识库"),
    ("quality", "AI回复库"),
    ("outreach", "随访"),
)

_P2_CSS = """
:root{
 --ink:#17242e;--bg:#f3f5f7;--card:#fff;--green:#15945c;--amber:#d97706;
 --red:#d92d20;--blue:#2563eb;--muted:#3e4e5a;--line:#e3e9ed;--text:#17242e;
 --r-card:14px;--r-ctl:10px;--r-pill:999px}
.p2{color:var(--text);font-size:14px;font-weight:400;line-height:1.5}
.p2 h1{font-size:20px;font-weight:700;margin:0}
.p2 h2.section,.p2 h3{font-size:16px;font-weight:600;margin:0}
.p2 h2.section{margin:0 0 8px}
.p2 .sub,.p2 .meta{font-size:12px;font-weight:400;color:var(--muted)}
.p2 .sub{font-size:13px}
.p2 a{color:var(--ink)}
.app{display:flex;min-height:100vh;align-items:stretch}
.side{width:216px;flex:0 0 216px;background:var(--ink);color:#e7eef3;
 padding:20px 14px;position:sticky;top:0;height:100vh;display:flex;
 flex-direction:column;gap:4px;box-sizing:border-box}
.side .brand{display:block;padding:2px 10px 16px}
.side .brand b{color:#fff;font-size:16px;font-weight:700;display:block}
.side .brand span{display:block;font-size:12px;font-weight:400;color:#d5e0e8}
.side a.navitem{display:flex;align-items:center;gap:8px;text-decoration:none;
 color:#e7eef3;padding:10px;border-radius:var(--r-ctl);font-size:14px;font-weight:400}
.side a.navitem.active{background:#fff;color:var(--ink);font-weight:600}
.side a.navitem .badge{margin-left:auto;background:var(--red);color:#fff;
 font-size:12px;font-weight:700;border-radius:var(--r-pill);padding:0 7px;line-height:18px}
.side details.nav-more{margin-top:8px}
.side details.nav-more>summary{cursor:pointer;color:#d5e0e8;font-size:13px;
 font-weight:600;padding:8px 10px;list-style:none}
.side details.nav-more .menu a{display:block;color:#e7eef3;text-decoration:none;
 font-size:13px;padding:7px 10px;border-radius:var(--r-ctl)}
.pane{flex:1;min-width:0;padding:22px 28px 48px}
.p2 .top{display:flex;align-items:baseline;gap:12px;flex-wrap:wrap;margin-bottom:14px}
.p2 .card{background:var(--card);border:1px solid var(--line);border-radius:var(--r-card);
 box-shadow:0 1px 2px rgba(23,36,46,.05);margin:0}
.p2 .pad{padding:16px 18px}
.p2 .brief{display:flex;gap:12px;align-items:flex-start;padding:16px 18px;margin-bottom:14px;
 background:var(--ink);color:#f4f7f8}
.p2 .brief p{margin:4px 0 0;font-size:14px;font-weight:400;color:#f4f7f8}
.p2 .brief b{font-size:16px;font-weight:700;color:#fff}
.kpis{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:14px;margin:14px 0}
.kpi{padding:16px 18px}
.kpi .lab{font-size:13px;font-weight:400;color:var(--muted)}
.kpi .big{font-size:20px;font-weight:700;line-height:1.3;margin-top:4px}
.kpi .big em{font-style:normal;font-size:13px;font-weight:400;color:var(--muted)}
.bar{height:8px;background:#e7edf1;border-radius:var(--r-pill);overflow:hidden;margin-top:8px}
.bar i{display:block;height:100%;background:var(--green)}
.signals{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:14px;margin-bottom:14px;align-items:stretch}
.signals .card,.cols .card{height:100%;box-sizing:border-box}
.cols{display:grid;grid-template-columns:minmax(0,1.7fr) minmax(0,1fr);gap:14px;align-items:stretch}
.stack{display:flex;flex-direction:column;gap:14px;height:100%;min-height:100%;min-width:0}
.stack>.card:last-child{flex:1 1 auto}
.head{display:flex;align-items:center;gap:8px;padding:14px 16px 6px;flex-wrap:wrap}
.head .sub{margin-left:auto}
.row,.mini{display:flex;gap:10px;align-items:flex-start;flex-wrap:wrap;padding:12px 16px;border-top:1px solid var(--line);min-width:0}
.row.overdue{background:#fdecea}
.row .main,.mini .main{flex:1 1 240px;min-width:min(100%,220px)}
.row .t,.mini .t{font-size:14px;font-weight:600}
.row .d,.mini .d{font-size:13px;font-weight:400;color:var(--muted);
 overflow-wrap:anywhere}
.pill{font-size:12px;font-weight:600;border-radius:var(--r-pill);padding:3px 10px;white-space:nowrap}
.pill.red{background:#fdecea;color:var(--red)}
.pill.amber{background:#fdf1e0;color:#8a4b08}
.pill.gray{background:#e7edf1;color:var(--muted)}
.pill.win{background:#e8effd;color:var(--blue)}
.pill.green{background:#e7f6ee;color:var(--green)}
.p2 .btn{border:1px solid var(--line);background:#fff;color:var(--ink);border-radius:var(--r-ctl);
 padding:7px 12px;font-size:13px;font-weight:600;cursor:pointer;text-decoration:none;
 display:inline-block;text-align:center;box-sizing:border-box}
.p2 .btn.pri{background:var(--ink);border-color:var(--ink);color:#fff}
.p2 .btn.ghost{border-color:transparent;background:transparent;color:var(--muted);font-weight:400}
.p2 .btn:disabled{opacity:.45}
.acts{display:flex;gap:8px;align-items:center;flex-wrap:wrap;flex:1 1 280px;min-width:min(100%,240px);justify-content:flex-end}
.acts>*{display:flex;min-width:0}
.acts form{gap:6px;flex-wrap:wrap;align-items:center}
.cap{display:inline-flex;background:#e7edf1;border-radius:var(--r-pill);padding:3px;flex-wrap:wrap}
.cap a{border-radius:var(--r-pill);padding:6px 12px;font-size:13px;font-weight:600;
 color:var(--muted);text-decoration:none}
.cap a.on{background:var(--ink);color:#fff}
.p2 details.fold>summary,.p2 summary{cursor:pointer;font-size:14px;font-weight:600;padding:12px 16px;list-style:none;color:var(--ink)}
.p2 .empty{padding:22px 16px;text-align:center;color:var(--muted);font-size:13px}
.p2 select,.p2 textarea,.p2 input[type=text]{border:1px solid var(--line);border-radius:var(--r-ctl);
 font:inherit;font-size:14px;padding:6px 8px;color:var(--text);background:#fff}
.ruler{padding:0 16px 14px}
.ruler-bar{position:relative;height:8px;background:#e7edf1;border-radius:var(--r-pill);margin:8px 0}
.ruler-bar i{position:absolute;top:-3px;width:2px;height:14px;background:var(--ink)}
.ruler-lab{display:flex;justify-content:space-between;font-size:12px;color:var(--muted)}
.flag{font-size:12px;font-weight:700}
.flag.red{color:var(--red)}
.alert-row.on{background:#f4f7f8}
.kv{display:grid;grid-template-columns:auto 1fr;gap:8px 12px;font-size:14px;padding:8px 0}
.kv dt{color:var(--muted);font-size:13px}
.kv dd{margin:0;font-weight:600;text-align:right}
.bnav{display:none}
.legacy{margin-top:18px;max-width:100%;overflow-x:auto}
html,body{overflow-x:hidden}
.legacy .btn.primary{background:var(--ink);border-color:var(--ink);color:#fff}
.legacy{--blue:#17242e;--muted:#3e4e5a}
@media(max-width:1180px) and (min-width:861px){
 .side{width:188px;flex-basis:188px}
 .kpis,.signals{grid-template-columns:1fr 1fr}
 .pane{padding:18px 16px 40px}
}
@media(max-width:860px){
 .row,.mini{flex-wrap:wrap}
 .row .main,.mini .main{flex:1 1 100%}
 .pill{white-space:normal}
 .todo .acts{flex:1 1 100%;width:100%;min-width:0}
 .todo .acts>*{flex:1 1 0;min-width:0}
 .todo .acts form{flex-direction:column;min-width:0}
 .todo .acts select,.todo .acts input,.todo .acts .btn{width:100%;max-width:100%;min-width:0}
 .p2,.pane,.card,.cols,.stack,.signals,.kpis{max-width:100%}
 .cols>*,.signals>*,.kpis>*{min-width:0}
 .side{display:none}
 .pane{padding:16px 14px 108px}
 .kpis{grid-template-columns:1fr 1fr}
 .signals,.cols{grid-template-columns:1fr}
 .todo .acts{width:100%}
 .todo .acts>*{flex:1}
 .todo .acts .btn,.todo .acts summary{width:100%}
 .bnav{display:grid;grid-template-columns:repeat(4,1fr);position:fixed;left:0;right:0;bottom:0;
  background:#fff;border-top:1px solid var(--line);z-index:40}
 .bnav a{text-decoration:none;color:var(--muted);font-size:12px;font-weight:600;
  text-align:center;padding:10px 2px}
 .bnav a.on{color:var(--ink);font-weight:700}
}
"""


def _esc(value) -> str:
    return html.escape("" if value is None else str(value))


def _href(path: str, q: str, **extra: str) -> str:
    parts = [q] if q else []
    for key, value in extra.items():
        if value is None or value == "":
            continue
        parts.append(f"{key}={html.escape(str(value), quote=True)}")
    query = "&".join(part for part in parts if part)
    return path + (f"?{query}" if query else "")


def _deadline_pill(seconds) -> tuple[str, str]:
    if seconds is None:
        return "gray", "任务截止 · 未设截止"
    if seconds < 0:
        mins = max(1, int((-seconds) // 60))
        if mins < 60:
            return "red", f"任务截止 · 已逾期 {mins} 分钟"
        return "red", f"任务截止 · 已逾期 {max(1, int((-seconds) // 3600))} 小时"
    if seconds < 3600:
        return "red", f"任务截止 · 剩 {max(1, int(seconds // 60))} 分钟"
    if seconds < 3 * 3600:
        hours = int(seconds // 3600)
        mins = int((seconds % 3600) // 60)
        extra = f" {mins} 分" if mins else ""
        return "amber", f"任务截止 · 剩 {hours} 小时{extra}"
    return "gray", f"任务截止 · 剩 {max(1, int(seconds // 3600))} 小时"


def _window_pill(hours) -> str | None:
    if hours is None:
        return None
    if hours <= 0:
        return "窗口关闭 · 已关闭"
    if hours < 1:
        return f"窗口关闭 · 剩 {max(1, int(hours * 60))} 分钟"
    whole = int(hours)
    mins = int(round((hours - whole) * 60))
    extra = f" {mins} 分" if mins else ""
    return f"窗口关闭 · 剩 {whole} 小时{extra}"


def _shell(title: str, sub: str, active: str, body: str, *, css: str, q: str,
           alert_n: int, report_n: int, legacy: str, refresh: int,
           advisor: str) -> str:
    def badge_for(key: str) -> str:
        if key == "alerts" and alert_n > 0:
            return f'<span class="badge">{alert_n}</span>'
        if key == "reports" and report_n > 0:
            return f'<span class="badge">{report_n}</span>'
        return ""

    def link(key: str, label: str) -> str:
        cls = "navitem active" if key == active else "navitem"
        return (f'<a class="{cls}" href="{_href(f"/workbench/{key}", q)}">'
                f"{label}{badge_for(key)}</a>")

    primary = "".join(link(key, label) for key, label in NAV_PRIMARY)
    more = "".join(
        f'<a href="{_href(f"/workbench/{key}", q)}">{label}{badge_for(key)}</a>'
        for key, label in NAV_MORE)
    bnav = "".join(
        f'<a class="{"on" if key == active else ""}" href="{_href(f"/workbench/{key}", q)}">'
        f'{label if key != "dashboard" else "今日"}</a>'
        for key, label in NAV_PRIMARY)
    who = _esc(advisor) if advisor else "营养师工作台"
    refresh_meta = f'<meta http-equiv="refresh" content="{int(refresh)}">' if refresh else ""
    legacy_html = (
        f'<details class="legacy"><summary>方案跟进（确认后才发给客户）</summary>'
        f'{legacy}</details>' if legacy else "")
    return f"""<!DOCTYPE html>
<html lang="zh"><head><meta charset="utf-8">
{refresh_meta}<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{_esc(title)} · 营养师工作台</title>
<style>{css}{_P2_CSS}</style></head>
<body>
<div class="app">
<aside class="side">
  <div class="brand"><b>AI 健康助理</b><span>{who}</span></div>
  <nav>{primary}
    <details class="nav-more"><summary>更多</summary><div class="menu">{more}</div></details>
  </nav>
</aside>
<main class="pane">
  <div class="p2" id="p2-root">
    <div class="top"><h1>{_esc(title)}</h1><span class="sub">{sub}</span></div>
    {body}
  </div>
  {legacy_html}
</main>
</div>
<nav class="bnav" aria-label="主导航">{bnav}</nav>
</body></html>"""


def _counts_attrs(counts: dict) -> str:
    keys = (
        "alerts_pending", "alerts_red", "window_closing_6h", "backlog_pending",
        "todo_open", "todo_overdue", "todo_done", "todo_rate",
        "weekly_pending", "monthly_pending", "advice_pending", "excluded_clients",
        "recent_with_data",
    )
    return " ".join(
        f'data-{key.replace("_", "-")}="{int(counts.get(key) or 0)}"' for key in keys)


def _signal_card(title: str, key: str, block: dict, q: str) -> str:
    count = int(block.get("count") or 0)
    items = block.get("items") or []
    if not count:
        return (f'<details class="card fold" data-signal="{_esc(key)}">'
                f'<summary>{_esc(title)} · 0</summary>'
                f'<p class="empty">这一组现在没有人</p></details>')
    rows = []
    for item in items:
        deltas = "、".join(item.get("deltas") or [])
        missed = item.get("missed_days")
        bits = []
        if key == "dropped" and isinstance(missed, int):
            bits.append(f"连续未打卡 {missed} 天")
        if item.get("mark"):
            bits.append(item["mark"])
        if deltas:
            bits.append(deltas)
        adh = item.get("adherence")
        if adh is not None:
            bits.append(f"近 7 天依从 {adh}%")
        rows.append(
            f'<a class="mini" href="{_href("/workbench/client", q, u=item["uid"])}">'
            f'<div class="main"><div class="t">{_esc(item["name"])}</div>'
            f'<div class="d">{_esc(" · ".join(bits))}</div></div></a>')
    return (f'<section class="card" data-signal="{_esc(key)}">'
            f'<div class="head"><h3>{_esc(title)}</h3>'
            f'<span class="sub">{count} 人</span></div>{"".join(rows)}</section>')


def _todo_row(item: dict, q: str) -> str:
    tone, due = _deadline_pill(item.get("remaining_seconds"))
    window = _window_pill(item.get("window_hours"))
    window_html = f'<span class="pill win">{_esc(window)}</span>' if window else ""
    cls = "row todo overdue" if item.get("overdue") or item.get("pin") else "row todo"
    action = _todo_actions(item, q)
    return (
        f'<div class="{cls}" data-task="{item["id"]}" data-kind="{_esc(item["kind"])}"'
        f' data-no-defer="{"1" if item.get("red") else "0"}">'
        f'<div class="main"><div class="t">{_esc(item["title"])}</div>'
        f'<div class="d">{_esc(item["name"])} · {_esc(item["kind_label"])}'
        f' · {_esc(item["detail"])}'
        f'{(" · 延期原因：" + _esc(item.get("defer_reason") or "")) if item.get("defer_reason") else ""}'
        f'</div></div>'
        f'<span class="pill {tone}">{_esc(due)}</span>{window_html}'
        f'<div class="acts">{action}</div></div>')


def _todo_actions(item: dict, q: str) -> str:
    rid = item["id"]
    base = _href("/workbench/dashboard/task-confirm", q)
    if item["action"] == "review":
        primary = (f'<a class="btn pri" href="{_href(item["review_href"], q)}">去审核</a>')
    elif item["action"] == "nudge":
        blocked = item.get("nudge_blocked") or ""
        disabled = " disabled" if blocked else ""
        title = f' title="{_esc(blocked)}"' if blocked else ""
        primary = (
            f'<form method="post" action="{base}">{_hidden_rid(rid)}'
            f'<textarea name="draft" hidden>{_esc(item.get("draft"))}</textarea>'
            f'<button class="btn pri" type="submit"{disabled}{title}>确认催促</button></form>')
    else:
        options = "".join(
            f'<option value="{_esc(name)}">{_esc(name)}</option>'
            for name in ("已联系已调整", "已联系待观察", "建议就医", "误报"))
        primary = (
            f'<form method="post" action="{base}">{_hidden_rid(rid)}'
            f'<select name="outcome" required><option value="">处置结果</option>{options}</select>'
            f'<button class="btn pri" type="submit">标记已处理</button></form>')
    defer = ""
    if item.get("can_defer"):
        hours = "".join(
            f'<option value="{value}">{label}</option>'
            for value, label in ((2, "2 小时"), (24, "1 天"), (72, "3 天")))
        defer = (
            f'<form method="post" action="{_href("/workbench/dashboard/task-later", q)}">'
            f'{_hidden_rid(rid)}<select name="defer_hours" required>'
            f'<option value="">时长</option>{hours}</select>'
            f'<input type="text" name="defer_reason" required placeholder="延期原因" maxlength="120">'
            f'<button class="btn" type="submit">延期</button></form>')
    skip = ""
    if not item.get("red"):
        skip = (
            f'<form method="post" action="{_href("/workbench/dashboard/task-skip", q)}">'
            f'{_hidden_rid(rid)}<button class="btn ghost" type="submit">略过</button></form>')
    return primary + defer + skip


def _hidden_rid(rid: int) -> str:
    return f'<input type="hidden" name="rid" value="{int(rid)}">'


def _group(title: str, items: list[dict], q: str) -> str:
    if not items:
        return (f'<details class="fold"><summary>{_esc(title)} · 0</summary>'
                f'<p class="empty">这一组现在没有待办</p></details>')
    rows = "".join(_todo_row(item, q) for item in items)
    return (f'<section><div class="head"><h3>{_esc(title)}</h3>'
            f'<span class="sub">{len(items)}</span></div>{rows}</section>')


def _materials_block(materials: dict, q: str) -> str:
    weekly = materials.get("weekly") or []
    monthly = materials.get("monthly") or []
    if not weekly and not monthly:
        return ""
    def _form(rows, action, label):
        if not rows:
            return ""
        checks = "".join(
            f'<label class="meta" style="display:flex;gap:8px;align-items:center;margin:6px 0">'
            f'<input type="checkbox" name="rid" value="{int(row["id"])}" checked>'
            f'{_esc(row["name"])} · {_esc(row.get("period") or "")}</label>'
            for row in rows)
        return (
            f'<form method="post" action="{_href(action, q)}" style="margin-top:8px">'
            f'{checks}<button class="btn" type="submit">发送所选{label}</button></form>')
    return (
        f'<section class="card" id="materials-ready">'
        f'<div class="head"><h3>材料待发</h3></div>'
        f'<p class="meta" style="padding:0 16px 12px">周报 {len(weekly)} · 月报 {len(monthly)}。'
        f'报告不会自动发，由你决定是否发、何时发。'
        f'<a href="{_href("/workbench/weekly", q)}">周报</a> · '
        f'<a href="{_href("/workbench/reports", q)}">月报</a></p>'
        f'{_form(weekly, "/workbench/dashboard/batch-weekly", "周报")}'
        f'{_form(monthly, "/workbench/dashboard/batch-monthly", "月报")}'
        f'</section>')


def render_dashboard(model: dict, *, css: str, q: str, legacy: str,
                     materials: dict | None = None,
                     msg: str = "", err: str = "", advisor: str = "",
                     refresh: int = 120) -> str:
    counts = model["counts"]
    note = ""
    if msg:
        note += f'<p class="meta" style="color:var(--green);font-weight:600">{_esc(msg)}</p>'
    if err:
        note += f'<p class="meta" style="color:var(--red);font-weight:600">{_esc(err)}</p>'
    signals = model["signals"]
    signal_html = "".join(
        _signal_card(title, key, signals[key], q) for title, key in (
            ("最近更新", "recent"), ("正在改善", "improving"),
            ("停滞", "stalled"), ("断更", "dropped")))
    closing = "、".join(item["name"] for item in model["closing"][:4]) or "现在没有"
    rate = int(counts["todo_rate"])
    kpis = f"""
    <div class="kpis" id="p2-counts" {_counts_attrs(counts)}>
      <section class="card kpi"><div class="lab">今日待办</div>
        <div class="big">{int(counts["todo_open"])}</div>
        <div class="meta">按截止时间排序</div></section>
      <section class="card kpi"><div class="lab">已逾期</div>
        <div class="big" style="color:var(--red)">{int(counts["todo_overdue"])}</div>
        <div class="meta">只计已有截止的待办</div></section>
      <section class="card kpi"><div class="lab">窗口 6 小时内关闭</div>
        <div class="big" style="color:var(--blue)">{int(counts["window_closing_6h"])}</div>
        <div class="meta">{_esc(closing)}</div></section>
      <section class="card kpi"><div class="lab">今日已完成</div>
        <div class="big">{int(counts["todo_done"])} <em>完成率 {rate}%</em></div>
        <div class="bar"><i style="width:{rate}%"></i></div></section>
    </div>"""
    alert_items = [item for item in model["todos"] if item["group"] == "alert"]
    ops_items = [item for item in model["todos"] if item["group"] != "alert"]
    tools = (
        f'<form method="post" action="{_href("/workbench/dashboard/refresh", q)}" style="display:inline">'
        f'<button class="btn" type="submit">刷新任务</button></form> '
        f'<form method="post" action="{_href("/workbench/dashboard/push-bot", q)}" style="display:inline">'
        f'<button class="btn" type="submit">推送到企微</button></form>')
    backlog_rows = []
    hidden = []
    for item in model["backlog"]:
        row = (
            f'<a class="mini" href="{_href(item["href"], q)}">'
            f'<div class="main"><div class="t">{_esc(item["label"])}待审</div>'
            f'<div class="d">{_esc(item["wait"])}</div></div>'
            f'<span class="pill {"red" if item["count"] else "gray"}">{int(item["count"])} 条</span></a>')
        if item["count"]:
            backlog_rows.append(row)
        else:
            hidden.append(row)
    backlog = "".join(backlog_rows)
    if hidden:
        backlog += (f'<details class="fold"><summary>没有待审的分类</summary>'
                    f'{"".join(hidden)}</details>')
    body = f"""
    {note}
    <section class="card brief"><div><b>晨报</b><p>{_esc(model["brief"])}</p></div></section>
    <h2 class="section">数据动态</h2>
    <div class="signals" id="data-signals">{signal_html}</div>
    {kpis}
    <div class="cols">
      <section class="card">
        <div class="head"><h3>今日待办</h3><span class="sub">按截止时间排序</span></div>
        <div class="meta" style="padding:0 16px 8px">{tools}</div>
        {_group("告警", alert_items, q)}
        {_group("运营", ops_items, q)}
      </section>
      <div class="stack">
        <section class="card">
          <div class="head"><h3>待审核积压</h3>
            <span class="sub">{int(counts["backlog_pending"])} 条</span></div>
          {backlog or '<p class="empty">没有待审草稿</p>'}
        </section>
        {_materials_block(materials or {}, q)}
      </div>
    </div>
    """
    sub = "数据动态在前 · 待办按截止"
    return _shell("今日任务", sub, "dashboard", body, css=css, q=q,
                  alert_n=int(counts["alerts_pending"]),
                  report_n=int(counts["weekly_pending"]) + int(counts["monthly_pending"]),
                  legacy=legacy, refresh=refresh, advisor=advisor)


def render_alerts(page: dict, *, css: str, q: str, msg: str = "", err: str = "",
                  advisor: str = "", refresh: int = 60) -> str:
    counts = page["counts"]
    status = page["status"]
    chip = page["chip"]
    tabs = []
    for key, label in (("open", "待处理"), ("acked", "已处理"), ("closed", "已关闭"), ("all", "全部")):
        cls = " on" if status == key else ""
        tabs.append(f'<a class="{cls.strip()}" href="{_href("/workbench/alerts", q, status=key)}">{label}</a>')
    chips = []
    if status == "open":
        for key, label in (("all", "全部"), ("red", "今日必处理"), ("watch", "需关注"), ("stale", "数据过期")):
            cls = " on" if chip == key else ""
            chips.append(
                f'<a class="{cls.strip()}" href="{_href("/workbench/alerts", q, status="open", f=key)}">{label}</a>')
    note = ""
    if msg:
        note += f'<p class="meta" style="color:var(--green);font-weight:600">{_esc(msg)}</p>'
    if err:
        note += f'<p class="meta" style="color:var(--red);font-weight:600">{_esc(err)}</p>'
    rows = []
    selected_id = (page.get("selected") or {}).get("id")
    for row in page["rows"]:
        on = " on" if row["id"] == selected_id else ""
        flag = ""
        if row["breach"]:
            flag = '<div class="flag red">红旗 · 近期数据越界</div>'
        elif row["red"]:
            flag = '<div class="flag red">红色告警</div>'
        if row.get("stale"):
            flag += '<div class="flag" style="color:var(--muted)">灰旗 · 数据过期</div>'
        if row.get("transfer_suggested"):
            flag += '<div class="meta">已建议转交</div>'
        rows.append(
            f'<a class="row alert-row{on}" data-alert-row="{row["id"]}" '
            f'href="{_href("/workbench/alerts", q, status=status, f=chip if status == "open" else "", sel=row["id"])}">'
            f'<div class="main"><div class="t">{_esc(row["name"])} · {_esc(row["flag_label"])}</div>'
            f'<div class="d">{_esc(row["evidence"])}</div>{flag}</div>'
            f'<span class="pill gray">{_esc(row["status_label"])}</span></a>')
    list_html = "".join(rows) or '<p class="empty">这一类现在没有告警</p>'
    detail = _alert_detail(page.get("selected"), q, status)
    body = f"""
    {note}
    <div id="p2-counts" {_counts_attrs(counts)}></div>
    <section class="card" style="margin-bottom:14px">
      <div class="head"><div class="cap">{"".join(chips)}</div></div>
      <div class="cap" style="margin:0 16px 14px">{"".join(tabs)}</div>
    </section>
    <div class="cols">
      <section class="card">{list_html}</section>
      <section class="card pad">{detail}</section>
    </div>
    """
    sub = f"待处理 {int(counts['alerts_pending'])} 条"
    return _shell("告警队列", sub, "alerts", body, css=css, q=q,
                  alert_n=int(counts["alerts_pending"]),
                  report_n=int(counts["weekly_pending"]) + int(counts["monthly_pending"]),
                  legacy="", refresh=refresh, advisor=advisor)


def _alert_detail(row: dict | None, q: str, status: str) -> str:
    if not row:
        return '<p class="empty">队列已清空</p>'
    measures = "".join(f"<li>{_esc(line)}</li>" for line in row.get("measurements") or [])
    measure_html = f"<h3>近 7 天测量</h3><ul>{measures}</ul>" if measures else ""
    meds = row.get("meds") or []
    safety = row.get("safety") or []
    extra = ""
    if meds or safety:
        bits = []
        if meds:
            bits.append("用药：" + "、".join(_esc(item) for item in meds))
        if safety:
            bits.append("档案已有：" + "、".join(_esc(item) for item in safety))
        extra = f'<p class="meta">{"；".join(bits)}</p>'
    draft = row.get("draft") or ""
    draft_html = ""
    if draft:
        draft_html = (f'<p class="meta">话术草稿</p><p>{_esc(draft)}</p>')
    actions = ""
    if row.get("open"):
        options = "".join(
            f'<option value="{_esc(name)}">{_esc(name)}</option>'
            for name in ("已联系已调整", "已联系待观察", "建议就医", "误报"))
        transfer = '<p class="meta">已建议转交</p>'
        if not row.get("transfer_suggested"):
            transfer = (
                f'<form method="post" action="{_href(f"/workbench/alerts/{row["id"]}/transfer", q, back=status)}" style="margin-top:10px">'
                f'<button class="btn" type="submit">建议转医生或上级</button></form>')
        actions = f"""
        <div class="acts" style="margin-top:12px">
          <a class="btn" href="{_href("/workbench/outreach", q)}">联系客户</a>
        </div>
        {draft_html}
        {transfer}
        <form method="post" action="{_href(f"/workbench/alerts/{row['id']}/status", q, status="acked", back=status)}" style="margin-top:10px">
          <select name="outcome" required><option value="">处置结果</option>{options}</select>
          <button class="btn pri" type="submit">标记已处理</button>
        </form>
        """
    return f"""
    <h3>{_esc(row["name"])}</h3>
    <p class="meta">{_esc(row["flag_label"])} · {_esc(row["status_label"])}</p>
    <p>{_esc(row["evidence"])}</p>
    {measure_html}
    {extra}
    {actions}
    """
