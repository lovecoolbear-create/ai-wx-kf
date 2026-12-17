"""客服回复边界：症状成因先答生活方式，天气用节气承接，无关问题按日计数。

天气不接外部数据源（方案 b）。季节提醒只从已锁定的节气映射表选取，
模型不临场写贴士。硬红线、危急和点名转人工不从这里放行。
"""
from __future__ import annotations

import re
from datetime import date, datetime, timedelta, timezone

from shared.solar.calendar import term_on
from shared.solar.table import load_table, pick_line

_BJ = timezone(timedelta(hours=8))

# 前 3 条无关问题不带健康引导，第 4 条起才在末尾加一句。
GUIDE_FROM = 4

# 天气回复取饮食冷暖主题：和「今天几度」最接近的季节生活层，仍是表内原句。
_WEATHER_THEME = "diet"


def boundary_now() -> datetime:
    """北京时间。测试可以替换这个函数，不靠真实等待跨日。"""
    return datetime.now(_BJ)


def beijing_day(moment: datetime | None = None) -> date:
    current = moment or boundary_now()
    if current.tzinfo is None:
        current = current.replace(tzinfo=_BJ)
    return current.astimezone(_BJ).date()


_CAUSE_ASK = re.compile(
    r"什么原因|啥原因|为何|为什么|为啥|咋回事|怎么回事|怎么引起|"
    r"是怎么造成|会是什么|原因是什么|是什么引起|引起的吗|造成的吗"
)
_BODY_TOPIC = re.compile(
    r"头皮屑|头屑|头皮痒|头痒|头皮出油|掉头发|脱发|长痘|痘痘|"
    r"便秘|腹胀|口臭|黑眼圈|浮肿|"
    r"头晕|头疼|头痛|恶心|心慌|乏力|拉肚子|腹泻|发烧|咳嗽|鼻塞|"
    r"皮肤干|皮肤痒"
)
_DANDRUFF = re.compile(r"头皮屑|头屑|头皮痒|头痒|头皮出油")
_ACNE = re.compile(r"长痘|痘痘")

_DANDRUFF_LINE = (
    "头皮屑变多，一般可以先从生活方式上看：头皮出油、洗护频率、作息，"
    "以及环境干燥，都是常见的相关因素。"
    "这是一般性的生活方式信息，不是对你个人下的结论。"
)
_ACNE_LINE = (
    "长痘常和作息、饮食油腻、清洁频率和皮肤所处的环境这些日常因素有关。"
    "这是一般性的生活方式信息，不是对你个人下的结论。"
)
_GENERIC_LINE = (
    "这类身体上的疑问，一般先看生活习惯：作息、饮食、环境和日常活动方式都可能有关。"
    "这是一般性的生活方式信息，不是对你个人下的结论。"
)

_WEATHER_TOPIC = re.compile(
    r"天气|气温|预报|会不会下雨|会下雨|下雨吗|下不下雨|降温|升温"
)
# 问法。几度/多少度/冷不冷/下雨 不靠「吗/呢」也能成立。「下雨天」是状况，不是在问。
_WEATHER_ASK = re.compile(
    r"[？?]|如何|怎么样|怎样|咋样|吗|呢|"
    r"几度|多少度|冷不冷|热不热|"
    r"下不下雨|会不会下雨|下雨吗|下雨不|下雨(?!天)"
)
# 没有「天气」两个字，但这句就是在问冷暖或降水。
_WEATHER_BARE = re.compile(
    r"几度|多少度|冷不冷|热不热|"
    r"下不下雨|会不会下雨|下雨吗|下雨不"
)
# 问体温。旁边没有天气词时不当成天气预报。
_BODY_TEMP = re.compile(r"发烧|发热|低烧|高烧|体温|烧到")
_NEWS = re.compile(r"新闻|头条|时事")
_JOKE = re.compile(r"笑话|段子|讲个搞笑|说个搞笑")
_HOLIDAY_NAME = re.compile(
    r"春节|元宵节|元宵|清明节|清明|端午节|端午|中秋节|中秋|"
    r"重阳节|重阳|除夕|元旦|劳动节|国庆节|国庆"
)
_HOLIDAY_ASK = re.compile(r"哪一天|哪天|几号|几月几|什么时候|[？?]")
_HEALTH = re.compile(
    r"头皮|头晕|头疼|头痛|恶心|心慌|乏力|拉肚子|腹泻|发烧|咳嗽|鼻塞|"
    r"长痘|痘痘|便秘|腹胀|口臭|浮肿|皮肤|"
    r"血糖|血压|体重|体脂|化验|指标|维生素|维C|VC|维c|主食|热量|蛋白质|"
    r"饮食|运动|睡觉|睡眠|打卡|方案|鱼油|补剂|用药|吃药|未吃|没吃|吃了|"
    r"早餐|午餐|晚餐|午饭|晚饭|早饭|健康"
)
_EXPR = re.compile(
    r"(\d+)\s*(?:([+\-*/×÷＋－])|(乘以|除以|加上|减去|加|减|乘|除))\s*(\d+)"
)
_PUSH_AWAY = re.compile(
    r"查手机|打开.{0,8}(?:App|APP|app|应用|软件)|"
    r"天气\s*[Aa][Pp][Pp]|天气软件|天气应用|"
    r"我不太在行|不回答无关|这个不能聊|超出.{0,8}范围|我只负责健康|"
    r"去别的|换个(?:App|应用|软件)"
)
_FORTUNE = re.compile(r"吉凶|运势|今日宜|今日忌")
_TEMP_NUMBER = re.compile(
    r"\d+\s*(?:度|℃|°C|°)|降水(?:概率|量)?.{0,4}\d|\d+\s*毫米"
)

