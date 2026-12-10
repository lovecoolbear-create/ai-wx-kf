"""澄清追问的下一句：接回刚才那餐/那次运动，避免同一句确认打转。

低置信闸门会把「记录」「前一个」当成空的 input，再问一遍「饮食还是运动」。
这里在进模型前用近期对话消解。
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone

_CLARIFY_MARKERS = (
    "想跟您确认一下",
    "请问是记录饮食",
    "是要记成饮食或运动",
    "照片收到了。想确认一下",
)

_DIET_FOLLOW = re.compile(
    r"(记录|记下|餐饮|饮食|这餐|上一餐|前一个|上一个|刚才|帮我记|餐食)"
)
_EXERCISE_FOLLOW = re.compile(r"(运动|锻炼|健身|跑步|骑车)")
_MEAL_NOTE = re.compile(
    r"(一家|两人|三口|几口|分量|的量|份量|一半|没吃完|吃完了|口味)"
)


def is_clarify_prompt(text: str) -> bool:
    t = text or ""
    return any(m in t for m in _CLARIFY_MARKERS)


def followup_kind(user_text: str) -> str | None:
    """diet / exercise / None。只认在回答「要记什么」，不认新的长问题。"""
    t = (user_text or "").strip()
    if not t or len(t) > 40:
        if not re.search(r"(餐饮|饮食|这餐).{0,8}(记|记录)", t):
            return None
    if _EXERCISE_FOLLOW.search(t) and not re.search(r"餐|饮食|吃", t):
        return "exercise"
    if _DIET_FOLLOW.search(t):
        return "diet"
    return None


def dialog_excerpt(content: str, *, direction: str = "") -> str:
    """近期对话整段交给模型。单条最多 800 字，餐评后半段的改法还在。"""
    return (content or "")[:800]


def is_meal_critique(text: str) -> bool:
    """这条助手消息是不是餐评。新旧两种正文都认。"""
    t = text or ""
    if "看清楚了" in t or ("热量估算" in t and "整体评价" in t):
        return True
    if "已记下这餐，有" in t or "刚才那顿是" in t:
        return True
    if "这顿有" in t and "大卡" in t:
        return True
    if "已记下这餐" in t and "大卡" in t:
        return True
    return False


# 纠错/餐次/分量的短回执不是新的记账种类，要继续往前看上一顿
_TRANSIENT_ACK = (
    "更正记下",
    "已把这餐里的",
    "加上备注",
    "这条我没改到记录里",
    "已把这餐记成",
    "不另开一条",
    "记下了，这餐按",
)


def last_logged_kind(history: list) -> str | None:
    """最近一条实质助手回复刚记下的是饮食、运动还是指标。"""
    for m in reversed(history or []):
        direction = getattr(m, "direction", None) or (m[0] if isinstance(m, tuple) else "")
        content = getattr(m, "content", None) or (m[1] if isinstance(m, tuple) else "")
        content = (content or "").strip()
        if direction != "out" or not content:
            continue
        if is_clarify_prompt(content):
            continue
        if any(mark in content for mark in _TRANSIENT_ACK):
            continue
        if is_meal_critique(content) or ("已记下" in content and re.search(r"这餐|饮食", content)):
            return "diet"
        if "已记下这次运动" in content:
            return "exercise"
        if "从照片看" in content and "建议" in content:
            return "exercise"
        if "已记下" in content:
            if re.search(r"骑|跑|游|走|练|健身|运动", content):
                return "exercise"
            return "metric"
        return None
    return None


# 「我的晚餐」这类餐次标签不是在改食材
_MEAL_SLOT_LABEL = re.compile(
    r"^(这是)?(今天的?)?(我的?)?"
    r"(早餐|早饭|午餐|午饭|晚餐|晚饭|宵夜|夜宵|加餐)[。！!]?$"
)


# 「营养粉不是奶粉」是在改事实；「总结营养素」才是追问
_NEGATION_FIX = re.compile(r"(不是|并非|其实是|应该是|改成|改为)")
_NUTRIENT_ASK = re.compile(r"营养素|营养成分|哪些营养")
# 只认改口/指认。闲聊和打卡不能因为「不是问句」就被写成客户更正。
_CORRECTION_CUE = re.compile(
    r"(不是|并非|其实是|应该是|改成|改为|记成|的是)"
)


def is_fact_correction(user_text: str) -> bool:
    """刚记账之后的改口。必须命中更正措辞，闲聊和指标打卡不算。"""
    t = (user_text or "").strip()
    if not t or len(t) > 80:
        return False
    if t in {"好的", "谢谢", "嗯", "哦", "收到", "知道了", "是的", "不是"}:
        return False
    # 餐次标签走单独的 meal 字段更新，不写成「客户更正」备注。
    # 分量/补剂备注贴到 amount，不能被事实更正抢走。
    if meal_slot_correction(t) or is_meal_annotation(t):
        return False
    # 「血糖 6.5」是打卡，写进备注会挡住指标链路
    from shared.utils.selfquery import _has_metric_reading
    if _has_metric_reading(t):
        return False
    # 总结营养素 / 分析这餐是追问。否定句（营养粉不是奶粉）仍是更正，
    # 不能因为句子里有「营养」就整句丢掉。
    from shared.utils.meal_critique import wants_photo_analysis
    if wants_photo_analysis(t) and not _NEGATION_FIX.search(t):
        return False
    if re.search(r"(怎么样|为什么|怎么办|多少|分析|总结|哪些|有帮助吗)", t):
        return False
    if _NUTRIENT_ASK.search(t) and not _NEGATION_FIX.search(t):
        return False
    if t.endswith(("吗", "？", "?")):
        return False
    return bool(_CORRECTION_CUE.search(t))


_SLOT_WORDS = (
    ("早餐", "breakfast"), ("早饭", "breakfast"),
    ("午餐", "lunch"), ("午饭", "lunch"),
    ("晚餐", "dinner"), ("晚饭", "dinner"),
    ("宵夜", "snack"), ("夜宵", "snack"), ("加餐", "snack"),
)


def meal_slot_correction(text: str) -> str | None:
    """「我的晚餐 / 改成午餐 / 不是早餐是晚餐」→ meal 枚举。问句不算。"""
    t = (text or "").strip()
    if not t or len(t) > 24:
        return None
    if re.search(r"(怎么样|为什么|怎么办|分析|营养素|多少)", t):
        return None
    labeled = bool(_MEAL_SLOT_LABEL.match(t))
    switching = bool(re.search(r"(改成|改为|记成|不是)", t))
    if not (labeled or switching):
        return None
    best = None
    best_i = -1
    for word, slot in _SLOT_WORDS:
        i = t.rfind(word)
        if i > best_i:
            best_i = i
            best = slot
    return best


def is_meal_fact_followup(user_text: str) -> bool:
    return is_fact_correction(user_text)


def preceding_meal_critique(history: list) -> bool:
    return last_logged_kind(history) == "diet"


_SUPPLEMENT_NOTE = re.compile(
    r"(蛋白粉|营养粉|代餐粉|奶粉|益生菌|鱼油|维生素)"
)


def is_meal_portion_note(user_text: str) -> bool:
    t = (user_text or "").strip()
    if not t or len(t) > 24:
        return False
    if re.search(r"(怎么样|为什么|怎么办|分析)", t):
        return False
    return bool(_MEAL_NOTE.search(t))


def is_meal_annotation(user_text: str) -> bool:
    """分量或补剂备注。应写回最近一餐，不能再开一条饮食把统计翻倍。

    点名补剂并说吃了/没吃（「我是说昨天没吃鱼油」）是方案依从，不是这餐的备注。
    """
    if is_meal_portion_note(user_text):
        return True
    t = (user_text or "").strip()
    if not t or len(t) > 24:
        return False
    if re.search(r"(怎么样|为什么|怎么办|吗|？|\?|分析|不是|其实)", t):
        return False
    if not _SUPPLEMENT_NOTE.search(t):
        return False
    from shared.utils.adherence import adherence_for_plan_context
    if adherence_for_plan_context(t) is not None:
        return False
    return True


_MEAL_DEIXIS = re.compile(
    r"(这顿|这餐|刚才那|刚才的|上一顿|上一餐|那顿|那餐|这桌|"
    r"营养素|早餐|午饭|午餐|晚饭|晚餐|宵夜|夜宵)"
)


def has_meal_deixis(text: str) -> bool:
    """追问在指刚才那餐（含「总结营养素」）。光是「怎么样」不算。"""
    return bool(_MEAL_DEIXIS.search(text or ""))


_MEAL_SLOT_NOUN = r"(早餐|早饭|午餐|午饭|晚餐|晚饭|宵夜|夜宵)"
_MEAL_ASK_VERB = r"(怎么吃|怎么调整|吃什么|吃点什么|推荐|建议|注意什么|如何搭配|如何吃)"
# 「中午」不进过去指代：单独出现不一定是一餐。只有怎么吃/怎么搭配才算咨询。
_NOON_SLOT = r"(?:中餐|中饭|中午)"
_NOON_ASK_VERB = r"(怎么吃|怎么调整|吃什么|吃点什么|如何搭配|如何吃)"
_FUTURE_MEAL_ASK = re.compile(
    _MEAL_SLOT_NOUN + r".*" + _MEAL_ASK_VERB
    + r"|" + _MEAL_ASK_VERB + r".*" + _MEAL_SLOT_NOUN
    + r"|" + _NOON_SLOT + r".*" + _NOON_ASK_VERB
    + r"|" + _NOON_ASK_VERB + r".*" + _NOON_SLOT
)


def is_future_meal_advice(text: str) -> bool:
    """问的是还没吃的一餐（"晚饭怎么吃/怎么调整"），不是追问刚才那顿。

    「中午那顿怎么吃合适」里的「那顿」是餐次，问的仍是怎么吃，不是点评已记下的一餐。
    """
    return bool(_FUTURE_MEAL_ASK.search(text or ""))


_PAST_MEAL_MARKER = re.compile(r"(这顿|这餐|刚才|上一顿|上一餐|那顿|那餐|这桌)")


def is_past_meal_reference(text: str) -> bool:
    """是否在指过去的一餐。回指标记直接算；餐次名词/营养素在非未来咨询语境下
    也算，保持 has_meal_deixis 原有覆盖（"总结营养素"等）。"""
    t = text or ""
    if _PAST_MEAL_MARKER.search(t):
        return True
    if is_future_meal_advice(t):
        return False
    return bool(re.search(r"(营养素|" + _MEAL_SLOT_NOUN + r")", t))


def should_recritique_recent_meal(text: str) -> bool:
    """无新图追问分支的总开关：要点评照片 + 指的是过去那餐 + 不是问未来一餐怎么吃。"""
    from shared.utils.meal_critique import wants_photo_analysis
    t = (text or "").strip()
    return bool(
        t
        and wants_photo_analysis(t)
        and is_past_meal_reference(t)
        and not is_future_meal_advice(t)
    )


# 餐评词表故意不含胃疼，避免「这顿饭怎么样」被症状词拦下。
# 顾问暂缓这条路径单独认，纯「我胃疼」在模型漏标时仍交给有顾问的客户。
_HOLD_STOMACH = re.compile(r"胃疼|胃痛")


def _symptom_strings(output) -> list:
    if output is None:
        return []
    ex = getattr(output, "extracted_data", None)
    if ex is None:
        return []
    return list(getattr(ex, "symptoms", None) or [])


def _critical_metric_labels(output) -> list[str]:
    if output is None:
        return []
    ex = getattr(output, "extracted_data", None)
    if ex is None:
        return []
    labels: list[str] = []
    for item in (getattr(ex, "metrics", None) or []):
        if not _extracted_metric_is_critical(item):
            continue
        kind = str(getattr(item, "type", "") or "")
        value = getattr(item, "value", "")
        labels.append(f"{kind}={value}")
    return labels


def symptom_hold_cause(text: str, output=None) -> str:
    """症状暂缓的原因。空串表示不暂缓。

    text：原文里的症状词、胃疼，或睡眠同时带的求医/用药/困扰。
    extracted：词表没中，是理解层抽出的症状或危急读数单独触发的。
    单说睡眠时，抽出的睡眠说法本身不算。
    """
    from shared.solar.policy import (
        counted_symptoms, sleep_extra_concern, sleep_talk_only,
    )
    from shared.utils.utterance_safety import symptom_topic

    blob = text or ""
    if sleep_talk_only(blob):
        if counted_symptoms(blob, _symptom_strings(output)) or _critical_metric_labels(output):
            return "extracted"
        return ""
    if symptom_topic(blob) or _HOLD_STOMACH.search(blob) or sleep_extra_concern(blob):
        return "text"
    if extracted_symptom_or_critical(output):
        return "extracted"
    return ""


def symptom_for_advisor_hold(text: str, output=None) -> bool:
    """要不要按症状交给顾问：症状词、胃疼，或模型抽出的症状/危急读数。

    单说睡眠不算。同句带求医、用药、其他症状或明显困扰求助时，仍算。
    """
    return bool(symptom_hold_cause(text, output))


def symptom_hold_detail(text: str, output=None) -> str:
    """转交告警的 detail。抽取单独触发时注明字段和抽出的值。"""
    if symptom_hold_cause(text, output) != "extracted":
        return "symptom_hold"
    from shared.solar.policy import counted_symptoms, sleep_talk_only

    blob = text or ""
    symptoms = _symptom_strings(output)
    if sleep_talk_only(blob):
        symptoms = counted_symptoms(blob, symptoms)
    else:
        symptoms = [item for item in symptoms if str(item).strip()]
    fields: list[str] = []
    values: list[str] = []
    if symptoms:
        fields.append("extracted_data.symptoms")
        values.extend(str(item).strip() for item in symptoms if str(item).strip())
    metrics = _critical_metric_labels(output)
    if metrics:
        fields.append("extracted_data.metrics")
        values.extend(metrics)
    if not fields:
        return "symptom_hold"
    shown = "|".join(values)[:200]
    return (
        "symptom_hold;trigger_field="
        + ",".join(fields)
        + ";values="
        + shown
    )


def extracted_symptom_or_critical(output) -> bool:
    """理解层抽出了症状，或抽出了危急指标。

    词表没盖住的不适（如胃疼）也算。纯 medical 误标、没有症状也没有危急读数，不算。
    """
    if output is None:
        return False
    ex = getattr(output, "extracted_data", None)
    if ex is None:
        return False
    if any(str(item).strip() for item in (getattr(ex, "symptoms", None) or [])):
        return True
    return any(
        _extracted_metric_is_critical(item)
        for item in (getattr(ex, "metrics", None) or [])
    )


def _extracted_metric_is_critical(metric) -> bool:
    """抽出的指标换到标准单位后是否越过危急线。换算不了的不当成危急。"""
    from shared.constants.redlines import CRITICAL_THRESHOLDS
    from shared.utils.unit_converter import normalize

    kind = str(getattr(metric, "type", "") or "")
    try:
        raw = float(getattr(metric, "value"))
    except (TypeError, ValueError):
        return False
    unit = str(getattr(metric, "unit", "") or "")
    norm = normalize(kind, raw, unit)
    if norm is None:
        return False
    value = norm[0]
    limits = CRITICAL_THRESHOLDS
    if kind == "blood_glucose":
        return (
            value < limits["blood_glucose_low"]
            or value > limits["blood_glucose_high"]
        )
    if kind == "body_temperature":
        return value > limits["body_temperature_high"]
    if kind == "blood_pressure_sys":
        return value > limits["blood_pressure_sys_high"]
    if kind == "blood_pressure_dia":
        return value > limits["blood_pressure_dia_high"]
    return False


def blocks_single_meal_eval(text: str) -> bool:
    """这些不收成单餐点评：用药、危急、症状词、改方案、指标读数、点名转人工。"""
    from shared.constants.redlines import input_redline_kind
    from shared.constants.service_messages import explicit_human_request
    from shared.utils.plan_status import is_plan_change_request
    from shared.utils.selfquery import _has_metric_reading
    from shared.utils.utterance_safety import symptom_topic

    t = text or ""
    if input_redline_kind(t):
        return True
    if symptom_topic(t):
        return True
    if explicit_human_request(t):
        return True
    if is_plan_change_request(t):
        return True
    if _has_metric_reading(t):
        return True
    return False


def single_meal_eval_for_customer(text: str) -> bool:
    """客户在评价已经吃过的一餐。助手直接答，不进顾问草稿。

    刚记下的回执（食材 + 热量）也算。模型把它收成 lifestyle / medical
    不能改成「已转达顾问」。硬闸仍由 blocks_single_meal_eval 拦住。
    """
    t = (text or "").strip()
    if not should_recritique_recent_meal(t):
        return False
    return not blocks_single_meal_eval(t)


def customer_sees_meal_critique(
    *,
    reply_lock: str | None,
    reply: str,
    user_text: str,
    output=None,
) -> bool:
    """这一轮的正文要整段发给客户，挂顾问也不换成顾问承接。

    代码锁了餐评就发，不要求正文带「刚才那顿是 / 大卡」这类旧套话。
    没上锁、但客户就是在评价刚吃的一餐，模型写成的短评同样发。
    用药、危急、改方案、点名转人工不借这把锁绕过硬闸。
    抽出了症状或危急指标也不走直发，交给原来的顾问路径。
    """
    if not (reply or "").strip():
        return False
    if blocks_single_meal_eval(user_text):
        return False
    if extracted_symptom_or_critical(output):
        return False
    if reply_lock == "meal_critique":
        return True
    return single_meal_eval_for_customer(user_text)


def last_assistant_text(history: list) -> str:
    for m in reversed(history or []):
        direction = getattr(m, "direction", None) or (m[0] if isinstance(m, tuple) else "")
        content = getattr(m, "content", None) or (m[1] if isinstance(m, tuple) else "")
        if direction == "out" and (content or "").strip():
            return content
    return ""


def _message_content(m) -> str:
    content = getattr(m, "content", None)
    if content is None and isinstance(m, (tuple, list)) and len(m) > 1:
        content = m[1]
    return (content or "").strip()


def _message_direction(m) -> str:
    direction = getattr(m, "direction", None)
    if direction is None and isinstance(m, (tuple, list)) and m:
        direction = m[0]
    return direction or ""


def _message_time(m) -> datetime | None:
    ts = getattr(m, "created_at", None)
    if ts is None and isinstance(m, dict):
        ts = m.get("created_at")
    if not isinstance(ts, datetime):
        return None
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)
    return ts.astimezone(timezone.utc)


def _parse_time(value) -> datetime | None:
    if isinstance(value, datetime):
        ts = value
    elif value:
        try:
            ts = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        except ValueError:
            return None
    else:
        return None
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)
    return ts.astimezone(timezone.utc)


def _is_fresh(ts: datetime | None, *, hours: int = 36) -> bool:
    """没有时间戳时不判过期（兼容旧调用）。有时间戳则只认近期。"""
    if ts is None:
        return True
    now = datetime.now(timezone.utc)
    return now - ts <= timedelta(hours=hours)


def latest_meal_image_desc(history: list) -> str:
    """最近一条餐图描述全文（去掉 [图片] 前缀，不截断）。"""
    text, _ts = _latest_meal_image(history)
    return text


def _latest_meal_image(history: list) -> tuple[str, datetime | None]:
    for m in reversed(history or []):
        content = _message_content(m)
        if content.startswith("[图片]") and re.search(r"菜|饭|汤|肉|餐", content):
            return content.replace("[图片]", "", 1).strip(), _message_time(m)
    return "", None


def latest_meal_desc(history: list) -> str:
    """最近一条餐图描述（去掉 [图片] 前缀）。记账短名截到 80 字。"""
    desc = latest_meal_image_desc(history)
    if not desc:
        return ""
    return desc[:80] + ("…" if len(desc) > 80 else "")


def latest_assistant_meal_critique(history: list) -> str:
    """最近一条助手餐评全文。会话里没有餐图时，追问点评退回这里。"""
    text, _ts = _latest_meal_critique(history)
    return text


def already_critiqued_this_meal(history: list, meal_hint: str) -> bool:
    """启发式：助手是否已点评过同一餐。

    把 meal_hint 按标点切成候选菜品短语，统计有多少短语（或其前 4 字）
    出现在最近一条助手餐评里；命中 ≥ 一半（至少 1 个）即视为已点评。
    用于无新图追问分支，避免对同一餐重复点评、产出自相矛盾的版本。
    """
    critique = latest_assistant_meal_critique(history or [])
    hint = (meal_hint or "").strip()
    if not critique or not hint:
        return False
    phrases = [
        p.strip() for p in re.split(r"[，,。、；;\n]", hint) if p.strip()
    ]
    phrases = [p for p in phrases if len(p) >= 2]
    if not phrases:
        return False
    hit = 0
    for p in phrases:
        key = p[:4]
        if p in critique or (len(key) >= 2 and key in critique):
            hit += 1
    need = max(1, (len(phrases) + 1) // 2)
    return hit >= need


def _latest_meal_critique(history: list) -> tuple[str, datetime | None]:
    for m in reversed(history or []):
        if _message_direction(m) != "out":
            continue
        content = _message_content(m)
        if content and is_meal_critique(content):
            return content, _message_time(m)
    return "", None


def _timeline_line_time(line: str) -> datetime | None:
    m = re.match(r"(\d{4}-\d{2}-\d{2})", str(line or "").strip())
    if not m:
        return None
    try:
        day = datetime.strptime(m.group(1), "%Y-%m-%d")
    except ValueError:
        return None
    return day.replace(tzinfo=timezone.utc)



_TEXT_MEAL_ACK = re.compile(
    r"已记下(?:今天的)?(?:这餐|早餐|午餐|晚餐|早饭|午饭|晚饭)[:：]\s*(.+)$"
)
_TEXT_MEAL_ACK_YOU = re.compile(
    r"已记下这餐，有(.+?)[。．]?$"
)


def latest_assistant_meal_ack(history: list) -> tuple[str, datetime | None]:
    """最近一条纯文字记账回执里的菜名（「已记下今天的晚餐：…」）。

    文字晚饭的回执不是 is_meal_critique，旧逻辑会回退到更早的餐图点评，
    再和 recent_diet 比时间时，若 diet 只剩最后一道汤就会评错餐。
    """
    for m in reversed(history or []):
        if _message_direction(m) != "out":
            continue
        content = _message_content(m)
        if not content or is_meal_critique(content):
            continue
        for pat in (_TEXT_MEAL_ACK, _TEXT_MEAL_ACK_YOU):
            hit = pat.search(content.strip())
            if not hit:
                continue
            dishes = hit.group(1).strip().rstrip("。．")
            if dishes and "大卡" not in dishes:
                return dishes, _message_time(m)
    return "", None


def _diet_line_body(line: str) -> str:
    """recent_diet 现在带日期。追问这顿时只要菜名。"""
    from shared.utils.health_context import diet_line_body
    return diet_line_body(line)


def followup_meal_hint(history: list, health: dict | None = None) -> str:
    """无新图追问时，要点评的那一餐。

    会话餐图全文仍优先于同一次的 recent_diet 菜名；
    没有餐图时用文字记账回执（「已记下今天的晚餐：…」），再退回旧餐评。
    但要比时间：更新的文字饮食记录可以盖过更早的助手餐评/回执。
    recent_diet 只在 36 小时内才可作回退，避免拿 90 天前的一餐来评。
    recent_timeline 约定为最新在前。
    """
    health = health or {}
    image, image_at = _latest_meal_image(history)
    critique, critique_at = _latest_meal_critique(history)
    ack, ack_at = latest_assistant_meal_ack(history)
    # 会话优先：餐图全文 > 文字记账回执 > 旧餐评
    if image:
        session_text, session_at = image, image_at
    elif ack:
        session_text, session_at = ack, ack_at
    else:
        session_text, session_at = critique, critique_at

    meals = [str(x).strip() for x in (health.get("recent_diet") or []) if str(x).strip()]
    diet = _diet_line_body(meals[0]) if meals else ""
    diet_at = _parse_time(health.get("recent_diet_at"))
    diet_fresh = bool(diet) and _is_fresh(diet_at)
    if diet and diet_at is not None and not diet_fresh:
        diet = ""

    # 两边都有时间时，更新的文字记录赢过更老的餐评/餐图
    if session_text and diet and session_at is not None and diet_at is not None:
        if diet_at > session_at:
            return diet
        return session_text
    if session_text:
        return session_text
    if diet:
        return diet
    for line in list(health.get("recent_timeline") or []):
        text = str(line)
        if "饮食" not in text:
            continue
        line_at = _timeline_line_time(text)
        if line_at is not None and not _is_fresh(line_at):
            continue
        return text
    return ""


_TIMELINE_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}")


# 没有可指的一餐时用这句。不编菜名，也不假装已经点评过。
NO_MEAL_CRITIQUE_REPLY = "还没有可评的一餐。说一下吃了什么，或发一张餐图，我再看。"


def followup_fallback_text(meal_hint: str) -> str:
    """点评为空时的客户句。去掉开头的日期，正文最多 80 字。只剩日期就不说。"""
    hint = (meal_hint or "").strip()
    hint = _TIMELINE_DATE.sub("", hint, count=1).strip()
    if len(hint) > 80:
        hint = hint[:79].rstrip() + "…"
    hint = hint.strip().rstrip("。.!！")
    if not hint:
        return ""
    return f"刚才那顿是{hint}。"


def meal_already_acked(history: list) -> bool:
    """澄清之前助手是否已经说过记下这餐。"""
    for m in reversed(history or []):
        direction = getattr(m, "direction", None) or (m[0] if isinstance(m, tuple) else "")
        content = getattr(m, "content", None) or (m[1] if isinstance(m, tuple) else "")
        if direction != "out":
            continue
        if is_clarify_prompt(content or ""):
            continue
        return "已记下" in (content or "") and (
            "这餐" in content or "饮食" in content or "[图片]" in content
            or "从照片看" in content
        )
    return False


def recent_portion_note(history: list, current: str = "") -> str:
    if is_meal_portion_note(current):
        return current.strip()
    for m in reversed(history or []):
        direction = getattr(m, "direction", None) or (m[0] if isinstance(m, tuple) else "")
        content = (getattr(m, "content", None) or (m[1] if isinstance(m, tuple) else "") or "").strip()
        if direction == "in" and is_meal_portion_note(content):
            return content
    return ""
