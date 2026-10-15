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
    since: datetime      # UTC aware
    time_label: str      # 近7天 / 今天 / 上周 ...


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


def parse_query(text: str) -> QuerySpec | None:
    """识别「我上周血糖怎么样」类查数意图；识别不出返回 None（走正常链路）"""
    if _has_metric_reading(text):
        return None
    if not _has_query_hint(text):
        return None
    metric = metric_label = None
    for kw, m in _METRIC_MAP.items():
        if kw in text:
            metric, metric_label = m, _METRIC_LABEL[m]
            break
    if metric is None:
        return None
    since, time_label = _parse_time(text)
    return QuerySpec(metric=metric, metric_label=metric_label,
                     since=since, time_label=time_label)


def _parse_time(text: str) -> tuple[datetime, str]:
    now_cn = datetime.now(_CN)
    today0 = now_cn.replace(hour=0, minute=0, second=0, microsecond=0)
    if "昨天" in text:
        return (today0 - timedelta(days=1)).astimezone(timezone.utc), "昨天"
    if "今天" in text or "今日" in text:
        return today0.astimezone(timezone.utc), "今天"
    if "上周" in text:
        monday = today0 - timedelta(days=today0.weekday() + 7)
        return monday.astimezone(timezone.utc), "上周"
    if "本周" in text or "这周" in text:
        monday = today0 - timedelta(days=today0.weekday())
        return monday.astimezone(timezone.utc), "本周"
    if "这个月" in text or "本月" in text or "近一个月" in text:
        return today0.replace(day=1).astimezone(timezone.utc), "本月以来"
    m = re.search(r"近\s*(\d{1,2})\s*天", text)
    if m:
        n = int(m.group(1))
        return (today0 - timedelta(days=n - 1)).astimezone(timezone.utc), f"近{n}天"
    return (today0 - timedelta(days=6)).astimezone(timezone.utc), "近7天"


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
        if spec.metric == "blood_pressure":
            if sys_v is not None:
                points.append((ts, sys_v, dia_v))
        elif single is not None:
            points.append((ts, single, None))
    return points


def is_trend_request(text: str) -> bool:
    """S10 趋势可视化意图：含 看/趋势/曲线/走势/图 等关键词。

    需配合 parse_query 命中指标才走趋势 H5；纯闲聊（无指标）不会误触发。
    """
    return any(k in text for k in ("趋势", "曲线", "走势", "图", "看"))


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
