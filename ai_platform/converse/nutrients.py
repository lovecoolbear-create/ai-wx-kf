"""常见食物的粗估热量和蛋白质。按每一道菜自己的份量算，不把整句的倍数套到所有菜上。"""
from __future__ import annotations

import re

# (关键词, 千卡, 蛋白质克, 份量说明)。长名字先匹配。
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
    (re.compile(r"两大碗|两碗|两大"), 2.0),
    (re.compile(r"一大碗|大碗"), 1.4),
    (re.compile(r"小半碗|半碗"), 0.5),
    (re.compile(r"一小碗|小碗"), 0.7),
    (re.compile(r"一碗|1碗"), 1.0),
    (re.compile(r"两杯|2杯"), 2.0),
    (re.compile(r"一杯|1杯"), 1.0),
    (re.compile(r"两个|两颗|两只|2个"), 2.0),
    (re.compile(r"三个|3个"), 3.0),
    (re.compile(r"一个|一颗|一只|1个"), 1.0),
)
_SPLIT = re.compile(r"[、,，;；\n]|和(?=[一-龥])")
_NOISE = re.compile(r"^\[图片\]\s*")
_TAIL = re.compile(r"(?:这顿饭|这顿|这餐)$")
_QTY_PREFIX = re.compile(
    r"^(?:一大碗|大碗|一小碗|小碗|一碗|两碗|半碗|"
    r"一杯|两杯|一小杯|一个|两个|三个|一颗|两颗|一份)+"
)


def _factor(text: str) -> float:
    for pattern, factor in _AMOUNT:
        if pattern.search(text or ""):
            return factor
    return 1.0


def _core(segment: str) -> str:
    text = (segment or "").strip()
    previous = None
    while previous != text:
        previous = text
        text = _QTY_PREFIX.sub("", text).strip()
    return text


def estimates_for_text(text: str) -> list[dict]:
    """每道菜单独估。菜名要对上整道菜，不把「鱼香肉丝」算成鱼。"""
    blob = text or ""
    if not blob.strip():
        return []
    segments = [part.strip() for part in _SPLIT.split(blob) if part.strip()]
    if not segments:
        segments = [blob.strip()]
    out: list[dict] = []
    for segment in segments:
        core = _TAIL.sub("", _NOISE.sub("", _core(segment))).strip()
        factor = _factor(segment)
        matched = None
        for name, kcal, protein, basis in _TABLE:
            if core == name:
                matched = (name, kcal, protein, basis)
                break
        if matched is None:
            continue
        name, kcal, protein, basis = matched
        out.append({
            "item": name,
            "kcal": round(kcal * factor),
            "protein_g": round(protein * factor, 1),
            "basis": basis,
        })
    return out
