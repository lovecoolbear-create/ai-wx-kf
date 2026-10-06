"""S15 纠错撤销意图识别（纯代码，不占 LLM）

识别客户对「最近一条打卡」的更正/撤销请求，返回结构化提示。
提示放进模型上下文，不再短路成固定回复。改不改由模型动作决定，
执行器再做归属和时间窗校验。

动作：
- delete：撤销/删掉/取消/作废 最近一条
- modify：记错/改一下/更正/误记/写错 最近一条，并附带新数值

不依赖 LLM 解析指标类型：类型优先取用户措辞里的关键词（血糖/血压/…），
实在没有则由管道按「记录里唯一指标」或「询问」兜底。
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Optional

# 撤销类关键词（命中即 delete）
_DELETE_PAT = re.compile(
    r"(撤销|撤掉|删了|删掉|删除|作废|不要这条|那条不算|记错.*(删|撤销))")
# 更正类关键词（命中即 modify）—— 用词明确，避免误伤「改天」「其实」等日常表达
_MODIFY_PAT = re.compile(
    r"(记错|记错了|写错|写错了|录错|录错了|误记|弄错|改一下|改了|改正|更正|更正一下|纠正|刚才.*(记|写|录)错|那条.*错)")
# 数值（支持小数与千分位）
_NUMBER = re.compile(r"(\d+(?:\.\d+)?)")

# 指标关键词 → 规一类型（与 _METRIC_LABEL_CN / KNOWN_METRIC_TYPES 对齐）
_METRIC_HINTS = [
    (re.compile(r"血糖"), "blood_glucose"),
    (re.compile(r"血压"), "blood_pressure"),
    (re.compile(r"体重"), "weight"),
    (re.compile(r"心率|心跳"), "heart_rate"),
    (re.compile(r"睡眠|睡了|睡了多久"), "sleep_duration"),
    (re.compile(r"体温|发烧|发热"), "body_temperature"),
    (re.compile(r"早餐|早饭"), "breakfast"),
    (re.compile(r"午饭|午餐"), "lunch"),
    (re.compile(r"晚饭|晚餐"), "dinner"),
    (re.compile(r"刚才那条|刚那条"), "latest"),
    (re.compile(r"刚才那顿"), "recent_meal"),
    (re.compile(r"这餐|这顿|这一餐|饮食|那一餐|那餐|那顿"), "diet"),
    (re.compile(r"运动|跑步|走路"), "exercise"),
    (re.compile(r"尿酸"), "uric_acid"),
    (re.compile(r"胆固醇|血脂"), "blood_lipid_tc"),
]


# 「刚才那条」没有说是饭还是血糖。这种提示不能拿去删。
CONCRETE_REVOKE_HINTS = frozenset({
    "blood_glucose", "blood_pressure", "weight", "heart_rate",
    "sleep_duration", "body_temperature", "breakfast", "lunch", "dinner",
    "recent_meal", "diet", "exercise", "uric_acid", "blood_lipid_tc",
})


def names_record_type(hint: str | None) -> bool:
    return (hint or "") in CONCRETE_REVOKE_HINTS


@dataclass
class CorrectionSpec:
    action: str              # delete / modify
    value: Optional[float] = None
    metric_hint: Optional[str] = None
    # 血压成对：130/85。value 是收缩压，value_dia 是舒张压
    value_dia: Optional[float] = None


def detect_correction(text: str) -> Optional[CorrectionSpec]:
    t = (text or "").strip()
    if not t:
        return None
    is_delete = bool(_DELETE_PAT.search(t))
    is_modify = bool(_MODIFY_PAT.search(t))
    if not (is_delete or is_modify):
        return None
    action = "delete" if is_delete else "modify"
    value: Optional[float] = None
    value_dia: Optional[float] = None
    if action == "modify":
        pair = re.search(r"(\d{2,3})\s*[/／]\s*(\d{2,3})", t)
        if pair:
            value = float(pair.group(1))
            value_dia = float(pair.group(2))
        else:
            m = _NUMBER.search(t)
            if m:
                value = float(m.group(1))
    hint = None
    for pat, typ in _METRIC_HINTS:
        if pat.search(t):
            hint = typ
            break
    return CorrectionSpec(
        action=action, value=value, metric_hint=hint, value_dia=value_dia)
