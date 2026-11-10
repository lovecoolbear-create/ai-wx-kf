"""S14 对话式自查：自然语言查数 → 确定性统计回复

铁律：解析、统计、渲染全部纯代码，不过 LLM（数值计算永不交给 AI）。
血压特殊处理：sys/dia 按同一条打卡记录成对统计。
时区按北京时间（UTC+8）计算「今天/本周」等自然日边界。
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

_CN = timezone(timedelta(hours=8))

# 指标关键词 → 标准类型（与 PLAUSIBLE_RANGES / unit_converter 对齐）
_METRIC_MAP = {
    "血糖": "blood_glucose",
    "血压": "blood_pressure",       # 特殊：sys/dia 成对
    "体重": "weight",
    "心率": "heart_rate",
    "脉搏": "heart_rate",
    "睡眠": "sleep_duration",
    "体温": "body_temperature",
}

# 明确的查数提示。单字「看 / 记录」太宽，单独处理（见 _has_query_hint）
_QUERY_HINTS = ("怎么样", "如何", "多少", "情况", "统计", "汇总", "平均", "看看", "查看")

# 时段数字（近30天）不是指标读数
_DURATION_NUM = re.compile(
    r"\d+(?:\.\d+)?\s*(?:个)?(?:天|日|周|月|年|小时|分钟|分)"
)
_METRIC_READING = re.compile(
    r"(血糖|血压|体重|心率|脉搏|睡眠|体温).{0,6}\d"
    r"|\d+(?:\.\d+)?\s*(?:mmol/?l|mmhg|公斤|千克|kg|斤|次/?分|℃)"
    r"|\d{2,3}\s*[/／]\s*\d{2,3}",
    re.IGNORECASE,
)

_UNIT_LABEL = {
    "blood_glucose": "mmol/L", "weight": "kg", "heart_rate": "次/分",
    "sleep_duration": "小时", "body_temperature": "℃",
}
_METRIC_LABEL = {
    "blood_glucose": "血糖", "blood_pressure": "血压", "weight": "体重",
    "heart_rate": "心率", "sleep_duration": "睡眠时长", "body_temperature": "体温",
}

# 无数据话术的引导示例（按指标给合理示例值，避免「体重 6.5」这种荒谬文案）
_METRIC_EXAMPLE = {
    "blood_glucose": "血糖 6.5",
    "blood_pressure": "血压 130/85",
    "weight": "体重 70公斤",
    "heart_rate": "心率 72",
    "sleep_duration": "睡眠 7小时",
    "body_temperature": "体温 36.5",
}


@dataclass
class QuerySpec:
    metric: str          # blood_glucose / blood_pressure / ...
    metric_label: str
    since: datetime      # UTC aware，含起点
    time_label: str      # 近7天 / 今天 / 9月和10月 ...
    until: datetime | None = None  # UTC aware，不含终点；None 表示开到现在


# 曲线/趋势/走势没有写时间窗时，S10 用这一段，不再退回文字统计或化验对照。
# 点名的月份、近 N 天、近 N 个月优先于这个默认窗。
_CURVE_DEFAULT_DAYS = 90
_CURVE_WORDS = ("曲线", "趋势", "走势")
_LAB_CONTEXT = re.compile(r"(体检|化验|检验|报告|化验单|两份单)")
_COMPARE_VERB = re.compile(r"(对比|比较(?!好)|对照)")
_MONTH_LIST = re.compile(
    r"(?<!\d)((?:1[0-2]|[1-9])(?:\s*[.．、，,]\s*(?:1[0-2]|[1-9]))+)\s*月"
)
_MONTH_DOTS = re.compile(
    r"(?<!\d)((?:1[0-2]|[1-9])(?:\s*[.．、，,]\s*(?:1[0-2]|[1-9])){2,5})(?!\d)"
)
_MONTH_ONE = re.compile(
    r"(?<!\d)(1[0-2]|[1-9]|十二|十一|十|[一二三四五六七八九])\s*月"
)
_N_MONTHS = re.compile(
    r"(?:近|最近)?\s*"
    r"(12|11|10|[1-9]|十二|十一|十|两|[一二三四五六七八九])\s*个\s*月"
)
_CN_MONTH = {
    "十二": 12, "十一": 11, "十": 10, "九": 9, "八": 8, "七": 7,
    "六": 6, "五": 5, "四": 4, "三": 3, "二": 2, "一": 1,
}
_CN_N = {
    "一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5, "六": 6,
    "七": 7, "八": 8, "九": 9, "十": 10, "十一": 11, "十二": 12,
}
_SUBJECT_GLUE = re.compile(
    r"^(?:请|麻烦|帮我|帮忙|给我|我要|想要|要|看一下|看下|看看|看|查|问|"
    r"对比一下|对比下|对比|比较一下|比较|对照一下|对照|做一下|做下|只做|"
    r"那就|那就只做|再|一份|一个|个)+"
)
_BARE_FOLLOWUP = re.compile(
    r"^(?:我|自己|我自己)的?$|^([\u4e00-\u9fff]{2,8})的$"
)


def _has_metric_reading(text: str) -> bool:
    """原文里已经有指标数值（去掉「近7天」这类时段后）。打卡交给正常链路。"""
    stripped = _DURATION_NUM.sub(" ", text or "")
    return bool(_METRIC_READING.search(stripped))


def _has_query_hint(text: str) -> bool:
    """查数提示。收紧「看 / 记录」，避免「看见血糖」「帮我记录血糖 6.5」被当成查询。"""
    t = text or ""
    if any(h in t for h in _QUERY_HINTS):
        return True
    if "查" in t:
        return True
    # 「血糖记录 / 的记录」是在查档案；「帮我记录 / 记录一下」是记账口吻
    if "记录" in t and not re.search(r"(帮我记|记下|记录一下|记一下|记上)", t):
        return True
    # 「血压记了没 / 记了吗」是在问有没有记下，不是「记一下」这种记账口吻
    if re.search(r"记了(?:吗|没|么)|记下了吗|记上了吗|记上没|有没有记", t):
        return True
    # 「看近7天血糖」「看我的血压」算查询；「看见 / 好看 / 看电影 / 看病」不算
    if re.search(r"(?<![好观病])看(?!见|病|电影|电视|剧)", t):
        return True
    return False


def _curve_words(text: str) -> bool:
    return any(word in (text or "") for word in _CURVE_WORDS)


def lab_owns_sentence(text: str) -> bool:
    """点了体检/化验/报告的对比或曲线，留给化验对照，不进体征趋势。"""
    blob = text or ""
    if not _LAB_CONTEXT.search(blob):
        return False
    return bool(_curve_words(blob) or _COMPARE_VERB.search(blob))


def _bare_metric_compare(text: str) -> bool:
    """「对比体重」这类没写曲线、也没写体检报告的句子。"""
    blob = text or ""
    if lab_owns_sentence(blob) or _LAB_CONTEXT.search(blob):
        return False
    if not _COMPARE_VERB.search(blob):
        return False
    return any(kw in blob for kw in _METRIC_MAP)


def _metric_of(text: str) -> tuple[str | None, str | None]:
    for kw, metric in _METRIC_MAP.items():
        if kw in (text or ""):
            return metric, _METRIC_LABEL[metric]
    return None, None


def parse_query(text: str) -> QuerySpec | None:
    """识别「我上周血糖怎么样」类查数意图；识别不出返回 None（走正常链路）。

    曲线/趋势/走势和「对比体重」也算查数。没写月份时，曲线用近 90 天，
    普通查数仍是近 7 天。点名的月份或「近三个月」用那一段，不用默认窗。
    """
    if _has_metric_reading(text):
        return None
    if lab_owns_sentence(text):
        return None
    metric, metric_label = _metric_of(text)
    curve = _curve_words(text)
    bare_compare = _bare_metric_compare(text)
    if metric is None and curve and _COMPARE_VERB.search(text or ""):
        metric, metric_label = "weight", "体重"
    if metric is None:
        return None
    if not (_has_query_hint(text) or curve or bare_compare):
        return None
    since, time_label, until, explicit = _parse_time(text)
    if not explicit and (curve or bare_compare):
        since, time_label, until = _default_curve_window()
    return QuerySpec(metric=metric, metric_label=metric_label,
                     since=since, time_label=time_label, until=until)


def _default_curve_window() -> tuple[datetime, str, None]:
    """没写时间的曲线：从今天往前 90 天（含今天）。"""
    now_cn = datetime.now(_CN)
    today0 = now_cn.replace(hour=0, minute=0, second=0, microsecond=0)
    since = (today0 - timedelta(days=_CURVE_DEFAULT_DAYS - 1)).astimezone(timezone.utc)
    return since, f"近{_CURVE_DEFAULT_DAYS}天", None


def _month_token(token: str) -> int | None:
    token = (token or "").strip()
    if token in _CN_MONTH:
        return _CN_MONTH[token]
    if token.isdigit():
        number = int(token)
        if 1 <= number <= 12:
            return number
    return None


def _scrub_month_spans(text: str) -> str:
    """去掉「三个月 / 近三个月」，避免把跨度当成日历月。

    数字和中文数字分开认，免得「9.10.11三个月」把末尾的 11 一起擦掉。
    """
    return re.sub(
        r"(?:近|最近)?\s*(?:[一二两三四五六七八九十]{1,3}|\d{1,2})\s*个\s*月",
        " ",
        text or "",
    )


def _explicit_months(text: str) -> list[int]:
    """按出现顺序抽出日历月。9月和10月、10.11月、9.10.11 都算。"""
    scrub = _scrub_month_spans(text)
    found: list[tuple[int, int]] = []
    occupied: list[tuple[int, int]] = []

    def taken(pos: int) -> bool:
        return any(start <= pos < end for start, end in occupied)

    for match in _MONTH_LIST.finditer(scrub):
        parts = re.split(r"\s*[.．、，,]\s*", match.group(1))
        for part in parts:
            number = _month_token(part)
            if number:
                found.append((match.start(), number))
        occupied.append((match.start(), match.end()))
    for match in _MONTH_DOTS.finditer(scrub):
        if taken(match.start()):
            continue
        parts = re.split(r"\s*[.．、，,]\s*", match.group(1))
        numbers = [_month_token(part) for part in parts]
        if any(number is None for number in numbers):
            continue
        for number in numbers:
            found.append((match.start(), number))
        occupied.append((match.start(), match.end()))
    for match in _MONTH_ONE.finditer(scrub):
        if taken(match.start()):
            continue
        number = _month_token(match.group(1))
        if number:
            found.append((match.start(), number))
    ordered: list[int] = []
    for _, number in sorted(found, key=lambda item: item[0]):
        if number not in ordered:
            ordered.append(number)
    return ordered


def _month_window(months: list[int], today0: datetime) -> tuple[datetime, datetime, str]:
    pairs: list[tuple[int, int]] = []
    for month in months:
        year = today0.year - 1 if month > today0.month else today0.year
        pairs.append((year, month))
    pairs = sorted(set(pairs))
    starts = []
    ends = []
    for year, month in pairs:
        starts.append(datetime(year, month, 1, tzinfo=_CN))
        if month == 12:
            ends.append(datetime(year + 1, 1, 1, tzinfo=_CN))
        else:
            ends.append(datetime(year, month + 1, 1, tzinfo=_CN))
    years = {year for year, _ in pairs}
    bits = [
        f"{year}年{month}月" if len(years) > 1 else f"{month}月"
        for year, month in pairs
    ]
    if len(bits) == 2:
        label = f"{bits[0]}和{bits[1]}"
    else:
        label = "、".join(bits)
    since = min(starts).astimezone(timezone.utc)
    until = max(ends).astimezone(timezone.utc)
    return since, until, label


def _span_months(text: str, today0: datetime) -> tuple[datetime, str] | None:
    match = _N_MONTHS.search(text or "")
    if not match:
        return None
    token = match.group(1)
    count = int(token) if token.isdigit() else _CN_N[token]
    if count <= 0:
        return None
    if count == 1:
        return None
    year, month = today0.year, today0.month - (count - 1)
    while month <= 0:
        month += 12
        year -= 1
    since = datetime(year, month, 1, tzinfo=_CN).astimezone(timezone.utc)
    label = "近三个月" if count == 3 else f"近{count}个月"
    return since, label


def _parse_time(text: str) -> tuple[datetime, str, datetime | None, bool]:
    """返回 since、标签、until（不含）、是否点名了时间。

    第四项为 False 时调用方可以换成曲线默认窗。普通查数仍用近 7 天。
    """
    now_cn = datetime.now(_CN)
    today0 = now_cn.replace(hour=0, minute=0, second=0, microsecond=0)
    if "昨天" in text:
        return (today0 - timedelta(days=1)).astimezone(timezone.utc), "昨天", None, True
    if "今天" in text or "今日" in text:
        return today0.astimezone(timezone.utc), "今天", None, True
    if "上周" in text:
        monday = today0 - timedelta(days=today0.weekday() + 7)
        return monday.astimezone(timezone.utc), "上周", None, True
    if "本周" in text or "这周" in text:
        monday = today0 - timedelta(days=today0.weekday())
        return monday.astimezone(timezone.utc), "本周", None, True
    if ("这个月" in text or "本月" in text or "近一个月" in text
            or "近1个月" in text or "最近一个月" in text):
        return today0.replace(day=1).astimezone(timezone.utc), "本月以来", None, True
    months = _explicit_months(text)
    if months:
        since, until, label = _month_window(months, today0)
        return since, label, until, True
    span = re.search(r"近\s*(\d{1,2})\s*天", text)
    if span:
        count = int(span.group(1))
        return ((today0 - timedelta(days=count - 1)).astimezone(timezone.utc),
                f"近{count}天", None, True)
    spanned = _span_months(text, today0)
    if spanned is not None:
        since, label = spanned
        return since, label, None, True
    return (today0 - timedelta(days=6)).astimezone(timezone.utc), "近7天", None, False


def extract_points(spec: QuerySpec, records) -> list:
    """records: HealthRecord 列表（created_at 升序，已按 since 过滤）。

    返回 [(时间UTC, 主值, 副值|None), ...] —— 副值仅血压用（dia）。
    纯代码取点，供 S14 文字统计与 S10 趋势图复用（数值计算永不过 LLM）。
    """
    points: list[tuple[datetime, float, float | None]] = []
    for rec in records:
        sys_v = dia_v = single = None
        for m in (rec.metrics or []):
            t, v = m.get("type"), m.get("value")
            if v is None:
                continue
            if spec.metric == "blood_pressure":
                if t == "blood_pressure_sys":
                    sys_v = v
                elif t == "blood_pressure_dia":
                    dia_v = v
            elif t == spec.metric:
                single = v
        ts = rec.created_at
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=timezone.utc)
        until = getattr(spec, "until", None)
        if until is not None:
            if until.tzinfo is None:
                until = until.replace(tzinfo=timezone.utc)
            if ts >= until:
                continue
        if spec.metric == "blood_pressure":
            if sys_v is not None:
                points.append((ts, sys_v, dia_v))
        elif single is not None:
            points.append((ts, single, None))
    return points


def is_trend_request(text: str) -> bool:
    """S10 趋势可视化意图：曲线/趋势/走势/图/看，或没写报告的「对比体重」。

    需配合 parse_query 命中指标才走趋势 H5。点了体检/化验/报告的对比仍走化验，
    这里返回 False，避免曲线词把化验对照截走。
    """
    blob = text or ""
    if lab_owns_sentence(blob):
        return False
    if any(k in blob for k in ("趋势", "曲线", "走势", "图", "看")):
        return True
    return _bare_metric_compare(blob)


def is_bare_curve_followup(text: str) -> bool:
    """曲线刚答复完之后的「熊文的 / 我的」。整句就是称呼，没有新的时间窗。"""
    compact = re.sub(r"[。！!？?\s]+", "", (text or "").strip())
    match = _BARE_FOLLOWUP.fullmatch(compact)
    if not match:
        return False
    name = match.group(1) or ""
    if not name:
        return True
    if "月" in name or "报告" in name or name in {
            "报告", "体检", "化验", "检验", "对比", "曲线", "趋势", "走势",
            "体重", "血糖", "血压", "心率", "这个", "那个", "什么"}:
        return False
    return True


def _strip_subject_glue(raw: str) -> str:
    cleaned = _SUBJECT_GLUE.sub("", raw or "")
    if len(cleaned) >= 2:
        return cleaned
    return raw if len(raw or "") >= 2 else ""


def _reject_subject(name: str) -> bool:
    if not name or len(name) < 2:
        return True
    if name in {"我们", "本人", "自己", "这个", "那个", "三个月", "两个月", "一个月"}:
        return True
    if any(word in name for word in ("月", "年", "天", "周", "报告", "曲线", "趋势")):
        return True
    return False


def curve_subject_name(text: str) -> str | None:
    """曲线句里点到的人名。我/自己/时间词返回 None，表示当前客户本人。"""
    compact = re.sub(r"[。！!？?\s]+", "", (text or "").strip())
    if is_bare_curve_followup(compact):
        match = re.fullmatch(r"([\u4e00-\u9fff]{2,8})的", compact)
        if not match:
            return None
        name = match.group(1)
        return None if _reject_subject(name) else name
    match = re.search(
        r"([\u4e00-\u9fff]{2,8})的(?=(?:体重|血糖|血压|心率|脉搏|睡眠|体温|曲线|趋势|走势))",
        compact,
    )
    if not match:
        return None
    name = _strip_subject_glue(match.group(1))
    if _reject_subject(name):
        return None
    return name


def render_relative_curve_refusal(name: str, metric_label: str) -> str:
    """亲属档只有体检报告。不拿报告数字画曲线，也不新开一份报告。"""
    who = (name or "这位亲属").strip()
    label = (metric_label or "这项").strip()
    return (
        f"「{who}」的档案在亲属档，里面只有体检报告，没有{label}打卡。"
        f"我不能用报告数字画{label}曲线。"
    )


def render_answer(spec: QuerySpec, records) -> str:
    """records: HealthRecord 列表（created_at 升序，已按 since 过滤）"""
    points = extract_points(spec, records)

    if not points:
        return (f"{spec.time_label}还没有您的{spec.metric_label}记录。"
                f"直接把数值发给我（如「{_METRIC_EXAMPLE.get(spec.metric, spec.metric_label + ' 数值')}」），我帮您记。")

    n = len(points)
    values = [p[1] for p in points]
    avg = sum(values) / n
    hi, lo = max(values), min(values)
    last_ts, last_v, last_sub = points[-1]
    last_date = last_ts.astimezone(_CN).strftime("%m-%d")

    if spec.metric == "blood_pressure":
        dias = [p[2] for p in points if p[2] is not None]
        avg_dia = sum(dias) / len(dias) if dias else None
        head = (f"{spec.time_label}您共记录血压 {n} 次：平均 {avg:.0f}/{avg_dia:.0f} mmHg，"
                if avg_dia else f"{spec.time_label}您共记录血压 {n} 次：平均收缩压 {avg:.0f} mmHg，")
        body = f"收缩压最高 {hi:.0f}、最低 {lo:.0f}，"
        last = (f"最近一次 {last_v:.0f}/{last_sub:.0f}（{last_date}）。"
                if last_sub else f"最近一次 {last_v:.0f}（{last_date}）。")
    else:
        unit = _UNIT_LABEL.get(spec.metric, "")
        head = f"{spec.time_label}您共记录{spec.metric_label} {n} 次：平均 {avg:.1f} {unit}，"
        body = f"最高 {hi:g}、最低 {lo:g}，"
        last = f"最近一次 {last_v:g}（{last_date}）。"

    return head + body + last + _trend(values)


def _trend(values: list[float]) -> str:
    """≥4 个数据点时给半段对比趋势（并列陈述，不做因果归因）"""
    if len(values) < 4:
        return ""
    half = len(values) // 2
    first = sum(values[:half]) / half
    second = sum(values[-half:]) / half
    diff = second - first
    if abs(diff) < max(abs(first) * 0.03, 0.2):
        return "整体平稳。"
    return "后半段略高于前半段。" if diff > 0 else "后半段略低于前半段。"
