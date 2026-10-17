"""健康相关图片点评：路由只分大类，内容交给模型（不靠你逐图定规则）。

模型只回 JSON（items / overall / kcal / tip）。代码拼成客户看到的话：
记下了什么、大约热量、一两句有依据的分析。不出现分段标题。
不诊断、不改药。
"""
from __future__ import annotations

import json
import math
import re
from typing import Any, Optional

# 客户要分析/点评（餐食或运动图都适用）
_ANALYSIS_ASK = re.compile(
    r"(211|二一一|分析|点评|评价|怎么样|改进|建议|怎么吃|吃得?如何|"
    r"营养|结构|合不合理|好不好|练得|动作|强度)"
)

# 「下次不用问，直接分析记下」——餐图/运动图共用
_AUTO_PREF = re.compile(
    r"(不用再?问|别再问|下次直接|以后直接|直接(帮我)?(分析|点评|记录|记下)|"
    r"看到.*(直接|就).*(分析|记)|默认.*(分析|记))"
)

Scene = str  # "meal" | "exercise" | "other"

_VEG = (
    "菜花", "花菜", "西兰花", "豆芽", "白菜", "青菜", "菠菜", "生菜", "芹菜",
    "黄瓜", "西红柿", "番茄", "茄子", "豆角", "豆腐", "菌", "菇", "笋",
    "萝卜", "南瓜", "西葫芦", "莴笋", "油麦菜", "空心菜", "海带", "木耳",
)
_PROTEIN = (
    "肉", "猪", "牛", "羊", "鸡", "鸭", "鱼", "虾", "蛋", "豆腐", "豆干",
    "猪耳", "排骨", "鸡翅", "牛肉", "羊肉",
)
_STARCH = (
    "米饭", "白饭", "米饭", "面", "馒头", "包子", "饼", "粉", "粥", "土豆",
    "红薯", "玉米", "年糕", "米粉", "面条",
)
_SOUP = ("汤", "羹", "粥")

_SECTION_LABEL = re.compile(
    r"^(?:这顿我看清楚了|刚才那顿我记得|整体评价|热量估算(?:（[^）]*）)?|建议)\s*[:：]\s*"
)
_SECTION_LABEL_ANY = re.compile(
    r"(?:这顿我看清楚了|刚才那顿我记得|整体评价|热量估算(?:（[^）]*）)?|建议)\s*[:：]\s*"
)


def wants_meal_analysis(text: str) -> bool:
    """兼容旧名：客户是否在要点评/分析。"""
    return wants_photo_analysis(text)


def wants_photo_analysis(text: str) -> bool:
    t = (text or "").strip()
    return bool(t and _ANALYSIS_ASK.search(t))


def wants_diet_photo_auto(text: str) -> bool:
    """兼容旧名。"""
    return wants_photo_auto(text)


def wants_photo_auto(text: str) -> bool:
    t = (text or "").strip()
    return bool(t and _AUTO_PREF.search(t))


def diet_photo_auto_enabled(shadow_data: Optional[dict]) -> bool:
    """餐图/运动图：开启「自动分析记账」任一偏好即视为开启。"""
    return photo_auto_enabled(shadow_data)


def photo_auto_enabled(shadow_data: Optional[dict]) -> bool:
    prefs = (shadow_data or {}).get("prefs") or {}
    return bool(prefs.get("photo_auto_critique") or prefs.get("diet_photo_auto"))


def with_diet_photo_auto(shadow_data: Optional[dict], enabled: bool = True) -> dict:
    return with_photo_auto(shadow_data, enabled)


def with_photo_auto(shadow_data: Optional[dict], enabled: bool = True) -> dict:
    data = dict(shadow_data or {})
    prefs = dict(data.get("prefs") or {})
    prefs["photo_auto_critique"] = bool(enabled)
    prefs["diet_photo_auto"] = bool(enabled)  # 兼容旧字段
    data["prefs"] = prefs
    return data


def _dated_reading(label: str, blob: dict | None, *, default_unit: str = "") -> str | None:
    """指标原样事实。有记录日就带上，不把读数叫成「近期」。"""
    if not isinstance(blob, dict) or blob.get("latest") in (None, ""):
        return None
    unit = str(blob.get("unit") or default_unit or "")
    when = str(blob.get("latest_on") or "").strip()
    text = f"{label} {blob.get('latest')}{unit}".strip()
    if when:
        text += f"（记录于 {when}）"
    return text


