"""客户要求的方案打卡定时提醒。

只认两类：带钟点的方案打卡/服药提醒，或明确让助手「发消息提醒我」。
开会、喝水、没说钟点的「提醒我吃药」都不落这条。
识别结果交给管道落库；到点由调度器按 Asia/Shanghai 发出。
"""
from __future__ import annotations

import re
from dataclasses import dataclass

_DAY_PART = r"上午|下午|早上|早晨|晚上|中午|凌晨|傍晚"
_HANZI = r"[零〇一二两三四五六七八九十]{1,3}"
_CLOCK = re.compile(
    rf"(?:(?P<daily>每[天日]|天天|固定)\s*)?"
    rf"(?:(?P<part>{_DAY_PART})\s*)?"
    rf"(?P<num>\d{{1,2}}|{_HANZI})"
    rf"\s*(?:点半|点\s*(?P<minute>\d{{1,2}})\s*分|点|[:：]\s*(?P<minute2>\d{{2}}))"
)
_IMPERATIVE = re.compile(
    r"提醒我吧|帮我|记得提醒|希望|想让|设成|改成|调到|请你|麻烦你|发消息提醒"
)
_PURE_QUESTION = re.compile(
    r"什么时候|几点(?:钟)?(?:会|能|可以)?提醒|一般.{0,10}提醒|"
    r"会不会|有没有提醒|为什么.{0,8}提醒|怎么提醒|如何提醒|"
    r"还没(?:有)?提醒|没有提醒|未提醒|"
    r"会提醒我吗|能提醒我吗|可以提醒我吗"
)
# 助手到点给客户发消息，不是客户自己的日历事项。
_BOT_MESSAGE = re.compile(
    r"你发消息提醒|发消息提醒|发条消息提醒|发个消息提醒|定时推送|到点发消息"
)
# 本产品的方案打卡 / 服药提醒。
_PLAN_CHECKIN = re.compile(
    r"打卡|方案|依从|补充剂|补剂|营养素|服药提醒|吃药提醒|提醒我(?:按时)?(?:吃药|服药)"
)
# 改已经在说的这条提醒的钟点。别的事项（开会）在前面被排除。
_TIME_CHANGE = re.compile(r"改成|调到|设成|改到")
# 不是方案打卡的事项，有钟点也不建提醒。
_OFF_TOPIC = re.compile(
    r"开会|会议|出门|接孩子|闹钟|起床|睡觉|喝水|运动|买菜|缴费|交租"
)
# 没说钟点时，只有还在约「打卡/发消息」才追问几点。吃药、喝水不追问。
_NEEDS_CLOCK = re.compile(
    r"打卡|定时提醒|定时推送|你发消息提醒|发消息提醒|到点提醒"
)
_CANCEL = re.compile(
    r"(?:取消|关掉|关闭|停掉|别再|不要再|不用再|(?<!特)别|不要|不用).{0,8}(?:提醒|定时|推送)"
    r"|(?:提醒|定时推送).{0,6}(?:取消|关掉|关闭|停了|别发)"
)
_METRIC_READING = re.compile(
    r"(血糖|血压|体重|心率|体温|血脂|尿酸).{0,6}\d"
    r"|\d+(?:\.\d+)?\s*(?:mmol|mmhg|公斤|千克|kg|斤|bpm|次/分)",
    re.IGNORECASE,
)
_CN = {
    "零": 0, "〇": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4,
    "五": 5, "六": 6, "七": 7, "八": 8, "九": 9,
}


@dataclass(frozen=True)
class ReminderPref:
    hour: int
    minute: int
    label: str
    raw: str


def parse_reminder_cancel(text: str) -> bool:
    raw = (text or "").strip()
    if not raw or len(raw) > 40:
        return False
    if _PURE_QUESTION.search(raw) or _OFF_TOPIC.search(raw):
        return False
    if re.search(r"吃药|服药|喝水", raw) and not re.search(r"打卡|方案|定时", raw):
        return False
    return bool(_CANCEL.search(raw))


def parse_reminder_preference(text: str) -> ReminderPref | None:
    """「上午9点你发消息提醒我吧」「每天9点提醒我打卡」。

    开会、喝水、只说「提醒我吃药」都不算。问几点会提醒、报指标、吃饭时间也不是。
    """
    raw = (text or "").strip()
    if not raw or len(raw) > 80 or _METRIC_READING.search(raw):
        return None
    if parse_reminder_cancel(raw):
        return None
    if not _accepts_plan_clock(raw):
        return None
    match = _CLOCK.search(raw)
    if match is None:
        return None
    imperative = _IMPERATIVE.search(raw)
    if _PURE_QUESTION.search(raw) and not imperative:
        return None
    parsed = _clock_from_match(match)
    if parsed is None:
        return None
    hour, minute = parsed
    if not _clock_is_intentional(raw, match):
        return None
    return ReminderPref(
        hour=hour, minute=minute, label=clock_label(hour, minute), raw=raw,
    )


