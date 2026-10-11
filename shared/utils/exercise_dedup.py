"""2026-10-11：运动重复打卡 guard。

案发：用户发骑行截图记账（90.72km）后说"燃尽了"，理解层把同一条运动
又提取了一遍 → intent=input → 重复落库 + 回执"已记下今天的骑行记录"又念一遍。

规则：本条消息无新的运动证据（无图、无数字、无"又/再"）且今天已记过
同类运动 → 视为对已记运动的追聊：不重复落库，回执改为闲聊。
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone

# 新的运动证据：数字（距离/时长/配速/热量/圈数）、"又/再"+运动动词
_EXERCISE_NUM_RE = re.compile(r"\d+(\.\d+)?\s*(km|公里|米|分钟|小时|km/h|千卡|大卡|卡路里|圈)")
_EXERCISE_AGAIN_RE = re.compile(r"(又|再).{0,8}(骑|跑|游|练|运动|锻炼|打卡|跳绳)")

# 回执前缀："已记下今天的骑行记录：……。"
_EXERCISE_RECEIPT_RE = re.compile(r"^已记下今天的.{0,12}(记录|打卡)[：:][^。]*。")

_ACTIVITY_NORM = {
    "骑行": "骑车", "骑车": "骑车", "自行车": "骑车", "单车": "骑车",
    "跑步": "跑步", "慢跑": "跑步", "晨跑": "跑步", "夜跑": "跑步",
    "游泳": "游泳",
    "走路": "走路", "散步": "走路", "暴走": "走路", "健走": "走路",
    "徒步": "徒步", "爬山": "徒步", "登山": "徒步",
    "瑜伽": "瑜伽", "普拉提": "瑜伽",
    "力量训练": "力量", "撸铁": "力量", "健身": "力量",
    "跳绳": "跳绳", "球类": "球类",
}


def normalize_activity(s: str) -> str:
    s = (s or "").strip()
    return _ACTIVITY_NORM.get(s, s)


def has_new_exercise_evidence(texts, user_text: str) -> bool:
    """本条消息是否带有新的运动数据证据（图 / 数字 / 又|再）。"""
    try:
        from shared.utils.photo_intent import image_lines
        if image_lines(texts or []):
            return True
    except Exception:
        pass
    t = user_text or ""
    if _EXERCISE_NUM_RE.search(t):
        return True
    if _EXERCISE_AGAIN_RE.search(t):
        return True
    return False


def today_exercise_activities(records, client_id: int) -> list:
    """今天已落库的运动 activity（归一化后）列表。"""
    try:
        from shared.utils.health_context import is_revoked_record
    except Exception:
        is_revoked_record = lambda rec: False  # noqa: E731
    cn = timezone(timedelta(hours=8))
    day_start = datetime.now(cn).replace(hour=0, minute=0, second=0, microsecond=0)
    out = []
    try:
        recs = records.list_since(client_id, day_start.astimezone(timezone.utc))
    except Exception:
        return out
    for rec in recs:
        try:
            if is_revoked_record(rec):
                continue
        except Exception:
            pass
        for e in (getattr(rec, "exercise", None) or []):
            act = e.get("activity") if isinstance(e, dict) else getattr(e, "activity", None)
            if act:
                out.append(normalize_activity(act))
    return out


def is_duplicate_exercise(exercise_items, todays: list) -> bool:
    """提取出的运动是否与今天已记的同类运动重复。"""
    if not exercise_items or not todays:
        return False
    today_set = set(todays)
    for item in exercise_items:
        act = item.get("activity") if isinstance(item, dict) else getattr(item, "activity", None)
        if normalize_activity(act) in today_set:
            return True
    return False


def strip_exercise_receipt(draft: str) -> str:
    """去掉"已记下今天的骑行记录：……"回执前缀，保留后面的闲聊部分。"""
    return _EXERCISE_RECEIPT_RE.sub("", draft or "").strip()
