"""节气日期：按太阳视黄经计算，取北京时间的日历日。

不读人工排期。交节时刻用 Jean Meeus《Astronomical Algorithms》的太阳黄经近似，
精度够用来判定「这一天属于哪一个节气」。
"""
from __future__ import annotations

import math
from datetime import date, datetime, timedelta, timezone
from functools import lru_cache

# 小寒起算，每气 15°。小寒 = 黄经 285°。
TERM_NAMES: tuple[str, ...] = (
    "小寒", "大寒", "立春", "雨水", "惊蛰", "春分",
    "清明", "谷雨", "立夏", "小满", "芒种", "夏至",
    "小暑", "大暑", "立秋", "处暑", "白露", "秋分",
    "寒露", "霜降", "立冬", "小雪", "大雪", "冬至",
)

_BJ = timezone(timedelta(hours=8))


def _jd(dt: datetime) -> float:
    """UTC 时刻的儒略日。"""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    else:
        dt = dt.astimezone(timezone.utc)
    y, m = dt.year, dt.month
    day = (
        dt.day
        + (dt.hour + (dt.minute + dt.second / 60.0) / 60.0) / 24.0
    )
    if m <= 2:
        y -= 1
        m += 12
    century = int(y / 100)
    gregorian = 2 - century + int(century / 4)
    return (
        int(365.25 * (y + 4716))
        + int(30.6001 * (m + 1))
        + day
        + gregorian
        - 1524.5
    )


def _sun_longitude(jd: float) -> float:
    """太阳视黄经（度，0–360）。"""
    centuries = (jd - 2451545.0) / 36525.0
    mean_long = 280.46646 + 36000.76983 * centuries + 0.0003032 * centuries * centuries
    anomaly = 357.52911 + 35999.05029 * centuries - 0.0001537 * centuries * centuries
    anomaly_rad = math.radians(anomaly % 360.0)
    center = (
        (1.914602 - 0.004817 * centuries - 0.000014 * centuries * centuries)
        * math.sin(anomaly_rad)
        + (0.019993 - 0.000101 * centuries) * math.sin(2 * anomaly_rad)
        + 0.000289 * math.sin(3 * anomaly_rad)
    )
    omega = 125.04 - 1934.136 * centuries
    apparent = mean_long + center - 0.00569 - 0.00478 * math.sin(math.radians(omega))
    return apparent % 360.0


def _signed_delta(longitude: float, target: float) -> float:
    return (longitude - target + 180.0) % 360.0 - 180.0


def term_moment(year: int, index: int) -> datetime:
    """该公历年中第 index 个节气的北京时间（0 = 小寒）。"""
    if index < 0 or index > 23:
        raise ValueError(f"节气序号超出 0–23: {index}")
    target = (285 + 15 * index) % 360
    guess = datetime(year, 1, 5, tzinfo=timezone.utc) + timedelta(days=15.218425 * index)
    lo = guess - timedelta(days=5)
    hi = guess + timedelta(days=5)

    def _before(moment: datetime) -> bool:
        return _signed_delta(_sun_longitude(_jd(moment)), target) < 0

    for _ in range(8):
        if _before(lo) and not _before(hi):
            break
        lo -= timedelta(days=5)
        hi += timedelta(days=5)
    for _ in range(48):
        mid = lo + (hi - lo) / 2
        if _before(mid):
            lo = mid
        else:
            hi = mid
    return hi.astimezone(_BJ)


@lru_cache(maxsize=256)
def term_date(year: int, index: int) -> date:
    return term_moment(year, index).date()


def term_on(day: date) -> str:
    """这一天所属的节气：最近一个已经交过的节气。"""
    current = "冬至"
    for year in (day.year - 1, day.year):
        for index, name in enumerate(TERM_NAMES):
            if term_date(year, index) <= day:
                current = name
    return current


def term_index(name: str) -> int:
    """节气名 → TERM_NAMES 序号。未知名称抛 ValueError。"""
    try:
        return TERM_NAMES.index(name)
    except ValueError as exc:
        raise ValueError(f"未知节气: {name}") from exc


def next_term_date_on_or_after(day: date, name: str) -> date:
    """该节气在 day 当天或之后最近一次交节的北京日历日。"""
    index = term_index(name)
    this_year = term_date(day.year, index)
    if this_year >= day:
        return this_year
    return term_date(day.year + 1, index)