def looks_like_reminder_request(text: str) -> bool:
    """没说钟点、但在约方案打卡或「发消息提醒」。用来换掉饮食澄清，不拿来落库。

    「提醒我吃药」「提醒我多喝水」返回 False，留给原来的问答。
    """
    if parse_reminder_preference(text) is not None or parse_reminder_cancel(text):
        return True
    raw = (text or "").strip()
    if not raw or len(raw) > 80 or _METRIC_READING.search(raw):
        return False
    if _OFF_TOPIC.search(raw) or re.search(r"吃药|服药", raw):
        return False
    if _PURE_QUESTION.search(raw) and not _IMPERATIVE.search(raw):
        return False
    return bool(_NEEDS_CLOCK.search(raw))


def _accepts_plan_clock(raw: str) -> bool:
    """有钟点时，只收方案打卡/服药提醒，或明确的「发消息提醒我」，或改这条提醒的钟点。"""
    if _OFF_TOPIC.search(raw):
        return False
    if _BOT_MESSAGE.search(raw) or _PLAN_CHECKIN.search(raw):
        return True
    return bool(_TIME_CHANGE.search(raw) and re.search(r"提醒", raw))


def clock_label(hour: int, minute: int) -> str:
    if hour < 6:
        part, shown = "凌晨", 12 if hour == 0 else hour
    elif hour < 12:
        part, shown = "上午", hour
    elif hour == 12:
        part, shown = "中午", 12
    elif hour < 18:
        part, shown = "下午", hour - 12
    else:
        part, shown = "晚上", hour - 12
    if minute == 0:
        return f"{part}{shown}点"
    if minute == 30:
        return f"{part}{shown}点半"
    return f"{part}{shown}点{minute}分"


def render_set_ack(pref: ReminderPref, *, script: str = "", plan_title: str = "",
                   changed: bool = False, already_sent_today: bool = False) -> str:
    """确认提醒已设上：时间，以及到点会发的打卡话术。"""
    verb = "已经改成" if changed else "设好了"
    lines = [f"好的，每天{pref.label}的提醒{verb}。"]
    quote = (script or "").strip()
    title = (plan_title or "").strip()
    if quote:
        lines.append(f"到点会发方案打卡：「{quote}」")
    elif title:
        lines.append(f"到点会发「{title}」的方案打卡。")
    else:
        lines.append("您现在没有启用中的方案，到点我会发一条简短打卡提醒。")
    if already_sent_today:
        lines.append("今天已经提醒过了，新时间从明天开始。")
    lines.append("想改时间或取消，直接跟我说。")
    return "\n".join(lines)


def render_cancel_ack(*, had_schedule: bool, label: str = "") -> str:
    if not had_schedule:
        return "您现在没有设着的定时提醒。想设的话，告诉我每天几点就行。"
    when = label or "这个时间"
    return f"好的，每天{when}的提醒已取消，之后不会再按这个时间发。"


def render_need_clock_ack() -> str:
    return "您是想设每天的打卡提醒吗？告诉我几点，我按那个时间发。"


def _clock_from_match(match: re.Match) -> tuple[int, int] | None:
    number = _parse_number(match.group("num") or "")
    if number is None or not 0 <= number <= 23:
        return None
    if match.group(0).endswith("点半") or match.group(0).rstrip().endswith("点半"):
        minute = 30
    elif match.group("minute"):
        minute = int(match.group("minute"))
    elif match.group("minute2"):
        minute = int(match.group("minute2"))
    else:
        minute = 0
    if not 0 <= minute <= 59:
        return None
    hour = _apply_part(match.group("part"), number)
    if not 0 <= hour <= 23:
        return None
    return hour, minute


def _clock_is_intentional(raw: str, match: re.Match) -> bool:
    """没有上/下午、也不是阿拉伯数字时，避免把「有一点」当成一点钟。"""
    if match.group("part") or match.group("daily"):
        return True
    num = match.group("num") or ""
    if num.isdigit():
        return True
    start = match.start()
    if start >= 1 and raw[start - 1] == "有":
        return False
    tail = raw[match.end(): match.end() + 8]
    return bool(re.match(r"\s*(?:你|请你|帮我|给我|发消息|提醒)", tail))


def _parse_number(text: str) -> int | None:
    token = (text or "").strip()
    if not token:
        return None
    if token.isdigit():
        return int(token)
    if token == "十":
        return 10
    if "十" in token:
        left, _, right = token.partition("十")
        tens = 1 if left == "" else _CN.get(left)
        ones = 0 if right == "" else _CN.get(right)
        if tens is None or ones is None:
            return None
        return tens * 10 + ones
    if len(token) == 1:
        return _CN.get(token)
    return None


def _apply_part(part: str | None, hour: int) -> int:
    if part in ("下午", "晚上", "傍晚") and hour < 12:
        return hour + 12
    if part == "中午" and 1 <= hour <= 10:
        return hour + 12
    if part == "凌晨" and hour == 12:
        return 0
    return hour
