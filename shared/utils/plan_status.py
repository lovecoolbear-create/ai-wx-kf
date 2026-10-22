"""客户方案状态：问计划 / 无方案引导（纯代码，不经 LLM）"""
from __future__ import annotations

import re
from typing import Optional

from shared.constants import service_messages as sm

# 问「目前有没有计划 / 我的方案是什么」
_PLAN_ASK = re.compile(
    r"(我的|目前|现在|当前|今天).{0,6}(方案|计划|营养素方案|补充方案)"
    r"|(有没有|有无|什么|哪[个些]).{0,8}(方案|计划)"
    r"|(方案|计划)(是什么|内容|怎么样|如何|有哪些)"
    r"|我(在吃|吃的)(什么|哪些).{0,4}(补剂|营养素|方案)"
    r"|专属(健康)?计划"
)


# 要改方案本身。单餐「这顿怎么样」不是改方案。
_PLAN_CHANGE = re.compile(
    r"(?:调整|修改|更改|更换|换一下|换个|重做|重新定制|重新定|定制)"
    r".{0,8}(?:饮食方案|营养方案|补充方案|方案|计划)"
    r"|(?:饮食方案|营养方案|补充方案|方案|计划)"
    r".{0,8}(?:调整|修改|更改|换一下|换个|重做)"
)


def is_plan_change_request(text: str) -> bool:
    """客户要改方案或计划。交给顾问，不收成单餐点评。"""
    return bool(_PLAN_CHANGE.search(text or ""))


def is_plan_status_query(text: str) -> bool:
    t = (text or "").strip()
    if not t or len(t) > 80:
        return False
    # 「方案吃了没 / 方案吃得怎样」走依从，不走本短路
    if re.search(r"(吃了没|吃了吗|吃得怎样|吃得怎么样|按时吃|打卡)", t):
        return False
    return bool(_PLAN_ASK.search(t))


def _item_line(it: dict) -> str:
    name = (it.get("name") or "").strip()
    if not name:
        return ""
    bits = [name]
    if it.get("dose"):
        bits.append(str(it["dose"]))
    if it.get("timing"):
        bits.append(str(it["timing"]))
    return " · ".join(bits)


def render_plan_status(plan, today_adh: Optional[str] = None) -> str:
    """有启用方案 → 说明内容；无 → 引导联系营养师建计划。"""
    if plan is None or getattr(plan, "status", "active") != "active":
        return sm.NO_PLAN_GUIDE

    raw_items = [
        it if isinstance(it, dict) else {}
        for it in (getattr(plan, "items", None) or [])
    ]
    from shared.utils.health_book import customer_plan_label
    title = customer_plan_label(
        getattr(plan, "title", None) or "", raw_items) or "营养素补充方案"
    so = getattr(plan, "starts_on", None)
    eo = getattr(plan, "ends_on", None)
    window = f"{so or '未设开始日'} ～ {eo or '不限期'}"
    items = []
    for it in raw_items:
        line = _item_line(it)
        if line:
            items.append(line)
    items_txt = "、".join(items) if items else "（产品明细请咨询营养师）"
    adh_txt = ""
    if today_adh == "yes":
        adh_txt = "\n今天方案打卡：已确认按时吃。"
    elif today_adh == "no":
        adh_txt = "\n今天方案打卡：已记下还没吃。"
    else:
        adh_txt = "\n今天方案打卡：尚未确认。"
    return sm.PLAN_STATUS_ACTIVE.format(
        title=title, window=window, items=items_txt, today=adh_txt)