# 这一轮原话在问，才把对应读数算成「被问到」。
_GLUCOSE_ASK = re.compile(r"血糖|控糖|降糖|blood\s*sugar", re.I)
_WEIGHT_ASK = re.compile(r"体重|减重|减肥|减脂|控重|增重")
# 客户自己设过的目标，进 goal_hooks。病情标签不是管理目标，但能决定要不要附读数。
_GLUCOSE_GOAL = ("控糖", "降糖", "稳血糖", "血糖管理", "管理血糖")
# 病情标签不是管理目标。糖尿病前期含「糖尿病」；糖耐量、高血糖另列。有这些标签就附血糖读数。
_GLUCOSE_CONDITION = ("糖尿病", "糖耐量", "高血糖", "血糖偏高", "血糖异常")
_WEIGHT_GOAL = (
    "减重", "减肥", "减脂", "控重", "增重", "增肌", "体脂", "体重", "塑形",
)
_BP_CONDITION = ("高血压", "血压偏高", "血压异常")
_TRAINING_GOAL = ("增肌", "力量训练", "备赛", "马拉松", "配速")
_EXERCISE_TIMELINE = re.compile(r"运动[:：]\s*([^；;\n]+)")
# 化验单模板空腹血糖参考上限 6.1（GLU 3.9-6.1）。只决定要不要把原样数字放进运动 payload。
_GLUCOSE_EXERCISE_ABOVE = 6.1


def utterance_asks_glucose(text: str) -> bool:
    return bool(_GLUCOSE_ASK.search(text or ""))


def utterance_asks_weight(text: str) -> bool:
    return bool(_WEIGHT_ASK.search(text or ""))


def _tag_matches(tags: list[str], marks: tuple[str, ...]) -> bool:
    return any(mark in tag for tag in tags for mark in marks)


def exercise_goal_hooks(tags: list | None) -> list[str]:
    """和这次运动有关、客户自己设过的目标。只返回标签原文。病情标签不进这里。"""
    marks = _GLUCOSE_GOAL + _WEIGHT_GOAL + _TRAINING_GOAL
    hooks: list[str] = []
    for tag in (str(t).strip() for t in (tags or []) if str(t).strip()):
        if any(mark in tag for mark in marks) and tag not in hooks:
            hooks.append(tag)
    return hooks


def _metric_blob(metrics: dict | None, key: str) -> dict:
    blob = (metrics or {}).get(key) or {}
    return blob if isinstance(blob, dict) else {}


def _has_reading(metrics: dict | None, key: str) -> bool:
    return _metric_blob(metrics, key).get("latest") not in (None, "")


def _reading_number(metrics: dict | None, key: str) -> float | None:
    raw = _metric_blob(metrics, key).get("latest")
    if isinstance(raw, bool) or raw in (None, ""):
        return None
    if isinstance(raw, (int, float)):
        return float(raw)
    match = re.match(r"^[<>]?\s*(-?\d+(?:\.\d+)?)", str(raw).strip().replace(",", ""))
    if not match:
        return None
    return float(match.group(1))


def _glucose_for_exercise(
    tags: list[str], user_text: str, metrics: dict | None,
) -> bool:
    """血糖要不要进这次运动的档案。

    控糖目标、这一轮问到、糖尿病/控糖相关标签，或高出空腹参考上限的读数，才附。
    窗口里一条普通旧血糖不够。高出上限只用于挑选，不在文案里判高或下诊断。
    """
    if utterance_asks_glucose(user_text) or _tag_matches(tags, _GLUCOSE_GOAL):
        return True
    if _tag_matches(tags, _GLUCOSE_CONDITION):
        return True
    value = _reading_number(metrics, "blood_glucose")
    return value is not None and value > _GLUCOSE_EXERCISE_ABOVE


def _exercise_metric_rows(
    tags: list[str],
    user_text: str,
    metrics: dict | None = None,
) -> list[tuple[str, str, str]]:
    """运动场景附给模型的指标。没有对应事实就不附，避免空喊控糖或体重。"""
    rows: list[tuple[str, str, str]] = []
    if _glucose_for_exercise(tags, user_text, metrics):
        rows.append(("blood_glucose", "血糖", "mmol/L"))
    if utterance_asks_weight(user_text) or _tag_matches(tags, _WEIGHT_GOAL):
        rows.append(("weight", "体重", "kg"))
    if _tag_matches(tags, _BP_CONDITION) or _has_reading(metrics, "blood_pressure"):
        rows.append(("blood_pressure", "血压", "mmHg"))
    return rows


def profile_focus_lines(
    *,
    tags: list | None = None,
    meds: list | None = None,
    health: dict | None = None,
    user_text: str = "",
) -> list[str]:
    """运动图用的档案事实。只留原样标签、用得上的指标和用药红线，不写该怎么练。"""
    tags = [str(t) for t in (tags or []) if t]
    meds = [str(m) for m in (meds or []) if m]
    health = health or {}
    metrics = health.get("metrics") or {}
    lines: list[str] = []
    if tags:
        lines.append("标签 " + "、".join(tags))
    for key, label, unit in _exercise_metric_rows(tags, user_text, metrics):
        fact = _dated_reading(label, metrics.get(key) or {}, default_unit=unit)
        # 「高血压」里含「血压」，不能因此把读数行丢掉。只跳过已经写过的同一条指标。
        if fact and not any(x.startswith(f"{label} ") for x in lines):
            lines.append(fact)
    # 用药红线留在读数后面。多附一条血糖时也不要把它截掉。
    if meds:
        lines.append("有在服药物：只给饮食生活方式建议，不评价、不调整用药")
    return lines[:6]


