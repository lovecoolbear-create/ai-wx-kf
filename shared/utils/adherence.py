"""方案依从：从自然语言里兜底识别「吃了/没吃」（理解层优先，本模块作代码兜底）

饮食史不是方案打卡。问「有没有吃过某物 / 吃过某物吗」，或陈述「吃过某物 / 某物没吃过」，
都不推断依从。宾语看结构（吃过前后的实词），不靠品牌词表。
自由叙述的「今天没吃晚饭/早饭」是饮食事实。只有短确认（吃了/没吃）
或明确补剂/方案语境，才推断 adherence。
"""
from __future__ import annotations

import re
from typing import Optional

from shared.schemas.understanding import AdherenceStatus, DietItem, Meal

# 餐次名词：用于把「没吃某餐」从方案依从里剔除
_MEAL_NOUN = (
    r"(早饭|午饭|晚饭|早餐|午餐|晚餐|早午晚饭|正餐|宵夜|夜宵|加餐|"
    r"这一餐|这顿饭?|那顿饭?)"
)

# 明确跳餐/未吃某餐（饮食事实，不是方案依从）
_SKIP_MEAL = re.compile(
    rf"(?:没(?:有)?吃|忘记吃|漏吃|跳过|没赶上下?).{{0,8}}{_MEAL_NOUN}"
    rf"|{_MEAL_NOUN}.{{0,8}}(?:没(?:有)?吃|忘记吃|忘了吃|跳过|忘了)"
)

# 日常饮食语境（非补剂）→ 不推断依从，除非整句就是短确认
_MEAL_FOOD_CTX = re.compile(
    r"(燕麦|米饭|面条|外卖|水果|蔬菜|粥|包子|"
    r"早饭|午饭|晚饭|早餐|午餐|晚餐|宵夜|夜宵|加餐|正餐|这一餐|这顿|那顿)"
)

# 短方案确认：可带「我/今天」，不要带餐次
_SHORT_ADH = re.compile(
    r"^(?:我)?(?:今天|今日)?(?:已经|按时)?"
    r"(?:吃了|吃过了|吃啦|没吃|忘记吃|还没吃|吃完了|没按时|今天吃了|今天没吃)"
    r"(?:了|啦|啊|呀|哦|噢)?[!！。.~…\s]*$"
)

# 没吃优先（避免「没吃」被「吃」误伤）。故意不用裸「今天没」——
# 否则「我今天没吃晚饭」会被误判成方案未打卡。
# (?<!有)：「有没有吃 / 有没有吃过」里的「没有吃」是在问，不是在报未吃。
_NO = re.compile(
    r"((?<!有)没(?:有)?吃|忘记吃|漏吃|未吃|还没吃|忘了吃|没按时|今天没吃)")
_YES = re.compile(
    r"(吃了|吃过了|吃啦|已(?:经)?吃|按时吃|补剂.*吃|今天吃过|吃完了)")

# 「有没有/有无/有没…吃」是是非问。中间最多三个字（好好 / 在这周），
# 不把「有没有事，鱼油吃了」整句当成饮食史。
_HAVE_OR_NOT_EAT = re.compile(r"(?:有没有|有无|有没).{0,3}吃")
# 「吃过X吗 / 吃过没有 / 这周吃过肯德基吗」。吃过是饮食史，不是「今天吃了」短确认。
_ATE_BEFORE_Q = re.compile(
    r"吃过.{0,16}(?:[吗么嘛呢？?]|没(?:有)?(?:[啊呀哦噢吗么嘛？?！!。.\s]|$))"
)
# 短方案问法仍算依从（「吃了吗 / 今天吃了吗 / 鱼油吃了吗」），不算饮食史。
_CHECKIN_ATE_Q = re.compile(
    r"^(?:我)?(?:今天|今日|昨天)?(?:已经|按时)?"
    r"(?:方案|补剂|鱼油|营养素|胶囊|辅酶|蛋白粉|维生素?)?"
    r"吃了[吗么嘛呢？?][啊呀哦噢了啦！!。．?？~\s]*$"
)
# 「吃过 + 宾语」：没吃过某物 / 没有吃过某物 / 这周吃过某物。
# 吃过收在语气词上（今天吃过、吃过了）仍是短确认，这里不匹配。
_ATE_WITH_OBJECT = re.compile(
    r"吃过(?!了?[啊呀哦噢啦吧呢吗么嘛！!。．?？~，,、\s]*$)"
)
# 宾语在前且「没吃过」收尾：「肯德基没吃过」。剥掉人称/时间后再看有没有实词。
_NOT_EATEN_TAIL = re.compile(
    r"没(?:有)?吃过[啊呀哦噢啦吧呢吗么嘛！!。．?？~，,、\s]*$"
)
# 长的在前：「我」不能先吃掉「我们」里的「我」，剩下「们」当食物。
_GRAMMAR_PREFIX = re.compile(
    r"(?:我们|咱们|我|今天|今日|昨天|前天|这个星期|这星期|这周|本周|上周|"
    r"最近|从来|一直|还|已经|按时|都)*"
)

