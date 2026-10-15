"""健康相关图片点评：路由只分大类，内容交给模型（不靠你逐图定规则）。

模型只回 JSON（items / overall / kcal / tip）。代码拼成客户看到的话：
记下了什么、认得出什么、大约热量。不出现分段标题。
菜名由代码从认得出的叫法里定，不把外观长句当菜，也不编照片里没有的。
overall 和 tip 落不到这顿食物或客户档案上就丢掉。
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


def profile_focus_lines(
    *,
    tags: list | None = None,
    meds: list | None = None,
    health: dict | None = None,
) -> list[str]:
    """运动图用的档案事实。只留原样标签、指标和用药红线，不写该怎么吃。"""
    tags = [str(t) for t in (tags or []) if t]
    meds = [str(m) for m in (meds or []) if m]
    health = health or {}
    metrics = health.get("metrics") or {}
    lines: list[str] = []
    if tags:
        lines.append("标签 " + "、".join(tags))
    for key, label, unit in (
        ("blood_glucose", "血糖", "mmol/L"),
        ("blood_pressure", "血压", "mmHg"),
        ("weight", "体重", "kg"),
    ):
        fact = _dated_reading(label, metrics.get(key) or {}, default_unit=unit)
        if fact and not any(label in x for x in lines):
            lines.append(fact)
    if meds:
        lines.append("有在服药物：只给饮食生活方式建议，不评价、不调整用药")
    return lines[:4]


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


def _kcal_sentence(kcal: str) -> str:
    """热量必须是大约或区间。任一数字不在 (0, 5000] 就整句不说。"""
    t = _strip_label(kcal)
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
    # 千卡和大卡是同一单位。已写出任一单位就不再补。
    # 要补时先收掉句末标点，避免句号后面再接出孤立的「大卡。」
    if "大卡" not in t and "千卡" not in t:
        t = t.rstrip().rstrip("。！？…").rstrip()
        t += " 大卡"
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
        seen = _join_items(items) or _strip_label(overall)
        parts = []
        if logged:
            parts.append("已记下这次运动。")
        if seen:
            parts.append(_sentence(seen))
        extra = _sentence(tip)
        if extra:
            parts.append(extra)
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


def critique_text_from_model(
    raw: str,
    *,
    logged: bool = True,
    followup: bool = False,
    scene: Scene = "meal",
    meal_desc: str = "",
    ground_facts: list[str] | None = None,
) -> str:
    """模型 JSON → 客户正文。不是 JSON 就返回空，调用方走薄兜底，不把旧分段原文发出去。

    餐图的菜名改成日常叫法。overall / tip 对不上这顿食物或档案就留空。
    """
    data = _parse_critique_json(raw)
    if not data:
        return ""
    scene = scene if scene in ("meal", "exercise", "other") else "meal"
    items = list(data.get("items") or [])
    overall = _scalar_item(data.get("overall"))
    tip = _scalar_item(data.get("tip"))
    if scene == "meal":
        names = record_food_names(meal_desc, items)
        if names:
            items = names
        else:
            items = [n for n in items if _is_spoken_name(n)]
        anchors = ground_anchors(items, meal_desc, ground_facts)
        overall = _grounded_clause(overall, anchors)
        tip = _grounded_clause(tip, anchors)
    text = render_critique_text(
        items=items,
        overall=overall,
        kcal=_kcal_field(data.get("kcal")),
        tip=tip,
        logged=logged,
        followup=followup,
        scene=scene,
    )
    if len(text) > 640:
        text = text[:637] + "…"
    return text


# 外观修饰，不是菜名。从短语开头剥掉，剩下的才可能是日常叫法。
_LEADING_VISUAL = re.compile(
    r"^(?:"
    r"带[\u4e00-\u9fff]{1,12}的|"
    r"金黄色|浅色|深色|"
    r"长条状|块状|颗粒状|片状|条状|"
    r"(?:浅|深|淡|暗)?(?:褐|红|黄|绿|白|棕|黑|青|紫|橙|粉|灰)色|"
    r"少许|少量|若干|一些|一份|一碗|一盘|一碟|"
    r"桌上有|旁边(?:是|有)|盘子里有|碗里有|还有|以及|配上?|"
    r"已记下这餐|已记下这次运动|刚才那顿是|这顿有|"
    r"清淡|新鲜|有(?!机)(?=[\u4e00-\u9fff])"
    r")"
)
# 「酱汁裹着五花肉」留下后面的叫法，不把整句外观当菜名。
_WRAPS = re.compile(r"^[\u4e00-\u9fff]{1,8}着")
_NAME_SPLIT = re.compile(r"[\n、，,；;。！？!?]|以及|还有|和|跟|及|配")
_GENERIC_NAME = {"肉", "猪", "汤", "菜", "饭", "盘", "碗", "汁", "桌", "叶"}
_NOT_FOOD = {
    "看不清", "不清楚", "无法识别", "不确定", "不知道", "可能", "好像",
    "图片", "照片", "画面", "不是饭菜", "饭菜",
}
_NOT_SPOKEN = re.compile(r"[的色状汁酱颗]")
_NAMED_MEAL = re.compile(r"客户更正后的这餐[:：]\s*([^。\n]+)")

# 总评/建议里这些词不能单独证明「这句是在说这顿饭」。
_ANCHOR_STOP = {
    "食材", "餐食", "均衡", "营养", "膳食", "纤维", "蔬菜", "丰富",
    "多样", "多种", "一份", "这顿", "这餐", "可以", "考虑", "增加",
    "一些", "进一步", "建议", "整体", "包含", "左右", "大约", "照片",
    "画面", "客户", "看着", "这一", "一餐", "饮食", "健康", "搭配",
    "来丰", "丰富膳", "膳食纤",
}
_COLOR_GRAM = re.compile(
    r"^(?:[浅深淡暗]?[褐红黄绿白棕黑青紫橙粉灰]色?|金黄|浅色|深色|"
    r"颗粒|长条|块状|片状|条状)$"
)
_FOOD_SENTENCE = re.compile(
    r"^(?:已记下这餐|已记下这次|已收到这张图|这顿有|刚才那顿是)"
)
_KCAL_SENTENCE = re.compile(r"(?:大卡|千卡)")


def _is_spoken_name(text: str) -> bool:
    """日常会说的菜名或食物名。外观长句、单字大类不是。"""
    s = (text or "").strip()
    if not s or s in _GENERIC_NAME or s in _NOT_FOOD:
        return False
    if len(s) > 16:
        return False
    if not re.search(r"[\u4e00-\u9fff]", s):
        return False
    if _NOT_SPOKEN.search(s):
        return False
    return True


def _reduce_phrase(phrase: str) -> str:
    s = (phrase or "").strip()
    for _ in range(8):
        nxt = _LEADING_VISUAL.sub("", s, count=1).strip()
        wrapped = _WRAPS.sub("", nxt, count=1).strip()
        if wrapped and wrapped != nxt:
            nxt = wrapped
        if not nxt or nxt == s:
            break
        s = nxt
    s = s.strip(" ：:，,。 ")
    if len(s) > 2 and s.endswith("段"):
        s = s[:-1]
    return s.strip()


def plain_food_names(text: str) -> list[str]:
    """从识图或点评里抽出日常叫法。

    只保留原文里实有的字，剥掉颜色、形状、酱汁这类外观。
    剥不干净的长句丢掉，不另起一个照片里没有的菜名。
    「米饭」在「糙米饭」里时不会再拆出一碗白米饭。
    """
    raw = (text or "").strip()
    if not raw or re.match(r"^\s*不是饭菜", raw):
        return []
    named = _NAMED_MEAL.search(raw)
    if named:
        raw = named.group(1).strip()
    out: list[str] = []
    for part in _NAME_SPLIT.split(raw):
        reduced = _reduce_phrase(part)
        if not _is_spoken_name(reduced):
            continue
        if reduced not in out:
            out.append(reduced)
    return out


def record_food_names(vl_text: str, recognized: list[str] | None = None) -> list[str]:
    """档案菜名：优先用已经认出来、并且原文里有的叫法。没有就不编。"""
    vl = (vl_text or "").strip()
    vl_names = plain_food_names(vl)
    if not vl:
        chosen: list[str] = []
        for raw in recognized or []:
            for name in plain_food_names(raw) or (
                    [raw.strip()] if _is_spoken_name(raw) else []):
                if name not in chosen:
                    chosen.append(name)
        return chosen
    chosen = []
    for raw in recognized or []:
        reduced = plain_food_names(raw)
        candidates = reduced or ([raw.strip()] if _is_spoken_name(raw) else [])
        for name in candidates:
            if name in chosen:
                continue
            if name in vl or any(name == n or name in n or n in name for n in vl_names):
                chosen.append(name)
    return chosen or vl_names


def meal_record_from_texts(texts: list[str]) -> tuple[str, list[str]]:
    """餐图落库用的 item 和 foods。没有叫法就只用餐次，不存识图段落。"""
    from shared.utils.photo_intent import (
        critique_image_text, meal_label_cn, meal_slot_from_texts,
    )
    names = plain_food_names(critique_image_text(texts))
    if names:
        return "、".join(names), names
    return meal_label_cn(meal_slot_from_texts(texts)), []


def _cjk_runs(text: str) -> list[str]:
    return re.findall(r"[\u4e00-\u9fff]{2,}", text or "")


def _content_grams(text: str) -> list[str]:
    out: list[str] = []
    for run in _cjk_runs(text):
        for n in (2, 3, 4):
            if len(run) < n:
                continue
            for i in range(0, len(run) - n + 1):
                out.append(run[i:i + n])
    return out


def _profile_tokens(facts: list[str] | None) -> list[str]:
    out: list[str] = []
    for line in facts or []:
        text = str(line or "")
        for pat in (r"标签\s*(.+)", r"在用\s*(.+)"):
            m = re.search(pat, text)
            if not m:
                continue
            out.extend(
                p.strip() for p in re.split(r"[、，,\s]+", m.group(1)) if p.strip()
            )
        out.extend(re.findall(r"\d+(?:\.\d+)?", text))
    return [t for t in out if len(t) >= 2]


def ground_anchors(
    names: list[str] | None,
    vl_text: str = "",
    facts: list[str] | None = None,
) -> list[str]:
    """这顿认得出的叫法、描述里的实词、档案里的标签/用药/读数。"""
    anchors: list[str] = []
    for name in names or []:
        name = (name or "").strip()
        if name and name not in anchors:
            anchors.append(name)
    for gram in _content_grams(vl_text):
        if gram in _ANCHOR_STOP or _COLOR_GRAM.fullmatch(gram):
            continue
        if gram not in anchors:
            anchors.append(gram)
    for token in _profile_tokens(facts):
        if token not in anchors:
            anchors.append(token)
    return anchors


def _grounded_clause(text: str, anchors: list[str]) -> str:
    t = (text or "").strip()
    if not t:
        return ""
    if any(a and a in t for a in anchors):
        return t
    return ""


def _clauses(text: str) -> list[str]:
    out: list[str] = []
    for line in (text or "").splitlines():
        line = line.strip()
        if not line:
            continue
        bits = re.findall(r"[^。]+。?", line)
        out.extend(b.strip() for b in bits if b.strip())
    return out


def normalize_meal_receipt(
    text: str,
    vl_text: str = "",
    ground_facts: list[str] | None = None,
    *,
    logged: bool = True,
    followup: bool = False,
) -> str:
    """回执里的菜名改成代码认定的叫法；没有依据的总评和建议去掉。"""
    from shared.utils.meal_correction import foods_from_critique

    names = record_food_names(vl_text, foods_from_critique(text))
    anchors = ground_anchors(names, vl_text, ground_facts)
    kcal_bits: list[str] = []
    extras: list[str] = []
    for clause in _clauses(text):
        if _KCAL_SENTENCE.search(clause) and re.search(r"\d", clause):
            kcal_bits.append(clause)
            continue
        if _FOOD_SENTENCE.match(clause):
            continue
        kept = _grounded_clause(clause, anchors)
        if not kept:
            # 识图原文里的句子是这顿饭的事实，不是放在任意一餐也成立的套话。
            bare = clause.strip().rstrip("。！？!?")
            if bare and bare in (vl_text or ""):
                kept = clause
        if kept and kept not in extras:
            extras.append(kept)
    body = render_critique_text(
        items=names,
        kcal=" ".join(kcal_bits),
        overall="",
        tip="",
        logged=logged,
        followup=followup,
        scene="meal",
    )
    lines = [body] if body else []
    for extra in extras:
        if extra and extra not in body:
            lines.append(_sentence(extra))
    return "\n".join(p for p in lines if p).strip()


def _recognized_dishes(desc: str) -> list[str]:
    """从描述里抽出认得出的菜名。不评价油、主食或蛋白质够不够。"""
    return plain_food_names(desc)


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
    items = _recognized_dishes(desc)
    # 认得出菜才给一个量级；没有菜名就不编一个总热量。
    kcal = "大约 500–800 大卡，按一个人吃来估，不是称过" if items else ""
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


def meal_ground_facts(
    *,
    tags: list | None = None,
    meds: list | None = None,
    health: dict | None = None,
) -> list[str]:
    """餐图回执用来判断建议有没有档案依据。只含原样事实。"""
    return _meal_profile_facts(tags=tags, meds=meds, health=health)


def build_critique_user_payload(
    meal_desc: str,
    *,
    tags: list | None = None,
    meds: list | None = None,
    health: dict | None = None,
    logged: bool = True,
    scene: Scene = "meal",
    followup: bool = False,
) -> dict[str, Any]:
    scene = scene if scene in ("meal", "exercise", "other") else "meal"
    if scene == "meal":
        focus = _meal_profile_facts(tags=tags, meds=meds, health=health)
    else:
        focus = profile_focus_lines(tags=tags, meds=meds, health=health)
    frameworks = {
        "meal": "只填 JSON 的 items、overall、kcal、tip。kcal 用约或区间。overall 和 tip 没有依据就留空。",
        "exercise": "items 写看得见的活动。不要编组数或重量。",
        "other": "overall 一句。items 与 kcal 可空。",
    }
    # 餐图细描述大约 150～400 字；多图拼在一起后仍要留给点评，不能卡在 400
    desc = (meal_desc or "").strip()[:1200]
    return {
        "scene": scene,
        "image_description": desc,
        "meal_description": desc,  # 兼容旧字段
        "profile_focus": focus,
        "tags": list(tags or []),
        "meds": list(meds or [])[:8],
        "recent_metrics_hint": _metric_hint(health),
        "as_of": str((health or {}).get("as_of") or ""),
        "already_logged": bool(logged),
        "framework": frameworks[scene],
        "followup": bool(followup),
    }


def _metric_hint(health: dict | None) -> str:
    health = health or {}
    m = health.get("metrics") or {}
    bits = []
    for key, label in (
        ("blood_glucose", "血糖"),
        ("blood_pressure", "血压"),
        ("weight", "体重"),
    ):
        fact = _dated_reading(label, m.get(key) or {})
        if fact:
            bits.append(fact)
    return "；".join(bits) if bits else "暂无指标记录"


PHOTO_CRITIQUE_SYSTEM = """你是「小助」，私域健康助理的图片点评搭子（非医生，不诊断、不改药）。

