"""客户健康上下文：档案 + 打卡/指标摘要（纯代码统计，不过 LLM）

给理解层每次作答用：数字只来自 health_record / 档案 / 方案，禁止模型口算或编造。
"""
from __future__ import annotations

import re
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from typing import Any, Optional

_CN = timezone(timedelta(hours=8))

_METRIC_LABEL = {
    "blood_glucose": "血糖",
    "blood_pressure": "血压",
    "weight": "体重",
    "heart_rate": "心率",
    "sleep_duration": "睡眠时长",
    "body_temperature": "体温",
    "blood_lipid_tc": "总胆固醇",
    "blood_lipid_tg": "甘油三酯",
    "blood_lipid_hdl": "HDL",
    "blood_lipid_ldl": "LDL",
    "hba1c": "糖化血红蛋白",
    "uric_acid": "尿酸",
}

_UNIT = {
    "blood_glucose": "mmol/L",
    "weight": "kg",
    "heart_rate": "次/分",
    "sleep_duration": "小时",
    "body_temperature": "℃",
    "blood_lipid_tc": "mmol/L",
    "blood_lipid_tg": "mmol/L",
    "blood_lipid_hdl": "mmol/L",
    "blood_lipid_ldl": "mmol/L",
    "hba1c": "%",
    "uric_acid": "μmol/L",
}


def _as_naive_utc(dt) -> Optional[datetime]:
    if dt is None:
        return None
    if getattr(dt, "tzinfo", None) is not None:
        return dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt


def _bj_date(dt) -> str:
    naive = _as_naive_utc(dt)
    if naive is None:
        return ""
    return naive.replace(tzinfo=timezone.utc).astimezone(_CN).strftime("%Y-%m-%d")


def _beijing_today(now: datetime) -> date:
    """as_of 用北京日历日。aware 时间先换到东八区，不用调用方时区的 date()。"""
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    return now.astimezone(_CN).date()


def _days_since(today: date, day: str | None) -> int | None:
    """(as_of - last_on).days。没有记录日就返回 None，不用纪元或 0 凑数。"""
    if not day:
        return None
    try:
        last = date.fromisoformat(day)
    except ValueError:
        return None
    return (today - last).days


def diet_line_body(line: str) -> str:
    """去掉 recent_diet 行首日期，留下餐食正文。追问「这顿」时用正文，不把日期当菜名。"""
    return _DIET_DATE_PREFIX.sub("", str(line or "").strip()).strip()


def listed_meal_count(health: dict | None, start: str, end: str) -> int:
    """把 diet_day_meals 里落在 [start, end]（含端点）的 meals 相加。

    只加已经列出来的有餐日，不是任意窗口的数据库计数。
    窗口超出这份列表时，缺的日子不会被补成推断值；调用方不要改用 diet_span.meals。
    """
    total = 0
    for row in (health or {}).get("diet_day_meals") or []:
        if not isinstance(row, dict):
            continue
        day = str(row.get("on") or "")
        if not day or day < start or day > end:
            continue
        try:
            total += int(row.get("meals") or 0)
        except (TypeError, ValueError):
            continue
    return total


def exercise_count_in_month(health: dict | None, month: str) -> int | None:
    """recent_exercise 里该月出现了几次。月份不在列表里返回 None，不要当成 0 次。"""
    for row in (health or {}).get("exercise_month_counts") or []:
        if isinstance(row, dict) and str(row.get("month") or "") == month:
            try:
                return int(row.get("count") or 0)
            except (TypeError, ValueError):
                return None
    return None


REVOKED_MARK = "[已撤销]"


def is_revoked_record(record) -> bool:
    """软删记录：raw_text 带撤销标记。饮食/运动不能只清 metrics 就当还在。"""
    raw = getattr(record, "raw_text", None) or ""
    return str(raw).startswith(REVOKED_MARK)


