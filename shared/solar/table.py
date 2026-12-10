"""节气贴士静态表。正文只从配置文件里取，本模块不写句子。"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from shared.solar.calendar import TERM_NAMES

_TABLE_PATH = Path(__file__).resolve().parents[1] / "constants" / "solar_term_tips.json"

THEMES: tuple[str, ...] = ("sleep", "light", "diet", "activity", "mood")

THEME_LABELS = {
    "sleep": "睡眠",
    "light": "光照",
    "diet": "饮食冷暖",
    "activity": "活动",
    "mood": "情绪",
}


@dataclass(frozen=True)
class TipLine:
    id: str
    text: str
    theme: str
    culture: bool


@dataclass(frozen=True)
class TipTable:
    cooldown_days: int
    by_term: dict[str, dict[str, tuple[TipLine, ...]]]
    culture: dict[str, tuple[TipLine, ...]]
    ids: dict[str, TipLine]
    # 持续情绪低落：同一客户在窗口内出现的次数达到下限才进黄级。改 JSON 即可，不改代码。
    low_mood_window_days: int = 7
    low_mood_min_count: int = 2

    def lines_for(self, term: str, theme: str) -> tuple[TipLine, ...]:
        themed = self.by_term.get(term, {}).get(theme, ())
        extra = tuple(
            line for line in self.culture.get(term, ()) if line.theme == theme)
        return themed + extra


def table_path() -> Path:
    return _TABLE_PATH


@lru_cache(maxsize=1)
def load_table() -> TipTable:
    return load_table_from(table_path())


def load_table_from(path: Path) -> TipTable:
    raw = json.loads(path.read_text(encoding="utf-8"))
    cooldown = int(raw.get("cooldown_days") or 3)
    if cooldown < 1:
        raise ValueError("cooldown_days 必须 ≥ 1")
    mood_window = int(raw.get("low_mood_window_days") or 7)
    mood_min = int(raw.get("low_mood_min_count") or 2)
    if mood_window < 1 or mood_min < 1:
        raise ValueError("low_mood_window_days 与 low_mood_min_count 必须 ≥ 1")
    terms = raw.get("terms") or {}
    missing = [name for name in TERM_NAMES if name not in terms]
    if missing:
        raise ValueError("映射表缺节气: " + "、".join(missing))
    by_term: dict[str, dict[str, tuple[TipLine, ...]]] = {}
    culture: dict[str, tuple[TipLine, ...]] = {}
    ids: dict[str, TipLine] = {}
    for name in TERM_NAMES:
        block = terms[name]
        by_term[name] = {}
        for theme in THEMES:
            rows = block.get(theme) or []
            if len(rows) < 2:
                raise ValueError(f"{name}/{theme} 备选句少于 2 条")
            lines = tuple(_line(row, theme, culture=False) for row in rows)
            _remember(ids, lines)
            by_term[name][theme] = lines
        culture_rows = block.get("culture") or []
        if len(culture_rows) < 1:
            raise ValueError(f"{name} 缺少四时养生文化框架句")
        culture_lines = tuple(
            _line(row, str(row.get("theme") or ""), culture=True)
            for row in culture_rows)
        for line in culture_lines:
            if line.theme not in THEMES:
                raise ValueError(f"{name} 文化句主题无效: {line.theme}")
        _remember(ids, culture_lines)
        culture[name] = culture_lines
    return TipTable(
        cooldown_days=cooldown, by_term=by_term, culture=culture, ids=ids,
        low_mood_window_days=mood_window, low_mood_min_count=mood_min)


def _line(row: dict, theme: str, *, culture: bool) -> TipLine:
    tip_id = str(row.get("id") or "").strip()
    text = str(row.get("text") or "").strip()
    if not tip_id or not text:
        raise ValueError("贴士缺 id 或正文")
    return TipLine(id=tip_id, text=text, theme=theme, culture=culture)


def _remember(ids: dict[str, TipLine], lines: tuple[TipLine, ...]) -> None:
    for line in lines:
        if line.id in ids:
            raise ValueError(f"模板 ID 重复: {line.id}")
        ids[line.id] = line


def pick_line(table: TipTable, term: str, theme: str, key: str) -> TipLine:
    """按稳定散列从该节气该主题（含同主题文化句）里取一条。不改写正文。"""
    pool = table.lines_for(term, theme)
    if not pool:
        raise KeyError(f"没有可选取的贴士: {term}/{theme}")
    digest = hashlib.sha256(key.encode("utf-8")).hexdigest()
    return pool[int(digest[:8], 16) % len(pool)]


def all_texts(table: TipTable | None = None) -> set[str]:
    book = table or load_table()
    return {line.text for line in book.ids.values()}
