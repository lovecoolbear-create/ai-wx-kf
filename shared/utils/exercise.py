"""运动打卡规则兜底：模型漏抽时从口语补一条轻量 exercise。

只提取类型 + 时长/距离原文，不做卡路里/心率区间估算。
「运动建议 / 怎么锻炼」等求问句不抽，避免把咨询改成打卡。
"""
from __future__ import annotations

import re
from typing import Optional

from shared.schemas.understanding import ExerciseItem

# (关键词或模式, 标准活动名) — 泛称「运动」放最后且需完成态
_ACTIVITY_PATTERNS: list[tuple[str, str]] = [
    (r"骑车|骑行|单车|自行车", "骑车"),
    (r"跑步|慢跑|夜跑|跑了", "跑步"),
    (r"游泳|游了", "游泳"),
    (r"走路|散步|步行|快走|走了", "走路"),
    (r"爬山|登山|徒步", "徒步"),
    (r"瑜伽", "瑜伽"),
    (r"力量|器械|举铁|健身(房)?练", "力量训练"),
    (r"打球|篮球|羽毛球|乒乓球|网球", "球类"),
    (r"跳绳", "跳绳"),
]

# 泛称：仅当像「做完了一次运动」才认，避免「运动建议」误伤
_GENERIC_DONE = re.compile(
    r"(做了|练了|搞了|完成了|刚|今天|昨天|早上|晚上).{0,6}(运动|锻炼|健身)"
    r"|(运动|锻炼|健身).{0,4}(了|完|结束)"
)

# 求建议 / 提问：一律不当打卡
_ADVICE_ASK = re.compile(
    r"(建议|怎么|如何|该不该|有什么|怎样|可否|可以吗|好不好|合适吗|"
    r"计划|方案|指导|问问|想减重|想减肥|想瘦)"
)


def infer_exercise(text: str) -> Optional[list[ExerciseItem]]:
    """从原文规则抽取运动；无运动语义 / 求问句则返回 None。"""
    t = (text or "").strip()
    if not t:
        return None
    if _ADVICE_ASK.search(t):
        return None

    activity = None
    for pat, name in _ACTIVITY_PATTERNS:
        if re.search(pat, t):
            activity = name
            break
    if activity is None and _GENERIC_DONE.search(t):
        activity = "运动"
    if activity is None:
        return None

    duration = None
    m = re.search(
        r"(\d+(?:\.\d+)?)\s*(小时|个小时|分钟|分|小时半)|半小时|一个半小时",
        t,
    )
    if m:
        duration = m.group(0)

    distance = None
    m = re.search(
        r"([一二三四五六七八九十两\d]+(?:\.\d+)?)\s*多?\s*(公里|km|千米|米)",
        t,
        re.I,
    )
    if m:
        distance = m.group(0)

    feeling = None
    for tip in ("很不错", "挺好", "感觉很好", "舒服", "累", "轻松", "开心"):
        if tip in t:
            feeling = tip
            break

    return [ExerciseItem(
        activity=activity,
        duration_text=duration,
        distance_text=distance,
        feeling=feeling,
    )]
