"""体成分 / 体检 / 检验报告：只整理数字，绝不当成一餐。

10-10 事故：三张体成分图 +「帮我梳理一下对比」被记成饮食并回复「已记下这餐」。
10-12 事故：用户说「整体分析这份体检报告」误走体成分对比，回「没有体重/BMI」。
"""
from __future__ import annotations

import re

# 单独的「体重」是日常打卡，不是报告。这些词出现才认作报告。
_STRONG = (
    "体脂率", "内脏脂肪", "体成分", "体检报告", "检验报告", "化验单", "化验报告",
    "体测", "骨骼肌", "inbody", "InBody", "体格检查",
)
# 仅体成分语境（不含「体检报告」等化验单词）
_BODY_COMP_STRONG = (
    "体脂率", "内脏脂肪", "体成分", "体测", "骨骼肌", "inbody", "InBody",
)
_WEAK = ("BMI", "bmi", "基础代谢", "体水分", "体脂", "腰臀比")
_COMPARE_ASK = re.compile(r"(梳理|对比|比较|对照|帮我看)")
# 化验/体检报告的整体解读请求（不应走体成分数字对比）
_LAB_OVERALL_ASK = re.compile(
    r"(整体|全面|综合)?分析\s*(下|一下)?\s*(这份|这个|本份)?\s*"
    r"(体检|检验|化验)?报告"
    r"|(体检|检验|化验)报告.{0,8}(整体|全面|综合)?(分析|解读)"
    r"|解读\s*(下|一下)?\s*(这份|这个)?\s*(体检|检验|化验)?报告"
)

_BLOCK = re.compile(r"(?=\[(?:图片|报告|体检报告)\])")
_DATE = re.compile(
    r"(20\d{2}[-/.年]\d{1,2}[-/.月]\d{1,2}日?|\d{1,2}/\d{1,2}|三天前|今天|昨天)"
)
_FIELDS = (
    ("体重", re.compile(r"体重\s*[:：]?\s*(\d+(?:\.\d+)?)")),
    ("BMI", re.compile(r"(?:BMI|bmi)\s*[:：]?\s*(\d+(?:\.\d+)?)")),
    ("体脂率", re.compile(r"体脂率?\s*[:：]?\s*(\d+(?:\.\d+)?)")),
    ("内脏脂肪", re.compile(r"内脏脂肪(?:等级)?\s*[:：]?\s*(\d+(?:\.\d+)?)")),
    ("骨骼肌", re.compile(r"骨骼肌(?:量|率)?\s*[:：]?\s*(\d+(?:\.\d+)?)")),
)


def looks_like_health_report(text: str) -> bool:
    """体成分、体检、化验。日常「体重 70」或普通餐描不命中。"""
    blob = text or ""
    if not blob.strip():
        return False
    if blob.startswith("[报告]") or "[报告]" in blob or "[体检报告]" in blob:
        if any(word in blob for word in _STRONG) or sum(
                1 for word in _WEAK if word in blob) >= 1:
            return True
        if _COMPARE_ASK.search(blob) and ("体重" in blob or "BMI" in blob or "bmi" in blob):
            return True
    strong = [word for word in _STRONG if word in blob]
    if strong:
        return True
    weak_hits = [word for word in _WEAK if word in blob]
    if len(weak_hits) >= 2:
        return True
    if weak_hits and "体重" in blob and _COMPARE_ASK.search(blob):
        return True
    return False


def is_lab_report_overall_ask(text: str) -> bool:
    """用户要整体解读化验/体检报告（不是体成分读数对比）。"""
    t = (text or "").strip()
    if not t:
        return False
    return bool(_LAB_OVERALL_ASK.search(t))


def _has_body_comp_snapshot(text: str) -> bool:
    if _snapshot(text or ""):
        return True
    return any(_snapshot(chunk) for chunk in _chunks(text or ""))


