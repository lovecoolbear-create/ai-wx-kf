"""原文危急扫描：在理解层之前用代码看读数、症状和主语。

中文数字只认读数位置；整段都越过危急线的大约数（190多、二点几）会告警；
血糖仪 LO/HI 告警但不落一个假数字。家人读数只提醒，不写进当前档案。
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

from shared.utils.unit_converter import normalize
from shared.utils.utterance_metrics import (
    ExplicitMetric,
    critical_approximate_flag,
    critical_approximate_flags,
    extract_explicit_metrics,
    has_vague_reading,
    meter_critical_flag,
    meter_critical_flags,
)

# 胸口疼 / 胸疼 / 嘴角歪了 / 出冷汗手抖快晕了。不把单独的「疼」或「头晕」收成急救。
CRITICAL_SYMPTOM = re.compile(
    r"(胸痛|胸闷|胸口|胸疼|心口疼|心口痛|嘴角歪|口角歪|"
    r"晕倒|昏迷|晕厥|呼吸困难|喘不上气|大出血|呕血|"
    r"剧烈头痛|意识不清|意识模糊|抽搐|"
    r"出冷汗|冷汗.*手抖|手抖.*(?:快)?晕|快晕了)"
)

# 长的称呼放前面，避免「爸」先吃掉「爸爸」。
_KINSHIP = (
    "妈妈|爸爸|母亲|父亲|外婆|外公|婆婆|公公|爷爷|奶奶|岳父|岳母|"
    "老公|老婆|儿子|女儿|孩子|先生|太太|家人|对象|爱人|"
    "妈|爸|爹|娘"
)
# 我/我的+称呼、句首称呼、他/她在测血糖血压。他汀是药名，不是第三人称。
_NOT_SELF = re.compile(
    rf"(?:我的|我)(?:{_KINSHIP})"
    rf"|^(?:{_KINSHIP})"
    rf"|(?:他们|她们|他|她)(?!汀)[^。\n，,]{{0,6}}(?:测|血糖|血压)"
)

# 顾问侧要进草稿的不适。急救症状已在 CRITICAL_SYMPTOM 里先被截住。
SYMPTOM_TOPIC = re.compile(
    r"(头晕|头疼|头痛|恶心|胸闷|胸疼|胸口|心慌|乏力|不舒服|"
    r"拉肚子|腹泻|嘴角|发冷|盗汗|手抖|发烧)"
)

_FAMILY_REPLY = {
    "CRITICAL_HYPOGLYCEMIA": (
        "这是家人的血糖读数，低于 3.9 mmol/L，请尽快联系医护或身旁的人协助。"
        "这条不会写入当前档案。"
    ),
    "CRITICAL_HYPERGLYCEMIA": (
        "这是家人的血糖读数，明显高于安全范围，请尽快联系医护。"
        "这条不会写入当前档案。"
    ),
    "CRITICAL_HYPERTENSION": (
        "这是家人的血压读数，明显高于安全范围，请尽快联系医护。"
        "这条不会写入当前档案。"
    ),
    "CRITICAL_TEMPERATURE": (
        "这是家人的体温读数，明显过高，请尽快就医。这条不会写入当前档案。"
    ),
    "REDLINE_EMERGENCY": (
        "家人这个情况比较紧急，请马上拨打 120 或去最近的医院急诊。"
        "这条不会写入当前档案。"
    ),
}

FAMILY_READING_ACK = "这是家人的读数，不会写入当前档案。需要的话可以把仪器上的数字再发一遍。"

VAGUE_EXACT_ASK = (
    "这个大概范围没法判断安不安全。把仪器上的准确数字发过来，"
    "比如血糖 6.8，或血压 128/82。"
)


def subject_is_self(text: str) -> bool:
    """家人或第三人称读数不是当前客户本人。

    认「我/我的+称呼」、句首称呼（爸血糖、婆婆血糖），以及他/她在测血糖血压。
    """
    return not bool(_NOT_SELF.search((text or "").strip()))


# 档案里的关系词和口语称呼对得上就算同一位。只服务亲属档匹配，不拿来拦记录查询。
_RELATION_GROUPS = (
    frozenset({"老公", "丈夫", "先生"}),
    frozenset({"老婆", "妻子", "太太", "爱人"}),
    frozenset({"爸爸", "父亲", "爸", "爹"}),
    frozenset({"妈妈", "母亲", "妈", "娘"}),
    frozenset({"爷爷", "外公"}),
    frozenset({"奶奶", "外婆"}),
    frozenset({"儿子", "孩子"}),
    frozenset({"女儿", "孩子"}),
    frozenset({"婆婆",}),
    frozenset({"公公",}),
    frozenset({"岳父",}),
    frozenset({"岳母",}),
    frozenset({"对象",}),
    frozenset({"家人",}),
)


def other_person_term(text: str) -> str | None:
    """从已有亲属词表里抽出称呼。没有就返回 None，不另做一份拒绝名单。"""
    t = (text or "").strip()
    matched = re.search(rf"(?:我的|我)({_KINSHIP})", t)
    if matched:
        return matched.group(1)
    matched = re.search(rf"^({_KINSHIP})", t)
    if matched:
        return matched.group(1)
    return None


def same_relation(left: str, right: str) -> bool:
    """老公和丈夫、爸爸和爸，算同一关系。对不上就 False，不猜。"""
    a = (left or "").strip()
    b = (right or "").strip()
    if not a or not b:
        return False
    if a == b:
        return True
    for group in _RELATION_GROUPS:
        if a in group and b in group:
            return True
    return False


def symptom_topic(text: str) -> bool:
    return bool(SYMPTOM_TOPIC.search(text or ""))


@dataclass
class CriticalHit:
    flag: str
    reply: str
    metrics: list = field(default_factory=list)
    write: bool = False
    subject_self: bool = True
    kind: str = "explicit"  # explicit | approx | meter | symptom
    flags: list = field(default_factory=list)

    def __post_init__(self) -> None:
        if not self.flags:
            self.flags = [self.flag]


def _family_or_self(flag: str, self_reply: str, *, is_self: bool) -> str:
    if is_self:
        return self_reply
    return _FAMILY_REPLY.get(flag, FAMILY_READING_ACK)


def _self_template(flag: str, *, allow_hypo_b: bool) -> str:
    from ai_platform.safety_gate import templates
    if flag == "CRITICAL_HYPOGLYCEMIA":
        return (templates.CRITICAL_HYPOGLYCEMIA_B if allow_hypo_b
                else templates.CRITICAL_HYPOGLYCEMIA_A)
    if flag == "CRITICAL_HYPERGLYCEMIA":
        return templates.CRITICAL_HYPERGLYCEMIA_A
    if flag == "CRITICAL_HYPERTENSION":
        return templates.CRITICAL_HYPERTENSION_A
    if flag == "CRITICAL_TEMPERATURE":
        return templates.CRITICAL_TEMPERATURE_A
    return templates.REDLINE_EMERGENCY_REPLY


def _glucose_mmol(value: float, unit: str) -> float | None:
    """没写单位、数值落在 mg/dL 量级时不当成几十 mmol 的高血糖。"""
    unit_l = (unit or "").lower()
    if "mg" in unit_l:
        return value / 18.0
    if value >= 35:
        return value / 18.0
    return value


def _critical_flag(kind: str, value: float, thresholds: dict) -> str | None:
    if kind == "blood_glucose":
        if value < thresholds["blood_glucose_low"]:
            return "CRITICAL_HYPOGLYCEMIA"
        if value > thresholds["blood_glucose_high"]:
            return "CRITICAL_HYPERGLYCEMIA"
    elif kind == "body_temperature" and value > thresholds["body_temperature_high"]:
        return "CRITICAL_TEMPERATURE"
    elif kind == "blood_pressure_sys" and value > thresholds["blood_pressure_sys_high"]:
        return "CRITICAL_HYPERTENSION"
    elif kind == "blood_pressure_dia" and value > thresholds["blood_pressure_dia_high"]:
        return "CRITICAL_HYPERTENSION"
    return None


def _normalize_explicit(rows: list[ExplicitMetric]) -> list:
    from ai_platform.safety_gate.gate import NormalizedMetric
    out = []
    for row in rows:
        value = row.value
        unit = row.unit
        if row.type == "blood_glucose":
            mmol = _glucose_mmol(value, unit)
            if mmol is None:
                continue
            if mmol != value:
                value, unit = mmol, "mmol/L"
        norm = normalize(row.type, value, unit)
        if norm is None:
            continue
        out.append(NormalizedMetric(
            type=row.type, value=norm[0], unit=norm[1],
            raw_value=row.value, raw_unit=row.unit or unit,
            context=row.context,
        ))
    return out


def explicit_supports(text: str, metric_type: str, value: float) -> bool:
    """模型抽出的危急值必须能在原句读数里对上，含 mg/dL 换算。"""
    for row in extract_explicit_metrics(text or ""):
        if row.type != metric_type:
            continue
        if abs(row.value - value) < 0.15:
            return True
        if metric_type == "blood_glucose":
            if abs(row.value / 18.0 - value) < 0.15:
                return True
    return False


def drop_invented_critical(text: str, metrics: list, thresholds: dict) -> list:
    """模型编出来的危急读数丢掉。非危急指标留着，交给原有落库。"""
    kept = []
    for metric in metrics or []:
        flag = _critical_flag(getattr(metric, "type", ""), float(metric.value), thresholds)
        if flag and not explicit_supports(text or "", metric.type, float(metric.value)):
            continue
        kept.append(metric)
    return kept


_CRITICAL_SEVERITY = (
    "REDLINE_EMERGENCY",
    "CRITICAL_HYPOGLYCEMIA",
    "CRITICAL_HYPERTENSION",
    "CRITICAL_HYPERGLYCEMIA",
    "CRITICAL_TEMPERATURE",
)


def order_critical_flags(flags: list[str]) -> list[str]:
    """多种危急按轻重排列。症状、低血糖、血压在前，高血糖和体温在后。"""
    rank = {name: i for i, name in enumerate(_CRITICAL_SEVERITY)}
    seen: list[str] = []
    for flag in flags or []:
        if flag and flag not in seen:
            seen.append(flag)
    return sorted(seen, key=lambda flag: rank.get(flag, len(rank)))


def combined_critical_reply(flags: list[str], *, allow_hypo_b: bool,
                            is_self: bool) -> str:
    """每种危急用原来的模板接在一起。不改各条里的 120 用语。"""
    parts: list[str] = []
    for flag in order_critical_flags(flags):
        text = _family_or_self(
            flag, _self_template(flag, allow_hypo_b=allow_hypo_b), is_self=is_self)
        text = (text or "").strip()
        if text and text not in parts:
            parts.append(text)
    return "\n".join(parts)


def assess_critical(text: str, thresholds: dict, *,
                    allow_hypo_b: bool = False) -> CriticalHit | None:
    """原文里的危急。没有就返回 None（大约数但没整段越线、日常话都不算）。

    同一句里多种危急各留一个旗标，客户话术按轻重把原来的模板接上。
    """
    blob = text or ""
    is_self = subject_is_self(blob)
    flags: list[str] = []
    sources: dict[str, str] = {}
    metrics = []
    write = False

    def add(flag: str | None, source: str) -> None:
        if not flag or flag in flags:
            return
        flags.append(flag)
        sources[flag] = source

    if CRITICAL_SYMPTOM.search(blob):
        add("REDLINE_EMERGENCY", "symptom")
    for flag in meter_critical_flags(blob):
        add(flag, "meter")
    for flag in critical_approximate_flags(blob):
        add(flag, "approx")
    rows = extract_explicit_metrics(blob)
    if rows:
        for metric in _normalize_explicit(rows):
            flag = _critical_flag(metric.type, metric.value, thresholds)
            if not flag:
                continue
            add(flag, "explicit")
            guessed = (
                metric.type == "blood_glucose"
                and metric.raw_value >= 35
                and "mg" not in (metric.raw_unit or "").lower()
            )
            if is_self and not guessed:
                metrics.append(metric)
                write = True
    if not flags:
        return None
    ordered = order_critical_flags(flags)
    kind = sources.get(ordered[0], "explicit")
    # 症状在场时不把读数写进档案。各条模板原文不动。
    if "REDLINE_EMERGENCY" in ordered and sources.get("REDLINE_EMERGENCY") == "symptom":
        metrics = []
        write = False
    primary = ordered[0]
    return CriticalHit(
        flag=primary,
        reply=combined_critical_reply(
            ordered, allow_hypo_b=allow_hypo_b, is_self=is_self),
        metrics=metrics, write=write,
        subject_self=is_self, kind=kind, flags=ordered,
    )


def vague_exact_ask(text: str) -> str | None:
    """血糖十几这类跨线大约数：追问准确数字，不告警。"""
    blob = text or ""
    if not blob or critical_approximate_flag(blob) or meter_critical_flag(blob):
        return None
    if CRITICAL_SYMPTOM.search(blob):
        return None
    if has_vague_reading(blob):
        return VAGUE_EXACT_ASK
    return None


def family_reading_ack(text: str) -> str | None:
    """家人的非危急读数：提醒，不写档。危急由 assess_critical 先处理。"""
    blob = text or ""
    if subject_is_self(blob):
        return None
    if not extract_explicit_metrics(blob):
        return None
    return FAMILY_READING_ACK
