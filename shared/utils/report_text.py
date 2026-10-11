"""体成分 / 体检 / 检验报告：只整理数字，绝不当成一餐。

10-10 事故：三张体成分图 +「帮我梳理一下对比」被记成饮食并回复「已记下这餐」。
"""
from __future__ import annotations

import re

# 单独的「体重」是日常打卡，不是报告。这些词出现才认作报告。
_STRONG = (
    "体脂率", "内脏脂肪", "体成分", "体检报告", "检验报告", "化验单", "化验报告",
    "体测", "骨骼肌", "inbody", "InBody", "体格检查",
)
_WEAK = ("BMI", "bmi", "基础代谢", "体水分", "体脂", "腰臀比")
_COMPARE_ASK = re.compile(r"(梳理|对比|比较|对照|帮我看)")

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