_EXERCISE_CAP = 12
# 只在结构化距离为空时，从这一条原文补公里。均速里的 km/h 不算距离。
_RAW_DISTANCE = re.compile(
    r"(\d+(?:\.\d+)?)\s*(?:km|公里|千米)(?!/)",
    re.IGNORECASE,
)
_RAW_DURATION = re.compile(r"\d{1,2}:\d{2}:\d{2}")
_RAW_RIDE = re.compile(r"骑车|骑行|单车|自行车")
# 没带「运动」的「没有其他记录」也算空档。饮食/用药那句前面有主语，不在这里删。
_DENY_OTHER_EXERCISE = re.compile(
    r"(?:目前|现在)?(?:档案(?:中|里|内)?)?"
    r"(?:暂无|没有|无|未见|没看到|没找到)"
    r"(?:其他|别的|更多|其余)(?:的)?"
    r"(?:"
    r"(?:运动|骑行|骑车|锻炼|跑步)(?:记录|数据)?"
    r"|(?:记录|数据)"
    r")"
)
_ONLY_THIS_EXERCISE = re.compile(
    r"(?:目前|现在)?(?:档案(?:中|里|内)?)?"
    r"(?:只(?:有|剩下)|就)"
    r"(?:刚记下的|刚记录的|今天的|今天这)?"
    r"这一(?:次|条|趟)"
    r"(?:骑行|骑车|运动|记录)?"
)
_SCOPE_BEFORE = re.compile(
    r"(?:上个月|这个月|本月|上月|今天|昨天|上周|这周)\s*$"
)
_NON_EXERCISE_PREFACE = re.compile(
    r"(?:饮食|用餐|用药|药物|慢病|症状)\s*$"
)
_ASKS_EXERCISE = re.compile(r"运动|锻炼|骑行|骑车|跑步|健身")


def _as_exercise_dict(item) -> dict:
    if isinstance(item, dict):
        return item
    return {
        "activity": getattr(item, "activity", None),
        "duration_text": getattr(item, "duration_text", None),
        "distance_text": getattr(item, "distance_text", None),
        "feeling": getattr(item, "feeling", None),
        "measured_at": getattr(item, "measured_at", None),
    }


def _month_label(day: str, today) -> str:
    """行上的时间范围。本月 / 上个月用日历月，更早的写月份。"""
    if not day or len(day) < 7 or day[4] != "-":
        return ""
    try:
        year, month = int(day[:4]), int(day[5:7])
    except ValueError:
        return ""
    if year == today.year and month == today.month:
        return "本月"
    prev = today.replace(day=1) - timedelta(days=1)
    if year == prev.year and month == prev.month:
        return "上个月"
    if year == today.year:
        return f"{month}月"
    return f"{year}-{month:02d}"


def _exercise_fact(item, raw: str = "", day: str = "") -> str | None:
    """活动 + 距离/时长。字段空且这条原文里写了，才补进展示，不改库。"""
    row = _as_exercise_dict(item)
    act = str(row.get("activity") or "").strip()
    blob = raw or ""
    if act in ("", "运动") and _RAW_RIDE.search(blob):
        act = "骑车"
    if not act:
        return None
    dist = str(row.get("distance_text") or "").strip()
    dur = str(row.get("duration_text") or "").strip()
    if not dist and blob:
        matched = _RAW_DISTANCE.search(blob)
        if matched:
            dist = re.sub(r"\s+", "", matched.group(0))
    if not dur and blob:
        matched = _RAW_DURATION.search(blob)
        if matched:
            dur = matched.group(0)
    feel = str(row.get("feeling") or "").strip()
    when = str(row.get("measured_at") or "").strip()
    if when and day and (when == day or when.startswith(day)):
        when = ""
    head = " ".join(bit for bit in (act, dist, dur) if bit)
    notes = "，".join(bit for bit in (when, feel) if bit)
    if notes:
        return f"{head}（{notes}）"
    return head


def _timeline_parts(parts: list[str], limit: int = 6) -> list[str]:
    """一行有上限。运动被饮食挤出窗口时，至少留一条。"""
    if len(parts) <= limit:
        return parts
    shown = list(parts[:limit])
    if any(p.startswith("运动:") for p in shown):
        return shown
    for extra in parts[limit:]:
        if extra.startswith("运动:"):
            shown[-1] = extra
            break
    return shown


def _scrub_unscoped(pattern: re.Pattern[str], text: str) -> tuple[str, bool]:
    """删未限定到某月的空档说法。上个月/饮食开头的那句留给别的规则。"""
    changed = False

    def repl(match: re.Match[str]) -> str:
        nonlocal changed
        prev = text[max(0, match.start() - 8):match.start()]
        if _SCOPE_BEFORE.search(prev) or _NON_EXERCISE_PREFACE.search(prev):
            return match.group(0)
        changed = True
        return ""

    return pattern.sub(repl, text), changed


def _last_month_denial_false(sentence: str, user_text: str,
                             last_rows: list[str]) -> bool:
    """「上个月没有骑行」只有该月真有对得上的活动时才算假。"""
    if "上个月" not in sentence and "上月" not in sentence:
        return False
    if not re.search(r"没有|也无|并无|没见", sentence):
        return False
    # 「上个月没有不舒服」不是在说运动档案是空的。
    if not re.search(r"骑|跑|走|泳|运动|锻炼|健身|记录|打卡", sentence):
        bare = re.sub(r"[。！？\s]", "", sentence)
        if bare not in {"上个月没有", "上个月也没有", "上月没有", "上月也没有"}:
            return False
    if "骑" in sentence:
        return any("骑" in row for row in last_rows)
    if "跑" in sentence:
        return any("跑" in row for row in last_rows)
    if re.search(r"走路|散步|步行", sentence):
        return any(re.search(r"走|散步", row) for row in last_rows)
    # 没点活动：问的是骑行就只看骑行；问的是运动整体，有上个月的行即算假。
    if "骑" in (user_text or "") and "运动" not in (user_text or ""):
        return any("骑" in row for row in last_rows)
    return True


