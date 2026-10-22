"""客户已经说清「吃了什么」时，抽出饮食事实。

模型漏抽、或理解结果是空的，闸门会把这句当成「要记却什么都没记」，
换成「记饮食、运动还是身体指标」。这里只补陈述句里的食物和餐次。
问句、吃什么建议、跳餐、补剂短确认、「再加」都不抽。
有没有可并进的一餐由调用方看 open_meal，本模块不查库。
"""
from __future__ import annotations

import re
from dataclasses import dataclass

from shared.schemas.understanding import DietItem, Meal

_CLAUSE_SPLIT = re.compile(r"[。！？!?；;\n]+")
_QUESTION = re.compile(
    r"[吗么嘛？?]|吃了什么|吃什么|吃点什么|怎么吃|如何吃|好不好|有没有吃"
)
_BAD = re.compile(
    r"(怎么|如何|什么|建议|推荐|因为|所以|但是|然后|如果|觉得|怎么样|"
    r"热量|卡路里|血糖|血压|体重|心率|"
    r"降压药|降糖药|感冒药|吃药|停药|胶囊|鱼油|维生素|蛋白粉|营养素|辅酶|"
    r"益生菌|钙片|叶酸|二甲双胍|胰岛素|就能|才会|会瘦|有效|保证)"
)
_FOOD_SPLIT = re.compile(r"(?:以及|还有|加上|和|跟|、|，|,)")
_AMOUNT = re.compile(
    r"^(?P<amt>[0-9０-９一二两三四五六七八九十半几]+\s*(?:大|小)?\s*"
    r"(?:个|只|颗|粒|根|块|片|瓣|瓶|盒|杯|碗|份|袋|罐|听|包|串|盘|碟|勺|匙|把|条|支))"
)
_COUNTER = re.compile(
    r"^[0-9０-９一二两三四五六七八九十几多半]+(?:大|小)?(?:次|下|遍|回|顿|口|点|天)?$"
)
_HEAD = re.compile(
    r"^(?P<prefix>(?:我们|咱们|我)?"
    r"(?:今天|今日|昨天|前天|刚才|刚刚)?"
    r"(?:早上|中午|晚上|凌晨)?"
    r"(?:早饭|午饭|晚饭|早餐|午餐|晚餐|宵夜|夜宵|加餐)?"
    r"(?:又|也|还|再)?"
    r"(?:已经|按时)?)"
    r"吃了(?P<obj>.+)$"
)
_STOP = {
    "什么", "啥", "东西", "那个", "这个", "一下", "饭", "餐", "的",
    "早饭", "午饭", "晚饭", "早餐", "午餐", "晚餐", "宵夜", "夜宵", "加餐",
}
_SLOT_WORDS = (
    ("早饭", "breakfast"), ("早餐", "breakfast"),
    ("午饭", "lunch"), ("午餐", "lunch"),
    ("晚饭", "dinner"), ("晚餐", "dinner"),
    ("宵夜", "snack"), ("夜宵", "snack"), ("加餐", "snack"),
    ("早上", "breakfast"), ("中午", "lunch"),
    ("晚上", "dinner"), ("凌晨", "snack"),
)
_MEAL_CN = {
    "breakfast": "早餐",
    "lunch": "午餐",
    "dinner": "晚餐",
    "snack": "加餐",
}


@dataclass
class StatedMeal:
    """一句话里说清的食物。meal 只有全部同一餐次时才有值。"""

    items: list[DietItem]
    meal: str | None
    additive: bool
    clauses: int

    def merges_into(self, open_meal) -> bool:
        """同一餐次，或没写餐次但在往当前这餐再添，才并进 open_meal。"""
        if not isinstance(open_meal, dict) or not open_meal:
            return False
        if self.clauses != 1 or not self.items:
            return False
        open_slot = open_meal.get("meal") or None
        if self.meal and open_slot and self.meal != open_slot:
            return False
        if self.meal and open_slot and self.meal == open_slot:
            return True
        if self.additive and (self.meal is None or not open_slot or self.meal == open_slot):
            return True
        return False


def infer_stated_meal(text: str) -> StatedMeal | None:
    """从「今天晚饭又吃了一个苹果和一瓶酸奶」抽出食物。抽不到返回 None。"""
    raw = (text or "").strip()
    if not raw or len(raw) > 80:
        return None
    items: list[DietItem] = []
    slots: list[str] = []
    additive = False
    clauses = 0
    seen: set[str] = set()
    for clause in _clauses(raw):
        parsed = _parse_clause(clause)
        if parsed is None:
            continue
        foods, slot, added = parsed
        if not foods:
            continue
        clauses += 1
        if added:
            additive = True
        if slot:
            slots.append(slot)
        meal = Meal(slot) if slot else None
        for name, amount in foods:
            if name in seen:
                continue
            seen.add(name)
            items.append(DietItem(item=name, amount_text=amount, meal=meal))
    if not items:
        return None
    unique = set(slots)
    meal = unique.pop() if len(unique) == 1 and len(slots) == clauses else None
    return StatedMeal(items=items, meal=meal, additive=additive, clauses=clauses)


def stated_meal_receipt(stated: StatedMeal) -> str:
    """模型没写回执时用的事实句。不评价好不好。"""
    bits: list[str] = []
    for item in stated.items:
        bit = item.item
        if item.amount_text:
            bit = f"{item.amount_text}{item.item}"
        if bit not in bits:
            bits.append(bit)
    body = "、".join(bits)
    slot = _MEAL_CN.get(stated.meal or "", "")
    if slot and stated.clauses == 1:
        return f"已记下{slot}：{body}。"
    return f"已记下：{body}。"


def _clauses(text: str) -> list[str]:
    parts = _CLAUSE_SPLIT.split(text)
    return [p.strip() for p in parts if p and p.strip()]


def _parse_clause(clause: str) -> tuple[list[tuple[str, str | None]], str | None, bool] | None:
    clause = clause.strip().strip("。.!！~～")
    if not clause or len(clause) > 60 or _QUESTION.search(clause):
        return None
    matched = _HEAD.match(clause)
    if not matched:
        return None
    foods = _foods_from_object(matched.group("obj") or "")
    if not foods:
        return None
    prefix = matched.group("prefix") or ""
    return foods, _slot(prefix), bool(re.search(r"[又也还再]", prefix))


def _slot(prefix: str) -> str | None:
    for word, slot in _SLOT_WORDS:
        if word in prefix:
            return slot
    return None


def _foods_from_object(obj: str) -> list[tuple[str, str | None]]:
    obj = (obj or "").strip().strip("，,。.!！~～")
    if not obj:
        return []
    foods: list[tuple[str, str | None]] = []
    for piece in _FOOD_SPLIT.split(obj):
        piece = piece.strip().strip("，,。.!！~～")
        if not piece or _BAD.search(piece):
            continue
        amount = None
        name = piece
        amt = _AMOUNT.match(piece)
        if amt:
            amount = re.sub(r"\s+", "", amt.group("amt"))
            name = piece[amt.end():].strip()
        name = re.sub(r"^[的]+", "", name)
        name = re.sub(r"[啊呀哦噢啦吧呢了]+$", "", name).strip()
        if (not name or name in _STOP or _COUNTER.fullmatch(name)
                or _BAD.search(name) or len(name) > 12):
            continue
        if not re.search(r"[\u4e00-\u9fff]", name):
            continue
        foods.append((name, amount))
    return foods
