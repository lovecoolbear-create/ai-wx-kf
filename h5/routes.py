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
def profile_form(u: str = Query(""), sig: str = Query(""),
                 tab: str = Query("")):
    _check(u, sig)
    session = get_session()
    try:
        crepo = ClientRepository(session)
        profile = crepo.get_or_create(u, "")
        owner_age = profile.age or ""
        owner_gender = profile.gender or ""
        owner_tags = set(profile.tags or [])
        owner_meds = "、".join(profile.meds or [])
        owner_meds_none = profile.meds_confirmed and not profile.meds
        owner_tags_none = profile.tags_confirmed and not profile.tags
        relatives = crepo.list_relatives(u)

        # S17：有体检报告预填草稿时，草稿优先（客户尚未确认的最新提议值）
        draft = DraftRepository(session).get_draft(u)
        draft_banner = ""
        metrics_html = ""
        relative_mode = False
        rel_name = ""
        rel_age = ""
        rel_gender = ""
        # 本人表单默认用档案；非亲属草稿时可被草稿覆盖
        age = owner_age
        gender = owner_gender
        tags = set(owner_tags)
        meds = owner_meds
        meds_none = owner_meds_none
        tags_none = owner_tags_none
        if draft is not None:
            p = draft.payload or {}
            target = (p.get("archive_target") or "self")
            relative_mode = (target == "relative")
            if relative_mode:
                # 亲属档：表单身份字段用报告就诊人
                rel_age = p.get("age") or ""
                rel_gender = p.get("gender") or ""
                rel_name = (p.get("patient_name") or "")
            else:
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
            if relative_mode:
                draft_banner = (
                    f'<div class="banner">'
                    f'将写入<strong>亲属档</strong>（{who or "报告就诊人"}'
                    f'{(" · "+exam_date) if exam_date else ""}；{summary}）。'
                    f'<b>「亲属」页的姓名/年龄/性别仅属于亲属</b>；'
                    f'<b>不会改动「我的」页本人档案</b>。'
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
            # GET 绝不调用 HealthCommenter：评估只由上传链路异步写入。
            # 未就绪显示「评估生成中」；已尝试仍空显示「暂无」。
            if comments:
                body = html.escape(comments)
                metrics_html = (
                    f'<div class="grp">AI 初步评估与建议（须顾问复核后正式落档）</div>'
                    f'<textarea class="cbox" name="comments" rows="8">'
                    f'{body}</textarea>'
                    f'<div class="cnote">可先改写明显不符处。保存后进入顾问待复核；'
                    f'顾问确认前不算正式档案解读，亦不构成医疗诊断。</div>'
                ) + metrics_html
            elif p.get("metrics"):
                if p.get("comments_assessed"):
                    note = "暂无评估（可先核对下方指标；需要时请让顾问在工作台补充）。"
                else:
                    note = "评估生成中，请稍候刷新本页；也可先核对下方指标。"
                metrics_html = (
                    f'<div class="grp">AI 初步评估与建议</div>'
                    f'<div class="cnote">{note}</div>'
                ) + metrics_html
    finally:
        session.close()

    # 默认 tab：亲属写档时进「亲属」，否则「我的」
    tab_raw = (tab or "").strip().lower()
    if tab_raw in ("self", "me", "mine", "我的"):
        active_tab = "self"
    elif tab_raw in ("relative", "rel", "亲属"):
        active_tab = "relative"
    else:
        active_tab = "relative" if relative_mode else "self"

    def ck(name: str, value: str, checked: bool, label: str) -> str:
        c = "checked" if checked else ""
        return (f'<label class="opt"><input type="checkbox" name="{name}" '
                f'value="{html.escape(value)}" {c}>{html.escape(label)}</label>')

    chronic_boxes = "".join(
        ck("tags", t, t in tags, t) for t in CHRONIC_OPTIONS)
    owner_chronic_boxes = "".join(
        ck("tags", t, t in owner_tags, t) for t in CHRONIC_OPTIONS)

    q = f"u={html.escape(u)}&sig={html.escape(sig)}"
    tab_self_cls = "tab on" if active_tab == "self" else "tab"
    tab_rel_cls = "tab on" if active_tab == "relative" else "tab"
    tabs_html = (
        f'<div class="tabs" role="tablist">'
        f'<a class="{tab_self_cls}" href="/h5/profile?{q}&tab=self">我的</a>'
        f'<a class="{tab_rel_cls}" href="/h5/profile?{q}&tab=relative">亲属</a>'
        f'</div>'
    )

    # ---- 「我的」页内容 ----
    if relative_mode and active_tab == "self":
        # 亲属写档进行中：本人页只读，避免和亲属年龄混淆
        owner_who = "、".join(x for x in [
            (f'{owner_age}岁' if owner_age != "" else ""),
            html.escape(str(owner_gender or "")),
        ] if x) or "尚未填写"
        owner_tag_txt = "、".join(sorted(owner_tags)) if owner_tags else (
            "无（已确认）" if owner_tags_none else "未填")
        owner_med_txt = owner_meds or ("无（已确认）" if owner_meds_none else "未填")
        self_panel = f"""
<div class="banner">当前正在完善<strong>亲属档</strong>。本人档案如下（只读）；
要改本人请先保存或放弃亲属报告后再来。</div>
<div class="grp">我的身份（只读）</div>
<div class="ro">年龄/性别：{html.escape(owner_who)}</div>
<div class="ro">慢病：{html.escape(owner_tag_txt)}</div>
<div class="ro">用药：{html.escape(owner_med_txt)}</div>
<a class="switch" href="/h5/profile?{q}&tab=relative">返回「亲属」页继续核对报告 →</a>
"""
        self_form = False
    else:
        self_panel = f"""
<label class="f">年龄</label>
<input type="number" name="age" min="1" max="120" value="{age}" placeholder="周岁">
<label class="f">性别</label>
<select name="gender">
<option value="" {"selected" if not gender else ""}>请选择</option>
<option value="男" {"selected" if gender == "男" else ""}>男</option>
<option value="女" {"selected" if gender == "女" else ""}>女</option>
</select>
<label class="f">慢病情况（可多选）</label>
{chronic_boxes if not relative_mode else owner_chronic_boxes}
<label class="opt"><input type="checkbox" name="tags_none" value="1" {"checked" if (tags_none if not relative_mode else owner_tags_none) else ""}>以上都没有</label>
<label class="f">在服药物</label>
<input type="text" name="meds" value="{html.escape(meds if not relative_mode else owner_meds)}" placeholder="如：二甲双胍、缬沙坦（顿号或逗号分隔）">
<label class="opt"><input type="checkbox" name="meds_none" value="1" {"checked" if (meds_none if not relative_mode else owner_meds_none) else ""}>目前没有在服药物</label>
<div class="hint">用药信息用于识别保健品/营养素与药物的冲突风险，我们不会据此给用药建议。</div>
"""
        self_form = True

    # ---- 「亲属」页内容 ----
    if relative_mode:
        relative_panel = f"""
<div class="grp">亲属身份（可改）</div>
<label class="f">亲属姓名</label>
<input type="text" name="rel_name" value="{html.escape(str(rel_name or ""))}" placeholder="报告上的姓名">
<label class="f">亲属年龄</label>
<input type="number" name="age" min="1" max="120" value="{rel_age}" placeholder="周岁">
<label class="f">亲属性别</label>
<select name="gender">
<option value="" {"selected" if not rel_gender else ""}>请选择</option>
<option value="男" {"selected" if rel_gender == "男" else ""}>男</option>
<option value="女" {"selected" if rel_gender == "女" else ""}>女</option>
</select>
<div class="hint">以上三项只写入亲属档；「我的」页本人年龄/性别/慢病/用药不会被本页修改。</div>
{metrics_html}
"""
        relative_form = True
        submit_label = "保存到亲属档"
    else:
        # 只读列出已有亲属；无草稿时不可在此页改本人指标
        cards = []
        for r in relatives:
            if not isinstance(r, dict):
                continue
            bits = [x for x in [
                html.escape(str(r.get("name") or "")),
                (f'{r.get("age")}岁' if r.get("age") is not None else ""),
                html.escape(str(r.get("gender") or "")),
            ] if x]
            who = "、".join(bits) or f"亲属{r.get('slot') or ''}"
            n_m = len(r.get("metrics") or [])
            n_f = len(r.get("findings") or [])
            summ = html.escape(str(r.get("summary") or "")[:80])
            cards.append(
                f'<div class="relcard"><div class="relname">{who}</div>'
                f'<div class="relmeta">{n_m} 项指标'
                f'{f" · {n_f} 条结论" if n_f else ""}'
                f'{(" · "+summ) if summ else ""}</div></div>'
            )
        if cards:
            relative_panel = (
                '<div class="grp">已保存的亲属档（最多 2 位）</div>'
                + "".join(cards)
                + '<div class="hint">转发家人体检报告后，可选「记到亲属档」更新这里。</div>'
            )
        else:
            relative_panel = (
                '<div class="empty">暂无亲属档。每位客户最多可挂 2 位亲属；'
                '转发家人体检报告后，回复「亲属」即可写入。</div>'
            )
        relative_form = False
        submit_label = "保存"

    if active_tab == "relative":
        title = "完善亲属健康档案" if relative_mode else "健康档案 · 亲属"
        subtitle = (
            "本次只写入亲属档 · 不会改动您本人档案 · 数据可随时要求删除"
            if relative_mode else
            "查看已保存的亲属档 · 本人信息请切到「我的」"
        )
        panel = relative_panel
        use_form = relative_form
        show_banner = draft_banner if relative_mode else ""
        # 亲属写档时 metrics 已在 relative_panel；本人草稿 metrics 不在亲属页
        extra_metrics = ""
    else:
        title = "完善健康档案"
        subtitle = "约 1 分钟 · 仅用于为您提供更贴合的健康建议 · 数据可随时要求删除"
        panel = self_panel
        use_form = self_form and not relative_mode
        # 本人草稿预填时横幅+指标在「我的」
        show_banner = "" if relative_mode else draft_banner
        extra_metrics = "" if relative_mode else metrics_html
        if not relative_mode and metrics_html:
            use_form = True
            submit_label = "保存"

    if use_form:
        body_inner = f"""{show_banner}
<form method="post" action="/h5/profile?{q}&tab={active_tab}">
{panel}
{extra_metrics}
<button type="submit">{submit_label}</button>
</form>"""
    else:
        body_inner = f"""{show_banner}
{panel}"""

    return f"""<!DOCTYPE html>
<html lang="zh"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{"亲属档" if (relative_mode and active_tab == "relative") else "健康档案"} · AI健康助理</title>
<style>
body{{font-family:-apple-system,"PingFang SC",sans-serif;margin:0;background:#f5f7fa;color:#1a1a1a}}
.card{{max-width:480px;margin:0 auto;padding:20px 16px}}
h1{{font-size:17px;margin:8px 0 4px}}
.sub{{color:#888;font-size:12px;margin-bottom:12px}}
.tabs{{display:flex;gap:8px;margin:0 0 14px;flex-wrap:wrap}}
.tab{{font-size:14px;padding:7px 16px;border-radius:16px;background:#fff;
border:1px solid #d0d5dd;color:#334;text-decoration:none}}
.tab.on{{background:#164a70;color:#fff;border-color:#164a70}}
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
.ro{{font-size:14px;padding:8px 10px;background:#fff;border:1px solid #e5e7eb;
border-radius:6px;margin:6px 0}}
.switch{{display:inline-block;margin-top:14px;font-size:14px;color:#164a70}}
.relcard{{background:#fff;border:1px solid #e5e7eb;border-radius:8px;padding:10px 12px;margin:8px 0}}
.relname{{font-size:15px;font-weight:600}}
.relmeta{{font-size:12px;color:#666;margin-top:4px}}
.empty{{font-size:13px;color:#888;background:#fff;border:1px dashed #d0d5dd;
border-radius:8px;padding:14px;line-height:1.6}}
</style></head><body><div class="card">
<h1>{title}</h1>
<div class="sub">{subtitle}</div>
{tabs_html}
{body_inner}
</div></body></html>"""

def _draft_relative_id(payload: dict) -> int | None:
    raw = (payload or {}).get("subject_relative_id")
    if raw in (None, ""):
        return None
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return None
    if value <= 0:
        return None
    return value


def _issued_compare_relative_id(payload: dict) -> int | None:
    """本回合已签发对照链接里的 who。形如 r3。"""
    who = str((payload or {}).get("lab_compare_who") or "").strip()
    if not who.startswith("r"):
        return None
    try:
        value = int(who[1:])
    except (TypeError, ValueError):
        return None
    if value <= 0:
        return None
    return value


def _confirmed_relative_id(payload: dict) -> int | None:
    """确认后的亲属槽。已签发的 who 优先于草稿里可能被改过的姓名。"""
    issued = _issued_compare_relative_id(payload)
    if issued is not None:
        return issued
    return _draft_relative_id(payload)


def _issued_compare_report_ids(payload: dict) -> set[int]:
    found = set()
    for raw in (payload or {}).get("lab_compare_report_ids") or []:
        try:
            value = int(raw)
        except (TypeError, ValueError):
            continue
        if value > 0:
            found.add(value)
    return found


def _save_bound_relative(
        session, crepo, profile, external_userid: str, relative_id: int, *,
        name, age, gender, metrics, findings, exam_date, summary, comments):
    """只更新已经确认的那一位亲属。表单里的识图称呼不能据此再开一档。"""
    from datetime import datetime, timezone

    from sqlalchemy.orm.attributes import flag_modified

    from persistence.models import RelativeProfile
    from shared.utils.report_identity import looks_like_kinship_nickname

    row = session.get(RelativeProfile, int(relative_id))
    if row is None or row.client_id != profile.id:
        return None
    archive_name = (row.name or "").strip()
    submitted = (name or "").strip()
    if (not submitted or submitted == archive_name
            or (looks_like_kinship_nickname(submitted) and submitted != archive_name)):
        use_name = archive_name or None
    else:
        use_name = submitted
    if age is not None:
        row.age = age
    if gender:
        row.gender = gender
    if use_name:
        row.name = use_name
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    row.updated_at = now
    client = crepo.get_by_external_userid(external_userid)
    entry = {
        "slot": row.slot,
        "relation": row.relation,
        "name": row.name,
        "age": row.age,
        "gender": row.gender,
        "exam_date": exam_date,
        "summary": (summary or "")[:200],
        "findings": list(findings or [])[:40],
        "metrics": list(metrics or [])[:40],
        "comments": (comments or "")[:2000],
        "updated_at": now.isoformat(timespec="seconds"),
    }
    if client is not None:
        data = dict(client.shadow_data or {})
        rels = list(data.get("relatives") or [])
        match_i = None
        for i, item in enumerate(rels):
            if (isinstance(item, dict)
                    and int(item.get("slot") or 0) == int(row.slot or 0)):
                match_i = i
                break
        if match_i is None and archive_name:
            for i, item in enumerate(rels):
                if (isinstance(item, dict)
                        and (item.get("name") or "").strip() == archive_name):
                    match_i = i
                    break
        if match_i is not None:
            old = rels[match_i] if isinstance(rels[match_i], dict) else {}
            if not entry["relation"]:
                entry["relation"] = old.get("relation")
            rels[match_i] = entry
            data["relatives"] = rels
            client.shadow_data = data
            flag_modified(client, "shadow_data")
    session.commit()
    return entry


def _append_history_report(session, client_id, payload, metrics, comment, *,
                           draft_id=None, relative_entry=None, source_record_id=None):
    """历次报告：追加一份 health_report（本人/亲属都不覆盖）。

    失败只记日志，不影响旧链路（health_record / shadow_data 照常写）。
    已经挂在另一位亲属上的报告不改挂：对照链接仍按原 relative_id 验签。
    """
    from persistence.models import HealthReport
    from persistence.report_repository import ReportRepository
    try:
        repo = ReportRepository(session)
        rel_id = None
        subject = "self"
        if relative_entry is not None:
            rel_id = repo.sync_relative(client_id, relative_entry).id
            subject = "relative"
        elif payload.get("subject_type") == "relative" and payload.get("subject_relative_id"):
            rel_id = int(payload.get("subject_relative_id"))
            subject = "relative"
        hid = payload.get("history_report_id")
        hid_int = None
        if hid not in (None, ""):
            try:
                hid_int = int(hid)
            except (TypeError, ValueError):
                hid_int = None
        locked_ids = _issued_compare_report_ids(payload)
        issued_who = _issued_compare_relative_id(payload)
        if hid_int is not None:
            existing = session.get(HealthReport, hid_int)
            if (existing is not None
                    and existing.client_id == client_id
                    and existing.relative_id is not None):
                current = int(existing.relative_id)
                # 已挂在别人名下，或属于本回合已签发的 a/b：不按表单姓名改 who。
                signed_row = hid_int in locked_ids and issued_who is not None
                moving = rel_id is not None and current != int(rel_id)
                if moving or (signed_row and current != int(issued_who or current)):
                    rel_id = current
                    subject = existing.subject_type or subject
        common = dict(
            subject_type=subject,
            relative_id=rel_id,
            exam_date=payload.get("exam_date"),
            summary=payload.get("summary") or "",
            conclusions=payload.get("findings") or [],
            metrics=metrics,
            source_record_id=source_record_id,
            ai_comment=comment,
        )
        if hid_int is not None:
            updated = repo.rewrite_report(hid_int, **common)
            if updated is not None:
                return
        repo.add_report(
            client_id, source_draft_id=draft_id,
            doc_kind=payload.get("doc_kind") or "lab_report", **common)
    except Exception:  # noqa: BLE001
        session.rollback()
        import logging
        logging.getLogger("h5").exception("append history report failed")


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
    source_rec = None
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
            report_metrics = []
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
                # 历次报告：参考区间/异常标记照抄报告原文（表单不回传，按草稿下标取）
                src = {}
                pm = payload.get("metrics") or []
                if i.isdigit() and int(i) < len(pm) and isinstance(pm[int(i)], dict):
                    src = pm[int(i)]
                report_metrics.append({
                    "type": mtype, "value": value, "unit": munit,
                    "name": mname or src.get("name") or "",
                    "ref_range": src.get("ref_range") or "",
                    "flag": src.get("flag") or "",
                })
            comment = (form.get("comments") or "").strip() or None
            if comment is None:
                comment = (payload.get("comments") or "").strip() or None
            if target == "relative":
                # 表单上的姓名/年龄/性别属于亲属；缺省回退草稿报告字段
                rel_name = (form.get("rel_name") or "").strip() or payload.get("patient_name")
                rel_age = age if age is not None else payload.get("age")
                rel_gender = gender or payload.get("gender")
                bound_id = _confirmed_relative_id(payload)
                if bound_id is not None:
                    # 软确认或本回合对照 who 已锁定。只改这一位，不用识图称呼再开槽。
                    entry = _save_bound_relative(
                        session, crepo, profile, u, bound_id,
                        name=rel_name, age=rel_age, gender=rel_gender,
                        metrics=selected_dicts,
                        findings=payload.get("findings") or [],
                        exam_date=payload.get("exam_date"),
                        summary=payload.get("summary"),
                        comments=comment or "",
                    )
                else:
                    entry = crepo.upsert_relative_archive(
                        u,
                        age=rel_age, gender=rel_gender,
                        name=rel_name,
                        metrics=selected_dicts,
                        findings=payload.get("findings") or [],
                        exam_date=payload.get("exam_date"),
                        summary=payload.get("summary"),
                        comments=comment or "",
                    )
                if entry is None:
                    if bound_id is not None:
                        archive_note = (
                            "<p style='color:#c0392b'>这份报告已挂在确认过的亲属档上，"
                            "不能按表单姓名另建一位。本人档案未被修改。</p>")
                    else:
                        archive_note = (
                            "<p style='color:#c0392b'>亲属档已满 2 位，未能保存。"
                            "本人档案未被修改。</p>")
                else:
                    history_payload = payload
                    relative_entry = entry
                    if bound_id is not None:
                        history_payload = dict(payload)
                        history_payload["subject_type"] = "relative"
                        history_payload["subject_relative_id"] = bound_id
                        if entry.get("name"):
                            history_payload["patient_name"] = entry.get("name")
                        relative_entry = None
                    _append_history_report(
                        session, profile.id, history_payload, report_metrics, comment,
                        draft_id=draft.id, relative_entry=relative_entry)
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
                source_rec = RecordRepository(session).save_input(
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
            if target != "relative":
                # 本人：每次保存都追加一份历次报告（无勾选指标也留结论）
                _append_history_report(
                    session, profile.id, payload, report_metrics, comment,
                    draft_id=draft.id,
                    source_record_id=source_rec.id if source_rec is not None else None)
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


def _as_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


@router.get("/trend", response_class=HTMLResponse)
def trend_view(u: str = Query(""), sig: str = Query(""),
               metric: str = Query(""), since: str = Query(""),
               label: str = Query(""), until: str = Query("")):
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
    until_dt = None
    if until:
        try:
            until_dt = datetime.fromisoformat(until)
        except ValueError:
            until_dt = None
    from shared.utils.selfquery import extract_points
    from types import SimpleNamespace
    session = get_session()
    try:
        profile = ClientRepository(session).get_or_create(u, "")
        records = RecordRepository(session).list_since(profile.id, since_dt)
    finally:
        session.close()
    if until_dt is not None:
        end = _as_utc(until_dt)
        kept = []
        for rec in records:
            created = getattr(rec, "created_at", None)
            if created is None:
                continue
            if _as_utc(created) < end:
                kept.append(rec)
        records = kept
    points = extract_points(SimpleNamespace(metric=metric, until=until_dt), records)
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