_SUPPLEMENT_CTX = re.compile(r"(补|鱼油|维|胶囊|片剂|方案|营养素|辅酶|蛋白粉)")
# 整词，用来判断「吃了」后面的宾语是不是方案本身（单字「维」会把「维生素」拆残）
_SUPPLEMENT_WORD = re.compile(
    r"(补充剂|补剂|鱼油|胶囊|片剂|营养素|辅酶|蛋白粉|维生素|益生菌|钙片|叶酸)"
)

_MEAL_MAP = (
    (re.compile(r"早饭|早餐"), Meal.BREAKFAST, "早餐"),
    (re.compile(r"午饭|午餐"), Meal.LUNCH, "午餐"),
    (re.compile(r"晚饭|晚餐"), Meal.DINNER, "晚餐"),
    (re.compile(r"宵夜|夜宵|加餐"), Meal.SNACK, "加餐"),
)


def _object_before_not_eaten(t: str) -> bool:
    """「某物没吃过」：某物不是人称/时间，也不是餐次（餐次仍走跳餐）。"""
    if _SUPPLEMENT_CTX.search(t) or not _NOT_EATEN_TAIL.search(t):
        return False
    head = _NOT_EATEN_TAIL.sub("", t).strip()
    m = _GRAMMAR_PREFIX.match(head)
    if m:
        head = head[m.end():].strip(" ，,、的")
    if not head:
        return False
    if re.fullmatch(_MEAL_NOUN, head):
        return False
    return True


def is_meal_history(text: str) -> bool:
    """饮食史：询问或陈述「吃过/没吃过某物」，不是方案打卡。

    问句（有没有…吃、吃过…吗）和陈述（吃过后面还有实词，或某物在「没吃过」前）
    同一条规则。宾语若是补剂/方案（没吃过鱼油），留给依从。
    """
    if not text or not text.strip():
        return False
    t = text.strip()
    if _HAVE_OR_NOT_EAT.search(t) or _ATE_BEFORE_Q.search(t):
        return True
    # 「吃了某物吗」：有宾语或不是短方案问法
    if re.search(r"吃了", t) and re.search(r"[吗么嘛呢？?]", t):
        if not _CHECKIN_ATE_Q.match(t):
            return True
    if _ATE_WITH_OBJECT.search(t) and not _SUPPLEMENT_CTX.search(t):
        return True
    if _object_before_not_eaten(t):
        return True
    return False


def is_meal_history_question(text: str) -> bool:
    """兼容旧名。饮食史包括问句，也包括「没吃过某物」这类陈述。"""
    return is_meal_history(text)


def is_meal_skip_report(text: str) -> bool:
    """自由叙述在说「某餐没吃」，应记饮食而非方案依从。"""
    if not text or not text.strip():
        return False
    # 饮食史问句/「吃过某物」不是在报这一餐没吃
    if is_meal_history(text):
        return False
    return bool(_SKIP_MEAL.search(text.strip()))


def infer_skipped_meal(text: str) -> Optional[DietItem]:
    """从跳餐叙述抽出一条饮食事实；无法识别餐次时仍记「未进食」。"""
    if not is_meal_skip_report(text):
        return None
    t = text.strip()
    meal = None
    label = "未进食"
    for pat, meal_enum, cn in _MEAL_MAP:
        if pat.search(t):
            meal = meal_enum
            label = f"未吃{cn}"
            break
    return DietItem(item=label, amount_text="未吃", meal=meal)


