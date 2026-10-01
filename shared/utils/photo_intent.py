"""图片意图：区分「要记账」与「只发图/问拍得怎么样」。

VL 描述常含「骑车/跑步/餐食」字样，不能单凭描述就落库。
"""
from __future__ import annotations

import re

# 客户在问照片观感，不是在报打卡
_PHOTO_OPINION = re.compile(
    r"(拍的?怎么样|拍得?(怎么样|好不好|好看吗)|好看吗|漂亮吗|美不美|"
    r"咋样|怎么样啊|评价一下|看看这张|这张照片|照得)"
)

# 客户明确要求记运动/饮食
_EXPLICIT_LOG = re.compile(
    r"(记下|记一下|打卡|记录|帮我记|算运动|记成|记上)"
)

# 餐次说明：配图时视为明确记账（不必再问「要不要记」）
_MEAL_CAPTION = re.compile(
    r"(早餐|早饭|午餐|午饭|晚餐|晚饭|宵夜|加餐|"
    r"今天的?(早|午|晚)餐|我的?(早|午|晚)餐|"
    r"这是.*(早|午|晚)餐|早午晚饭)"
)

_EXERCISE_IN_DESC = re.compile(
    r"(骑车|骑行|自行车|跑步|慢跑|游泳|徒步|爬山|瑜伽|打球|跳绳|运动|锻炼)"
)

_DIET_IN_DESC = re.compile(
    r"(吃|餐|饭|面|菜|肉|水果|沙拉|牛奶|面包|食物|食品)"
)

_ACTIVITY_FROM_DESC: list[tuple[str, str]] = [
    (r"骑车|骑行|自行车|公路车", "骑车"),
    (r"跑步|慢跑|夜跑", "跑步"),
    (r"游泳", "游泳"),
    (r"走路|散步|步行", "走路"),
    (r"爬山|登山|徒步", "徒步"),
    (r"瑜伽", "瑜伽"),
    (r"打球|篮球|羽毛球", "球类"),
    (r"跳绳", "跳绳"),
    (r"运动|锻炼|健身", "运动"),
]


def guess_activity_from_texts(texts: list[str]) -> str:
    blob = "\n".join(image_lines(texts) + ([user_text_only(texts)]
                                           if user_text_only(texts) else []))
    for pat, name in _ACTIVITY_FROM_DESC:
        if re.search(pat, blob):
            return name
    return "运动"


def diet_hint_from_texts(texts: list[str]) -> str:
    for line in image_lines(texts):
        desc = line.replace("[图片]", "").strip()
        if desc:
            return desc[:40] + ("…" if len(desc) > 40 else "")
    return "饮食"


def user_text_only(texts: list[str]) -> str:
    """去掉 VL 图片描述行，只留客户原文。"""
    return "\n".join(
        t for t in (texts or [])
        if t and not t.startswith("[图片]")
    ).strip()


def image_lines(texts: list[str]) -> list[str]:
    return [t for t in (texts or []) if t and t.startswith("[图片]")]


def is_photo_opinion_ask(texts: list[str]) -> bool:
    u = user_text_only(texts)
    return bool(u and _PHOTO_OPINION.search(u))


def is_image_only_batch(texts: list[str]) -> bool:
    ts = [t for t in (texts or []) if (t or "").strip()]
    return bool(ts) and all(t.startswith("[图片]") for t in ts)


def wants_explicit_log(texts: list[str]) -> bool:
    u = user_text_only(texts)
    return bool(u and (_EXPLICIT_LOG.search(u) or _MEAL_CAPTION.search(u)))


def is_meal_log_caption(texts: list[str]) -> bool:
    """「我今天的早餐」+ 图 → 明确饮食打卡。"""
    return bool(_MEAL_CAPTION.search(user_text_only(texts) or ""))


def meal_slot_from_texts(texts: list[str]) -> str | None:
    u = user_text_only(texts) or ""
    if re.search(r"早餐|早饭", u):
        return "breakfast"
    if re.search(r"午餐|午饭", u):
        return "lunch"
    if re.search(r"晚餐|晚饭", u):
        return "dinner"
    if re.search(r"宵夜|加餐|零食", u):
        return "snack"
    return None


def meal_label_cn(slot: str | None) -> str:
    return {
        "breakfast": "早餐", "lunch": "午餐",
        "dinner": "晚餐", "snack": "加餐",
    }.get(slot or "", "这餐")


def desc_suggests_exercise(texts: list[str]) -> bool:
    blob = "\n".join(image_lines(texts))
    return bool(_EXERCISE_IN_DESC.search(blob))


def desc_suggests_diet(texts: list[str]) -> bool:
    blob = "\n".join(image_lines(texts))
    return bool(_DIET_IN_DESC.search(blob))
