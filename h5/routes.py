"""S9 客户自填画像 H5：GET 表单（预填已有值）→ POST 落库 → 完备度更新

访问控制：链接带 HMAC 签名（h5/sign.py），只能填自己的档案。
页面刻意极简：中老年客户可用，单手可操作。
"""
from __future__ import annotations

import html
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import HTMLResponse

_CN = timezone(timedelta(hours=8))  # 北京时间，用于趋势图日期标签

from persistence.db import get_session
from persistence.repositories import (
    ClientRepository, DraftRepository, RecordRepository, ShadowRepository,
)

from .sign import verify_uid

router = APIRouter(prefix="/h5")

CHRONIC_OPTIONS = ["糖尿病", "高血压", "高血脂", "痛风", "肥胖", "冠心病", "肾病"]

_CATEGORY_ORDER = [
    ("general", "一般检查"), ("blood_rt", "血常规"), ("urine", "尿常规"),
    ("biochem", "生化检验"), ("immune", "免疫检查"), ("other", "其他项目"),
]
_FLAG_BADGE = {
    "H": '<span class="flagH">偏高 ↑</span>',
    "L": '<span class="flagL">偏低 ↓</span>',
}


def _render_metrics_review(metrics: list) -> str:
    """S17 指标核对区：按体检报告通用结构分组，逐项勾选 + 数值可改"""
    if not metrics:
        return ""
    groups: dict[str, list] = {}
    for i, m in enumerate(metrics):
        groups.setdefault(m.get("category") or "other", []).append((i, m))
    parts = [
        f'<label class="f">报告指标核对（共 {len(metrics)} 项，不勾选的不入库）</label>']
    for cat, label in _CATEGORY_ORDER:
        rows = groups.get(cat)
        if not rows:
            continue
        parts.append(f'<div class="grp">{label}</div><table class="mt">'
                     '<tr><th></th><th>项目</th><th>结果</th><th>参考范围</th></tr>')
        for i, m in rows:
            name = html.escape(str(m.get("name") or m.get("type") or "项目"))
            unit = html.escape(str(m.get("unit") or ""))
            ref = html.escape(str(m.get("ref_range") or "—")) or "—"
            flag = str(m.get("flag") or "").upper()
            badge = _FLAG_BADGE.get(flag, "")
            mtype = html.escape(str(m.get("type") or "other"))
            parts.append(
                f'<tr><td><input type="checkbox" name="m{i}_on" value="1" checked></td>'
                f'<td class="mn">{name}{badge}'
                f'<input type="hidden" name="m{i}_name" value="{name}">'
                f'<input type="hidden" name="m{i}_type" value="{mtype}">'
                f'<input type="hidden" name="m{i}_unit" value="{unit}"></td>'
                f'<td class="mval"><input class="mv" type="number" step="any" '
                f'name="m{i}_value" value="{m.get("value")}">'
                f'<span class="mu">{unit}</span></td>'
                f'<td class="ref">{ref}</td></tr>')
        parts.append("</table>")
    return "".join(parts)


def _check(u: str, sig: str) -> None:
    if not u or not verify_uid(u, sig):
        raise HTTPException(status_code=403, detail="链接无效或已过期，请在对话中重新获取")