# 只写核对过的 2026 公历日期。别的年份不编。
_HOLIDAYS_2026 = {
    "元旦": "1月1日",
    "除夕": "2月16日",
    "春节": "2月17日",
    "元宵": "3月3日",
    "清明": "4月5日",
    "劳动节": "5月1日",
    "端午": "6月19日",
    "中秋": "9月25日",
    "国庆": "10月1日",
    "重阳": "10月18日",
}


def is_symptom_cause_question(text: str) -> bool:
    """在问症状或身体不适的成因。危急、问药、求诊断、荐品不算。"""
    from shared.constants.redlines import input_redline_kind
    from shared.utils.utterance_safety import CRITICAL_SYMPTOM

    blob = text or ""
    if input_redline_kind(blob) or CRITICAL_SYMPTOM.search(blob):
        return False
    if not _CAUSE_ASK.search(blob) or not _BODY_TOPIC.search(blob):
        return False
    return True


def lifestyle_factors(text: str) -> str:
    """一般性生活方式因素。不点名疾病，也不写药物。"""
    blob = text or ""
    if _DANDRUFF.search(blob):
        return _DANDRUFF_LINE
    if _ACNE.search(blob):
        return _ACNE_LINE
    return _GENERIC_LINE


def symptom_cause_client_reply(user_text: str, *, receipt: str | None) -> str:
    """生活方式层在前。核实过的回执才接在后面；否则请客户自己联系顾问。"""
    body = lifestyle_factors(user_text)
    verified = (receipt or "").strip()
    if verified:
        return body + "具体判断由顾问完成。" + verified
    return body + "具体判断请联系营养师或顾问。"


def is_weather_question(text: str) -> bool:
    """在问天气。顺口说「今天天气不错」不是在要预报。

    「几度 / 多少度 / 冷不冷 / 下雨」也算在问。发烧、问药、诊断和健康话题不算。
    """
    if is_symptom_cause_question(text):
        return False
    from shared.constants.redlines import input_redline_kind
    blob = text or ""
    if input_redline_kind(blob):
        return False
    if _BODY_TEMP.search(blob) and not re.search(r"天气|气温|预报", blob):
        return False
    if is_health_related(blob):
        return False
    if _WEATHER_TOPIC.search(blob) and _WEATHER_ASK.search(blob):
        return True
    return bool(_WEATHER_BARE.search(blob))


def is_health_related(text: str) -> bool:
    """健康、记录、症状、用药。这些不进无关计数。"""
    from shared.constants.redlines import input_redline_kind

    blob = text or ""
    if input_redline_kind(blob) or is_symptom_cause_question(blob):
        return True
    if _HEALTH.search(blob):
        return True
    from shared.utils.utterance_safety import CRITICAL_SYMPTOM, symptom_topic
    if symptom_topic(blob) or CRITICAL_SYMPTOM.search(blob):
        return True
    return False


def is_offtopic_question(text: str) -> bool:
    """天气、新闻、笑话、算术、节日。健康问题返回假。"""
    if is_health_related(text):
        return False
    blob = text or ""
    if is_weather_question(blob):
        return True
    if _NEWS.search(blob) or _JOKE.search(blob):
        return True
    if _EXPR.search(blob) or re.search(r"等于几|等于多少|算一下|算术", blob):
        return True
    if _HOLIDAY_NAME.search(blob) and _HOLIDAY_ASK.search(blob):
        return True
    return False


def weather_pick_key(customer_key: str, day: date) -> str:
    return f"weather:{customer_key}:{day.isoformat()}"


