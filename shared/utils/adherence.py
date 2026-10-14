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
    r"(?:吃了|没吃|忘记吃|还没吃|吃完了|没按时|今天吃了|今天没吃)"
    r"(?:了|啦|啊|呀|哦|噢)?[!！。.~…\s]*$"
)

# 没吃优先（避免「没吃」被「吃」误伤）。故意不用裸「今天没」——
# 否则「我今天没吃晚饭」会被误判成方案未打卡。
# (?<!有)：「有没有吃 / 有没有吃过」里的「没有吃」是在问，不是在报未吃。
_NO = re.compile(
    r"((?<!有)没(?:有)?吃|忘记吃|漏吃|未吃|还没吃|忘了吃|没按时|今天没吃)")
_YES = re.compile(
    r"(吃了|已(?:经)?吃|按时吃|补剂.*吃|今天吃过|吃完了)")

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
    """从原文推断依从；无法判断返回 None（不等于 unknown）。"""
    if not text or not text.strip():
        return None
    t = text.strip()
    # 跳餐叙述 → 饮食路径，绝不推断方案依从
    if is_meal_skip_report(t):
        return None
    # 饮食史（问或陈述吃过某物）不是方案短确认
    if is_meal_history(t):
        return None
    # 明显是日常饮食而非补剂时，不推断（留给 diet）；整句短确认除外
    if _MEAL_FOOD_CTX.search(t) and not _SUPPLEMENT_CTX.search(t):
        if not _SHORT_ADH.match(t):
            return None
    if _NO.search(t):
        return AdherenceStatus.NO
    if _YES.search(t):
        return AdherenceStatus.YES
    return None