@router.get("/profile", response_class=HTMLResponse)
def profile_form(u: str = Query(""), sig: str = Query("")):
    _check(u, sig)
    session = get_session()
    try:
        profile = ClientRepository(session).get_or_create(u, "")
        age = profile.age or ""
        gender = profile.gender or ""
        tags = set(profile.tags or [])
        meds = "、".join(profile.meds or [])
        meds_none = profile.meds_confirmed and not profile.meds
        tags_none = profile.tags_confirmed and not profile.tags
        # S17：有体检报告预填草稿时，草稿优先（客户尚未确认的最新提议值）
        draft = DraftRepository(session).get_draft(u)
        draft_banner = ""
        metrics_html = ""
        if draft is not None:
            p = draft.payload or {}
            target = (p.get("archive_target") or "self")
            if target != "relative":
                age = p.get("age") or age
                gender = p.get("gender") or gender
                if p.get("tags"):
                    tags = set(p["tags"])
                    tags_none = False
                if p.get("meds"):
                    meds = "、".join(p["meds"])
                    meds_none = False
            summary = html.escape(p.get("summary", ""))
            exam_date = html.escape(str(p.get("exam_date") or ""))
            who = "、".join(x for x in [
                html.escape(str(p.get("patient_name") or "")),
                (f'{p.get("age")}岁' if p.get("age") else ""),
                html.escape(str(p.get("gender") or "")),
            ] if x)
            if target == "relative":
                draft_banner = (
                    f'<div class="banner">'
                    f'将写入<strong>亲属档</strong>（{who or "报告就诊人"}'
                    f'{(" · "+exam_date) if exam_date else ""}；{summary}）。'
                    f'<b>不会改动您本人的年龄/性别/慢病/用药</b>。'
                    f'请核对指标后保存到亲属档。</div>')
            else:
                draft_banner = (
                    f'<div class="banner">'
                    f'已根据您的体检报告预填以下内容（{summary}'
                    f'{(" · "+exam_date) if exam_date else ""}）。'
                    f'<b>请逐项核对修改后再保存</b>，保存后才会写入您的档案。</div>')
            findings = p.get("findings") or []
            findings_html = ""
            if findings:
                items = "".join(f"<li>{html.escape(str(f))}</li>" for f in findings[:20])
                findings_html = (
                    f'<div class="grp">影像/文字结论（只读，随档案一并保存）</div>'
                    f'<ul style="font-size:13px;line-height:1.6">{items}</ul>')
            metrics_html = findings_html + _render_metrics_review(p.get("metrics") or [])
            comments = (p.get("comments") or "").strip()
            if not comments and p.get("metrics"):
                # 兜底：回执后异步生成未完成时，打开 H5 现场补一次
                try:
                    from ai_platform.understand.health_comments import HealthCommenter
                    from ai_platform.understand.report_ocr import ReportExtraction
                    c = HealthCommenter().generate(ReportExtraction.model_validate(p))
                    if c:
                        comments = c
                        p["comments"] = c
                        DraftRepository(session).save_draft(u, draft.open_kfid, p)
                except Exception:
                    pass
            if comments:
                body = html.escape(comments)
                metrics_html = (
                    f'<div class="grp">AI 初步评估与建议（须顾问复核后正式落档）</div>'
                    f'<textarea class="cbox" name="comments" rows="8">'
                    f'{body}</textarea>'
                    f'<div class="cnote">可先改写明显不符处。保存后进入顾问待复核；'
                    f'顾问确认前不算正式档案解读，亦不构成医疗诊断。</div>'
                ) + metrics_html
    finally:
        session.close()

    def ck(name: str, value: str, checked: bool, label: str) -> str:
        c = "checked" if checked else ""
        return (f'<label class="opt"><input type="checkbox" name="{name}" '
                f'value="{html.escape(value)}" {c}>{html.escape(label)}</label>')

    chronic_boxes = "".join(
        ck("tags", t, t in tags, t) for t in CHRONIC_OPTIONS)
    return f"""<!DOCTYPE html>
<html lang="zh"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>健康档案 · AI健康助理</title>
<style>
body{{font-family:-apple-system,"PingFang SC",sans-serif;margin:0;background:#f5f7fa;color:#1a1a1a}}
.card{{max-width:480px;margin:0 auto;padding:20px 16px}}
h1{{font-size:17px;margin:8px 0 4px}}
.sub{{color:#888;font-size:12px;margin-bottom:16px}}
label.f{{display:block;font-size:14px;font-weight:600;margin:16px 0 6px}}
input[type=text],input[type=number],select{{width:100%;padding:10px;font-size:15px;
border:1px solid #ccc;border-radius:6px;box-sizing:border-box;background:#fff}}
.opt{{display:inline-block;margin:4px 12px 4px 0;font-size:15px}}
.opt input{{margin-right:4px;transform:scale(1.2)}}
button{{width:100%;margin-top:24px;padding:13px;font-size:16px;background:#164a70;
color:#fff;border:none;border-radius:8px}}
.hint{{font-size:12px;color:#999;margin-top:4px}}
.banner{{background:#fff7e6;border:1px solid #f0c36d;border-radius:8px;
padding:10px 12px;font-size:13px;margin-bottom:14px}}
.grp{{font-size:13px;font-weight:600;color:#164a70;margin:14px 0 4px}}
table.mt{{width:100%;border-collapse:collapse;font-size:13px;background:#fff;
border:1px solid #e5e7eb;border-radius:6px;margin-bottom:4px}}
table.mt th{{background:#f0f4f8;font-weight:600;padding:6px 4px;text-align:left;
font-size:12px;color:#555}}
table.mt td{{padding:6px 4px;border-top:1px solid #eef0f2;vertical-align:middle}}
td.mn{{font-size:13px}}
input.mv{{width:72px;padding:5px;font-size:14px;border:1px solid #ccc;border-radius:5px}}
span.mu{{font-size:11px;color:#888;margin-left:2px}}
td.ref{{font-size:12px;color:#777;white-space:nowrap}}
.flagH{{color:#c0392b;font-size:11px;margin-left:4px;font-weight:600}}
.flagL{{color:#d68910;font-size:11px;margin-left:4px;font-weight:600}}
.cbox{{background:#f0f7f0;border:1px solid #b7d9b7;border-radius:8px;
padding:12px;font-size:13px;line-height:1.7;margin-bottom:6px;
width:100%;box-sizing:border-box;resize:vertical;font-family:inherit}}
.cnote{{font-size:11px;color:#888;margin-top:8px;border-top:1px dashed #c5dcc5;padding-top:6px}}
</style></head><body><div class="card">
<h1>完善健康档案</h1>
<div class="sub">约 1 分钟 · 仅用于为您提供更贴合的健康建议 · 数据可随时要求删除</div>
{draft_banner}
<form method="post" action="/h5/profile?u={html.escape(u)}&sig={html.escape(sig)}">
<label class="f">年龄</label>
<input type="number" name="age" min="1" max="120" value="{age}" placeholder="周岁">
<label class="f">性别</label>
<select name="gender">
<option value="" {"selected" if not gender else ""}>请选择</option>
<option value="男" {"selected" if gender == "男" else ""}>男</option>
<option value="女" {"selected" if gender == "女" else ""}>女</option>
</select>
<label class="f">慢病情况（可多选）</label>
{chronic_boxes}
<label class="opt"><input type="checkbox" name="tags_none" value="1" {"checked" if tags_none else ""}>以上都没有</label>
<label class="f">在服药物</label>
<input type="text" name="meds" value="{html.escape(meds)}" placeholder="如：二甲双胍、缬沙坦（顿号或逗号分隔）">
<label class="opt"><input type="checkbox" name="meds_none" value="1" {"checked" if meds_none else ""}>目前没有在服药物</label>
<div class="hint">用药信息用于识别保健品/营养素与药物的冲突风险，我们不会据此给用药建议。</div>
{metrics_html}
<button type="submit">保存</button>
</form></div></body></html>"""