def infer_adherence(text: str) -> Optional[AdherenceStatus]:
    """从原文推断依从；无法判断返回 None（不等于 unknown）。

    「吃了 + 非方案宾语」（吃了苹果）与饮食史一样不是方案打卡。
    有没有启用方案、24h 打卡窗是否开着，由调用方再收紧。
    """
    if not text or not text.strip():
        return None
    t = text.strip()
    # 跳餐叙述 → 饮食路径，绝不推断方案依从
    if is_meal_skip_report(t):
        return None
    # 饮食史（问或陈述吃过某物）不是方案短确认
    if is_meal_history(t):
        return None
    # 吃了某物：宾语不是补剂/方案名 → 饮食，不是依从
    if ate_food_item(t):
        return None
    return _infer_markers(t)


def _infer_markers(t: str) -> Optional[AdherenceStatus]:
    """宽标记。只在没有饮食史、跳餐、食物宾语时调用。"""
    # 明显是日常饮食而非补剂时，不推断（留给 diet）；整句短确认除外
    if _MEAL_FOOD_CTX.search(t) and not _SUPPLEMENT_CTX.search(t):
        if not _SHORT_ADH.match(t):
            return None
    if _NO.search(t):
        return AdherenceStatus.NO
    if _YES.search(t):
        return AdherenceStatus.YES
    return None


# ---------- 方案打卡窗（顾问催办成功后 24h）----------

PENDING_NAMESPACE = "plan_adherence"
PENDING_TTL_SECONDS = 24 * 3600

ADH_MENU_YES = "adh_yes"
ADH_MENU_NO = "adh_no"
ADH_BTN_YES = "已吃"
ADH_BTN_NO = "未吃"

# 当日已经记过：不是新的成功回执，不带品名。
ADH_RECEIPT_ALREADY = "今天已记下。"
# 条目和方案名都拿不到时的回执主语。菜单空话术也用这个，避免客户不知道在打哪张卡。
_RECEIPT_NAME_FALLBACK = "当前方案"

# 客户能看见窗口开着：菜单尾注，不靠模型发挥
WINDOW_CUE = "现在回「吃了 / 吃过了 / 已吃」或「没吃 / 未吃」才算打卡。"

_CLAUSE_SPLIT = re.compile(r"[，,。！？!?；;\n]+")
# 「吃了」起句，后面还剩实词才是食物宾语。语气词、问号收尾仍是短确认。
_ATE_HEAD = re.compile(
    r"^(?:我们|咱们|我)?(?:今天|今日|昨天|前天)?(?:已经|按时)?吃了(.+)$"
)
_PARTICLE_ONLY = re.compile(
    r"^[了啦啊呀哦噢哈吧呢吗么嘛！!。．?？~，,、\s]*$"
)
# 整句/整子句短确认。不要「吗」——「吃了吗」是在问，不是在报。
# 长的说法放前面。人称、今天由前缀吃掉，避免「今天今天吃了」。
_SHORT_YES_CLAUSE = re.compile(
    r"^(?:我们|咱们|我)?(?:今天|今日)?"
    r"(?:已经|按时)?"
    r"(?:吃完了|吃过了|已吃|吃了|吃过|吃啦)"
    r"(?:啦|啊|呀|哦|噢)?[!！。.~…\s]*$"
)
_SHORT_NO_CLAUSE = re.compile(
    r"^(?:我们|咱们|我)?(?:今天|今日)?"
    r"(?:已经)?"
    r"(?:我今天没吃过|还没有吃|没有吃过|还没吃过|今天没吃|忘记吃了|忘记吃|"
    r"没有吃|忘了吃|还没吃|没吃过|没按时吃|没按时|未吃|没吃)"
    r"(?:了|啦|啊|呀|哦|噢)?[!！。.~…\s]*$"
)
_METRIC_TOPIC = re.compile(r"(血糖|血压|体重|心率|体温|公斤|千克|mmol|mmHg)")
_DOSE_NOISE = re.compile(
    r"(?:[0-9一二两三几]+\s*)?(?:粒|片|颗|包|袋|次|勺|毫克|mg|g|克)"
)


