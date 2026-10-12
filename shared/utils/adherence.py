"""方案依从：从自然语言里兜底识别「吃了/没吃」（理解层优先，本模块作代码兜底）

自由叙述的「今天没吃晚饭/早饭」是饮食/生活方式反馈，不是方案打卡。
只有短确认（吃了/没吃）或明确补剂/方案语境，才推断 adherence。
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
_NO = re.compile(
    r"(没(?:有)?吃|忘记吃|漏吃|未吃|还没吃|忘了吃|没按时|今天没吃)")
_YES = re.compile(
    r"(吃了|已(?:经)?吃|按时吃|补剂.*吃|今天吃过|吃完了)")

_SUPPLEMENT_CTX = re.compile(r"(补|鱼油|维|胶囊|片剂|方案|营养素|辅酶|蛋白粉)")

_MEAL_MAP = (
    (re.compile(r"早饭|早餐"), Meal.BREAKFAST, "早餐"),
    (re.compile(r"午饭|午餐"), Meal.LUNCH, "午餐"),
    (re.compile(r"晚饭|晚餐"), Meal.DINNER, "晚餐"),
    (re.compile(r"宵夜|夜宵|加餐"), Meal.SNACK, "加餐"),
)


def is_meal_skip_report(text: str) -> bool:
    """自由叙述在说「某餐没吃」，应记饮食而非方案依从。"""
    if not text or not text.strip():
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
    # 明显是日常饮食而非补剂时，不推断（留给 diet）；整句短确认除外
    if _MEAL_FOOD_CTX.search(t) and not _SUPPLEMENT_CTX.search(t):
        if not _SHORT_ADH.match(t):
            return None
    if _NO.search(t):
        return AdherenceStatus.NO
    if _YES.search(t):
        return AdherenceStatus.YES
    return None