@router.post("/profile", response_class=HTMLResponse)
async def profile_save(request: Request, u: str = Query(""), sig: str = Query("")):
    _check(u, sig)
    form = await request.form()
    age_raw = (form.get("age") or "").strip()
    age = int(age_raw) if age_raw.isdigit() and 1 <= int(age_raw) <= 120 else None
    gender = (form.get("gender") or "").strip() or None
    tags = [t for t in form.getlist("tags") if t in CHRONIC_OPTIONS]
    tags_confirmed = bool(tags) or bool(form.get("tags_none"))
    meds_raw = (form.get("meds") or "").strip()
    meds = [m.strip() for m in meds_raw.replace("，", "、").replace(",", "、").split("、")
            if m.strip()][:20]
    meds_confirmed = bool(meds) or bool(form.get("meds_none"))

    session = get_session()
    metrics_flushed = 0
    metrics_total = 0
    archive_note = ""
    try:
        draft = DraftRepository(session).get_draft(u)
        target = ((draft.payload or {}).get("archive_target") if draft else None) or "self"
        crepo = ClientRepository(session)
        if target == "relative":
            # 亲属档：绝不改本人 age/gender/tags/meds
            profile = crepo.get_or_create(u, "")
        else:
            profile = crepo.update_profile(
                u, "", age=age, gender=gender,
                tags=tags, tags_confirmed=tags_confirmed,
                meds=meds, meds_confirmed=meds_confirmed)
        pct = round(profile.profile_completeness * 100)
        # S17：客户已确认 → 勾选的指标（含客户改过的值）落打卡记录，草稿清除
        if draft is not None:
            payload = draft.payload or {}
            metrics_total = len(payload.get("metrics") or [])
            from shared.schemas.understanding import ExtractedData, Metric
            selected = []
            selected_dicts = []
            for key in form.keys():
                if not (key.startswith("m") and key.endswith("_on")):
                    continue
                i = key[1:-3]
                try:
                    value = float(form.get(f"m{i}_value"))
                except (TypeError, ValueError):
                    continue
                mtype = form.get(f"m{i}_type") or "other"
                munit = form.get(f"m{i}_unit") or ""
                mname = form.get(f"m{i}_name") or None
                selected.append(Metric(
                    type=mtype, value=value, unit=munit, name=mname))
                selected_dicts.append({
                    "type": mtype, "value": value, "unit": munit,
                    "name": mname or "",
                })
            comment = (form.get("comments") or "").strip() or None
            if comment is None:
                comment = (payload.get("comments") or "").strip() or None
            if target == "relative":
                entry = crepo.upsert_relative_archive(
                    u,
                    age=payload.get("age"), gender=payload.get("gender"),
                    name=payload.get("patient_name"),
                    metrics=selected_dicts,
                    findings=payload.get("findings") or [],
                    exam_date=payload.get("exam_date"),
                    summary=payload.get("summary"),
                    comments=comment or "",
                )
                if entry is None:
                    archive_note = (
                        "<p style='color:#c0392b'>亲属档已满 2 位，未能保存。"
                        "本人档案未被修改。</p>")
                else:
                    metrics_flushed = len(selected_dicts)
                    findings_n = len(payload.get("findings") or [])
                    archive_note = (
                        f"<p>已写入亲属档第 {entry.get('slot')} 位"
                        f"（{metrics_flushed} 项指标"
                        f"{f' · {findings_n} 条结论' if findings_n else ''}）。"
                        f"您本人的年龄/性别未被改动。</p>")
            elif selected:
                # 本人或新建挂靠客户：指标进打卡 + 影子
                date_bit = payload.get("exam_date") or ""
                findings_bit = "；".join(payload.get("findings") or [])[:200]
                raw = f"[体检报告] {payload.get('summary', '')}"
                if date_bit:
                    raw = f"[体检报告:{date_bit}] {payload.get('summary', '')}"
                if findings_bit:
                    raw = (raw + "｜" + findings_bit)[:500]
                RecordRepository(session).save_input(
                    client_id=profile.id,
                    raw_text=raw[:500],
                    extracted=ExtractedData(metrics=selected),
                    normalized_metrics=None, confidence=0.6,
                    msgid=f"report_draft_{draft.id}",
                    ai_comment=comment,
                    ai_comment_status="pending" if comment else None)
                metrics_flushed = len(selected)
                from ai_platform.shadow.report_to_shadow import metrics_to_vitals
                ShadowRepository(session).append_vitals(
                    u, metrics_to_vitals(selected), source="lab_report")
            DraftRepository(session).clear_draft(u)
    finally:
        session.close()
    flushed_line = archive_note or (
        (f"<p>已同步 {metrics_flushed} 项（共提取 {metrics_total} 项）"
         f"报告指标到健康记录与健康本，侧边栏也能看到。</p>")
        if metrics_flushed else "")
    return f"""<!DOCTYPE html>
<html lang="zh"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>已保存 · AI健康助理</title>
<style>body{{font-family:-apple-system,"PingFang SC",sans-serif;text-align:center;
padding:60px 24px;color:#1a1a1a}}.ok{{font-size:48px}}p{{font-size:15px;line-height:1.8}}</style>
</head><body>
<div class="ok">✓</div>
<p><b>档案已保存</b>（完备度 {pct}%）</p>
{flushed_line}
<p>AI 建议已提交顾问复核，确认后才会写入正式解读。<br>
请返回对话继续。如需修改基本信息，发送「完善资料」可再次打开本页。</p>
</body></html>"""