只输出一个 JSON 对象，不要 markdown，不要其它文字：
{"items":[],"overall":"","kcal":"","tip":""}

- items：认得出的食物用日常会说的名字，或看得见的活动。没有就 []。不要把颜色、形状、酱汁这类外观长句当成名字。不要编没看到的菜、重量、组数或时长。
- overall：默认空字符串。只有这一句离开这顿饭里认得出的食物，或离开 profile_focus 里已有的目标、标签、指标就不成立时才写一句。放在任意一餐都成立的总评不要写。
- kcal：meal 时写这一餐的大约总区间，必须含「约」或数字区间，并写明按一个人吃、不是称过。看不清或不是餐就 ""。
- tip：默认空字符串。只有依据本顿认得出的食物，或 profile_focus 里已有的目标、标签、指标时才写一句。没有这种依据就留空。不要写不看这顿、不看档案也成立的通用建议。不要列清单。

禁止诊断、改药、承诺疗效，禁止把指标说成正常、危险或达标。
profile_focus、recent_metrics_hint 里的日期是记录日，对照 as_of 判断新旧；不要把较早的读数说成近期。
followup 为 true 时不要写「已记下」。
不要输出分段标题。"""

# 兼容旧 import 名
MEAL_CRITIQUE_SYSTEM = PHOTO_CRITIQUE_SYSTEM