def recent_exercise_lines(health: dict | None, *, limit: int = 3) -> list[str]:
    """更早的运动记录，供和这次比较。不把同一行里的血糖数字带进来。"""
    health = health or {}
    out: list[str] = []

    def add(line: str) -> None:
        text = (line or "").strip()
        if text and text not in out:
            out.append(text)

    explicit = health.get("recent_exercise")
    if isinstance(explicit, list):
        for item in explicit:
            if isinstance(item, str):
                add(item)
            elif isinstance(item, dict):
                body = str(item.get("text") or item.get("activity") or "").strip()
                when = str(
                    item.get("time") or item.get("measured_at")
                    or item.get("recorded_at") or ""
                ).strip()
                add(f"{when} {body}".strip() if when and body else body or when)
            if len(out) >= limit:
                return out[:limit]
        if out:
            return out[:limit]
    for row in health.get("recent_timeline") or []:
        text = str(row or "").strip()
        if not text:
            continue
        day = text[:10] if re.match(r"\d{4}-\d{2}-\d{2}", text) else ""
        for match in _EXERCISE_TIMELINE.finditer(text):
            piece = match.group(1).strip()
            if not piece:
                continue
            add(f"{day} {piece}".strip() if day else piece)
            if len(out) >= limit:
                return out[:limit]
    return out[:limit]


def _hits(desc: str, words: tuple[str, ...]) -> list[str]:
    return [w for w in words if w in (desc or "")]


def _strip_label(text: str) -> str:
    return _SECTION_LABEL.sub("", (text or "").strip()).strip()


def _sentence(text: str) -> str:
    t = _strip_label(text)
    if not t:
        return ""
    if t[-1] not in "。！？…":
        t += "。"
    return t


def _scalar_item(value) -> str:
    """只收字符串和数字。布尔值、对象、列表都丢掉。"""
    if isinstance(value, bool) or value is None:
        return ""
    if isinstance(value, (int, float, str)):
        return str(value).strip()
    return ""


_BARE_NUMBER = re.compile(r"\d+(?:\.\d+)?")


def _is_bare_number(text: str) -> bool:
    return bool(_BARE_NUMBER.fullmatch((text or "").strip()))


def _coerce_item(value) -> str:
    """dict 只取 name / item / food。纯数字不是菜名，其余非字符串丢掉。"""
    if isinstance(value, dict):
        for key in ("name", "item", "food"):
            got = _scalar_item(value.get(key))
            if got and not _is_bare_number(got):
                return got
        return ""
    got = _scalar_item(value)
    if _is_bare_number(got):
        return ""
    return got


_KCAL_MIN = 0  # 必须大于 0
_KCAL_MAX = 5000
# 区间里的连字符不当成负号，所以减号不能紧挨在数字后面。
_KCAL_NUM = re.compile(r"(?<![\d.])-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?")
_KCAL_RANGE = re.compile(
    r"(\d+(?:\.\d+)?)\s*([-–~～到至])\s*(\d+(?:\.\d+)?)"
)
# 千卡、大卡、kcal、数字后的「卡」都算已经有单位。菜名里的字不算。
_KCAL_UNIT = re.compile(
    r"千[\s\u200b]*卡|大[\s\u200b]*卡|卡路里|kcal"
    r"|(?<![\u4e00-\u9fff])卡(?![\u4e00-\u9fff])",
    re.I,
)
_TRAILING_PAREN = re.compile(
    r"\s*([（(][^（）()]{0,48}[）)])\s*[。！？….!]*\s*$"
)
# 句号或右括号后面再粘一个大卡：线上「不是称过。大卡。」「不是称过） 大卡。」
_GLUED_DAKA_AFTER_PAREN = re.compile(
    r"([（(][^（）()]{0,48}[）)])\s*大卡\s*[。！？….!]*\s*$"
)
_GLUED_DAKA_AFTER_PERIOD = re.compile(
    r"([。．.])\s*大卡\s*[。．.]*\s*$"
)


def _format_kcal_number(n: float) -> str:
    """650.0 写成 650，小数保留有效位。"""
    text = format(n, "f").rstrip("0").rstrip(".")
    return text or "0"


def _kcal_ok(n: float) -> bool:
    return math.isfinite(n) and _KCAL_MIN < n <= _KCAL_MAX


def _kcal_number(value) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        n = float(value)
    elif isinstance(value, str) and re.fullmatch(
            r"-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?", value.strip()):
        n = float(value.strip())
    else:
        return None
    if not math.isfinite(n):
        return None
    return n