# ---------- S10 趋势可视化 H5 ----------

def _render_trend_svg(metric: str, points: list):
    """points: [(ts_utc, main, sub|None), ...] → (svg_html, stats_dict)。

    纯 SVG 折线（不依赖任何 CDN/JS），适配微信内置浏览器离线打开。
    """
    if not points:
        return ("<div class='empty'>这段时间还没有您的打卡数据，先发几条数值给我吧～</div>", None)
    n = len(points)
    series = []
    if metric == "blood_pressure":
        s_sys = [(i, p[1]) for i, p in enumerate(points) if p[1] is not None]
        s_dia = [(i, p[2]) for i, p in enumerate(points) if p[2] is not None]
        series = [("收缩压", s_sys, "#c0392b"), ("舒张压", s_dia, "#164a70")]
    else:
        s_main = [(i, p[1]) for i, p in enumerate(points) if p[1] is not None]
        series = [("数值", s_main, "#164a70")]
    allv = [v for _, s, _ in series for _, v in s]
    if not allv:
        return ("<div class='empty'>未识别到该指标的数值。</div>", None)
    vmin, vmax = min(allv), max(allv)
    pad = max((vmax - vmin) * 0.15, 0.5)
    lo, hi = vmin - pad, vmax + pad
    W, H = 460, 260
    pl, pr, pt, pb = 42, 16, 20, 34
    iw, ih = W - pl - pr, H - pt - pb
    def X(i): return pl + (iw * i / (n - 1)) if n > 1 else pl + iw / 2
    def Y(v): return pt + ih * (1 - (v - lo) / (hi - lo)) if hi > lo else pt + ih / 2
    parts = []
    for k in range(4):
        gv = lo + (hi - lo) * k / 3
        gy = Y(gv)
        parts.append("<line x1='%g' y1='%.1f' x2='%g' y2='%.1f' stroke='#eef0f2'/>" % (pl, gy, W - pr, gy))
        parts.append("<text x='%g' y='%.1f' font-size='10' fill='#aaa'>%.1f</text>" % (3, gy + 3, gv))
    for _, s, color in series:
        if not s:
            continue
        pts_str = " ".join("%.1f,%.1f" % (X(i), Y(v)) for i, v in s)
        parts.append("<polyline points='%s' fill='none' stroke='%s' stroke-width='2' stroke-linejoin='round'/>" % (pts_str, color))
        for i, v in s:
            parts.append("<circle cx='%.1f' cy='%.1f' r='3' fill='%s'/>" % (X(i), Y(v), color))
            if n <= 10:
                parts.append("<text x='%.1f' y='%.1f' font-size='9' fill='%s' text-anchor='middle'>%.1f</text>" % (X(i), Y(v) - 7, color, v))
    for i in ([0, n // 2, n - 1] if n > 2 else list(range(n))):
        d = points[i][0]
        if d.tzinfo is None:
            d = d.replace(tzinfo=timezone.utc)
        parts.append("<text x='%.1f' y='%g' font-size='10' fill='#aaa' text-anchor='middle'>%s</text>" % (X(i), H - 12, d.astimezone(_CN).strftime("%m-%d")))
    svg = "<svg viewBox='0 0 %g %g' width='100%%' preserveAspectRatio='xMidYMid meet'>%s</svg>" % (W, H, "".join(parts))
    if metric == "blood_pressure":
        sysv = [v for _, v in series[0][1]]
        diav = [v for _, v in series[1][1]] if len(series) > 1 else []
        stats = {"kind": "bp", "n": n,
                 "sys_avg": (sum(sysv) / len(sysv)) if sysv else 0,
                 "sys_hi": max(sysv) if sysv else 0, "sys_lo": min(sysv) if sysv else 0,
                 "dia_avg": (sum(diav) / len(diav)) if diav else 0,
                 "dia_hi": max(diav) if diav else 0, "dia_lo": min(diav) if diav else 0}
    else:
        v = [x[1] for x in points if x[1] is not None]
        stats = {"kind": "single", "n": n,
                 "avg": (sum(v) / len(v)) if v else 0,
                 "hi": max(v) if v else 0, "lo": min(v) if v else 0}
    return svg, stats


@router.get("/trend", response_class=HTMLResponse)
def trend_view(u: str = Query(""), sig: str = Query(""),
               metric: str = Query(""), since: str = Query(""),
               label: str = Query("")):
    _check(u, sig)
    # 解析窗口（聊天侧传 ISO，解析失败兜底近 7 天）
    since_dt = None
    if since:
        try:
            since_dt = datetime.fromisoformat(since)
        except ValueError:
            since_dt = None
    if since_dt is None:
        since_dt = datetime.now(timezone.utc) - timedelta(days=6)
    from shared.utils.selfquery import extract_points
    from types import SimpleNamespace
    session = get_session()
    try:
        profile = ClientRepository(session).get_or_create(u, "")
        records = RecordRepository(session).list_since(profile.id, since_dt)
    finally:
        session.close()
    points = extract_points(SimpleNamespace(metric=metric), records)
    _LABEL = {"blood_glucose": "血糖", "blood_pressure": "血压", "weight": "体重",
              "heart_rate": "心率", "sleep_duration": "睡眠时长", "body_temperature": "体温"}
    _UNIT = {"blood_glucose": " mmol/L", "weight": " kg", "heart_rate": " 次/分",
             "sleep_duration": " 小时", "body_temperature": " ℃"}
    metric_cn = _LABEL.get(metric, metric or "指标")
    time_label = label or "近期"
    svg, stats = _render_trend_svg(metric, points)
    if stats and stats["kind"] == "bp":
        stat_html = (
            f'<div class="stats">'
            f'<div class="st"><b>{stats["n"]}</b><span>打卡次数</span></div>'
            f'<div class="st"><b>{stats["sys_avg"]:.0f}/{stats["dia_avg"]:.0f}</b><span>平均 mmHg</span></div>'
            f'<div class="st"><b>{stats["sys_hi"]:.0f}/{stats["dia_hi"]:.0f}</b><span>最高</span></div>'
            f'<div class="st"><b>{stats["sys_lo"]:.0f}/{stats["dia_lo"]:.0f}</b><span>最低</span></div>'
            f'</div>'
            f'<div class="legend"><i style="background:#c0392b"></i>收缩压'
            f'<i style="background:#164a70"></i>舒张压</div>')
    elif stats:
        unit = _UNIT.get(metric, "")
        stat_html = (
            f'<div class="stats">'
            f'<div class="st"><b>{stats["n"]}</b><span>打卡次数</span></div>'
            f'<div class="st"><b>{stats["avg"]:.1f}</b><span>平均{unit}</span></div>'
            f'<div class="st"><b>{stats["hi"]:g}</b><span>最高</span></div>'
            f'<div class="st"><b>{stats["lo"]:g}</b><span>最低</span></div>'
            f'</div>')
    else:
        stat_html = ""
    return f"""<!DOCTYPE html>
<html lang="zh"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>趋势 · AI健康助理</title>
<style>
body{{font-family:-apple-system,"PingFang SC",sans-serif;margin:0;background:#f5f7fa;color:#1a1a1a}}
.card{{max-width:480px;margin:0 auto;padding:18px 14px}}
h1{{font-size:17px;margin:6px 0 2px}}
.sub{{color:#888;font-size:12px;margin-bottom:14px}}
.panel{{background:#fff;border:1px solid #e5e7eb;border-radius:10px;padding:14px 10px;margin-bottom:12px}}
.stats{{display:flex;gap:8px;margin-bottom:10px}}
.st{{flex:1;background:#fff;border:1px solid #e5e7eb;border-radius:8px;text-align:center;padding:8px 2px}}
.st b{{display:block;font-size:17px;color:#164a70}}
.st span{{font-size:11px;color:#999}}
.legend{{font-size:12px;color:#666;margin:2px 0 10px}}
.legend i{{display:inline-block;width:10px;height:10px;border-radius:2px;margin:0 4px 0 10px;vertical-align:middle}}
.empty{{text-align:center;color:#999;font-size:14px;padding:40px 10px}}
.note{{font-size:11px;color:#aaa;margin-top:14px;text-align:center}}
</style></head><body><div class="card">
<h1>{metric_cn}趋势</h1>
<div class="sub">{time_label} · 来自您的打卡记录</div>
{stat_html}
<div class="panel">{svg}</div>
<div class="note">数据仅您本人可见，仅供参考，不构成医疗诊断。</div>
</div></body></html>"""


# ---------- 成长曲线 H5（方案期可持续回看） ----------

def _growth_svg(points: list[tuple], color: str = "#164a70") -> str:
    """points: [(datetime, float), ...] 升序 → SVG。无数据返回空串。"""
    if not points:
        return ""
    vals = [v for _, v in points]
    vmin, vmax = min(vals), max(vals)
    pad = max((vmax - vmin) * 0.15, 0.5)
    lo, hi = vmin - pad, vmax + pad
    n = len(points)
    W, H = 460, 220
    pl, pr, pt, pb = 42, 16, 18, 32
    iw, ih = W - pl - pr, H - pt - pb

    def X(i):
        return pl + (iw * i / (n - 1)) if n > 1 else pl + iw / 2

    def Y(v):
        return pt + ih * (1 - (v - lo) / (hi - lo)) if hi > lo else pt + ih / 2

    parts = []
    for k in range(4):
        gv = lo + (hi - lo) * k / 3
        gy = Y(gv)
        parts.append(
            f"<line x1='{pl}' y1='{gy:.1f}' x2='{W - pr}' y2='{gy:.1f}' stroke='#eef0f2'/>")
        parts.append(
            f"<text x='3' y='{gy + 3:.1f}' font-size='10' fill='#aaa'>{gv:.1f}</text>")
    pts_str = " ".join(f"{X(i):.1f},{Y(v):.1f}" for i, (_, v) in enumerate(points))
    parts.append(
        f"<polyline points='{pts_str}' fill='none' stroke='{color}' "
        f"stroke-width='2' stroke-linejoin='round'/>")
    for i, (_, v) in enumerate(points):
        parts.append(
            f"<circle cx='{X(i):.1f}' cy='{Y(v):.1f}' r='3' fill='{color}'/>")
    for i in ([0, n // 2, n - 1] if n > 2 else list(range(n))):
        d = points[i][0]
        if d.tzinfo is None:
            d = d.replace(tzinfo=timezone.utc)
        parts.append(
            f"<text x='{X(i):.1f}' y='{H - 10}' font-size='10' fill='#aaa' "
            f"text-anchor='middle'>{d.astimezone(_CN).strftime('%m-%d')}</text>")
    return (f"<svg viewBox='0 0 {W} {H}' width='100%' "
            f"preserveAspectRatio='xMidYMid meet'>{''.join(parts)}</svg>")


def _adh_calendar_html(by_day: list[tuple[str, str]]) -> str:
    if not by_day:
        return "<div class='empty'>这段时间还没有「吃了/没吃」记录。</div>"
    cells = []
    for day, st in by_day[-42:]:  # 最多展示约 6 周
        cls = {"yes": "y", "no": "n", "unknown": "u"}.get(st, "")
        label = {"yes": "✓", "no": "×", "unknown": "?"}.get(st, "·")
        md = day[5:]  # MM-DD
        cells.append(f"<div class='cell {cls}' title='{day}'><span>{md}</span>"
                     f"<b>{label}</b></div>")
    return f"<div class='cal'>{''.join(cells)}</div>"


@router.get("/growth", response_class=HTMLResponse)
def growth_view(u: str = Query(""), sig: str = Query(""),
                range: str = Query("plan")):  # noqa: A002 — 与前端参数名一致
    _check(u, sig)
    from persistence.repositories import PlanRepository
    from shared.utils.growth import (
        METRIC_LABEL, adherence_summary, build_adherence_by_day,
        build_metric_series, filter_records_since, primary_metrics,
        resolve_period)

    session = get_session()
    try:
        profile = ClientRepository(session).get_or_create(u, "")
        plan = PlanRepository(session).get_active(profile.id)
        plan_start = plan.created_at if plan else None
        since, time_label = resolve_period(range, plan_start)
        # 取足够历史再按 since 过滤（list_for_client 倒序）
        all_recs = RecordRepository(session).list_for_client(profile.id, limit=500)
        records = filter_records_since(all_recs, since)
    finally:
        session.close()

    series = build_metric_series(records)
    keys = primary_metrics(series)
    # 血压：有 sys 时附带 dia
    panels = []
    for key in keys:
        pts = series.get(key) or []
        if key == "blood_pressure_sys":
            label = "血压（收缩压）"
        else:
            label = METRIC_LABEL.get(key, key)
        svg = _growth_svg(pts)
        if not svg:
            continue
        vals = [v for _, v in pts]
        avg = sum(vals) / len(vals)
        panels.append(
            f"<div class='panel'><div class='ptitle'>{html.escape(label)}</div>"
            f"<div class='psum'>共 {len(pts)} 次 · 均值 {avg:.1f} · "
            f"最高 {max(vals):g} · 最低 {min(vals):g}</div>"
            f"{svg}</div>")
        if key == "blood_pressure_sys" and series.get("blood_pressure_dia"):
            dia = series["blood_pressure_dia"]
            dvals = [v for _, v in dia]
            davg = sum(dvals) / len(dvals)
            panels.append(
                f"<div class='panel'><div class='ptitle'>血压（舒张压）</div>"
                f"<div class='psum'>共 {len(dia)} 次 · 均值 {davg:.1f} · "
                f"最高 {max(dvals):g} · 最低 {min(dvals):g}</div>"
                f"{_growth_svg(dia, '#c0392b')}</div>")

    by_day = build_adherence_by_day(records)
    summ = adherence_summary(by_day)
    rate_txt = (f"{summ['rate']}% 按时吃（{summ['yes']}/{summ['total']} 天有记录）"
                if summ["rate"] is not None else "暂无依从记录")
    adh_html = (
        f"<div class='panel'><div class='ptitle'>补充方案依从</div>"
        f"<div class='psum'>{html.escape(rate_txt)} · ✓按时 · ×未吃 · ?不明</div>"
        f"{_adh_calendar_html(by_day)}</div>")

    body = "".join(panels) or (
        "<div class='empty'>这段时间还没有指标打卡，先发体重或血糖给我吧～</div>")
    # 切换窗口
    tabs = []
    for key, lab in (("plan", "方案期"), ("30d", "近30天"),
                     ("7d", "近7天"), ("all", "全部")):
        cls = "tab on" if key == range else "tab"
        tabs.append(
            f"<a class='{cls}' href='/h5/growth?u={html.escape(u)}"
            f"&sig={html.escape(sig)}&range={key}'>{lab}</a>")
    plan_note = ""
    if plan:
        plan_note = f"<div class='sub'>当前方案：{html.escape(plan.title)}</div>"

    return f"""<!DOCTYPE html>
<html lang="zh"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>成长曲线 · AI健康助理</title>
<style>
body{{font-family:-apple-system,"PingFang SC",sans-serif;margin:0;background:#f5f7fa;color:#1a1a1a}}
.card{{max-width:480px;margin:0 auto;padding:18px 14px}}
h1{{font-size:17px;margin:6px 0 2px}}
.sub{{color:#888;font-size:12px;margin-bottom:10px}}
.tabs{{display:flex;gap:6px;margin-bottom:14px;flex-wrap:wrap}}
.tab{{font-size:12px;padding:5px 10px;border-radius:14px;background:#fff;
border:1px solid #dde3ea;color:#556;text-decoration:none}}
.tab.on{{background:#164a70;color:#fff;border-color:#164a70}}
.panel{{background:#fff;border:1px solid #e5e7eb;border-radius:10px;
padding:12px 10px;margin-bottom:12px}}
.ptitle{{font-size:14px;font-weight:600;color:#164a70}}
.psum{{font-size:11px;color:#999;margin:4px 0 8px}}
.empty{{text-align:center;color:#999;font-size:14px;padding:28px 10px}}
.cal{{display:flex;flex-wrap:wrap;gap:6px}}
.cell{{width:48px;height:44px;border-radius:8px;background:#f0f3f7;
display:flex;flex-direction:column;align-items:center;justify-content:center;
font-size:10px;color:#888}}
.cell b{{font-size:14px;line-height:1.1}}
.cell.y{{background:#e8f5e9;color:#1a7f37}}
.cell.n{{background:#fdecea;color:#c0392b}}
.cell.u{{background:#fff8e6;color:#c47f00}}
.note{{font-size:11px;color:#aaa;margin-top:8px;text-align:center}}
</style></head><body><div class="card">
<h1>健康成长曲线</h1>
<div class="sub">{html.escape(time_label)} · 只展示记录到的变化，不做原因解释</div>
{plan_note}
<div class="tabs">{"".join(tabs)}</div>
{body}
{adh_html}
<div class="note">数据仅您本人可见，仅供参考，不构成医疗诊断。</div>
</div></body></html>"""