def adherence_menu_head(reminder_script: str, plan_title: str = "") -> str:
    """菜单 head_content：有催办话术用话术；空则带上方案名，避免客户不知道在打哪张卡。"""
    script = (reminder_script or "").strip()
    if script:
        return script
    title = (plan_title or "").strip() or "当前方案"
    return f"今天「{title}」按计划吃了吗？"


def adherence_menu_tail() -> str:
    return WINDOW_CUE


def adherence_menu_clicks() -> list[tuple[str, str]]:
    """只有已吃 / 未吃。不放「完成」「稍后再说」。"""
    return [(ADH_MENU_YES, ADH_BTN_YES), (ADH_MENU_NO, ADH_BTN_NO)]


def _source_title(source) -> str:
    if source is None:
        return ""
    if isinstance(source, dict):
        return str(source.get("plan_title") or source.get("title") or "").strip()
    return str(getattr(source, "title", "") or "").strip()


def _names_from_items(raw) -> list[str]:
    names: list[str] = []
    for it in raw or []:
        if isinstance(it, str):
            name = it.strip()
        elif isinstance(it, dict):
            name = str(it.get("name") or it.get("product_name") or "").strip()
        else:
            name = str(getattr(it, "name", "") or "").strip()
        if name and name not in names:
            names.append(name)
    return names


def _source_names(source) -> list[str]:
    """挂起载荷或方案上的产品/条目名。显式单名优先于列表。"""
    if source is None:
        return []
    if isinstance(source, dict):
        for key in ("item_name", "product_name"):
            one = str(source.get(key) or "").strip()
            if one:
                return [one]
        raw = source.get("item_names")
        if raw is None:
            raw = source.get("items")
        return _names_from_items(raw)
    return _names_from_items(getattr(source, "items", None))


def adherence_subject_name(pending=None, plan=None) -> str:
    """回执主语：恰好一个产品/条目名优先，否则方案标题。

    先看打卡窗载荷（菜单问的就是这份），没有条目名再看当前方案。
    多个条目不挑其中一个，用方案标题。
    """
    for source in (pending, plan):
        names = _source_names(source)
        if len(names) == 1:
            return names[0]
        if len(names) > 1:
            return _source_title(pending) or _source_title(plan)
    return _source_title(pending) or _source_title(plan)


def adherence_receipt(taken: bool, name: str = "") -> str:
    """写入成功之后才发的短回执。只报记下了哪一项，不夸奖，不追问。"""
    label = (name or "").strip() or _RECEIPT_NAME_FALLBACK
    state = "已吃" if taken else "未吃"
    return f"已记下：今天{label}{state}"


def adherence_window_payload(plan, *, client_id: int | None = None) -> dict:
    """打开打卡窗时记下问的是哪一项，回执不依赖之后方案是否被改过。"""
    payload = {
        "kind": PENDING_NAMESPACE,
        "plan_title": _source_title(plan),
        "item_names": _source_names(plan),
    }
    if client_id is not None:
        payload["client_id"] = client_id
    return payload


def _context_names(plan_names=(), plan_title: str = "") -> list[str]:
    out: list[str] = []
    for raw in list(plan_names or []) + [plan_title or ""]:
        name = (raw or "").strip()
        if len(name) >= 2 and name not in out:
            out.append(name)
    return out


def _split_clauses(text: str) -> list[str]:
    parts = _CLAUSE_SPLIT.split((text or "").strip())
    return [p.strip() for p in parts if p and p.strip()]


def _ate_object(clause: str) -> Optional[str]:
    m = _ATE_HEAD.match((clause or "").strip())
    if not m:
        return None
    obj = m.group(1).strip()
    if not obj or _PARTICLE_ONLY.match(obj):
        return None
    return obj