def _drop_false_month(user_text: str, text: str,
                      rows: list[str]) -> tuple[str, bool]:
    last = [row for row in rows if "上个月" in row]
    if not last or not text:
        return text, False
    parts = re.findall(r"[^。！？\n]+[。！？\n]?", text)
    if not parts:
        return text, False
    kept: list[str] = []
    dropped = False
    for part in parts:
        if _last_month_denial_false(part, user_text, last):
            dropped = True
            continue
        kept.append(part)
    if not dropped:
        return text, False
    return "".join(kept).strip(), True


def guard_false_empty_exercise(user_text: str, reply: str,
                               health: dict | None) -> str:
    """档案里已有更早的运动时，删掉空档说法并补上这些行。

    空档包括「暂无其他运动记录」「没有其他记录」「只有这一次」。
    只有当天一条时不动。上个月的否定句，该月对不上就不改。
    只改这句假空档。其余措辞仍留给模型。
    """
    health = health or {}
    rows = [
        str(x).strip() for x in (health.get("recent_exercise") or [])
        if str(x).strip()
    ]
    today = str(health.get("as_of") or "")
    earlier = [row for row in rows if not (today and row.startswith(today))]
    text = reply or ""
    if not rows or not _ASKS_EXERCISE.search(user_text or ""):
        return text
    changed = False
    if earlier:
        text, hit = _scrub_unscoped(_DENY_OTHER_EXERCISE, text)
        changed = changed or hit
        text, hit = _scrub_unscoped(_ONLY_THIS_EXERCISE, text)
        changed = changed or hit
    text, hit = _drop_false_month(user_text, text, rows)
    changed = changed or hit
    if not changed:
        return reply or ""
    cleaned = re.sub(r"[，,；;]{2,}", "，", text)
    cleaned = re.sub(r"[，,]\s*。", "。", cleaned)
    cleaned = re.sub(r"。{2,}", "。", cleaned).strip(" ，,；; \n")
    window = str(health.get("exercise_window") or "最近").strip()
    # 触发条件是「还有更早的记录」或上个月被说空；列出来时带上今天。
    fact = f"{window}的运动记录：{'；'.join(rows[:6])}。"
    if not cleaned:
        return fact
    if not cleaned.endswith(("。", "！", "？", "…")):
        cleaned += "。"
    return f"{cleaned}{fact}"


_MEAL_CN = {
    "breakfast": "早餐",
    "lunch": "午餐",
    "dinner": "晚餐",
    "snack": "加餐",
}
_MEAL_WORD = {
    "早餐": "早餐", "早饭": "早餐",
    "午餐": "午餐", "午饭": "午餐",
    "晚餐": "晚餐", "晚饭": "晚餐",
    "加餐": "加餐", "宵夜": "加餐", "夜宵": "加餐",
}
# 客户自己写的菜名、短句原样留下。再长就是识图散文，只留短标签，不把整段描述塞进上下文。
_ITEM_KEEP_MAX = 80
_VL_LABEL_MAX = 36
_FOODS_MAX = 80
_NOTE_MAX = 80
_DIET_DAY_CAP = 14
# recent_diet 去重后的条数上限。这是列表长度，不是某段日历里的餐数。
_RECENT_DIET_CAP = 12
# 客服通道：北京日历日差达到这个天数，就标成空窗，列表不再叫「近期」。
# 不要复用健康本 H5 的 summary_is_stale（那是另一套 14 天滚动摘要窗）。
_STALE_GAP_DAYS = 7
_DIET_DATE_PREFIX = re.compile(r"^\d{4}-\d{2}-\d{2}\s+")
# 刚记下的一餐还能往里加菜的窗口。过了就不再当成「这餐还开着」。
# 模型只看见有没有这条事实，不自己算钟点。
OPEN_MEAL_MINUTES = 120
_MEALS_PER_DAY = 8
_BARE_SKIP = {"未吃", "没吃", "不吃", "不吃了", "跳过", "跳过了"}
_SKIP_ITEM = re.compile(
    r"^(?:今天|昨天|昨日)?"
    r"(?:早餐|早饭|午餐|午饭|晚餐|晚饭|加餐|宵夜|夜宵)?"
    r"(?:没吃|未吃|不吃了?|跳过了?)"
    r"(?:早餐|早饭|午餐|午饭|晚餐|晚饭|加餐|宵夜|夜宵)?$"
)


