"""从客户原句抽出指标。数值换算和危急判断仍由代码做，不交给模型。

移植自已关闭的 PR#4（cursor/llm-first-pipeline-e684 @ fd4bcb0）
`ai_platform/converse/metrics.py`，接到当前理解层 → 闸门链路，不引入那套对话执行器。
"""
from __future__ import annotations

import re
from dataclasses import dataclass

_TIME_UNIT_TAIL = re.compile(r"\s*(?:个)?(?:月|年|天|日|周|小时|分钟|分)")
_DELTA_BEFORE = re.compile(r"(?:瘦了|减了|降了|胖了|轻了|重了|掉了)\s*$")
_NOW_BEFORE = re.compile(r"(?:现在|目前|如今)\s*$")
_GLUCOSE_TOPIC = re.compile(r"血糖|空腹|餐后|空臹")
_UNIT = r"(mmol/?L|mg/?dL|mg/dl|mg)"
_CN_DIGIT = {
    "零": 0, "〇": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4,
    "五": 5, "六": 6, "七": 7, "八": 8, "九": 9,
}
_CN_UNIT = {"十": 10, "百": 100, "千": 1000}
_CN_INT = r"[零〇一二两三四五六七八九十百千]"
# 单个「一/两/十/百/千」不是完整读数。「一直」「两次」「十几」「千万」都不能当数字。
_NUM_TOKEN = (
    rf"(?:\d+\s*点\s*\d+|{_CN_INT}+点{_CN_INT}+|{_CN_INT}{{2,}}|\d+(?:\.\d+)?)"
)
_READING_PREFIX = re.compile(
    r"(?:血糖|血压|高压|收缩压|低压|舒张压|体温|发烧|发热|高烧|"
    r"烧了|烧到|烧至|空腹|餐后|随机|测了|到了|是|到|有|为)\s*$"
)