def _kcal_phrase(a: float, b: float) -> str:
    """两个数都要在范围内，否则整句不要。大的在前就对调，相等就写一个数。"""
    if not (_kcal_ok(a) and _kcal_ok(b)):
        return ""
    if a > b:
        a, b = b, a
    if a == b:
        return f"大约 {_format_kcal_number(a)} 大卡"
    return f"大约 {_format_kcal_number(a)}–{_format_kcal_number(b)} 大卡"


def _kcal_field(value) -> str:
    """字符串和数字照旧。区间写成大约 a–b 大卡。越界或别的结构整段丢掉。"""
    if isinstance(value, (list, tuple)):
        if len(value) != 2:
            return ""
        a, b = _kcal_number(value[0]), _kcal_number(value[1])
        if a is None or b is None:
            return ""
        return _kcal_phrase(a, b)
    if isinstance(value, dict):
        if "min" not in value and "max" not in value:
            return ""
        a, b = _kcal_number(value.get("min")), _kcal_number(value.get("max"))
        if a is None or b is None:
            return ""
        return _kcal_phrase(a, b)
    n = _kcal_number(value)
    if n is not None:
        if not _kcal_ok(n):
            return ""
        return _format_kcal_number(n)
    return _scalar_item(value)


def _join_items(items: list | None) -> str:
    clean: list[str] = []
    for raw in items or []:
        s = _strip_label(_coerce_item(raw)).strip("，,。 ")
        if not s or s in ("肉", "猪", "汤", "菜") or s in clean:
            continue
        clean.append(s)
    if not clean:
        return ""
    if len(clean) == 1:
        return clean[0]
    return "、".join(clean[:-1]) + "和" + clean[-1]


def _normalize_kcal_ranges(text: str) -> str:
    def repl(m: re.Match) -> str:
        a = float(m.group(1))
        b = float(m.group(3))
        if a > b:
            a, b = b, a
        if a == b:
            return _format_kcal_number(a)
        return f"{_format_kcal_number(a)}–{_format_kcal_number(b)}"
    return _KCAL_RANGE.sub(repl, text)


def _drop_glued_daka(text: str) -> str:
    """千卡句末多粘的大卡删掉；没单位却粘在右括号外的，挪回括号前。"""
    t = text or ""
    paren = _GLUED_DAKA_AFTER_PAREN.search(t)
    if paren:
        head = t[:paren.start()]
        note = paren.group(1)
        if _KCAL_UNIT.search(head):
            return head + note
        head = head.rstrip().rstrip("。！？….!").rstrip()
        return f"{head} 大卡{note}" if head else t
    if re.search(r"千[\s\u200b]*卡|kcal", t, re.I):
        t = _GLUED_DAKA_AFTER_PERIOD.sub(r"\1", t)
        # 免责括号删掉后可能剩「千卡 大卡」
        t = re.sub(r"(千[\s\u200b]*卡)\s*大卡\s*[。．.]*\s*$", r"\1", t, flags=re.I)
    return t


def _with_kcal_unit(text: str) -> str:
    """有单位就不再补。要补时放在免责括号前面，避免「） 大卡。」"""
    t = _drop_glued_daka(text)
    if _KCAL_UNIT.search(t):
        return t
    note = ""
    paren = _TRAILING_PAREN.search(t)
    if paren:
        note = paren.group(1)
        t = t[:paren.start()]
    t = t.rstrip().rstrip("。！？….!").rstrip()
    if not t:
        return ""
    t = f"{t} 大卡"
    return f"{t}{note}" if note else t



_KCAL_HEDGE = re.compile(
    r"[，,]?\s*"
    r"(?:"
    r"按一人份估算[、，,]?\s*不是称过|"
    r"按一个人吃[、，,]?\s*不是称过|"
    r"按一人份[、，,]?\s*不是称过"
    r")"
    r"(?=\s|[。．.!！）)]|$)"
)
_KCAL_HEDGE_PAREN = re.compile(
    r"\s*[（(]\s*"
    r"(?:"
    r"按一人份估算[、，,]?\s*不是称过|"
    r"按一个人吃[、，,]?\s*不是称过|"
    r"按一人份[、，,]?\s*不是称过"
    r")"
    r"\s*[）)]\s*"
)


def _strip_kcal_hedge(text: str) -> str:
    """客户侧禁词：称重免责套话不再出现在热量句里。"""
    t = text or ""
    t = _KCAL_HEDGE_PAREN.sub("", t)
    t = _KCAL_HEDGE.sub("", t)
    t = re.sub(r"[，,]{2,}", "，", t)
    t = re.sub(r"\s{2,}", " ", t)
    return t.strip(" ，,")