def _clip(text: str, limit: int) -> str:
    text = re.sub(r"\s+", " ", (text or "").strip())
    if len(text) <= limit:
        return text
    cut = text[: limit - 1].rstrip(" …")
    return (cut or text[: limit - 1]) + "…"


def _meal_cn(raw: str) -> str:
    key = (raw or "").strip()
    if key in _MEAL_CN:
        return _MEAL_CN[key]
    return _MEAL_WORD.get(key, "")


def _meal_word_in(text: str) -> str:
    for word, cn in _MEAL_WORD.items():
        if word in (text or ""):
            return cn
    return ""


def _is_skipped_meal(item: str, amount: str) -> bool:
    item_compact = re.sub(r"\s+", "", (item or "").strip())
    amount = (amount or "").strip()
    if item_compact and _SKIP_ITEM.match(item_compact):
        return True
    # 「未吃」写在数量上、菜名很短或为空：记成跳餐。有实菜名时不拿数量盖掉菜。
    return amount in _BARE_SKIP and len(item_compact) <= 4


def _foods_label(foods) -> str:
    if not isinstance(foods, list):
        return ""
    names: list[str] = []
    for raw in foods:
        name = str(raw).strip()
        if name and name not in names:
            names.append(name)
    if not names:
        return ""
    return _clip("、".join(names), _FOODS_MAX)


def _diet_fact(entry) -> Optional[dict]:
    """一餐的可读事实：有 foods 用食材清单；只有识图长描述时用短标签。"""
    if not isinstance(entry, dict):
        return None
    foods = _foods_label(entry.get("foods"))
    item = str(entry.get("item") or entry.get("name") or "").strip()
    amount = str(entry.get("amount_text") or "").strip()
    note = str(entry.get("note") or "").strip()
    meal = _meal_cn(str(entry.get("meal") or ""))
    skipped = (not foods) and _is_skipped_meal(item, amount)
    if foods:
        body = foods
    elif item:
        collapsed = re.sub(r"\s+", " ", item).strip()
        body = collapsed if len(collapsed) <= _ITEM_KEEP_MAX else _clip(collapsed, _VL_LABEL_MAX)
    elif skipped:
        body = "未吃"
    else:
        return None
    if skipped and body in _BARE_SKIP:
        slot = meal or _meal_word_in(item)
        if slot and slot not in body:
            body = f"未吃{slot}"
            meal = slot
    elif skipped and not meal:
        meal = _meal_word_in(item)
    note_bit = f"（{_clip(note, _NOTE_MAX)}）" if note else ""
    if skipped or not meal:
        shown = body + note_bit
    else:
        shown = f"{meal}：{body}{note_bit}"
    if not shown.strip():
        return None
    return {"meal": meal, "shown": shown, "skipped": skipped}


def _shown_body(fact: dict) -> str:
    """去掉「晚餐：」前缀，留下菜名/食材正文（可含备注括号）。"""
    shown = str(fact.get("shown") or "").strip()
    meal = str(fact.get("meal") or "").strip()
    if meal and shown.startswith(meal + "："):
        return shown[len(meal) + 1:].strip()
    return shown


def _coalesce_record_diet_facts(facts: list[dict]) -> list[dict]:
    """同一条打卡里的多道菜合成一餐。

    文字晚饭常被拆成 6 行 diet；若不合并，recent_diet[0] 只剩最后一道
    （今晚线上「晚餐：牛肉汤」），追问「这顿怎么样」就会把整顿饭评成汤。
    已是 foods 清单的单行（餐图）保持原样。
    """
    if len(facts) <= 1:
        return list(facts)
    skipped = [f for f in facts if f.get("skipped")]
    eaten = [f for f in facts if not f.get("skipped")]
    if len(eaten) <= 1:
        return list(facts)

    from collections import OrderedDict
    groups: "OrderedDict[str, list[dict]]" = OrderedDict()
    for f in eaten:
        groups.setdefault(str(f.get("meal") or ""), []).append(f)

    out: list[dict] = []
    for meal, rows in groups.items():
        if len(rows) == 1:
            out.append(rows[0])
            continue
        bodies: list[str] = []
        notes: list[str] = []
        for r in rows:
            body = _shown_body(r)
            note_m = re.match(r"^(.*?)（([^）]+)）\s*$", body)
            if note_m:
                body, note = note_m.group(1).strip(), note_m.group(2).strip()
                if note and note not in notes:
                    notes.append(note)
            if body and body not in bodies:
                bodies.append(body)
        if not bodies:
            continue
        joined = "、".join(bodies)
        note_bit = f"（{'；'.join(notes)}）" if notes else ""
        shown = f"{meal}：{joined}{note_bit}" if meal else f"{joined}{note_bit}"
        out.append({"meal": meal, "shown": shown, "skipped": False})
    out.extend(skipped)
    return out