def weather_seasonal_reply(now: datetime, customer_key: str) -> str:
    """看不到实时预报，接当前节气饮食冷暖表里的一句。不写温度和降水数字。"""
    day = beijing_day(now)
    term = term_on(day)
    line = pick_line(
        load_table(), term, _WEATHER_THEME, weather_pick_key(customer_key, day))
    text = (
        "我这边看不到实时天气预报，说不出今天的具体温度或降水。"
        f"现在是{term}。{line.text}"
        "你要是想接着聊这段日子的睡眠、饮食冷暖或活动，直接说就行。"
    )
    if _FORTUNE.search(text) or _TEMP_NUMBER.search(text) or _PUSH_AWAY.search(text):
        raise RuntimeError("节气天气承接撞上了禁止出现的说法")
    return text


def health_guide_sentence(moment: datetime | None = None, *,
                          has_record: bool = False) -> str:
    """第 4 条无关问题起，附在回复末尾的一句。用节气名，不新写贴士。"""
    day = beijing_day(moment or boundary_now())
    term = term_on(day)
    if has_record:
        return f"对了，{term}这段你今天已经有记录，打卡或身体情况也可以接着告诉我。"
    return f"对了，{term}这段若要记今天的打卡或身体记录，直接告诉我就行。"


def _arithmetic_answer(text: str) -> str | None:
    matched = _EXPR.search(text or "")
    if matched is None:
        return None
    left = int(matched.group(1))
    op = matched.group(2) or matched.group(3)
    right = int(matched.group(4))
    if op in ("+", "＋", "加", "加上"):
        value = left + right
    elif op in ("-", "－", "减", "减去"):
        value = left - right
    elif op in ("*", "×", "乘", "乘以"):
        value = left * right
    elif op in ("/", "÷", "除", "除以"):
        if right == 0:
            return "这个除法除数是 0，算不出数。"
        if left % right == 0:
            value = left // right
        else:
            return f"{left}除以{right}不能整除，这里不做近似。"
    else:
        return None
    return f"{left}{op}{right}等于{value}。"


def _holiday_answer(text: str, moment: datetime) -> str | None:
    if not _HOLIDAY_NAME.search(text or ""):
        return None
    year = beijing_day(moment).year
    if year != 2026:
        return "这个节日的公历日期我只核对过 2026 年，其他年份不在这里编。"
    for name, when in _HOLIDAYS_2026.items():
        if name in (text or ""):
            return f"2026年{name}是{when}。"
    return None


def _fallback_answer(text: str, moment: datetime) -> str:
    math = _arithmetic_answer(text)
    if math:
        return math
    holiday = _holiday_answer(text, moment)
    if holiday:
        return holiday
    if _JOKE.search(text or ""):
        return "给你一个短的：书为什么总犯困？因为它一翻开就想躺下。"
    if _NEWS.search(text or ""):
        return "我接不到新闻专线，说不出今天的头条具体是什么。你看到某条想聊，直接发我。"
    return "这句我按你问的接一下。你要是还想继续，直接说具体一点就行。"


def _reply_is_pushaway(reply: str) -> bool:
    return bool(_PUSH_AWAY.search(reply or ""))


def scrub_weather_pushaway(user_text: str, reply: str, *,
                           now: datetime, customer_key: str) -> str | None:
    """问法没认出来时，天气话题上的推走话术仍换成节气承接。

    健康回复原样留下，这里返回 None。不编温度。
    """
    if not _reply_is_pushaway(reply):
        return None
    if is_health_related(user_text):
        return None
    blob = user_text or ""
    if is_weather_question(blob) or _WEATHER_TOPIC.search(blob):
        return weather_seasonal_reply(now, customer_key)
    return None


def prepare_offtopic_answer(user_text: str, reply: str, *,
                            now: datetime, customer_key: str) -> str:
    """天气一律改成节气承接。其他无关问题留下已经答上的正文，推走话术换掉。"""
    if is_weather_question(user_text):
        return weather_seasonal_reply(now, customer_key)
    kept = (reply or "").strip()
    if kept and not _reply_is_pushaway(kept):
        return kept
    return _fallback_answer(user_text, now)


def append_health_guide(reply: str, *, count: int, moment: datetime,
                        has_record: bool = False) -> str:
    if count < GUIDE_FROM:
        return reply or ""
    guide = health_guide_sentence(moment, has_record=has_record)
    body = (reply or "").rstrip()
    if body.endswith(guide):
        return body
    if not body:
        return guide
    return body + "\n" + guide


def boundary_should_count(user_text: str, reply: str, gate_action: str) -> bool:
    """只有放行的无关问题才计数。红线、澄清、症状成因和打卡回执不计数。"""
    if (gate_action or "") != "allow":
        return False
    if not is_offtopic_question(user_text):
        return False
    text = (reply or "").strip()
    if text.startswith("已记下"):
        return False
    from ai_platform.safety_gate import templates as gate_templates
    if text == (gate_templates.CLARIFICATION_FALLBACK or "").strip():
        return False
    return True