def _kcal_sentence(kcal: str) -> str:
    """热量必须是大约或区间。任一数字不在 (0, 5000] 就整句不说。"""
    t = _strip_kcal_hedge(_strip_label(kcal))
    t = re.sub(r"^(热量)\s*[:：]\s*", "", t).strip()
    if not t or not re.search(r"\d", t):
        return ""
    nums = []
    for raw in _KCAL_NUM.findall(t):
        try:
            nums.append(float(raw))
        except ValueError:
            return ""
    if not nums or any(not _kcal_ok(n) for n in nums):
        return ""
    t = _KCAL_NUM.sub(lambda m: _format_kcal_number(float(m.group(0))), t)
    t = _normalize_kcal_ranges(t)
    if not re.search(r"约|大概|左右", t):
        t = "大约 " + t
    t = _with_kcal_unit(t)
    return _sentence(t)


def render_critique_text(
    *,
    items: list[str] | None = None,
    overall: str = "",
    kcal: str = "",
    tip: str = "",
    logged: bool = True,
    followup: bool = False,
    scene: Scene = "meal",
) -> str:
    """把结构化字段拼成客户看到的话。不写分段标题。"""
    if _is_bare_number(_strip_label(tip).strip().rstrip("。.!！")):
        tip = ""
    scene = scene if scene in ("meal", "exercise", "other") else "meal"
    if scene == "exercise":
        # 图上活动是第一句。overall 是强度/负荷，有 items 时也不能丢掉。
        # tip 可以空；这里不补「有助于控糖」这类话。
        seen = _join_items(items)
        parts: list[str] = []
        if logged:
            parts.append("已记下这次运动。")
        seen_s = _sentence(seen) if seen else ""
        if seen_s:
            parts.append(seen_s)
        overall_s = _sentence(overall)
        if overall_s and overall_s != seen_s:
            parts.append(overall_s)
        tip_s = _sentence(tip)
        if tip_s and tip_s not in (seen_s, overall_s):
            parts.append(tip_s)
        return _SECTION_LABEL_ANY.sub("", "\n".join(parts)).strip()
    if scene == "other":
        body = _sentence(overall or tip or "和健康相关的信息有限")
        head = "已收到这张图。" if logged else ""
        ask = "若要记账，直接说是饮食还是运动。"
        return "\n".join(p for p in (head, body, ask) if p).strip()

    dishes = _join_items(items)
    parts: list[str] = []
    if logged and not followup:
        parts.append(f"已记下这餐，有{dishes}。" if dishes else "已记下这餐。")
    elif followup:
        if logged:
            parts.append("已记下这餐。")
        if dishes:
            parts.append(f"刚才那顿是{dishes}。")
    elif dishes:
        parts.append(f"这顿有{dishes}。")
    elif logged:
        parts.append("已记下这餐。")
    kcal_s = _kcal_sentence(kcal)
    if kcal_s:
        parts.append(kcal_s)
    overall_s = _sentence(overall)
    if overall_s:
        parts.append(overall_s)
    tip_s = _sentence(tip)
    if tip_s:
        parts.append(tip_s)
    text = _SECTION_LABEL_ANY.sub("", "\n".join(parts)).strip()
    return text


def _parse_critique_json(raw: str) -> dict | None:
    t = (raw or "").strip()
    if t.startswith("```"):
        t = re.sub(r"^```(?:json)?\s*", "", t)
        t = re.sub(r"\s*```$", "", t).strip()
    try:
        data = json.loads(t)
    except json.JSONDecodeError:
        m = re.search(r"\{.*\}", t, re.S)
        if not m:
            return None
        try:
            data = json.loads(m.group(0))
        except json.JSONDecodeError:
            return None
    if not isinstance(data, dict):
        return None
    items = data.get("items")
    if isinstance(items, str):
        data["items"] = [p.strip() for p in re.split(r"[、，,；;]|和|跟|及", items) if p.strip()]
    elif isinstance(items, list):
        data["items"] = [s for x in items if (s := _coerce_item(x))]
    else:
        data["items"] = []
    return data


def vl_food_lines(text: str) -> list[str]:
    """餐食细描述里的菜名，按原文保留。

    「像红烧肉」整段留下，不删掉「像」，也不改成确定的菜名。
    没有餐食细描述标记的短分诊（饭菜：大约两盘）不是菜名清单。
    """
    from shared.utils.photo_intent import MEAL_VL_MARK, strip_meal_vl_mark

    raw = text or ""
    named = re.search(r"客户更正后的这餐[:：]\s*([^。\n]+)", raw)
    if named:
        source = named.group(1)
    elif MEAL_VL_MARK not in raw:
        return []
    else:
        source = strip_meal_vl_mark(raw).replace("[图片]", " ")
    source = (source or "").strip()
    if not source or source.startswith("不是饭菜"):
        return []
    out: list[str] = []
    for part in re.split(r"[\n、，,；;]+", source):
        piece = part.strip().strip("。")
        if not piece or piece in out:
            continue
        out.append(piece)
    return out