def _diet_day_line(day: str, rows: list[dict]) -> str:
    """一天一行事实：餐数、未吃、每餐食材。不写建议。"""
    eaten = [r for r in rows if not r["skipped"]]
    skipped = [r for r in rows if r["skipped"]]
    head: list[str] = []
    if eaten:
        head.append(f"{len(eaten)}餐")
    if skipped:
        labels: list[str] = []
        for row in skipped:
            label = row["shown"].split("（", 1)[0].strip() or "未吃"
            if label not in labels:
                labels.append(label)
        head.append("、".join(labels))
    parts = [f"{day}：" + ("，".join(head) if head else "0餐")]
    shown = eaten[:_MEALS_PER_DAY]
    parts.extend(row["shown"] for row in shown)
    extra = len(eaten) - len(shown)
    if extra > 0:
        parts.append(f"另有{extra}餐")
    for row in skipped:
        if "（" in row["shown"]:
            parts.append(row["shown"])
    return "；".join(parts)


def _fmt(v) -> str:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return str(v)
    return str(int(f)) if f == int(f) else f"{f:.1f}"


def _metric_stats(values: list[tuple[datetime, float]]) -> dict:
    nums = [v for _, v in values]
    latest_at, latest = values[-1]
    return {
        "count": len(nums),
        "latest": _fmt(latest),
        "latest_on": _bj_date(latest_at),
        "avg": _fmt(sum(nums) / len(nums)),
        "min": _fmt(min(nums)),
        "max": _fmt(max(nums)),
        "unit": "",
    }


