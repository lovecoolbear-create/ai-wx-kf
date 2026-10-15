"""记录在不在：餐食、补剂/用药打卡、运动、饮水。纯代码查库，不交给模型。

模型跑之前，只接「有没有记下」这种存在性问法（有记录吗 / 记了吗 / 吃了吗）。
「吃了什么」「吃什么能降糖」先交给模型，避免把建议题答成一份假记录。
是不是本人不在这里判断：亲属称呼由理解层和已有的主语工具认，这里不列一份拒绝名单。
用药建议、改方案、点名转人工、危急读数、指标自查都不从这里走。
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from shared.utils.health_context import is_revoked_record

_CN = timezone(timedelta(hours=8))

# 模型跑之前只认「有没有记下」。开放的「吃了什么」先交给模型。
_RECORD_ASK = re.compile(
    r"有(?:没有)?记录|记录了(?:吗|没)|记了(?:吗|没|么)|记下了吗|"
    r"记上了吗|记上没|有没有记|打卡了(?:吗|没)|"
    r"(?:都)?吃了(?:吗|没)|吃过(?:吗|没)"
)
# 模型之后，餐食/打卡事实问（含「吃了什么」）才用来查亲属档，仍不含建议题。
_FACT_ASK = re.compile(
    r"有(?:没有)?记录|记录了(?:吗|没)|记了(?:吗|没|么)|记下了吗|"
    r"记上了吗|记上没|有没有记|打卡了(?:吗|没)|"
    r"吃了什么|喝了什么|喝了多少|做了什么|记的是什么|记录是什么|"
    r"(?:都)?吃了(?:吗|没)|吃过(?:吗|没)"
)
# 窄的建议口吻。免得「吃了什么比较好 / 能降糖」在模型之前被当成查记录。
_ADVICE = re.compile(
    r"比较好|推荐|能降|怎么吃|怎么搭配|怎么减|吃什么能|适合吃"
)
# 「记下了吗」是在问有没有记下，不能被「记下」这截记账口吻吃掉。
_LEDGER_TONE = re.compile(r"帮我记|记下(?!了)|记录一下|记一下|记上一下")

_SUPPLEMENT = re.compile(
    r"补剂|补充剂|营养素|鱼油|维生素|蛋白粉|益生菌|辅酶|钙片|叶酸|胶囊|保健品"
)
_MED = re.compile(r"药|吃药|服药|用药|胰岛素|二甲双胍|阿卡波糖")
_WATER = re.compile(r"喝水|饮水|杯水|白开水|温水|毫升|喝了[^。\n]{0,6}水")
_EXERCISE = re.compile(r"运动|跑步|骑车|骑行|游泳|走路|锻炼|健身|瑜伽|散步|徒步")
_MEAL = re.compile(
    r"早餐|早饭|午餐|午饭|中饭|晚餐|晚饭|加餐|宵夜|夜宵|"
    r"上一餐|上一顿|这顿|那顿|吃饭|饮食|餐"
)
_NAME_HINTS = (
    "鱼油", "维生素", "蛋白粉", "益生菌", "辅酶", "钙片", "叶酸",
    "褪黑素", "二甲双胍", "阿卡波糖", "胰岛素",
)
_SLOT_WORD = (
    ("早餐", "breakfast", "早餐"),
    ("早饭", "breakfast", "早餐"),
    ("午餐", "lunch", "午餐"),
    ("午饭", "lunch", "午餐"),
    ("中饭", "lunch", "午餐"),
    ("晚餐", "dinner", "晚餐"),
    ("晚饭", "dinner", "晚餐"),
    ("加餐", "snack", "加餐"),
    ("宵夜", "snack", "加餐"),
    ("夜宵", "snack", "加餐"),
)
_SLOT_CN = {
    "breakfast": "早餐", "lunch": "午餐", "dinner": "晚餐", "snack": "加餐",
}
_ACTIVITY_HINT = (
    ("跑步", "跑"), ("骑车", "骑"), ("骑行", "骑"), ("游泳", "泳"),
    ("走路", "走"), ("散步", "走"), ("瑜伽", "瑜伽"), ("健身", "健身"),
    ("徒步", "徒步"),
)
_KCAL = re.compile(
    r"(?:大约|约)?\s*\d+(?:\.\d+)?\s*[–\-~到至]\s*\d+(?:\.\d+)?"
    r"\s*(?:大卡|千卡|kcal)"
    r"|(?:大约|约)\s*\d+(?:\.\d+)?\s*(?:大卡|千卡|kcal)",
    re.IGNORECASE,
)
_CHECKIN_VERB = re.compile(r"吃了|打了|吃过|已吃|打卡|漏吃|忘了吃|没吃|还没吃")
_WATER_FACT = re.compile(r"喝水|饮水|杯水|白开水|温水|毫升|喝了[^。\n]{0,8}水")
# 记录查询里额外认的不适。全局症状词表故意不含胃疼，避免误伤餐评。
_EXTRA_SYMPTOM = re.compile(r"胃疼|胃痛|腹痛|难受")


@dataclass
class RecordLookup:
    kind: str                 # meal | supplement | exercise | water
    since: datetime           # UTC aware
    until: datetime | None    # UTC aware, exclusive; None = 直到现在
    time_label: str
    slot: str | None
    slot_label: str
    latest_only: bool
    name_hint: str


def lookup_has_symptom(text: str) -> bool:
    from shared.utils.utterance_safety import symptom_topic
    t = text or ""
    return symptom_topic(t) or bool(_EXTRA_SYMPTOM.search(t))


def _blocked(text: str) -> bool:
    from shared.constants.redlines import asks_about_drug, input_redline_kind
    from shared.constants.service_messages import explicit_human_request
    from shared.utils.plan_status import is_plan_change_request
    from shared.utils.selfquery import _has_metric_reading

    if input_redline_kind(text) or asks_about_drug(text):
        return True
    if explicit_human_request(text) or is_plan_change_request(text):
        return True
    if _has_metric_reading(text):
        return True
    # 指标自查仍走 parse_query（昨天血糖记录了吗）
    if any(k in text for k in ("血糖", "血压", "体重", "心率", "脉搏", "睡眠", "体温")):
        return True
    return False


def _slot_in(text: str) -> tuple[str | None, str]:
    for word, key, label in _SLOT_WORD:
        if word in text:
            return key, label
    return None, ""


def _window(text: str) -> tuple[datetime, datetime | None, str, bool]:
    now = datetime.now(_CN)
    today0 = now.replace(hour=0, minute=0, second=0, microsecond=0)
    latest = bool(re.search(r"上一餐|上一顿|这顿|那顿", text))
    if latest and "昨天" not in text and "今天" not in text and "本周" not in text and "这周" not in text:
        since = (today0 - timedelta(days=14)).astimezone(timezone.utc)
        return since, None, "上一餐", True
    if "前天" in text:
        start = today0 - timedelta(days=2)
        end = today0 - timedelta(days=1)
        return (start.astimezone(timezone.utc), end.astimezone(timezone.utc),
                "前天", False)
    if "昨天" in text or "昨日" in text:
        start = today0 - timedelta(days=1)
        return (start.astimezone(timezone.utc), today0.astimezone(timezone.utc),
                "昨天", False)
    if "今天" in text or "今日" in text:
        return today0.astimezone(timezone.utc), None, "今天", False
    if "上周" in text:
        this_monday = today0 - timedelta(days=today0.weekday())
        start = this_monday - timedelta(days=7)
        return (start.astimezone(timezone.utc), this_monday.astimezone(timezone.utc),
                "上周", False)
    if "本周" in text or "这周" in text:
        monday = today0 - timedelta(days=today0.weekday())
        return monday.astimezone(timezone.utc), None, "本周", False
    if "这个月" in text or "本月" in text:
        return today0.replace(day=1).astimezone(timezone.utc), None, "本月", False
    matched = re.search(r"近\s*(\d{1,2})\s*天", text)
    if matched:
        n = int(matched.group(1))
        start = today0 - timedelta(days=n - 1)
        return start.astimezone(timezone.utc), None, f"近{n}天", False
    # 只点了餐次：默认今天这一餐
    if _slot_in(text)[0]:
        return today0.astimezone(timezone.utc), None, "今天", False
    if latest:
        since = (today0 - timedelta(days=14)).astimezone(timezone.utc)
        return since, None, "上一餐", True
    return today0.astimezone(timezone.utc), None, "今天", False


def _kind(text: str) -> str | None:
    # 药/补剂先于「吃了」，避免「药吃了吗」被收成餐食。
    if _SUPPLEMENT.search(text) or (_MED.search(text) and not _MEAL.search(text)):
        return "supplement"
    if _MED.search(text) and _RECORD_ASK.search(text):
        return "supplement"
    if _WATER.search(text):
        return "water"
    if _EXERCISE.search(text):
        return "exercise"
    if _MEAL.search(text) or "吃了什么" in text or "吃的" in text:
        return "meal"
    if "打卡" in text:
        return "supplement"
    return None


def _name_hint(text: str) -> str:
    for name in _NAME_HINTS:
        if name in text:
            return name
    return ""


def _has_time_anchor(text: str) -> bool:
    if re.search(
            r"今天|今日|昨天|昨日|前天|本周|这周|上周|本月|这个月|近\s*\d{1,2}\s*天|"
            r"上一餐|上一顿|这顿|那顿",
            text):
        return True
    return _slot_in(text)[0] is not None


def is_record_fact_question(text: str) -> bool:
    """餐食、打卡、运动、饮水在问事实。不判断是不是本人，也不拦亲属称呼。

    建议口吻和红线不走查记录。开放的「吃了什么」算事实问，给模型之后的亲属档用。
    """
    t = (text or "").strip()
    if not t or len(t) > 80 or _blocked(t) or _LEDGER_TONE.search(t):
        return False
    if _ADVICE.search(t) or not _FACT_ASK.search(t):
        return False
    if re.search(r"怎么样|如何|评价|点评", t) and not re.search(
            r"有(?:没有)?记录|记了|记录了|打卡了", t):
        return False
    return _kind(t) is not None


def parse_record_lookup(text: str) -> RecordLookup | None:
    """识别「昨天晚餐有记录吗 / 鱼油打卡了吗 / 二甲双胍吃了吗」。不是就返回 None。

    「吃了什么」不在模型之前短路。主语是不是本人由调用方用已有工具判断。
    """
    t = (text or "").strip()
    if not t or len(t) > 80:
        return None
    if _blocked(t) or _LEDGER_TONE.search(t) or _ADVICE.search(t):
        return None
    if not _RECORD_ASK.search(t):
        return None
    # 「这顿怎么样」是评价，不是在问记录在不在。
    if re.search(r"怎么样|如何|评价|点评", t) and not re.search(
            r"有(?:没有)?记录|记了|记录了|打卡了", t):
        return None
    if not _has_time_anchor(t):
        return None
    kind = _kind(t)
    if kind is None:
        return None
    since, until, label, latest = _window(t)
    slot, slot_label = _slot_in(t)
    if latest and kind == "meal":
        slot, slot_label = None, ""
    elif slot and label == "今天" and "今天" not in t and "今日" not in t:
        label = "今天"
    return RecordLookup(
        kind=kind, since=since, until=until, time_label=label,
        slot=slot, slot_label=slot_label, latest_only=latest and kind == "meal",
        name_hint=_name_hint(t),
    )


def _as_utc(dt) -> datetime | None:
    if dt is None:
        return None
    if getattr(dt, "tzinfo", None) is not None:
        return dt.astimezone(timezone.utc)
    return dt.replace(tzinfo=timezone.utc)


def _in_window(rec, spec: RecordLookup) -> bool:
    ts = _as_utc(getattr(rec, "created_at", None))
    if ts is None:
        return False
    if ts < spec.since:
        return False
    if spec.until is not None and ts >= spec.until:
        return False
    return True


def _clock(rec) -> str:
    ts = _as_utc(getattr(rec, "created_at", None))
    if ts is None:
        return ""
    return ts.astimezone(_CN).strftime("%H:%M")


def _kcal_phrase(rec, diet_row: dict | None = None) -> str:
    blobs = [getattr(rec, "raw_text", None) or ""]
    if diet_row:
        blobs.append(str(diet_row.get("note") or ""))
        blobs.append(str(diet_row.get("item") or ""))
    for blob in blobs:
        matched = _KCAL.search(blob)
        if matched:
            return re.sub(r"\s+", "", matched.group(0))
    return ""


def _meal_body(row: dict) -> str:
    foods = row.get("foods") if isinstance(row, dict) else None
    names: list[str] = []
    if isinstance(foods, list):
        for raw in foods:
            name = str(raw).strip()
            if name and name not in names:
                names.append(name)
    if names:
        body = "、".join(names)
    else:
        body = str((row or {}).get("item") or "").strip()
    amount = str((row or {}).get("amount_text") or "").strip()
    if amount and amount not in body:
        body = f"{body} {amount}".strip()
    return body


def _row_slot(row: dict) -> str | None:
    meal = str((row or {}).get("meal") or "").strip()
    if meal in _SLOT_CN:
        return meal
    blob = str((row or {}).get("item") or "")
    key, _label = _slot_in(blob)
    return key


def _meal_lines(spec: RecordLookup, records) -> list[str]:
    lines: list[str] = []
    ranked = [r for r in records if _in_window(r, spec) and not is_revoked_record(r)]
    if spec.latest_only:
        ranked = [r for r in ranked if getattr(r, "diet", None)]
        if not ranked:
            return []
        ranked = [ranked[-1]]
    for rec in ranked:
        for row in (getattr(rec, "diet", None) or []):
            if not isinstance(row, dict):
                continue
            if spec.slot and _row_slot(row) != spec.slot:
                continue
            body = _meal_body(row)
            if not body:
                continue
            kcal = _kcal_phrase(rec, row)
            bit = f"{_clock(rec)} {body}".strip()
            if kcal:
                bit = f"{bit}（{kcal}）"
            lines.append(bit)
    return lines


def _supplement_hit(rec, spec: RecordLookup) -> bool:
    raw = getattr(rec, "raw_text", None) or ""
    hint = spec.name_hint
    adh = getattr(rec, "adherence", None)
    if hint and hint not in raw:
        return False
    if adh:
        return True
    if hint and hint in raw and _CHECKIN_VERB.search(raw):
        return True
    if not hint and _CHECKIN_VERB.search(raw) and (_SUPPLEMENT.search(raw) or _MED.search(raw)):
        return True
    return False


def _supplement_lines(spec: RecordLookup, records) -> list[str]:
    lines: list[str] = []
    for rec in records:
        if not _in_window(rec, spec) or is_revoked_record(rec):
            continue
        if not _supplement_hit(rec, spec):
            continue
        adh = getattr(rec, "adherence", None)
        label = {"yes": "已服", "no": "未服", "unknown": "提到了但没说清"}.get(
            str(adh or ""), "")
        raw = (getattr(rec, "raw_text", None) or "").strip().replace("\n", " ")
        if len(raw) > 40:
            raw = raw[:40] + "…"
        bit = _clock(rec)
        if label:
            bit = f"{bit} {label}".strip()
        if raw:
            bit = f"{bit}（{raw}）".strip()
        if bit:
            lines.append(bit)
    return lines


def _activity_stem(text_hint: str) -> str:
    for word, stem in _ACTIVITY_HINT:
        if word in text_hint:
            return stem
    return ""


def render_record_answer(spec: RecordLookup, records, *, ask_text: str = "") -> str:
    """按库里的原文列出来。犹豫的菜名原样保留，不改成确定的名字。"""
    rows = [r for r in (records or []) if not is_revoked_record(r)]
    if spec.kind == "meal":
        lines = _meal_lines(spec, rows)
        what = "饮食"
    elif spec.kind == "supplement":
        lines = _supplement_lines(spec, rows)
        what = spec.name_hint or "补剂或用药打卡"
    elif spec.kind == "exercise":
        stem = _activity_stem(ask_text)
        lines = []
        for rec in rows:
            if not _in_window(rec, spec):
                continue
            for item in (getattr(rec, "exercise", None) or []):
                if not isinstance(item, dict):
                    continue
                act = str(item.get("activity") or "").strip()
                if stem and stem not in act:
                    continue
                bits = [b for b in (
                    act,
                    str(item.get("distance_text") or "").strip(),
                    str(item.get("duration_text") or "").strip(),
                ) if b]
                if not bits:
                    continue
                lines.append(f"{_clock(rec)} {' '.join(bits)}".strip())
        what = "运动"
    else:
        lines = []
        for rec in rows:
            if not _in_window(rec, spec):
                continue
            raw = getattr(rec, "raw_text", None) or ""
            blobs = [raw]
            for row in (getattr(rec, "diet", None) or []):
                if isinstance(row, dict):
                    blobs.append(str(row.get("item") or ""))
            shown = ""
            for blob in blobs:
                if _WATER_FACT.search(blob):
                    shown = re.sub(r"\s+", " ", blob).strip()
                    break
            if not shown:
                continue
            if len(shown) > 40:
                shown = shown[:40] + "…"
            lines.append(f"{_clock(rec)} {shown}".strip())
        what = "喝水"

    head = spec.time_label
    if spec.slot_label and spec.kind == "meal":
        head = f"{spec.time_label}{spec.slot_label}"
    if not lines:
        return f"{head}还没有{what}记录。直接发过来，我帮你补上。"
    shown = lines[:8]
    body = "；".join(shown)
    extra = len(lines) - len(shown)
    if extra > 0:
        body = f"{body}；另有{extra}条"
    return f"{head}有记录：{body}"