def _spoken_int(token: str) -> int | None:
    """一百九是 190，一百零九是 109，三十九是 39。"""
    if not token:
        return None
    total = 0
    num: int | None = None
    last_unit = 0
    saw_zero = False
    seen = False
    for ch in token:
        if ch in _CN_DIGIT:
            seen = True
            if _CN_DIGIT[ch] == 0 and ch in ("零", "〇"):
                saw_zero = True
                num = None
                continue
            num = _CN_DIGIT[ch]
            continue
        if ch in _CN_UNIT:
            seen = True
            unit = _CN_UNIT[ch]
            total += (1 if num is None else num) * unit
            num = None
            last_unit = unit
            saw_zero = False
            continue
        return None
    if not seen:
        return None
    if num is not None:
        if last_unit >= 100 and not saw_zero:
            total += num * (last_unit // 10)
        else:
            total += num
    return total


def parse_spoken_number(token: str) -> float | None:
    """阿拉伯数字、二点八、2点8、三十九。"""
    text = re.sub(r"\s+", "", token or "")
    if not text:
        return None
    if re.fullmatch(r"\d+(?:\.\d+)?", text):
        return float(text)
    mixed = re.fullmatch(r"(\d+)点(\d+)", text)
    if mixed:
        return float(f"{mixed.group(1)}.{mixed.group(2)}")
    if "点" in text:
        left, right = text.split("点", 1)
        whole = _spoken_int(left) if left else 0
        if whole is None:
            return None
        frac = []
        for ch in right:
            if ch not in _CN_DIGIT and not ch.isdigit():
                return None
            frac.append(str(_CN_DIGIT[ch]) if ch in _CN_DIGIT else ch)
        if not frac:
            return None
        return float(f"{whole}.{''.join(frac)}")
    if re.fullmatch(r"\d+", text):
        return float(text)
    return None if _spoken_int(text) is None else float(_spoken_int(text))


def _complete_chinese_number(token: str) -> bool:
    """完整的中文读数。单独一个「一」或「十」不算。"""
    compact = re.sub(r"\s+", "", token or "")
    if not compact or not re.search(rf"{_CN_INT}", compact):
        return True
    if "点" in compact:
        left, right = compact.split("点", 1)
        return bool(left and right)
    return len(compact) >= 2


_APPROX_TAIL = re.compile(r"(?:多|几|次|点钟|个(?!点))")


def _approximate_reading(token: str, text: str, end: int) -> bool:
    """两三、三四、二三十，以及数字后面的多/几/次/点钟/个。十几也不是读数。"""
    compact = re.sub(r"\s+", "", token or "")
    if re.search(r"[一二两三四五六七八九]{2}", compact):
        return True
    if "十几" in compact or compact.endswith("几"):
        return True
    return bool(_APPROX_TAIL.match((text or "")[end:end + 4]))


def _chinese_reading_context(text: str, start: int, token: str) -> bool:
    """中文数字只认指标名后面，或「是/到/有/测了」后面。"""
    if not re.search(rf"{_CN_INT}", token or ""):
        return True
    if not _complete_chinese_number(token):
        return False
    prefix = (text or "")[max(0, start - 12):start]
    return bool(_READING_PREFIX.search(prefix))


def text_has_value(text: str, value: float) -> bool:
    """原句里有没有这个数。支持阿拉伯数字、N度M、中文数字。"""
    compact = re.sub(r"\s+", "", text or "")
    if abs(value - round(value)) < 1e-9:
        token = str(int(round(value)))
        if re.search(rf"(?<!\d){re.escape(token)}(?:\.\d+)?(?!\d)", compact):
            return True
    else:
        shown = f"{value:.10f}".rstrip("0").rstrip(".")
        if shown in compact:
            return True
        whole = int(value)
        tenths = int(round((value - whole) * 10))
        if tenths and re.search(rf"{whole}(?:度|点){tenths}(?!\d)", compact):
            return True
    for match in re.finditer(
            rf"{_CN_INT}+(?:点{_CN_INT}+)?|\d+点\d+", compact):
        if not _complete_chinese_number(match.group(0)):
            continue
        parsed = parse_spoken_number(match.group(0))
        if parsed is not None and abs(parsed - float(value)) < 0.051:
            return True
    for match in re.finditer(rf"(\d+|{_CN_INT}+)度(\d|{_CN_INT})", compact):
        whole = parse_spoken_number(match.group(1))
        frac_token = match.group(2)
        frac = int(frac_token) if frac_token.isdigit() else _CN_DIGIT.get(frac_token)
        if whole is None or frac is None:
            continue
        if abs(whole - round(whole)) > 1e-9:
            continue
        parsed = int(round(whole)) + frac / 10.0
        if abs(parsed - float(value)) < 0.051:
            return True
    return False


def _capture_number(token: str) -> float | None:
    return parse_spoken_number(token)


def _number_is_duration(text: str, match: re.Match, group: int = 1) -> bool:
    end = match.end(group)
    return bool(_TIME_UNIT_TAIL.match(text[end:end + 6]))


def _slash_pair_is_workout(text: str, match: re.Match) -> bool:
    """运动截图里的「1:30:41 / 149W」不是血压。120/80、190/130 仍算。"""
    start = match.start(1)
    if start > 0 and text[start - 1] == ":":
        return True
    tail = text[match.end(2):match.end(2) + 4]
    return re.match(r"\s*[Ww](?![A-Za-z])", tail) is not None


_GLUCOSE_DELTA = re.compile(
    r"(?:均值|环比|较|相比|差值|变化|波动|\+|＋|−|－|-)"
)


def _glucose_number_is_delta(text: str, match: re.Match) -> bool:
    """「血糖均值环比 +0.8」是变化量，不是一次血糖读数。"""
    gap = (text or "")[match.start():match.start(1)]
    return bool(_GLUCOSE_DELTA.search(gap))


def _number_is_quantity(text: str, match: re.Match, group: int = 1) -> bool:
    """「1杯水」是份量，不是血糖读数。「18口干」「3个点多」仍是读数。"""
    end = match.end(group)
    tail = text[end:end + 4]
    if re.match(r"\s*口(?:干|渴|苦|腔)", tail):
        return False
    if re.match(r"\s*个点", tail):
        return False
    return bool(re.match(r"\s*(?:杯|碗|片|个|颗|口)", tail))


@dataclass
class ExplicitMetric:
    type: str
    value: float
    unit: str
    context: str | None = None


def _glucose_context_at(text: str, start: int) -> str | None:
    window = text[max(0, start - 8):start + 2]
    if "空腹" in window or "空臹" in window:
        return "fasting"
    if "餐后" in window:
        return "postprandial"
    if "随机" in window:
        return "random"
    return None


def _weight_unit(raw: str | None) -> str:
    unit = (raw or "kg").strip().lower()
    if unit in ("公斤", "千克"):
        return "kg"
    return unit or "kg"


def _glucose_unit(raw: str | None) -> str:
    unit = (raw or "").strip()
    if not unit:
        return "mmol/L"
    low = unit.lower().replace(" ", "")
    if "mg" in low:
        return "mg/dL"
    return "mmol/L"


def _add_span(found: list, spans: list[tuple[int, int]], start: int, end: int,
              metric: ExplicitMetric) -> None:
    for left, right in spans:
        if not (end <= left or start >= right):
            return
    spans.append((start, end))
    found.append(metric)


_METRIC_WORD = (
    r"(?:血糖|血压|高压|收缩压|低压|舒张压|体温|发烧|发热|高烧|烧到|烧至|空腹|餐后|随机)"
)
_VAGUE_RANGE = re.compile(r"(?:十几|几十|几百|十几点|几点)")


def has_unparsed_reading_token(text: str) -> bool:
    """指标旁边有没解析成的具体读数。十几这种大概范围不算。"""
    blob = text or ""
    attempt = re.compile(
        rf"{_METRIC_WORD}(?:是|到了|到|有|测了|为)?\s*"
        rf"(\d+\s*点\s*\d*|\d+(?:\.\d+)?|"
        rf"[零〇一二两三四五六七八九十百千]+(?:点[零〇一二两三四五六七八九几]+)?)"
    )
    for match in attempt.finditer(blob):
        token = re.sub(r"\s+", "", match.group(1))
        if not token:
            continue
        # 二点几整段都在低血糖线以下，不能当成「没读数」丢掉。
        if _approximate_reading(token, blob, match.end(1)) and not token.endswith("点几"):
            continue
        if token in ("一点", "有点") or re.fullmatch(r"[一二两]?点", token):
            continue
        if "点" not in token and (_VAGUE_RANGE.fullmatch(token) or token.endswith("几")):
            continue
        if re.fullmatch(r"[一两十百千]", token):
            continue
        if parse_spoken_number(token) is not None and _complete_chinese_number(token):
            continue
        return True
    return False


_APPROX_PHRASE = (
    r"(?:十几|几十|几百|十几点|"
    r"[零〇一二两三四五六七八九]点几|"
    r"[零〇一二两三四五六七八九十百千]{1,8}多|"
    r"[一二两三四五六七八九]{2})"
)


def _approx_bounds(token: str) -> tuple[float, float] | None:
    """N多、十几、N点几的开区间下沿和上沿。两三、次数不算。"""
    compact = re.sub(r"\s+", "", token or "")
    if compact == "十几":
        return 10.0, 20.0
    if compact.endswith("点几") and "点几" in compact:
        whole = parse_spoken_number(compact[: -len("点几")])
        if whole is None:
            return None
        return float(whole), float(whole) + 1.0
    if compact.endswith("多"):
        number = parse_spoken_number(compact[:-1])
        if number is None:
            return None
        base = float(number)
        if base >= 100 and abs(base % 100) < 1e-6:
            step = 100.0
        elif base >= 10 and abs(base % 10) < 1e-6:
            step = 10.0
        else:
            step = 1.0
        return base, base + step
    return None


def _interval_entirely_critical(kind: str, low: float, high: float) -> str | None:
    """开区间 (low, high) 里每一个数都越过危急线时，返回告警旗标。"""
    from shared.constants.redlines import CRITICAL_THRESHOLDS
    limits = CRITICAL_THRESHOLDS
    if kind == "glucose":
        if high <= limits["blood_glucose_low"]:
            return "CRITICAL_HYPOGLYCEMIA"
        if low >= limits["blood_glucose_high"]:
            return "CRITICAL_HYPERGLYCEMIA"
        return None
    if kind == "sys" and low >= limits["blood_pressure_sys_high"]:
        return "CRITICAL_HYPERTENSION"
    if kind == "dia" and low >= limits["blood_pressure_dia_high"]:
        return "CRITICAL_HYPERTENSION"
    if kind == "temp" and low >= limits["body_temperature_high"]:
        return "CRITICAL_TEMPERATURE"
    return None


_RANGE_VALUE = (
    r"(十几|\d+(?:\.\d+)?点几|[零〇一二两三四五六七八九]点几|"
    r"\d+(?:\.\d+)?多|[零〇一二两三四五六七八九十百千]{1,8}多)"
)
_RANGE_SPECS = (
    (re.compile(rf"(?:血压|高压|收缩压)\s*(?:是|有|到了|到|为)?\s*({_RANGE_VALUE})"), "sys"),
    (re.compile(rf"(?:低压|舒张压)\s*(?:是|有|到了|到|为)?\s*({_RANGE_VALUE})"), "dia"),
    (re.compile(
        rf"(?:血糖|空腹|餐后|随机)\s*(?:是|有|到了|到|为|测了)?\s*({_RANGE_VALUE})"),
     "glucose"),
    (re.compile(
        rf"(?:体温|发烧|发热|高烧|烧了|烧到|烧至)\s*({_RANGE_VALUE})"),
     "temp"),
)
_RANGE_COUNT = re.compile(r"^(?:次|点钟|个(?!点))")


def critical_approximate_flags(text: str) -> list[str]:
    """同一句里每种越过危急线的大约数都留下。跨线或没到线的跳过，次数也不算。"""
    blob = text or ""
    found: list[str] = []
    for pattern, kind in _RANGE_SPECS:
        for match in pattern.finditer(blob):
            if _RANGE_COUNT.match(blob[match.end():match.end() + 3]):
                continue
            bounds = _approx_bounds(match.group(1))
            if bounds is None:
                continue
            flag = _interval_entirely_critical(kind, bounds[0], bounds[1])
            if flag and flag not in found:
                found.append(flag)
    return found


def critical_approximate_flag(text: str) -> str | None:
    """整段大约数都在危急线以外。跨线或没到线的返回 None，次数也不算。"""
    flags = critical_approximate_flags(text)
    return flags[0] if flags else None


_METER_LO = re.compile(r"血糖仪.{0,6}(?:显示|示数|是|为)?\s*LO\b", re.IGNORECASE)
_METER_HI = re.compile(r"血糖仪.{0,6}(?:显示|示数|是|为)?\s*HI\b", re.IGNORECASE)


def meter_critical_flags(text: str) -> list[str]:
    """血糖仪显示 LO / HI。同一句两种都出现时各留一个旗标。"""
    blob = text or ""
    found: list[str] = []
    if _METER_LO.search(blob):
        found.append("CRITICAL_HYPOGLYCEMIA")
    if _METER_HI.search(blob):
        found.append("CRITICAL_HYPERGLYCEMIA")
    return found


def meter_critical_flag(text: str) -> str | None:
    """血糖仪显示 LO / HI。没有可写入的数字，但整段都在危急线外。"""
    flags = meter_critical_flags(text)
    return flags[0] if flags else None


def has_vague_reading(text: str) -> bool:
    """大约数，而且整段没有完全越过危急线。十几、一百多。二点几不算。"""
    blob = text or ""
    if not blob or critical_approximate_flag(blob) or meter_critical_flag(blob):
        return False
    if has_unparsed_reading_token(blob):
        return True
    return bool(re.search(
        rf"{_METRIC_WORD}[^。\n]{{0,10}}{_APPROX_PHRASE}", blob))


def qualitative_metric_without_number(text: str) -> bool:
    """说了偏高偏低，但没有精确读数，也不是十几、两三这种大约数。"""
    blob = text or ""
    if not blob or has_vague_reading(blob) or extract_explicit_metrics(blob):
        return False
    return bool(re.search(
        rf"{_METRIC_WORD}[^。\n]{{0,8}}(?:一直|偏高|偏低|很高|很低|有点高|有一点高)",
        blob))


# 体重和数字之间，只有这些连接才是已经测到的读数。
# 「是 / 到了 / 大概」说的是当前值；空着或只隔标点（「体重 70」）也是。
_WEIGHT_UNIT_TOKEN = r"(公斤|千克|kg|斤)"
_MEASURED_WEIGHT_FWD_RE = re.compile(
    rf"体重[\s:：,，、]*(?:是|为|有|到了|大概|大约|约|将近|差不多)?"
    rf"[\s:：,，、]*(\d+(?:\.\d+)?)\s*{_WEIGHT_UNIT_TOKEN}?",
    re.IGNORECASE,
)
_MEASURED_WEIGHT_REV_RE = re.compile(
    rf"(\d+(?:\.\d+)?)\s*{_WEIGHT_UNIT_TOKEN}[\s的:：,，、]{{0,4}}体重",
    re.IGNORECASE,
)
# 旧纠偏窗：最多隔 4 个非数字。窗太宽时「体重减重到65」会把目标当成实测。
_LOOSE_WEIGHT_FWD_RE = re.compile(
    rf"体重[^0-9]{{0,4}}(\d+(?:\.\d+)?)\s*{_WEIGHT_UNIT_TOKEN}?",
    re.IGNORECASE,
)
_LOOSE_WEIGHT_REV_RE = re.compile(
    rf"(\d+(?:\.\d+)?)\s*{_WEIGHT_UNIT_TOKEN}[^。\n]{{0,4}}体重",
    re.IGNORECASE,
)
# 已经说清的目标：「减重到65」「减到65」「想减到65」。不是本次数值。
_GOAL_WEIGHT_RE = re.compile(
    rf"(?:想\s*)?减\s*(?:重\s*)?[到至]\s*(\d+(?:\.\d+)?)\s*{_WEIGHT_UNIT_TOKEN}?",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class _WeightHit:
    start: int
    value: float
    unit: str


def _weight_delta_at(text: str, number_start: int) -> bool:
    prefix = (text or "")[max(0, number_start - 4):number_start]
    return bool(_DELTA_BEFORE.search(prefix))


def _weight_hits(text: str, pattern: re.Pattern) -> list[_WeightHit]:
    hits: list[_WeightHit] = []
    for match in pattern.finditer(text or ""):
        if _number_is_duration(text, match, 1):
            continue
        if _weight_delta_at(text, match.start(1)):
            continue
        raw_unit = match.group(2)
        hits.append(_WeightHit(
            match.start(1),
            float(match.group(1)),
            _weight_unit(raw_unit) if raw_unit else "",
        ))
    return hits


def _goal_weight_hits(text: str) -> list[_WeightHit]:
    return _weight_hits(text, _GOAL_WEIGHT_RE)


def _measured_weight_hits(text: str) -> list[_WeightHit]:
    goal_at = {hit.start for hit in _goal_weight_hits(text)}
    found: list[_WeightHit] = []
    for pattern in (_MEASURED_WEIGHT_FWD_RE, _MEASURED_WEIGHT_REV_RE):
        for hit in _weight_hits(text, pattern):
            if hit.start in goal_at:
                continue
            found.append(hit)
    return found


def goal_weight_mentions(text: str) -> list[tuple[float, str]]:
    """减重到 / 减到 / 想减到 后面的数是目标，不是这次称出来的体重。"""
    return [(hit.value, hit.unit or "kg") for hit in _goal_weight_hits(text)]


def measured_weight_mention(text: str) -> tuple[float, str] | None:
    """原文已经把这个数说成当前体重时，返回 (数值, 单位)。"""
    hits = _measured_weight_hits(text)
    if not hits:
        return None
    hit = hits[0]
    return hit.value, hit.unit or "kg"


def ambiguous_weight_mention(text: str) -> tuple[float, str] | None:
    """数字挨着体重，但看不出是实测还是目标。单位空串表示原文没写单位。

    已经有明确实测，或已经有「减到 / 减重到 / 想减到」，就不算说不清。
    """
    if _measured_weight_hits(text) or _goal_weight_hits(text):
        return None
    for pattern in (_LOOSE_WEIGHT_FWD_RE, _LOOSE_WEIGHT_REV_RE):
        hits = _weight_hits(text, pattern)
        if hits:
            hit = hits[0]
            return hit.value, hit.unit
    return None


def _non_reading_weight_starts(text: str) -> set[int]:
    """目标数，以及挨着「体重」但分不清是不是实测的数。不能当读数。"""
    goal_at = {hit.start for hit in _goal_weight_hits(text)}
    measured_at = {hit.start for hit in _measured_weight_hits(text)}
    loose_at: set[int] = set()
    for pattern in (_LOOSE_WEIGHT_FWD_RE, _LOOSE_WEIGHT_REV_RE):
        loose_at.update(hit.start for hit in _weight_hits(text, pattern))
    return goal_at | (loose_at - measured_at)


def extract_explicit_metrics(text: str) -> list[ExplicitMetric]:
    """抽出本句里的每一个读数。时间单位（3个月）不是读数。危急判断在过滤之前。"""
    text = text or ""
    if not text.strip():
        return []
    found: list[ExplicitMetric] = []
    spans: list[tuple[int, int]] = []

    blocked_weights = _non_reading_weight_starts(text)
    weights: list[tuple[bool, re.Match]] = []
    for match in re.finditer(
            r"(\d+(?:\.\d+)?)\s*(公斤|千克|kg|斤|市斤)(?![A-Za-z0-9])",
            text, re.IGNORECASE):
        if _number_is_duration(text, match, 1):
            continue
        prefix = text[max(0, match.start(1) - 4):match.start(1)]
        if _DELTA_BEFORE.search(prefix):
            continue
        if match.start(1) in blocked_weights:
            continue
        weights.append((bool(_NOW_BEFORE.search(prefix)), match))
    if weights:
        current = [item for item in weights if item[0]]
        chosen = current or weights
        # 「瘦了50斤，现在140斤」只留现在的体重。
        match = chosen[-1][1]
        _add_span(found, spans, match.start(1), match.end(), ExplicitMetric(
            "weight", float(match.group(1)), _weight_unit(match.group(2))))

    glucose_hit = bool(_GLUCOSE_TOPIC.search(text))
    _not_num = "0-9零〇一二两三四五六七八九十百千点"
    glucose_pats = [
        rf"(?:空腹|餐后|随机|空臹)?血糖[^{_not_num}]{{0,6}}({_NUM_TOKEN})\s*({_UNIT})?",
        rf"(?:空腹|餐后|随机|空臹)\s*({_NUM_TOKEN})\s*({_UNIT})?",
    ]
    if glucose_hit:
        glucose_pats.append(
            rf"(?:又测|再测)\s*({_NUM_TOKEN})\s*({_UNIT})?")
    for pattern in glucose_pats:
        for match in re.finditer(pattern, text, re.IGNORECASE):
            if _number_is_duration(text, match, 1) or _number_is_quantity(text, match, 1):
                continue
            if _glucose_number_is_delta(text, match):
                continue
            if not _chinese_reading_context(text, match.start(1), match.group(1)):
                continue
            if _approximate_reading(match.group(1), text, match.end(1)):
                continue
            value = _capture_number(match.group(1))
            if value is None:
                continue
            unit = _glucose_unit(match.group(2) if match.lastindex and match.lastindex >= 2 else None)
            _add_span(
                found, spans, match.start(1), match.end(1),
                ExplicitMetric(
                    "blood_glucose", value, unit,
                    _glucose_context_at(text, match.start(1))))

    for match in re.finditer(r"(\d{2,3})\s*[/／]\s*(\d{2,3})", text):
        if _number_is_duration(text, match, 1) or _slash_pair_is_workout(text, match):
            continue
        _add_span(found, spans, match.start(1), match.end(1), ExplicitMetric(
            "blood_pressure_sys", float(match.group(1)), "mmHg"))
        _add_span(found, spans, match.start(2), match.end(2), ExplicitMetric(
            "blood_pressure_dia", float(match.group(2)), "mmHg"))
    for match in re.finditer(
            rf"(?:血压|高压|收缩压)\s*(?:是|有|到了|为)?\s*({_NUM_TOKEN})(?!\s*[/／])",
            text):
        if not _chinese_reading_context(text, match.start(1), match.group(1)):
            continue
        if _approximate_reading(match.group(1), text, match.end(1)):
            continue
        value = _capture_number(match.group(1))
        if value is None:
            continue
        _add_span(found, spans, match.start(1), match.end(1), ExplicitMetric(
            "blood_pressure_sys", value, "mmHg"))
    for match in re.finditer(
            rf"(?:低压|舒张压)\s*(?:是|有|到了|为)?\s*({_NUM_TOKEN})", text):
        if not _chinese_reading_context(text, match.start(1), match.group(1)):
            continue
        if _approximate_reading(match.group(1), text, match.end(1)):
            continue
        value = _capture_number(match.group(1))
        if value is None:
            continue
        _add_span(found, spans, match.start(1), match.end(1), ExplicitMetric(
            "blood_pressure_dia", value, "mmHg"))

    for match in re.finditer(
            rf"(?:体温|发烧|发热|高烧|烧了|烧到|烧至)\s*({_NUM_TOKEN})"
            rf"\s*(?:℃|°C|度)?\s*(\d|[零〇一二两三四五六七八九])?",
            text):
        if _number_is_duration(text, match, 1):
            continue
        if not _chinese_reading_context(text, match.start(1), match.group(1)):
            continue
        if _approximate_reading(match.group(1), text, match.end(1)):
            continue
        value = _capture_number(match.group(1))
        if value is None:
            continue
        extra = match.group(2)
        if extra and abs(value - round(value)) < 1e-9:
            frac = int(extra) if extra.isdigit() else _CN_DIGIT.get(extra)
            if frac is not None:
                value = int(round(value)) + frac / 10.0
        _add_span(found, spans, match.start(1), match.end(1), ExplicitMetric(
            "body_temperature", value, "℃"))
    for match in re.finditer(r"(?<![0-9.])(\d{2}(?:\.\d+)?)\s*(?:℃|°C)", text):
        prefix = text[max(0, match.start(1) - 2):match.start(1)]
        if prefix in ("外面", "气温", "天气"):
            continue
        _add_span(found, spans, match.start(1), match.end(1), ExplicitMetric(
            "body_temperature", float(match.group(1)), "℃"))
    return found