def _is_plan_object(obj: str, names: list[str]) -> bool:
    """宾语去掉方案名、补剂词和剂量后没有剩字，才是在说方案本身。"""
    if not obj:
        return False
    mentioned = bool(_SUPPLEMENT_WORD.search(obj) or _SUPPLEMENT_CTX.search(obj))
    mentioned = mentioned or any(n and n in obj for n in names)
    if not mentioned:
        return False
    rest = _SUPPLEMENT_WORD.sub("", obj)
    rest = _SUPPLEMENT_CTX.sub("", rest)
    for name in sorted(names, key=len, reverse=True):
        rest = rest.replace(name, "")
    rest = _DOSE_NOISE.sub("", rest)
    rest = re.sub(r"[的了啦啊呀哦噢哈吧呢吗么嘛\s]", "", rest)
    return rest == ""


def ate_food_item(text: str, plan_names=(), plan_title: str = "") -> Optional[str]:
    """「吃了 + 实词宾语」且宾语不是补剂/方案名。按子句看，不靠品牌词表。

    「吃了，血糖 6.1」的「吃了」单独成句，没有宾语。饮食史、跳餐不在这里抽食物。
    """
    if not text or not str(text).strip():
        return None
    if is_meal_history(text) or is_meal_skip_report(text):
        return None
    names = _context_names(plan_names, plan_title)
    for clause in _split_clauses(text):
        obj = _ate_object(clause)
        if obj and not _is_plan_object(obj, names):
            return obj.strip()
    return None


def food_diet_item(text: str, plan_names=(), plan_title: str = "") -> Optional[DietItem]:
    item = ate_food_item(text, plan_names, plan_title)
    if not item:
        return None
    return DietItem(item=item)


def has_supplement_or_plan_context(
        text: str, plan_names=(), plan_title: str = "") -> bool:
    t = text or ""
    if _SUPPLEMENT_CTX.search(t) or _SUPPLEMENT_WORD.search(t):
        return True
    return any(n in t for n in _context_names(plan_names, plan_title))


def statement_checkin(text: str) -> Optional[AdherenceStatus]:
    """整句或标点切开的子句是短确认。子串「吃了」不算。没吃优先。"""
    if not text or not str(text).strip():
        return None
    if is_meal_history(text) or is_meal_skip_report(text):
        return None
    saw_yes = False
    saw_no = False
    for clause in _split_clauses(text):
        if _ate_object(clause):
            continue
        if _SHORT_NO_CLAUSE.match(clause):
            saw_no = True
        elif _SHORT_YES_CLAUSE.match(clause):
            saw_yes = True
    if saw_no and not saw_yes:
        return AdherenceStatus.NO
    if saw_yes and not saw_no:
        return AdherenceStatus.YES
    return None


def pending_checkin(text: str, plan_names=(), plan_title: str = "") -> Optional[AdherenceStatus]:
    """打卡窗内只认：短确认、或补剂/方案名语境。不用宽子串。"""
    if not text or not str(text).strip():
        return None
    if is_meal_history(text) or is_meal_skip_report(text):
        return None
    short = statement_checkin(text)
    if short is not None:
        return short
    if not has_supplement_or_plan_context(text, plan_names, plan_title):
        return None
    if ate_food_item(text, plan_names, plan_title):
        return None
    return _infer_markers(text.strip())


def adherence_for_plan_context(
        text: str, plan_names=(), plan_title: str = "") -> Optional[AdherenceStatus]:
    """窗外仍允许的窄规则：句子里点了补剂或方案名，且不是在吃别的食物。"""
    if not text or not str(text).strip():
        return None
    if is_meal_history(text) or is_meal_skip_report(text):
        return None
    if not has_supplement_or_plan_context(text, plan_names, plan_title):
        return None
    if ate_food_item(text, plan_names, plan_title):
        return None
    return _infer_markers(text.strip())


def is_adherence_topic_change(
        text: str, *, has_log: bool = False,
        plan_names=(), plan_title: str = "") -> bool:
    """没有打卡信号时，这轮已经明显在说饮食、指标或另一件事。"""
    if statement_checkin(text) is not None:
        return False
    if pending_checkin(text, plan_names, plan_title) is not None:
        return False
    if is_meal_history(text) or is_meal_skip_report(text):
        return True
    if ate_food_item(text, plan_names, plan_title):
        return True
    if _METRIC_TOPIC.search(text or ""):
        return True
    return bool(has_log)