def meal_record_from_texts(texts: list[str]) -> tuple[str | None, list[str] | None]:
    """走过餐食细描述时，健康本用 VL 原文做菜名。没走过则交给原来的短标签。"""
    from shared.utils.photo_intent import MEAL_VL_MARK, image_lines

    marked = [line for line in image_lines(texts) if MEAL_VL_MARK in (line or "")]
    if not marked:
        return None, None
    names = vl_food_lines("\n".join(marked))
    if not names:
        return None, None
    return "、".join(names), names


def diet_item_for_record(texts: list[str], hint: str) -> tuple[str, list[str] | None]:
    label, names = meal_record_from_texts(texts)
    if names:
        return label, names
    return hint, None


def critique_text_from_model(
    raw: str,
    *,
    logged: bool = True,
    followup: bool = False,
    scene: Scene = "meal",
    meal_desc: str = "",
) -> str:
    """模型 JSON → 客户正文。不是 JSON 就返回空，调用方走薄兜底，不把旧分段原文发出去。

    餐食细描述已经写出的菜名原样进回执，模型 items 不能把它改成确定的叫法。
    overall 和 tip 照模型所写拼上；有没有依据只由提示词约束，这里不删句子。
    """
    data = _parse_critique_json(raw)
    if not data:
        return ""
    scene_name = scene if scene in ("meal", "exercise", "other") else "meal"
    items = list(data.get("items") or [])
    if scene_name == "meal":
        named = vl_food_lines(meal_desc)
        if named:
            items = named
    text = render_critique_text(
        items=items,
        overall=_scalar_item(data.get("overall")),
        kcal=_kcal_field(data.get("kcal")),
        tip=_scalar_item(data.get("tip")),
        logged=logged,
        followup=followup,
        scene=scene_name,
    )
    if len(text) > 640:
        text = text[:637] + "…"
    return text


def _recognized_dishes(desc: str) -> list[str]:
    """从描述里抽出认得出的菜名。不评价油、主食或蛋白质够不够。"""
    named_meal = re.search(r"客户更正后的这餐[:：]\s*([^。\n]+)", desc or "")
    if named_meal:
        dish = named_meal.group(1).strip()
        return [dish] if dish else []
    # 「米饭」嵌在「糙米饭」里不是另一碗白米饭
    plain_rice = bool(
        re.search(r"(?<![糙杂全])米饭", desc or "")
        or "白饭" in (desc or "")
        or "白米饭" in (desc or "")
    )
    def take(words: tuple[str, ...], n: int) -> list[str]:
        out: list[str] = []
        for w in _hits(desc, words):
            if w in ("肉", "猪", "汤", "菜") or w in out:
                continue
            if w == "米饭" and not plain_rice:
                continue
            out.append(w)
            if len(out) >= n:
                break
        return out

    return take(_VEG, 3) + take(_PROTEIN, 2) + take(_STARCH, 1) + take(_SOUP, 1)


def rule_fallback_critique(
    meal_desc: str,
    *,
    focus: list[str] | None = None,
    logged: bool = True,
    scene: Scene = "meal",
    followup: bool = False,
) -> str:
    """无 LLM 时的薄兜底：记下了、认得出的菜、大约热量。不开油/主食/蛋白质的方子。"""
    if scene == "exercise":
        return _rule_fallback_exercise(meal_desc, logged=logged)
    if scene == "other":
        return render_critique_text(logged=logged, scene="other")
    desc = (meal_desc or "").strip()
    # 细描述已经给出的叫法优先，避免「像红烧肉」被收成字表里的「肉」。
    items = vl_food_lines(desc) or _recognized_dishes(desc)
    # 认得出菜才给一个量级；没有菜名就不编一个总热量。
    # 兜底没有模型，不另编分析句，也不再塞「按一人份估算、不是称过」。
    kcal = "大约 500–800 大卡" if items else ""
    return render_critique_text(
        items=items, kcal=kcal, logged=logged, followup=followup, scene="meal",
    )


def _rule_fallback_exercise(
    desc: str,
    *,
    logged: bool = True,
) -> str:
    d = (desc or "").strip() or "这次运动"
    short = d if len(d) <= 48 else d[:48] + "…"
    return render_critique_text(items=[short], logged=logged, scene="exercise")


def _meal_profile_facts(
    *,
    tags: list | None = None,
    meds: list | None = None,
    health: dict | None = None,
) -> list[str]:
    """餐图只附档案原样事实，不写该点评什么。"""
    health = health or {}
    facts: list[str] = []
    age = health.get("age")
    if age not in (None, ""):
        facts.append(f"年龄 {age}")
    tag_s = [str(t).strip() for t in (tags or []) if str(t).strip()]
    if tag_s:
        facts.append("标签 " + "、".join(tag_s))
    med_s = [str(m).strip() for m in (meds or []) if str(m).strip()]
    if med_s:
        facts.append("在用 " + "、".join(med_s[:8]))
        facts.append("有在服药物：只给饮食生活方式建议，不评价、不调整用药")
    metrics = health.get("metrics") or {}
    for key, label in (
        ("blood_glucose", "血糖"),
        ("blood_pressure", "血压"),
        ("weight", "体重"),
    ):
        fact = _dated_reading(label, metrics.get(key) or {})
        if fact:
            facts.append(fact)
    return facts