def looks_like_body_comp_compare(text: str) -> bool:
    """仅体成分数字对比路径：文中已有体重/BMI/体脂读数，或体成分强词+对比意图。

    「整体分析这份体检报告」等化验单解读请求返回 False，避免空 BMI 回执。
    """
    blob = text or ""
    if not blob.strip():
        return False
    # 化验整体解读且没有体成分读数 → 不走此路径
    if is_lab_report_overall_ask(blob) and not _has_body_comp_snapshot(blob):
        if not any(w in blob for w in _BODY_COMP_STRONG):
            return False
    if _has_body_comp_snapshot(blob):
        return True
    if any(w in blob for w in _BODY_COMP_STRONG) and (
            _COMPARE_ASK.search(blob) or is_lab_report_overall_ask(blob)):
        return True
    # 带 [报告]/[图片] 前缀的体成分批次（10-10 回归）
    if ("[报告]" in blob or "[图片]" in blob) and (
            any(w in blob for w in _BODY_COMP_STRONG)
            or (sum(1 for w in _WEAK if w in blob) >= 1 and "体重" in blob)):
        return True
    return False


def _chunks(text: str) -> list[str]:
    parts = [p for p in _BLOCK.split(text or "") if p and p.strip()]
    return parts or ([text] if (text or "").strip() else [])


def _snapshot(chunk: str) -> dict | None:
    fields = {}
    for label, pattern in _FIELDS:
        match = pattern.search(chunk or "")
        if match:
            fields[label] = match.group(1)
    if not fields:
        return None
    date = ""
    found = _DATE.search(chunk or "")
    if found:
        date = found.group(1)
    return {"date": date, "fields": fields}


def compare_report_numbers(text: str) -> str:
    """按日期并列数字。不下诊断，不说已记下。"""
    snaps = []
    for chunk in _chunks(text):
        snap = _snapshot(chunk)
        if snap:
            snaps.append(snap)
    if not snaps:
        snap = _snapshot(text or "")
        if snap:
            snaps.append(snap)
    lines = ["这几份数字我按出现顺序排了一下（只对照读数，不下结论）："]
    if not snaps:
        lines.append("· 图里没有对上体重、BMI、体脂率或内脏脂肪这些读数。")
        return "\n".join(lines)
    for index, snap in enumerate(snaps, 1):
        label = snap["date"] or f"第{index}份"
        bits = [f"{name} {value}" for name, value in snap["fields"].items()]
        lines.append(f"· {label}：{'，'.join(bits)}")
    if len(snaps) >= 2:
        first, last = snaps[0], snaps[-1]
        changes = []
        for name in first["fields"]:
            if name in last["fields"] and first["fields"][name] != last["fields"][name]:
                changes.append(f"{name} {first['fields'][name]} → {last['fields'][name]}")
        if changes:
            lines.append("前后变化：" + "；".join(changes) + "。")
    return "\n".join(lines)


def format_lab_report_brief(payload: dict | None) -> str:
    """用草稿/挂起包里的指标与结论拼一段整体解读骨架（无 LLM）。"""
    payload = payload or {}
    lines: list[str] = []
    summary = (payload.get("summary") or "").strip()
    who_bits = [x for x in [
        str(payload.get("patient_name") or "").strip(),
        (f'{payload.get("age")}岁' if payload.get("age") is not None else ""),
        str(payload.get("gender") or "").strip(),
    ] if x]
    exam_date = str(payload.get("exam_date") or "").strip()
    head = "、".join(who_bits) if who_bits else ""
    if exam_date:
        head = f"{head} · {exam_date}" if head else exam_date
    if head or summary:
        lines.append(f"报告要点：{head + '；' if head else ''}{summary or '已识别主要项目'}".rstrip("；"))

    metrics = payload.get("metrics") or []
    flagged = []
    normals = []
    for m in metrics[:40]:
        if not isinstance(m, dict):
            continue
        name = m.get("name") or m.get("type") or "项目"
        val = m.get("value")
        unit = m.get("unit") or ""
        flag = str(m.get("flag") or "").upper()
        bit = f"{name} {val}{unit}".strip()
        if flag == "H":
            flagged.append(f"{bit}↑")
        elif flag == "L":
            flagged.append(f"{bit}↓")
        else:
            normals.append(bit)
    if flagged:
        lines.append("需关注：" + "；".join(flagged[:12]) + "。")
    elif metrics:
        lines.append(f"已核对 {len(metrics)} 项指标（未见明确偏高/偏低标记）。")

    findings = [str(f).strip() for f in (payload.get("findings") or []) if str(f).strip()]
    if findings:
        lines.append("影像/文字结论：" + "；".join(findings[:8]) + "。")

    comments = (payload.get("comments") or "").strip()
    if comments:
        lines.append("")
        lines.append(comments)

    if not lines:
        return ""
    if not comments:
        lines.append("以上仅按报告读数整理，不做诊断；正式结论须顾问复核。")
    return "\n".join(lines)
