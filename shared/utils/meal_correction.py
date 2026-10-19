"""餐食食材更正：「白的是铁棍山药」要真的把那一样换掉，并能核验。

背景（2026-10-11 线上）：VL 把去皮铁棍山药认成「肠粉或米皮卷」。客户说
「白的是铁棍山药，已经去皮」，旧逻辑只在 diet[0] 追加 note，item 里仍是
肠粉/米皮卷，却回复「已按你说的更正记下」——写入声称与事实不符（硬闸③）。

本模块只做纯函数：
- parse_item_correction：从客户原话解析「哪一样 → 换成什么」
- foods_from_critique / foods_from_record：拿到这餐的食材清单
- apply_item_correction：在清单里定位并替换，返回新清单与被换掉的那一样
定位不到就返回 None，调用方不得声称已更正。
同一餐拆成多行要一起改；当前餐评没有菜名就不借上一餐；
谁吃的不是新菜名；多写或少写客户没说的字都不落库。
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


# 「我妈吃的 / 我爸的 / 给孩子的」是在说谁吃的，不是新菜名
_KINSHIP = (
    "妈妈", "爸爸", "老爸", "老妈", "老公", "老婆", "丈夫", "妻子",
    "孩子", "儿子", "女儿", "宝宝", "小孩", "小朋友",
    "奶奶", "爷爷", "姥姥", "姥爷", "外公", "外婆",
    "哥哥", "姐姐", "弟弟", "妹妹", "公公", "婆婆", "岳父", "岳母", "媳妇",
    "家人", "别人",
)
_MEAL_CRITIQUE_MARK = re.compile(
    r"看清楚了|我记得|已记下这餐|热量估算|刚才那顿是|这顿有"
)


def is_eater_not_dish(name: str) -> bool:
    """候选名是用餐的人，不是菜。命中则不得替换菜名、不得回「已改」。"""
    n = (name or "").strip()
    if not n:
        return False
    if n.endswith("吃的") or n.endswith("的"):
        return True
    if re.match(r"^给.+的$", n):
        return True
    if re.search(r"[我你她咱]", n):
        return True
    return n in _KINSHIP


def _strip_negation_tail(name: str) -> str:
    """「山药不是土豆」只留下客户要记的那一段。"""
    return re.sub(r"(?:不是|并非).*$", "", name or "").strip(" ，,")


def _usable_extra(extra: Optional[str]) -> Optional[str]:
    extra = _clean(extra) if extra else ""
    if not extra or re.match(r"^(?:不是|并非)", extra):
        return None
    return extra


def _pack(new: str, **kwargs) -> Optional[ItemCorrection]:
    new = _strip_negation_tail(_clean(new))
    if not new:
        return None
    if "extra" in kwargs:
        kwargs["extra"] = _usable_extra(kwargs.get("extra"))
    return ItemCorrection(new_item=new, **kwargs)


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
        return _pack(new, old_hint=_clean(m.group(1)) or None,
                     extra=_clean(rest) or None)

    # 这个是B / 那盘其实是B（泛指）
    m = re.search(r"^((?:这|那)(?:个|盘|碗|份|道|块|样|杯|碟)?)(?:其实|应该|实际)?是(.{1,16})$", head)
    if m:
        return _pack(m.group(2), generic=True, extra=extra)

    # A其实是B / A应该是B
    m = re.search(r"^(.{1,12}?)(?:其实是|应该是|实际是)(.{1,16})$", head)
    if m:
        old, new = _clean(m.group(1)), m.group(2)
        if _POINTER.match(old):
            return _pack(new, generic=True, extra=extra)
        color = re.match(rf"^{_COLOR}(?:色)?的?$", old)
        if color:
            return _pack(new, color_hint=color.group(1), extra=extra)
        return _pack(new, old_hint=old or None, extra=extra)

    # 白的是B / 白色的是B / 圆的是B
    m = re.search(rf"^{_COLOR}(?:色)?(?:的|那个)(?:是|就是)(.{{1,16}})$", head)
    if m:
        return _pack(m.group(2), color_hint=m.group(1), extra=extra)
    m = re.search(rf"^{_SHAPE}(?:是|就是)(.{{1,16}})$", head)
    if m:
        return _pack(m.group(2), shape_hint=m.group(1), extra=extra)

    # 把A改成B / A改成B
    m = re.search(r"^(?:把)?(.{1,12}?)(?:改成|改为|记成)(.{1,16})$", head)
    if m:
        old, new = _clean(m.group(1)), m.group(2)
        if old and new:
            return _pack(new, old_hint=old, extra=extra)
    return None


def _split_foods(line: str) -> list[str]:
    out: list[str] = []
    for part in _SEP.split(line or ""):
        p = _FILLER.sub("", _clean(part))
        if p and len(p) <= 20 and p not in out:
            out.append(p)
    return out


def foods_from_critique(text: str) -> list[str]:
    """从餐评里取菜名。

    新正文是「已记下这餐，有A和B。」/「刚才那顿是A、B。」/「这顿有A、B。」。
    旧正文「看清楚了：A、B」仍认，历史消息不用重写。
    """
    t = text or ""
    patterns = (
        r"(?:看清楚了|我记得)[:：]\s*([^\n。]+)",
        r"已记下这餐，有([^。\n]+)",
        r"刚才那顿是([^。\n]+)",
        r"这顿有([^。\n]+)",
    )
    for pat in patterns:
        m = re.search(pat, t)
        if not m:
            continue
        line = m.group(1)
        # 「A、B或C」：「或」是同一样的不同猜测，保留为一项
        foods = _split_foods(line)
        if foods:
            return foods
    return []


def _push_dish(out: list[str], text: str) -> None:
    text = (text or "").strip()
    if not text:
        return
    parts = _split_foods(text) if _SEP.search(text) else [text]
    for p in parts:
        if p and len(p) <= 20 and p not in out:
            out.append(p)


def foods_from_record(diet: list[dict] | None) -> list[str]:
    """一餐里每一行的菜名。有 foods 用 foods；没写 foods 的短 item 也算上。

    同一餐拆成多行时不能只看第一行，否则改一行会把兄弟行的菜丢掉。
    长识图描述不当菜名，返回空让调用方另取。
    """
    if not diet:
        return []
    out: list[str] = []
    rows = [d for d in diet if isinstance(d, dict)]
    explicit = False
    for d in rows:
        foods = d.get("foods")
        if isinstance(foods, list) and foods:
            explicit = True
            for f in foods:
                _push_dish(out, str(f))
    for d in rows:
        foods = d.get("foods")
        if explicit and isinstance(foods, list) and foods:
            continue
        it = str(d.get("item") or "").strip()
        if it and len(it) <= 20:
            _push_dish(out, it)
    return out


def display_food_names(diet: list[dict] | None) -> list[str]:
    """给模型和回执看的菜名。有清单用清单；只有长描述时留一个短标签，不把整段识图塞进去。"""
    names = foods_from_record(diet)
    if names:
        return names
    out: list[str] = []
    for d in diet or []:
        if not isinstance(d, dict):
            continue
        item = str(d.get("item") or "").strip()
        if not item:
            continue
        if len(item) > 80:
            item = item[:79].rstrip() + "…"
        if item not in out:
            out.append(item)
    return out


def food_names_from_extracted(items) -> list[str]:
    """模型抽出的新增食物。有 foods 用 foods；否则用 item，数量写在菜名前面。"""
    names: list[str] = []
    for raw in items or []:
        if isinstance(raw, dict):
            foods = raw.get("foods")
            item = raw.get("item")
            amount = raw.get("amount_text")
        else:
            foods = getattr(raw, "foods", None)
            item = getattr(raw, "item", None)
            amount = getattr(raw, "amount_text", None)
        chunk: list[str] = []
        if isinstance(foods, list) and any(str(f).strip() for f in foods):
            for f in foods:
                text = str(f).strip()
                if text:
                    chunk.append(text)
        else:
            text = str(item or "").strip()
            if text:
                qty = str(amount or "").strip()
                if qty and qty not in text:
                    text = f"{qty}{text}"
                chunk.append(text)
        for text in chunk:
            if text not in names:
                names.append(text)
    return names


def foods_from_records(records) -> list[str]:
    """同一餐的多条打卡拼成一份菜名，顺序按记录先后。"""
    out: list[str] = []
    for rec in records or []:
        for name in foods_from_record(getattr(rec, "diet", None)):
            if name not in out:
                out.append(name)
    return out


def foods_from_latest_meal_critique(history) -> list[str]:
    """只读最近一条餐评。它没有菜名清单就返回空，禁止再往前借上一餐。"""
    for m in reversed(history or []):
        if getattr(m, "direction", "") != "out":
            continue
        content = getattr(m, "content", "") or ""
        if not _MEAL_CRITIQUE_MARK.search(content):
            continue
        # 「这顿有点咸」不是菜名清单；新正文里的「这顿有」会同时写着大卡。
        if ("这顿有" in content and "大卡" not in content
                and "看清楚了" not in content and "已记下这餐，有" not in content):
            continue
        return foods_from_critique(content)
    return []


def _locate(foods: list[str], corr: ItemCorrection, desc: str) -> Optional[int]:
    if corr.generic:
        return 0 if len(foods) == 1 else None
    if corr.old_hint:
        # 只认「整道菜」或「菜名嵌在这一项里」。两项都含同一个旧名（红烧肉米饭、红烧肉粥）
        # 就不定哪一项，避免改掉一道、丢掉另一道。
        hint = corr.old_hint
        hits = [i for i, f in enumerate(foods) if hint == f or hint in f]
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
    # 旧名只是这一项的一部分（红烧肉米饭）时，只换这一段，不要整项换成新菜把米饭丢掉
    if corr.old_hint and corr.old_hint != old and corr.old_hint in old:
        shown = old.replace(corr.old_hint, corr.new_item, 1)
    else:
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


def _tokens(text: str) -> list[str]:
    text = (text or "").strip()
    if not text:
        return []
    if _SEP.search(text):
        return _split_foods(text)
    cleaned = _clean(text)
    return [cleaned] if cleaned else []


def _pieces(row: dict) -> list[str]:
    """核验用的菜名片段。不读 note / original_item，那两处本来就要留旧名。"""
    foods = [str(f).strip() for f in (row.get("foods") or []) if str(f).strip()]
    item = str(row.get("item") or "").strip()
    pieces = list(foods)
    if item:
        pieces.append(item)
    for text in list(foods) + ([item] if item else []):
        pieces.extend(_tokens(text))
    return pieces


def _still_has_dish(token: str, name: str, shown: str) -> bool:
    """旧菜名是否还以一道菜的身份留着。

    「糙米饭」里的「米饭」是新名的一部分，不算没改掉。
    整段仍是「红烧肉」，或另一项里还嵌着「红烧肉」，算还在。
    """
    if not token or not name:
        return False
    if shown and token == shown:
        return False
    if name in (shown or ""):
        return token == name
    return token == name or name in token


def correction_verified(
    diet: list[dict] | None, old: str, shown: str, *, hint: str | None = None,
) -> bool:
    """回读：新名在 foods 和 item 里；每一行都不再单独留着旧菜。

    diet 可以是一条记录的多行，也可以是同一餐多条记录拼起来的行。
    任一兄弟行还留着旧菜就返回 False，调用方不得说「已改」。
    """
    if not shown:
        return False
    rows = [d for d in (diet or []) if isinstance(d, dict)]
    if not rows:
        return False
    names = [old] if old else []
    if hint and hint != old and hint not in shown:
        names.append(hint)
    foods_hit = False
    item_hit = False
    for row in rows:
        foods = [str(f).strip() for f in (row.get("foods") or []) if str(f).strip()]
        item = str(row.get("item") or "")
        if any(shown == f or shown in f for f in foods):
            foods_hit = True
        if shown and shown in item:
            item_hit = True
        for token in _pieces(row):
            for name in names:
                if _still_has_dish(token, name, shown):
                    return False
    return foods_hit and item_hit


def drop_old_dish_calorie_lines(
    text: str, old: str, shown: str, *, hint: str | None = None,
) -> str:
    """重算点评时丢掉仍在报旧菜热量的行。新名里带旧字（糙米饭）的行留下。"""
    if not text:
        return text or ""
    names: list[str] = []
    for raw in (old, hint):
        if not raw:
            continue
        for part in [raw, *re.split(r"或|/", raw)]:
            part = part.strip()
            if len(part) >= 2 and part not in names:
                names.append(part)
    if not names:
        return text
    kept: list[str] = []
    for line in text.splitlines():
        if "大卡" in line:
            masked = line.replace(shown, "") if shown else line
            if any(n in masked for n in names):
                continue
        kept.append(line)
    return "\n".join(kept).strip()
