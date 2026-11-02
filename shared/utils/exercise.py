"""运动打卡规则兜底：模型漏抽时从口语补一条轻量 exercise。

只提取类型 + 时长/距离原文，不做卡路里/心率区间估算。
「运动建议 / 怎么锻炼」等求问句不抽，避免把咨询改成打卡。
「有没有记录 / 上个月也没有骑行记录吗 / 最近骑行怎么样 / 上次骑行呢」
是在查历史，同样不抽。没带呢/吗/怎么样的「上次骑行」「最近运动」也是回头看。
「上个月骑行」「上周运动」「上月骑行」「这个月运动」「本月骑行」同样是回头看。
「本周骑行」「这周运动」「这个星期骑行」「本星期运动」「下个月骑行」「下月骑行」也是。
带了公里或时长的陈述仍是打卡。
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

# 在问记录在不在（含否定追问）。带公里/时长的陈述仍是打卡，不走这里。
_HISTORY_ASK = re.compile(
    r"有没有|有无|没有"
    r"|有[^。！？?\n]{0,12}记录"
    r"|记录(?:吗|么)"
)
_EXERCISE_TOPIC = re.compile(
    r"运动|锻炼|健身|骑行|骑车|跑步|游泳|走路|散步|徒步|瑜伽"
)
# 阿拉伯数字或中文数量都算「这次报了量」。问句里带了量仍是打卡。
_NEW_EFFORT = re.compile(
    r"(?:\d+(?:\.\d+)?|[一二三四五六七八九十百两半]+)\s*多?"
    r"\s*(?:公里|km|千米|分钟|个?小时)"
    r"|半个?小时|一个半小时",
    re.IGNORECASE,
)
# 「么」要躲开「什么 / 怎么样」里的那个字，避免把陈述句收成查历史。
_QUESTION_MARK = re.compile(r"吗|？|\?|(?<![什怎])么")
# 回头看已有记录，不是在报一次新的。
# 上周及近义（上星期/上个周/上礼拜）在这里补过。
# 本周/这周及近义（这个星期/这个礼拜/本星期）、下个月/下一月/下月同样在这里。
_LOOKBACK = re.compile(
    r"最近|近来|近期|上次|之前|以前|上个月|这个月|本月|上月|历史|情况|记录"
    r"|上上周|上个星期|上个礼拜|上个周|上星期|上礼拜|上周"
    r"|下个月|下一月|下月"
    r"|这个星期|这个礼拜|本星期|本周|这周"
)
_STATUS_HOW = re.compile(r"怎么样|如何|咋样|怎样")
_SOFT_Q = re.compile(r"呢|了没|了没有|有吗|有没有")
_LOOKUP = re.compile(r"看看|看下|查一下|查查|回顾|有哪些|列一下|汇总")
# 「骑行怎么样 / 运动情况怎么样」。不把「没有运动，感觉怎么样」收进来。
_BARE_STATUS = re.compile(
    r"(?:骑行|骑车|跑步|走路|散步|游泳|锻炼|健身|运动)"
    r"(?:情况|记录)?怎么样"
)
_TOPIC_Q = re.compile(
    r"(?:骑行|骑车|跑步|走路|散步|游泳|锻炼|健身|运动)"
    r"(?:记录|情况)?(?:呢|吗)"
)
# 整句就是「上次/最近/上个月/上周/这个月/本周/下个月 + 运动话题」。
# 没写呢/吗/怎么样也是在问记录。
# 中间夹了「开始 / 骑了 / 做了」，或句尾是完成态，不当成这句空问。
# 日历词取长优先：上个月先于上月，下个月先于下月，这个星期先于本周，
# 避免只吃掉前半截（「下个月」不能收成「下月」再去对话题）。
_BARE_LOOKBACK_TOPIC = re.compile(
    r"^(?:(?:嗯|啊|哦|呃|那|对了|想问一下|想问|问问|问一下|问下|帮我|给我|说说|讲讲|聊聊)"
    r"[，,。\s]*){0,2}"
    r"(?:我|咱们|咱)?"
    r"(?:最近一次|最近|近来|近期|上一次|上回|上次|前一次|之前|以前"
    r"|上上个月|上个月|上一个月|上月"
    r"|下个月|下一月|下月"
    r"|上上周|上个星期|上个礼拜|上个周|上星期|上礼拜|上周"
    r"|这个星期|这个礼拜|本星期|本周|这周"
    r"|这个月|本月)"
    r"\s*(?:的|那次|那回)?\s*"
    r"(?:运动|锻炼|健身|骑行|骑车|跑步|走路|散步|徒步|游泳|瑜伽)"
    r"(?:的)?(?:情况|记录|数据|历史)?"
    r"(?:怎么样|如何|咋样|怎样|呢|吗|啊|呀)?"
    r"[。！？?~～\s…]*$"
)


def is_exercise_history_question(text: str) -> bool:
    """问运动记录在不在或最近怎么样，不是在报一次新的运动。

    「上次骑行」「最近运动」这种没带呢/吗/怎么样的话题短语也算。
    「上个月骑行」「上周运动」「这个月运动」这种没带语气词的日历回头看也算。
    「本周骑行」「这周运动」「下个月骑行」这种本周/下月窗也算。
    写了公里或时长的陈述仍不是。句尾「了」或中间「开始」仍是打卡。
    """
    t = (text or "").strip().strip("「」『』\"'“”").strip()
    if not t or len(t) > 80:
        return False
    if _NEW_EFFORT.search(t):
        return False
    if _BARE_LOOKBACK_TOPIC.match(t):
        return True
    if not _EXERCISE_TOPIC.search(t):
        return False
    if _QUESTION_MARK.search(t) and _HISTORY_ASK.search(t):
        return True
    if _LOOKBACK.search(t) and (
            _STATUS_HOW.search(t) or _SOFT_Q.search(t)
            or _QUESTION_MARK.search(t) or _LOOKUP.search(t)):
        return True
    if _BARE_STATUS.search(t) or _TOPIC_Q.search(t):
        return True
    return False


def infer_exercise(text: str) -> Optional[list[ExerciseItem]]:
    """从原文规则抽取运动；无运动语义 / 求问句 / 查历史则返回 None。"""
    t = (text or "").strip()
    if not t:
        return None
    if is_exercise_history_question(t) or _ADVICE_ASK.search(t):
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