_EXERCISE_FRAMEWORK = (
    "只填 JSON 的 items、overall、kcal、tip。"
    "先评这次活动：items 保留图上关键数字（距离、时长、功率、配速、爬升、训练负荷），没有的不要编。"
    "overall 用这些看得见的数字写一句这次的强度或负荷；看不清就用空字符串。"
    "overall 不要写成「有助于控制血糖」或「有助于控制体重」。"
    "tip 是可有可无的第二句，没有依据就用空字符串。"
    "依据可以是：goal_hooks 里客户自己设过的训练、减重减脂或控糖目标；"
    "recent_exercise 里能对上的更早一次运动（比距离、时长或负荷）；"
    "user_utterance 这一轮在问血糖、控糖、体重或减脂；"
    "以及 profile_focus 里已经写明、和这次运动有关的档案事实"
    "（糖尿病、糖尿病前期或控糖相关标签，和附上的血糖读数；高血压标签或血压读数；减重减脂目标配上的体重）。"
    "写 tip 要点出档案里的指标名和数字，有记录日就写记录日，再落到这次的距离、功率、配速、爬升或训练负荷上。"
    "profile_focus 里没有的血糖、血压或体重不要提，也不要编数字。"
    "不要新下诊断，不要把读数说成偏高、超标、正常、危险或达标。"
    "不要写「有助于控制血糖和体重」或任何没有点出档案事实的同类空话。"
)


def build_critique_user_payload(
    meal_desc: str,
    *,
    tags: list | None = None,
    meds: list | None = None,
    health: dict | None = None,
    logged: bool = True,
    scene: Scene = "meal",
    followup: bool = False,
    user_text: str = "",
) -> dict[str, Any]:
    scene = scene if scene in ("meal", "exercise", "other") else "meal"
    tag_list = [str(t) for t in (tags or []) if t]
    if scene == "meal":
        focus = _meal_profile_facts(tags=tags, meds=meds, health=health)
        hint = _metric_hint(health)
    elif scene == "exercise":
        focus = profile_focus_lines(
            tags=tag_list, meds=meds, health=health, user_text=user_text)
        metrics = (health or {}).get("metrics") or {}
        rows = _exercise_metric_rows(tag_list, user_text, metrics)
        hint = _metric_hint(health, keys=[(key, label) for key, label, _unit in rows])
    else:
        focus = profile_focus_lines(tags=tag_list, meds=meds, health=health)
        hint = _metric_hint(health)
    frameworks = {
        "meal": (
            "只填 JSON 的 items、overall、kcal、tip。"
            "这餐认得出菜时 overall 写一句，还有依据再写 tip；看不清或不是餐才用空字符串。"
            "kcal 用约或区间。不要写「按一人份估算、不是称过」或同类免责套话。"
        ),
        "exercise": _EXERCISE_FRAMEWORK,
        "other": "overall 一句。items 与 kcal 可空。",
    }
    # 餐图细描述大约 150～400 字；多图拼在一起后仍要留给点评，不能卡在 400。
    # 内部标记不进模型，避免它把标记抄进菜名。
    from shared.utils.photo_intent import strip_meal_vl_mark
    desc = strip_meal_vl_mark((meal_desc or "").strip())[:1200]
    payload: dict[str, Any] = {
        "scene": scene,
        "image_description": desc,
        "meal_description": desc,  # 兼容旧字段
        "profile_focus": focus,
        "tags": list(tags or []),
        "meds": list(meds or [])[:8],
        "recent_metrics_hint": hint,
        "as_of": str((health or {}).get("as_of") or ""),
        "already_logged": bool(logged),
        "framework": frameworks[scene],
        "followup": bool(followup),
    }
    if scene == "exercise":
        payload["user_utterance"] = (user_text or "").strip()[:400]
        payload["goal_hooks"] = exercise_goal_hooks(tag_list)
        payload["recent_exercise"] = recent_exercise_lines(health)
    return payload


def _metric_hint(
    health: dict | None,
    keys: list[tuple[str, str]] | None = None,
) -> str:
    health = health or {}
    m = health.get("metrics") or {}
    spec = keys if keys is not None else (
        ("blood_glucose", "血糖"),
        ("blood_pressure", "血压"),
        ("weight", "体重"),
    )
    bits = []
    for key, label in spec:
        fact = _dated_reading(label, m.get(key) or {})
        if fact:
            bits.append(fact)
    if bits:
        return "；".join(bits)
    # 运动场景主动没附的读数，不能说成没有记录。
    if keys is not None:
        return ""
    return "暂无指标记录"


