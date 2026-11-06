"""两期化验对照页。只排已识别的数值，不做诊断。

链接由 h5.sign.lab_compare_url 签发。查询串绑定客户、就诊人槽和两份报告 id，
不放姓名。签名不符、过期或报告不属于该客户，一律 403，并返回和成功页同一套
HTML（utf-8），不回裸 JSON。
"""
from __future__ import annotations

import html

from fastapi import APIRouter, Query
from fastapi.responses import HTMLResponse

from h5.sign import verify_lab_compare
from persistence.db import get_session
from persistence.models import HealthReport, RelativeProfile
from persistence.repositories import ClientRepository
from shared.utils.report_text import build_lab_compare_grid

router = APIRouter(prefix="/h5", tags=["h5-lab-compare"])

# Lucy 定稿。标题 / 正文 / 引导分开写，页面上原样出现，不加错误码或硬闸说明。
_DENY_TITLE = "对照链接已失效"
_DENY_BODY = "这份体检对照打不开了，多半是链接过期或档案已更新。"
_DENY_CTA = "请回到企微对话，再说一次「对比」，我给你发新的对照链接。"


def render_lab_compare_deny_page() -> str:
    """签名、过期或归属对不上时的人话页。版式跟成功页同一套，正文用 Lucy 定稿。"""
    title = html.escape(_DENY_TITLE)
    body = html.escape(_DENY_BODY)
    cta = html.escape(_DENY_CTA)
    return f"""<!DOCTYPE html>
<html lang="zh-CN"><head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{title}</title>
<style>
body {{ margin:0; font-family:"PingFang SC","Noto Sans SC",sans-serif;
  background:#f6f4f1; color:#1a1a1a; font-size:15px; }}
main {{ max-width:720px; margin:0 auto; padding:16px 14px 32px; }}
h1 {{ font-size:20px; margin:0 0 6px; }}
.who {{ color:#2c5f4a; font-weight:600; margin:0 0 4px; line-height:1.6; }}
.sub {{ color:#6b6560; font-size:13px; margin:0 0 14px; line-height:1.6; }}
</style></head><body><main>
<h1>{title}</h1>
<p class="who">{body}</p>
<p class="sub">{cta}</p>
</main></body></html>"""


def _deny() -> HTMLResponse:
    return HTMLResponse(
        render_lab_compare_deny_page(),
        status_code=403,
        media_type="text/html; charset=utf-8",
    )


def _period_from_report(row: HealthReport, who: str) -> dict:
    subject = "relative" if who.startswith("r") else "self"
    relative_id = int(who[1:]) if subject == "relative" else None
    return {
        "exam_date": str(row.exam_date or "").strip(),
        "report_id": row.id,
        "subject_type": subject,
        "relative_id": relative_id,
        "metrics": [
            {
                "name": (ind.raw_name or ind.name or "").strip(),
                "value": ind.value,
                "unit": ind.unit or "",
                "ref_range": ind.ref_range or "",
                "flag": ind.abnormal_flag or "",
            }
            for ind in (row.indicators or [])
        ],
    }


def _load_subject(session, uid: str, who: str, report_a: str, report_b: str):
    profile = ClientRepository(session).get_by_external_userid(uid)
    if profile is None:
        return None
    try:
        ids = [int(report_a), int(report_b)]
    except (TypeError, ValueError):
        return None
    rows = []
    for report_id in ids:
        row = session.get(HealthReport, report_id)
        if row is None or row.client_id != profile.id:
            return None
        if (row.doc_kind or "") == "body_comp":
            return None
        rows.append(row)
    if who == "self":
        if any((row.subject_type or "") != "self" for row in rows):
            return None
        return "本人", rows
    if not who.startswith("r"):
        return None
    try:
        relative_id = int(who[1:])
    except ValueError:
        return None
    if any(
            (row.subject_type or "") != "relative" or row.relative_id != relative_id
            for row in rows):
        return None
    relative = session.get(RelativeProfile, relative_id)
    if relative is None or relative.client_id != profile.id:
        return None
    name = (relative.name or "").strip()
    label = f"亲属（{name}）" if name else "亲属"
    return label, rows


