"""常见食物的粗估热量和蛋白质。给模型当上下文，避免它自己编克数。"""
from __future__ import annotations

import re

# (关键词, 千卡, 蛋白质克, 份量说明)。先匹配更长的词。
_TABLE = (
    ("牛肉面", 480, 22.0, "一碗"),
    ("鸡蛋", 78, 6.5, "1个"),
    ("牛奶", 120, 6.5, "约200毫升"),
    ("豆浆", 70, 6.0, "一杯"),
    ("酸奶", 100, 5.0, "一小杯"),
    ("白粥", 140, 2.0, "一碗"),
    ("杂粮粥", 160, 3.5, "一碗"),
    ("粥", 140, 2.0, "一碗"),
    ("牛肉", 180, 22.0, "一掌"),
    ("鸡胸", 130, 24.0, "一掌"),
    ("猪肉", 200, 16.0, "一掌"),
    ("猪耳", 200, 12.0, "一小碟"),
    ("鱼", 120, 20.0, "一掌"),
    ("虾", 80, 16.0, "一小碟"),
    ("豆腐", 80, 8.0, "一块"),
    ("米饭", 180, 3.5, "一小碗"),
    ("白饭", 180, 3.5, "一小碗"),
    ("面条", 280, 8.0, "一碗"),
    ("馒头", 220, 7.0, "一个"),
    ("红薯", 90, 1.5, "一个小的"),
    ("青菜", 30, 2.0, "一碟"),
    ("蔬菜", 35, 2.0, "一碟"),
    ("时蔬", 35, 2.0, "一碟"),
)

_AMOUNT = (
    (re.compile(r"两大碗|两碗"), 2.0),
    (re.compile(r"一大碗|大碗"), 1.4),
    (re.compile(r"小半碗|半碗"), 0.5),
    (re.compile(r"一小碗|小碗"), 0.7),
    (re.compile(r"一碗|1碗"), 1.0),
    (re.compile(r"两杯|2杯"), 2.0),
    (re.compile(r"一杯|1杯"), 1.0),
    (re.compile(r"两个|两颗|2个"), 2.0),
    (re.compile(r"一个|一颗|1个"), 1.0),
)


def _factor(text: str) -> float:
    for pat, factor in _AMOUNT:
        if pat.search(text or ""):
            return factor
    return 1.0


def estimates_for_text(text: str) -> list[dict]:
    """按菜名给估算。同一句里同一关键词只出一次。"""
    blob = text or ""
    if not blob.strip():
        return []
    factor = _factor(blob)
    used: set[str] = set()
    out: list[dict] = []
    for name, kcal, protein, basis in _TABLE:
        if name in used or name not in blob:
            continue
        # 「牛肉面」已经覆盖「牛肉」
        if any(name != longer and name in longer and longer in blob
               for longer, *_ in _TABLE):
            continue
        used.add(name)
        out.append({
            "item": name,
            "kcal": round(kcal * factor),
            "protein_g": round(protein * factor, 1),
            "basis": basis,
        })
    return out