def build_health_context(profile, records: list, plan=None,
                         today_adh: Optional[str] = None,
                         now: Optional[datetime] = None) -> dict[str, Any]:
    """汇总档案 + 近期打卡，供理解层 client_context.health 使用。"""
    now = now or datetime.now(_CN)
    today = _beijing_today(now)
    window_days = 90
    # list_since 已是升序；这里再按时间排一次，避免调用方打乱后 [0] 又不是最近一餐
    recs = sorted(
        list(records or []),
        key=lambda r: _as_naive_utc(getattr(r, "created_at", None)) or datetime.min,
    )

    by_type: dict[str, list[tuple[datetime, float]]] = defaultdict(list)
    bp_pairs: list[tuple[datetime, float, float]] = []
    recent_lines: list[str] = []
    exercise_rows: list[tuple[datetime, str, str]] = []
    diet_events: list[dict] = []
    newest_diet_at = None
    last_yes_at = None
    adh_yes = adh_no = 0
    days_with_record: set[str] = set()

    for r in recs:
        if is_revoked_record(r):
            continue
        created = _as_naive_utc(getattr(r, "created_at", None)) or datetime.utcnow()
        day = _bj_date(created)
        days_with_record.add(day)
        adh = getattr(r, "adherence", None)
        if adh == "yes":
            adh_yes += 1
            last_yes_at = created
        elif adh == "no":
            adh_no += 1

        mets = list(getattr(r, "metrics", None) or [])
        sys_v = dia_v = None
        parts = []
        for m in mets:
            t = (m.get("type") or "").strip()
            if not t or t == "other":
                continue
            try:
                val = float(m.get("value"))
            except (TypeError, ValueError):
                continue
            ctx = m.get("context")
            if t in ("blood_pressure_sys", "systolic"):
                sys_v = val
                continue
            if t in ("blood_pressure_dia", "diastolic"):
                dia_v = val
                continue
            if t == "blood_pressure":
                # 单值血压：当作收缩压，等同条舒张再配对
                if sys_v is None:
                    sys_v = val
                else:
                    dia_v = val
                continue
            by_type[t].append((created, val))
            extra = f"（{ctx}）" if ctx else ""
            parts.append(f"{_METRIC_LABEL.get(t, t)}{_fmt(val)}{extra}")

        if sys_v is not None and dia_v is not None:
            bp_pairs.append((created, sys_v, dia_v))
            parts.append(f"血压{int(sys_v)}/{int(dia_v)}")
        elif sys_v is not None:
            parts.append(f"血压{int(sys_v)}")

        record_facts: list[dict] = []
        for d in (getattr(r, "diet", None) or []):
            fact = _diet_fact(d)
            if fact:
                record_facts.append(fact)
        for fact in _coalesce_record_diet_facts(record_facts):
            newest_diet_at = created
            parts.append(f"饮食:{fact['shown']}")
            diet_events.append({"day": day, **fact})
        ex_list = list(getattr(r, "exercise", None) or [])
        raw_text = str(getattr(r, "raw_text", None) or "")
        # 一条记录里多段运动时，原文里的公里对不上某一段，不拿来填。
        raw_for_fill = raw_text if len(ex_list) == 1 else ""
        for e in ex_list:
            fact = _exercise_fact(e, raw_for_fill, day)
            if not fact:
                continue
            parts.append(f"运动:{fact}")
            exercise_rows.append((created, day, fact))
        if adh:
            parts.append(f"方案:{'已吃' if adh == 'yes' else ('未吃' if adh == 'no' else adh)}")
        if parts:
            recent_lines.append(f"{day} " + "；".join(_timeline_parts(parts)))

    metrics_out = {}
    for t, series in by_type.items():
        series.sort(key=lambda x: x[0])
        st = _metric_stats(series)
        st["unit"] = _UNIT.get(t, "")
        st["label"] = _METRIC_LABEL.get(t, t)
        metrics_out[t] = st

    if bp_pairs:
        bp_pairs.sort(key=lambda x: x[0])
        syss = [a for _, a, _ in bp_pairs]
        dias = [b for _, _, b in bp_pairs]
        last_at, ls, ld = bp_pairs[-1]
        metrics_out["blood_pressure"] = {
            "count": len(bp_pairs),
            "latest": f"{int(ls)}/{int(ld)}",
            "latest_on": _bj_date(last_at),
            "avg": f"{_fmt(sum(syss)/len(syss))}/{_fmt(sum(dias)/len(dias))}",
            "min": f"{int(min(syss))}/{int(min(dias))}",
            "max": f"{int(max(syss))}/{int(max(dias))}",
            "unit": "mmHg",
            "label": "血压",
        }

    plan_items = []
    plan_title = None
    plan_window = None
    if plan is not None:
        so = getattr(plan, "starts_on", None)
        eo = getattr(plan, "ends_on", None)
        plan_window = f"{so or '未设'} ～ {eo or '不限期'}"
        for it in (getattr(plan, "items", None) or []):
            name = (it.get("name") or "").strip()
            if name:
                plan_items.append({
                    "name": name,
                    "dose": it.get("dose") or "",
                    "timing": it.get("timing") or "",
                })
        # 理解层看到的标题：内部代号换成品名，避免回复照抄 E2E/测试。
        from shared.utils.health_book import customer_plan_label
        plan_title = customer_plan_label(
            str(getattr(plan, "title", None) or ""), plan_items)

    by_day: dict[str, list] = defaultdict(list)
    for ev in diet_events:
        if ev.get("day"):
            by_day[ev["day"]].append(ev)
    diet_days_newest = sorted(by_day, reverse=True)[:_DIET_DAY_CAP]
    diet_by_day = [
        _diet_day_line(day, by_day[day])
        for day in diet_days_newest
    ]
    diet_day_meals = [
        {
            "on": day,
            "meals": sum(1 for row in by_day[day] if not row.get("skipped")),
        }
        for day in diet_days_newest
    ]

    # 最新在前、按餐食正文去重，同一道菜只留最近一次的日期。[0] 仍是最近一餐。
    unique_diet: list[dict] = []
    seen_diet: set[str] = set()
    for ev in reversed(diet_events):
        shown = str(ev.get("shown") or "").strip()
        if not shown or shown in seen_diet:
            continue
        seen_diet.add(shown)
        unique_diet.append(ev)
    diet_capped = len(unique_diet) > _RECENT_DIET_CAP
    kept_diet = unique_diet[:_RECENT_DIET_CAP]
    recent_diet = [
        f"{ev['day']} {ev['shown']}".strip() if ev.get("day") else ev["shown"]
        for ev in kept_diet
    ]
    span_days = [str(ev.get("day") or "") for ev in kept_diet if ev.get("day")]
    if kept_diet:
        diet_span = {
            "from": min(span_days) if span_days else None,
            "to": max(span_days) if span_days else None,
            "meals": len(kept_diet),
            "capped": diet_capped,
        }
        if diet_capped:
            diet_span["note"] = (
                "meals 是这份封顶列表的条数，只属于 from～to，"
                "不是别的日历窗口的总餐数。"
            )
    else:
        diet_span = None

    # 近 7 / 30 天打卡天数。这是任何打卡日，不是饮食空窗。
    def _days_in(n: int) -> int:
        cutoff = (today - timedelta(days=n - 1)).isoformat()
        return sum(1 for d in days_with_record if d >= cutoff)

    exercise_rows.sort(key=lambda x: x[0], reverse=True)
    recent_exercise: list[str] = []
    month_counts: dict[str, int] = {}
    for _created, day, fact in exercise_rows:
        label = _month_label(day, today)
        prefix = f"{day}（{label}）" if label else day
        recent_exercise.append(f"{prefix} {fact}".strip())
        month = day[:7] if len(day) >= 7 else ""
        if month:
            month_counts[month] = month_counts.get(month, 0) + 1
        if len(recent_exercise) >= _EXERCISE_CAP:
            break
    exercise_month_counts = [
        {
            "month": month,
            "label": _month_label(f"{month}-01", today),
            "count": month_counts[month],
        }
        for month in sorted(month_counts, reverse=True)
    ]

    diet_dates = [str(ev.get("day") or "") for ev in diet_events if ev.get("day")]
    exercise_dates = [day for _created, day, _fact in exercise_rows if day]
    last_diet_on = max(diet_dates) if diet_dates else None
    last_exercise_on = max(exercise_dates) if exercise_dates else None
    days_since_last_diet = _days_since(today, last_diet_on)
    days_since_last_exercise = _days_since(today, last_exercise_on)
    as_of = today.isoformat()
    diet_gap_note = _gap_sentence(as_of, last_diet_on, days_since_last_diet, "饮食")
    exercise_gap_note = _gap_sentence(
        as_of, last_exercise_on, days_since_last_exercise, "运动")
    gap_bits = [bit for bit in (diet_gap_note, exercise_gap_note) if bit]
    gap_note = "".join(gap_bits) if gap_bits else None
    if not recent_diet:
        diet_list_label = None
    elif diet_gap_note:
        diet_list_label = "空窗前的饮食列表（不是近期）"
    else:
        diet_list_label = "近期饮食"

    last_adherence_on = _bj_date(last_yes_at) or None
    days_since_last_adherence = _days_since(today, last_adherence_on)
    adherence_note = _adherence_note(as_of, last_adherence_on, days_since_last_adherence)

    open_meal = _open_meal_fact(recs, now)
    health = {
        "as_of": as_of,
        "window_days": window_days,
        "record_count": len(recs),
        "checkin_days_7": _days_in(7),
        "checkin_days_30": _days_in(30),
        "today_adherence": today_adh,
        "adherence_in_window": {"yes": adh_yes, "no": adh_no},
        "last_adherence_on": last_adherence_on,
        "days_since_last_adherence": days_since_last_adherence,
        "adherence_note": adherence_note,
        "metrics": metrics_out,
        # 有餐的最近若干天，一天一行。不是近若干个日历日。事实，不是建议。
        "diet_by_day": diet_by_day,
        "diet_day_meals": diet_day_meals,
        # 最新在前。每条带北京日期。[0] 是最近一餐，避免升序去重把旧餐留在开头。
        "recent_diet": recent_diet,
        "diet_span": diet_span,
        "diet_list_label": diet_list_label,
        "last_diet_on": last_diet_on,
        "days_since_last_diet": days_since_last_diet,
        "diet_gap_note": diet_gap_note,
        "diet_stale": diet_gap_note is not None,
        # 最新一条饮食的时间，供追问时和会话餐评比新旧
        "recent_diet_at": (
            newest_diet_at.replace(tzinfo=timezone.utc).isoformat()
            if newest_diet_at is not None else None
        ),
        # 最近一餐仍在短窗口内才有。null = 没有可补的那一餐。事实，不是意图。
        "open_meal": open_meal,
        # 最新在前，最多 18 条。旧实现 [:18] 留的是窗口里最早的几天。
        "recent_timeline": list(reversed(recent_lines[-18:])),
        # 运动单独成列，避免被饮食行挤出时间线。新到旧，带日期和本月/上个月。
        "recent_exercise": recent_exercise,
        "exercise_month_counts": exercise_month_counts,
        "exercise_window": f"截至{as_of}的近{window_days}天",
        "last_exercise_on": last_exercise_on,
        "days_since_last_exercise": days_since_last_exercise,
        "exercise_gap_note": exercise_gap_note,
        "exercise_stale": exercise_gap_note is not None,
        "gap_note": gap_note,
        "plan": {
            "title": plan_title,
            "window": plan_window,
            "items": plan_items,
        } if plan_items or plan_title else None,
        "note": (
            "以上数字由系统从打卡记录统计，回答客户关于自己数据的问题时"
            "只能引用这里出现的数字；没有的指标就说尚未记录，禁止编造。"
            "last_diet_on、days_since_last_diet、last_exercise_on、days_since_last_exercise"
            "按北京日历日用 as_of 减去最后记录日。从未有记录时日期和天数都是 null，不要用纪元凑数。"
            "days_since_last_diet 或 days_since_last_exercise 达到 7 天时，对应的 gap 说明写明空窗，"
            "diet_list_label 不再把这份列表称作近期。有空窗先说空窗，不要把停记多日的列表说成最近很丰富。"
            "不要把「最近」做成禁词：天数小于 7 且没有空窗说明时，仍可说近期饮食。"
            "checkin_days_7 和 checkin_days_30 是任何打卡的天数，不能单独当成饮食空窗。"
            "recent_diet 与 recent_timeline 都按时间新到旧排列，第一条是最近一餐或最近一条记录。"
            "recent_diet 每条带日期。同一条打卡里的多道菜已合成一餐，不会把最后一道汤单独当成「这顿」。"
            "diet_by_day 是有餐的最近若干天，不是近若干个日历日；按日期新到旧，一天一行，"
            "写当天餐数、未吃的餐和每餐食材"
            "（有菜名清单用清单，只有识图长描述时用短标签）。这是事实，不是建议。"
            "说某一段日期有几餐，只把 diet_day_meals 里落在这段的 meals 相加。"
            "diet_span.meals 是 recent_diet 这份列表的条数，要说必须连同 from～to；"
            "capped 为 true 时它不是另一段日历窗口的总餐数。"
            "exercise_month_counts 是 recent_exercise 里已经出现的月份各有几次，说某月几次就引用 count，不要自己重数。"
            "open_meal 只在最近一餐仍处于短窗口内时给出（record_id、foods、meal、age_minutes）；"
            "为 null 表示没有可补的那一餐，不要编一餐出来，也不要自己判断窗口过没过。"
            "recent_exercise 是近窗运动，新到旧，每条有日期、本月或上个月、活动，"
            "有距离或时长才写。问最近运动或某月有没有骑行时引用这些行并点明时间范围；"
            "列表里已有更早记录时，不要说暂无其他运动记录、没有其他记录、"
            "没有别的记录或只有这一次。没写出的功率、爬升不要编。"
            "plan.title 是正在执行的补充方案名，不是已经完成的目标，也不等于持续执行中。"
            "last_adherence_on 是最近一次已吃的日期。方案仍启用只表示还开着；"
            "最后已吃已隔多日时不要说持续执行中。"
            "today_adherence 只表示今天方案吃没吃（yes 已吃 / no 未吃 / unknown 还不清楚），不等于目标完成。"
            + (gap_note or "")
        ),
    }
    return health