def _cell_html(cell: dict) -> str:
    value = html.escape(str(cell.get("value") or "").strip() or "—")
    unit = html.escape(str(cell.get("unit") or "").strip())
    ref = html.escape(str(cell.get("ref") or "").strip())
    mark = html.escape(str(cell.get("mark") or "").strip())
    bits = [value]
    if unit:
        bits.append(f" {unit}")
    body = "".join(bits)
    extra = []
    if ref:
        extra.append(f'<div class="ref">参考 {ref}</div>')
    if mark:
        extra.append(f'<div class="mark">{mark}</div>')
    return body + "".join(extra)


def render_lab_compare_page(subject: str, grid: dict) -> str:
    columns = list(grid.get("columns") or [])
    heads = "".join(f"<th>{html.escape(str(col))}</th>" for col in columns)
    body_rows = []
    for row in grid.get("rows") or []:
        cells = "".join(f"<td>{_cell_html(cell)}</td>" for cell in row.get("cells") or [])
        delta = html.escape(str(row.get("delta") or "").strip())
        arrow = html.escape(str(row.get("delta_mark") or "").strip())
        delta_bit = f"{delta} {arrow}".strip() or "—"
        body_rows.append(
            f"<tr><th>{html.escape(str(row.get('name') or ''))}</th>"
            f"{cells}<td class='delta'>{delta_bit}</td></tr>"
        )
    span = "｜".join(html.escape(str(col)) for col in columns)
    table = (
        "<table><thead><tr><th>项目</th>"
        f"{heads}<th>相差</th></tr></thead><tbody>"
        + "".join(body_rows)
        + "</tbody></table>"
    ) if body_rows else "<p class='empty'>这两期没有可并排的项目。</p>"
    return f"""<!DOCTYPE html>
<html lang="zh-CN"><head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>两期对照</title>
<style>
body {{ margin:0; font-family:"PingFang SC","Noto Sans SC",sans-serif;
  background:#f6f4f1; color:#1a1a1a; font-size:15px; }}
main {{ max-width:720px; margin:0 auto; padding:16px 14px 32px; }}
h1 {{ font-size:20px; margin:0 0 6px; }}
.who {{ color:#2c5f4a; font-weight:600; margin:0 0 4px; }}
.sub {{ color:#6b6560; font-size:13px; margin:0 0 14px; }}
.wrap {{ overflow-x:auto; background:#fff; border:1px solid #ddd6cc; border-radius:12px; }}
table {{ border-collapse:collapse; width:100%; min-width:420px; }}
th, td {{ border-bottom:1px solid #eee; padding:8px 10px; text-align:left; vertical-align:top; }}
thead th {{ font-size:13px; color:#6b6560; font-weight:600; }}
tbody th {{ font-weight:600; }}
.ref, .mark {{ color:#6b6560; font-size:12px; }}
.delta {{ white-space:nowrap; }}
.foot {{ margin-top:14px; text-align:center; color:#6b6560; font-size:13px; }}
.empty {{ padding:16px; color:#6b6560; }}
</style></head><body><main>
<h1>两期对照</h1>
<p class="who">对照对象：{html.escape(subject)}</p>
<p class="sub">{span}</p>
<div class="wrap">{table}</div>
<p class="foot">相差＝后一期减前一期；↑↓只表示数值增减或报告上的高低标记。只整理，不做诊断。</p>
</main></body></html>"""


@router.get("/lab-compare", response_class=HTMLResponse)
def lab_compare_page(
        u: str = Query(""),
        who: str = Query(""),
        a: str = Query(""),
        b: str = Query(""),
        exp: str = Query(""),
        sig: str = Query(""),
):
    if not verify_lab_compare(u, who, a, b, exp, sig):
        return _deny()
    session = get_session()
    try:
        loaded = _load_subject(session, u, who, a, b)
        if loaded is None:
            return _deny()
        subject, rows = loaded
        periods = [_period_from_report(row, who) for row in rows]
        grid = build_lab_compare_grid(periods)
        if not grid:
            return _deny()
        page = render_lab_compare_page(subject, grid)
    finally:
        session.close()
    return page