PHOTO_CRITIQUE_SYSTEM = """你是「小助」，私域健康助理的图片点评搭子（非医生，不诊断、不改药）。

只输出一个 JSON 对象，不要 markdown，不要其它文字。下面是字段形状，空字符串不是填写范例：
{"items":["…"],"overall":"…","kcal":"…","tip":"…"}

代码会先写一句记下了什么，再接 kcal、overall、tip。发餐图这一轮就要带轻量分析，不要等客户再问怎么样。算上记下的那句，全文大约 3～5 句、80～150 字；记下之后是 2～3 句分析。每句短，不要小作文，也不要只剩菜名。

- items：这张图里认得出的食物，或看得见的活动。没有就 []。不要编没看到的菜、重量、组数或时长。描述里的叫法原样写，叫不准时保留「像」，不要改成确定的菜名。
- overall：这餐认得出菜时写一句。看主食、蛋白、蔬菜齐不齐，缺的点出来。菜名里有糖醋、红烧、油炸、腌制时可以点出糖、油或盐；从菜名看不出来就不要猜。看不清或不是餐就用空字符串。不要加小标题。
- kcal：meal 且认得出菜时写大约总区间，含「约」或数字区间。不要写「按一人份估算、不是称过」「按一个人吃，不是称过」或任何称重免责套话；数字带「约」即可。看不清或不是餐就用空字符串。单位用千卡或大卡其中一个。
- tip：还有一句依据时再写，只针对这一餐。profile_focus 里有控糖、减重、减脂、高血压这类目标或标签时，用这一句接到那个事实；没有这类目标就不要空喊健康，没有第二句依据就用空字符串。不要列清单。

没有依据就留空，不要硬编。
followup 为 true 时不要写「已记下」，可以比默认稍具体，仍然是短评，不要转成顾问。
禁止诊断、改药、承诺疗效，禁止把指标说成正常、危险或达标，禁止继续保持、加油、再接再厉。
profile_focus、recent_metrics_hint 里的日期是记录日，对照 as_of 判断新旧；不要把较早的读数说成近期。
不要输出分段标题。"""

# 运动图不用餐评那条「接到控糖/减重」的 tip。餐评提示词保持不动。
EXERCISE_CRITIQUE_SYSTEM = """你是「小助」，私域健康助理的运动图片点评搭子（非医生，不诊断、不改药）。

只输出一个 JSON 对象，不要 markdown，不要其它文字。下面是字段形状，空字符串不是填写范例：
{"items":["…"],"overall":"…","kcal":"…","tip":"…"}

代码会先写一句记下了什么，再接 overall、tip。先让人看出这次活动本身。算上记下的那句，全文大约 2～4 句。每句短。

- items：图上看得见的活动，保留关键数字（距离、时长、功率、配速、爬升、训练负荷，图上有才写）。没有就 []。不要编没看到的组数、重量、时长、功率或消耗。
- overall：有看得见的数字时写一句，读这次活动的强度或负荷，只用图上的功率、配速、爬升、训练负荷、时长或距离。看不清或没有数字就用空字符串。不要加小标题。不要把这句写成「有助于控制血糖」或「有助于控制体重」。
- kcal：图上写了消耗才填，否则用空字符串。不要编。
- tip：评完这次活动之后可以再写一句，但只有和这次运动有关的档案依据时才写，否则用空字符串。依据可以是：goal_hooks 里客户设过的训练、减重减脂或控糖目标；recent_exercise 里能对上的更早一次运动；user_utterance 这一轮在问血糖、控糖、体重或减脂；以及 profile_focus 里已经写明的事实——糖尿病、糖尿病前期或控糖相关标签，和附上的血糖读数；高血压标签或血压读数；减重减脂目标配上的体重。血糖、血压、体重可以写，但要点出档案里的指标名和数字，有记录日就写记录日，并落到这次的距离、功率、配速、爬升或训练负荷上。有日期的读数优先于空泛的「有助于」。profile_focus 里没有的指标不要提，也不要编数字。不要新下诊断，不要把读数说成偏高、超标、正常、危险或达标。不要写「有助于控制血糖和体重」或任何没有点出档案事实的同类空话。不要列清单。

没有依据就留空，不要硬编。
followup 为 true 时不要写「已记下」。
禁止诊断、改药、承诺疗效，禁止把指标说成正常、危险或达标，禁止继续保持、加油、再接再厉。
profile_focus、recent_metrics_hint 里的日期是记录日，对照 as_of 判断新旧；不要把较早的读数说成近期。
不要输出分段标题。"""


def critique_system_prompt(scene: str = "meal") -> str:
    """餐评与运动评的 tip/overall 分开。餐评仍用 PHOTO_CRITIQUE_SYSTEM。"""
    if scene == "exercise":
        return EXERCISE_CRITIQUE_SYSTEM
    return PHOTO_CRITIQUE_SYSTEM


# 兼容旧 import 名
MEAL_CRITIQUE_SYSTEM = PHOTO_CRITIQUE_SYSTEM