def _gap_sentence(as_of: str, last_on: str | None, days: int | None, kind: str) -> str | None:
    """空窗说明。不足 7 个北京日历日，或从未记录，都不编一句空窗。"""
    if not last_on or days is None or days < _STALE_GAP_DAYS:
        return None
    return f"{last_on}之后无{kind}记录，截至{as_of}已空窗{days}天。"


def _adherence_note(as_of: str, last_on: str | None, days: int | None) -> str:
    """方案仍开着不是持续在吃。问到方案时才把这句话放进终审卡片。"""
    hold = "方案仍启用只表示还开着，不是持续在吃，不要说持续执行中。"
    if not last_on or days is None:
        return "还没有已吃打卡。" + hold
    if days >= _STALE_GAP_DAYS:
        return f"最近一次已吃是{last_on}，截至{as_of}已隔{days}天。" + hold
    if days == 0:
        return f"最近一次已吃是{last_on}（今天）。" + hold
    return f"最近一次已吃是{last_on}，距今{days}天。" + hold


def _open_meal_fact(recs: list, now: datetime) -> Optional[dict]:
    """最新一条饮食。超出窗口就返回 None，更早的一餐不算还开着。"""
    from shared.utils.meal_correction import display_food_names

    now_utc = _as_naive_utc(now) or datetime.utcnow()
    for record in reversed(recs or []):
        if is_revoked_record(record):
            continue
        diet = list(getattr(record, "diet", None) or [])
        if not diet:
            continue
        created = _as_naive_utc(getattr(record, "created_at", None))
        if created is None:
            return None
        age = (now_utc - created).total_seconds() / 60
        if age > OPEN_MEAL_MINUTES:
            return None
        foods = display_food_names(diet)
        if not foods:
            return None
        meal = None
        for row in diet:
            if isinstance(row, dict) and row.get("meal"):
                meal = str(row.get("meal"))
                break
        return {
            "record_id": getattr(record, "id", None),
            "foods": foods,
            "meal": meal,
            "age_minutes": int(max(0, age)),
            "logged_at": created.replace(tzinfo=timezone.utc).isoformat(),
        }
    return None


def profile_block(profile) -> dict[str, Any]:
    return {
        "age": getattr(profile, "age", None),
        "gender": getattr(profile, "gender", None),
        "tags": list(getattr(profile, "tags", None) or []),
        "meds": list(getattr(profile, "meds", None) or []),
        "profile_completeness": getattr(profile, "profile_completeness", 0),
    }
