"""餐食食材更正：「白的是铁棍山药」要真的把那一样换掉，并能核验。

背景（2026-10-11 线上）：VL 把去皮铁棍山药认成「肠粉或米皮卷」。客户说
「白的是铁棍山药，已经去皮」，旧逻辑只在 diet[0] 追加 note，item 里仍是
肠粉/米皮卷，却回复「已按你说的更正记下」——写入声称与事实不符（硬闸③）。

本模块只做纯函数：
- parse_item_correction：从客户原话解析「哪一样 → 换成什么」
- foods_from_critique / foods_from_record：拿到这餐的食材清单
- apply_item_correction：在清单里定位并替换，返回新清单与被换掉的那一样
定位不到就返回 None，调用方不得声称已更正。
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Optional

# 颜色/形状指代 → 在 VL 描述里找它后面紧跟的食物
_COLOR = r"(乳白|白|绿|黄|红|黑|棕|褐|紫|橙|粉|灰|透明|深绿|浅绿|浅黄|金黄)"
_SHAPE = r"(圆的|长的|条的|卷的|块的|片的|丝的|粒的|方的)"

_CONTAINER = re.compile(
    r"(分隔|盘|碟|碗|盆|杯|毛巾|桌|底|勺|筷|盒|托|边|瓷|纸|袋|锅|罐|瓶)")

_SEP = re.compile(r"[、，,；;/]|以及|还有|和|跟|及")
_FILLER = re.compile(r"^(一份|一碗|一盘|一些|少量|几块|几片|一卷|一把|两|三)")


@dataclass
class ItemCorrection:
    new_item: str
    old_hint: Optional[str] = None      # 「不是X」里的 X / 「X其实是Y」里的 X
    color_hint: Optional[str] = None    # 「白的」
    shape_hint: Optional[str] = None
    extra: Optional[str] = None         # 「已经去皮」
    generic: bool = False               # 「那盘/这个是X」：只在单菜时可定位


_POINTER = re.compile(r"^(?:这|那)?(?:个|盘|碗|份|道|块|样|杯|碟)?$")


def _clean(s: str) -> str:
    s = (s or "").strip(" ，,。.！!~～")
    s = re.sub(r"^(那个|这个|那|这)", "", s)
    return s.strip()


def parse_item_correction(text: str) -> Optional[ItemCorrection]:
    """只认「指认某一样是什么」。泛泛补充（分量、口味）返回 None。"""
    t = (text or "").strip()
    if not t or len(t) > 60:
        return None
    # 主句 + 补充（以首个逗号切）
    m_split = re.match(r"^(.+?)[，,。；;](.+)$", t)
    if m_split:
        head, tail = m_split.group(1), m_split.group(2)
    else:
        head, tail = t, ""
    extra = _clean(tail) or None

    # 不是A，是B / 不是A是B / 不是A而是B
    m = re.search(r"不是(.{1,12}?)[，, ]?(?:而)?是(.{1,16})$", t)
    if m:
        new = _clean(re.split(r"[，,。；;]", m.group(2))[0])
        rest = m.group(2)[len(new):]
        return ItemCorrection(new_item=new, old_hint=_clean(m.group(1)),
                              extra=_clean(rest) or None) if new else None

    # 这个是B / 那盘其实是B（泛指）
    m = re.search(r"^((?:这|那)(?:个|盘|碗|份|道|块|样|杯|碟)?)(?:其实|应该|实际)?是(.{1,16})$", head)
    if m:
        new = _clean(m.group(2))
        return ItemCorrection(new_item=new, generic=True, extra=extra) if new else None

    # A其实是B / A应该是B
    m = re.search(r"^(.{1,12}?)(?:其实是|应该是|实际是)(.{1,16})$", head)
    if m:
        old, new = _clean(m.group(1)), _clean(m.group(2))
        if _POINTER.match(old):
            return ItemCorrection(new_item=new, generic=True, extra=extra) if new else None
        color = re.match(rf"^{_COLOR}(?:色)?的?$", old)
        if color:
            return ItemCorrection(new_item=new, color_hint=color.group(1), extra=extra)
        return ItemCorrection(new_item=new, old_hint=old or None, extra=extra) if new else None

    # 白的是B / 白色的是B / 圆的是B
    m = re.search(rf"^{_COLOR}(?:色)?(?:的|那个)(?:是|就是)(.{{1,16}})$", head)
    if m:
        new = _clean(m.group(2))
        return ItemCorrection(new_item=new, color_hint=m.group(1), extra=extra) if new else None
    m = re.search(rf"^{_SHAPE}(?:是|就是)(.{{1,16}})$", head)
    if m:
        new = _clean(m.group(2))
        return ItemCorrection(new_item=new, shape_hint=m.group(1), extra=extra) if new else None

    # 把A改成B / A改成B
    m = re.search(r"^(?:把)?(.{1,12}?)(?:改成|改为|记成)(.{1,16})$", head)
    if m:
        old, new = _clean(m.group(1)), _clean(m.group(2))
        if old and new:
            return ItemCorrection(new_item=new, old_hint=old, extra=extra)
    return None


def _split_foods(line: str) -> list[str]:
    out: list[str] = []
    for part in _SEP.split(line or ""):
        p = _FILLER.sub("", _clean(part))
        if p and len(p) <= 20 and p not in out:
            out.append(p)
    return out


def foods_from_critique(text: str) -> list[str]:
    """从餐评「这顿我看清楚了：A、B。」/「刚才那顿我记得：A、B。」取菜名。"""
    m = re.search(r"(?:看清楚了|我记得)[:：]\s*([^\n。]+)", text or "")
    if not m:
        return []
    line = m.group(1)
    # 「A、B或C」：「或」是同一样的不同猜测，保留为一项
    return _split_foods(line)


def foods_from_record(diet: list[dict] | None) -> list[str]:
    """已结构化的 foods 优先；否则短 item 当菜名；长 VL 描述返回空让调用方另取。"""
    if not diet:
        return []
    first = diet[0] or {}
    foods = first.get("foods")
    if isinstance(foods, list) and foods:
        return [str(f) for f in foods if str(f).strip()]
    items = []
    for d in diet:
        it = str((d or {}).get("item") or "").strip()
        if it and len(it) <= 20:
            items.append(it)
    return items


def _locate(foods: list[str], corr: ItemCorrection, desc: str) -> Optional[int]:
    if corr.generic:
        return 0 if len(foods) == 1 else None
    if corr.old_hint:
        hits = [i for i, f in enumerate(foods)
                if corr.old_hint in f or f in corr.old_hint]
        if len(hits) == 1:
            return hits[0]
        return None
    hint = corr.color_hint or corr.shape_hint
    if not hint:
        return None
    # 1) 菜名本身带颜色（白粥、白米饭）
    own = [i for i, f in enumerate(foods) if hint in f]
    if len(own) == 1:
        return own[0]
    # 2) 在 VL 描述里：颜色词后 40 字内最先出现的那个菜名
    desc = desc or ""
    best: Optional[tuple[int, int]] = None
    for m in re.finditer(re.escape(hint), desc):
        after = desc[m.end(): m.end() + 6]
        # 「白色分隔盘」「蓝色毛巾」是餐具/背景，不是在描述食物
        if _CONTAINER.match(re.sub(r"^色?的?", "", after)):
            continue
        window = desc[m.end(): m.end() + 40]
        for i, f in enumerate(foods):
            # 菜名可能是「A或B」，任一猜测命中即可
            for alias in re.split(r"或|/", f):
                alias = alias.strip()
                if len(alias) >= 2 and alias in window:
                    pos = window.index(alias)
                    if best is None or pos < best[1]:
                        best = (i, pos)
        if best is not None:
            return best[0]
    return None


def apply_item_correction(
    foods: list[str], corr: ItemCorrection, desc: str = "",
) -> Optional[tuple[list[str], str, str]]:
    """返回 (新清单, 被替换的旧项, 新项展示名)；定位失败 None。"""
    if not foods or corr is None or not corr.new_item:
        return None
    idx = _locate(foods, corr, desc)
    if idx is None:
        return None
    old = foods[idx]
    shown = corr.new_item
    if corr.extra and corr.extra not in shown:
        shown = f"{shown}（{corr.extra}）"
    new_foods = list(foods)
    new_foods[idx] = shown
    # 去重（客户把 B 改成已存在的 A）
    dedup: list[str] = []
    for f in new_foods:
        if f not in dedup:
            dedup.append(f)
    return dedup, old, shown


def correction_verified(diet: list[dict] | None, old: str, shown: str) -> bool:
    """回读核验：新项在、旧项不在（按 foods/item 文本）。"""
    if not diet:
        return False
    first = diet[0] or {}
    foods = [str(f) for f in (first.get("foods") or [])]
    item = str(first.get("item") or "")
    return (shown in foods and old not in foods
            and shown in item and old not in item)
