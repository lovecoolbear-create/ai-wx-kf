"""运动图落进 health_record.exercise。

活动、距离、时长只取图里写明的原文，发生日只取客户说的「前天/昨天」。
不估算热量或功率。没写进库就不能说已记下。
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone

from shared.schemas.understanding import ExerciseItem
from shared.utils.exercise import _ACTIVITY_PATTERNS
from shared.utils.exercise_dedup import normalize_activity

_SH = timezone(timedelta(hours=8))

# 长的放前面，避免「前天」先吃掉「大前天」。
_WHEN = (
    ("大前天", 3),
    ("前天", 2),
    ("昨天", 1),
    ("昨日", 1),
    ("今天", 0),
    ("今日", 0),
)
_WHEN_WORD = {0: "今天", 1: "昨天", 2: "前天", 3: "大前天"}

# 别人的运动不进当前客户档案。
_OTHER_PERSON = re.compile(r"朋友|同事|家人|别人|他人|他的|她的")

# 「这是我前天的运动」与餐次配文同一口径：声明这是自己的运动，不是在问。
_EXERCISE_CAPTION = re.compile(
    r"(?:"
    r"这是我?.{0,10}(?:运动|骑行|骑车|跑步|锻炼|健身)"
    r"|(?:我|自己)(?:大前天|前天|昨天|昨日|今天|今日)?的?.{0,6}"
    r"(?:运动|骑行|骑车|跑步)"
    r"|(?:大前天|前天|昨天|昨日|今天|今日)的(?:运动|骑行|骑车|跑步|锻炼)"
    r")"
)

# 「记在我的运动档案里」。健康本、饮食不走这里。
_ARCHIVE = re.compile(
    r"记(?:在|到|进|入).{0,12}运动档案"
    r"|运动档案.{0,8}(?:记下|记上|写上|记一下|帮我记)"
    r"|记(?:在|到|进|入).{0,8}运动记录"
)
_REFUSE_LOG = re.compile(r"(?:不要|别|不用|不).{0,4}记")

# 距离不吃配速「29.9km/h」。
_DISTANCE = re.compile(
    r"(\d+(?:\.\d+)?)\s*(km|公里|千米)(?!\s*/\s*h)",
    re.IGNORECASE,
)
_HMS = re.compile(r"(?<!\d)(\d{1,2}:\d{2}:\d{2})(?!\d)")
_SPOKEN_DURATION = re.compile(
    r"(\d+(?:\.\d+)?)\s*(?:个小时|小时|分钟|分)|半小时|一个半小时"
)

ALREADY_IN_ARCHIVE = "这次运动已经在运动档案里了，不用再记一遍。"


def day_offset(text: str) -> int | None:
    raw = text or ""
    for word, offset in _WHEN:
        if word in raw:
            return offset
    return None


def measured_at_for_offset(offset: int | None, *, now: datetime | None = None) -> str | None:
    """北京时间的日历日。客户没说哪一天就留空，健康本用记下的时间。"""
    if offset is None:
        return None
    base = now or datetime.now(_SH)
    if base.tzinfo is None:
        base = base.replace(tzinfo=_SH)
    else:
        base = base.astimezone(_SH)
    return (base.date() - timedelta(days=offset)).isoformat()


def when_word(measured_at: str | None, *, now: datetime | None = None) -> str:
    day = (measured_at or "")[:10]
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", day):
        return ""
    base = now or datetime.now(_SH)
    if base.tzinfo is None:
        base = base.replace(tzinfo=_SH)
    else:
        base = base.astimezone(_SH)
    try:
        delta = (base.date() - datetime.strptime(day, "%Y-%m-%d").date()).days
    except ValueError:
        return ""
    return _WHEN_WORD.get(delta, day)


def mentions_other_person(text: str) -> bool:
    return bool(_OTHER_PERSON.search(text or ""))


def is_exercise_log_caption(texts) -> bool:
    """「这是我前天的运动」配图：和「这是我的早餐」一样，视为要记账。"""
    from shared.utils.confirm_intent import looks_like_question
    from shared.utils.photo_intent import is_meal_question, user_text_only

    if isinstance(texts, list):
        user = user_text_only(texts)
        if is_meal_question(texts):
            return False
    else:
        user = texts or ""
    user = (user or "").strip()
    if not user or mentions_other_person(user) or looks_like_question(user):
        return False
    return bool(_EXERCISE_CAPTION.search(user))


def wants_exercise_archive(text: str) -> bool:
    """客户明确要把先前那次运动写进运动档案。"""
    from shared.utils.confirm_intent import looks_like_question

    raw = (text or "").strip()
    if not raw or looks_like_question(raw) or _REFUSE_LOG.search(raw):
        return False
    return bool(_ARCHIVE.search(raw))


def _activity_in(text: str) -> str | None:
    # 「运动档案」不是一项运动。
    blob = re.sub(r"运动档案|运动记录", "", text or "")
    for pat, name in _ACTIVITY_PATTERNS:
        if re.search(pat, blob):
            return name
    return None


def _distance_in(text: str) -> str | None:
    matched = _DISTANCE.search(text or "")
    if not matched:
        return None
    unit = matched.group(2).lower()
    if unit in ("公里", "千米"):
        unit = "公里"
    else:
        unit = "km"
    return f"{matched.group(1)}{unit}"


def _duration_in(text: str) -> str | None:
    clock = _HMS.search(text or "")
    if clock:
        return clock.group(1)
    spoken = _SPOKEN_DURATION.search(text or "")
    if spoken:
        return spoken.group(0)
    return None


def exercise_item_from_sources(image_blob: str, when_text: str = "") -> ExerciseItem | None:
    """图上的活动/距离/时长，加上客户说的哪一天。图里没有运动就不编一条。"""
    blob = image_blob or ""
    activity = _activity_in(blob) or _activity_in(when_text or "")
    if activity is None and re.search(r"运动|锻炼", re.sub(r"运动档案|运动记录", "", blob)):
        activity = "运动"
    if activity is None:
        return None
    return ExerciseItem(
        activity=activity,
        duration_text=_duration_in(blob),
        distance_text=_distance_in(blob),
        measured_at=measured_at_for_offset(day_offset(when_text or "")),
    )


def exercise_log_label(item: ExerciseItem, *, now: datetime | None = None) -> str:
    """回执里只重复已经放进记录的事实。"""
    word = when_word(item.measured_at, now=now)
    head = f"{word}的{item.activity}" if word else item.activity
    bits = [head]
    if item.distance_text:
        bits.append(item.distance_text)
    if item.duration_text:
        bits.append(item.duration_text)
    return " ".join(bits)


def _norm_measure(value) -> str:
    return re.sub(r"\s+", "", str(value or "")).lower()


def same_saved_exercise(saved: dict, item: ExerciseItem) -> bool:
    if normalize_activity(str(saved.get("activity") or "")) != normalize_activity(item.activity):
        return False
    saved_dist = _norm_measure(saved.get("distance_text"))
    item_dist = _norm_measure(item.distance_text)
    if saved_dist and item_dist:
        return saved_dist == item_dist
    saved_dur = _norm_measure(saved.get("duration_text"))
    item_dur = _norm_measure(item.duration_text)
    saved_day = str(saved.get("measured_at") or "")[:10]
    item_day = str(item.measured_at or "")[:10]
    if saved_dur and item_dur and saved_dur == item_dur:
        if saved_day and item_day:
            return saved_day == item_day
        return True
    return bool(saved_day and item_day and saved_day == item_day and not saved_dist and not item_dist)


def _message_parts(message) -> tuple[str, str]:
    direction = getattr(message, "direction", None)
    content = getattr(message, "content", None)
    if direction is None and isinstance(message, (tuple, list)) and len(message) > 1:
        direction, content = message[0], message[1]
    return (direction or ""), (content or "")


def prior_exercise_from_history(history, user_text: str = "") -> tuple[ExerciseItem | None, str]:
    """最近一张运动图 + 客户说过的日期。没有运动图就返回空，不凭空记账。"""
    from shared.utils.photo_intent import desc_suggests_exercise

    image = ""
    captions: list[str] = []
    for message in history or []:
        direction, content = _message_parts(message)
        if direction != "in" or not content.strip():
            continue
        if content.startswith("[图片]"):
            if desc_suggests_exercise([content]):
                image = content
            continue
        if content.startswith("["):
            continue
        captions.append(content.strip())
    if not image:
        return None, ""
    others = [line for line in captions if line != (user_text or "").strip()]
    if any(mentions_other_person(line) for line in others):
        return None, ""
    when = "\n".join(captions + [user_text or ""])
    return exercise_item_from_sources(image, when), image


def item_from_pending(pending: dict, confirm_text: str = "") -> ExerciseItem:
    """确认句只补活动名或日期，不丢掉挂起时从图片取出的距离和时长。"""
    from shared.utils.exercise import infer_exercise

    activity = (pending.get("activity") or "").strip() or "运动"
    guessed = infer_exercise(confirm_text or "")
    if guessed and guessed[0].activity and guessed[0].activity != "运动":
        activity = guessed[0].activity
    distance = pending.get("distance_text") or None
    duration = pending.get("duration_text") or None
    if guessed:
        distance = distance or guessed[0].distance_text
        duration = duration or guessed[0].duration_text
    measured = pending.get("measured_at") or None
    if not measured:
        measured = measured_at_for_offset(day_offset(confirm_text or ""))
    if not measured:
        measured = measured_at_for_offset(day_offset(pending.get("raw_text") or ""))
    return ExerciseItem(
        activity=activity,
        duration_text=duration,
        distance_text=distance,
        measured_at=measured,
    )


def find_saved_exercise(records, client_id: int, item: ExerciseItem):
    """近 7 天已有同一项运动（活动 + 距离，或同时长同日）则不再写一条。"""
    from shared.utils.health_context import is_revoked_record

    since = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=7)
    for rec in records.list_since(client_id, since):
        if is_revoked_record(rec):
            continue
        for saved in (getattr(rec, "exercise", None) or []):
            if isinstance(saved, dict) and same_saved_exercise(saved, item):
                return rec
    return None


def pending_measure_fields(image_blob: str, when_text: str = "") -> dict:
    item = exercise_item_from_sources(image_blob, when_text)
    if item is None:
        return {}
    return {
        "activity": item.activity,
        "duration_text": item.duration_text,
        "distance_text": item.distance_text,
        "measured_at": item.measured_at,
    }
