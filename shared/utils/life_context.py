"""情绪 / 生活场景轻量标签（档案板块 7–8）

只做随手记：从口语抽标签，不评分、不催填、不诊断心理。
"""
from __future__ import annotations

import re
from dataclasses import dataclass


@dataclass(frozen=True)
class LifeTag:
    kind: str          # emotion | lifestyle
    label: str
    confidence: float = 0.8


# (pattern, label) — 先匹配先生效；同句可多标签
_EMOTION_RULES: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"压力\s*(很大|好大|有点大|大)|压力大|压力爆"), "压力大"),
    (re.compile(r"焦虑|紧张得|心里慌"), "焦虑"),
    (re.compile(r"失眠|睡不着|半夜醒|睡眠不好|没睡好"), "睡眠差"),
    (re.compile(r"心情不好|郁闷|难过|情绪低落|提不起劲"), "情绪低落"),
    (re.compile(r"心烦|烦躁|易怒|发脾气"), "烦躁"),
    (re.compile(r"挺开心|心情不错|状态不错|感觉很好"), "心情不错"),
    (re.compile(r"放松|轻松了|松了口气"), "放松"),
]

_LIFESTYLE_RULES: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"出差|在外地|外地开会"), "出差"),
    (re.compile(r"外卖|点了外卖|美团|饿了么"), "外卖多"),
    (re.compile(r"自己做[饭菜]|自己烧|自厨|在家做饭"), "自厨"),
    (re.compile(r"熬夜|一夜没睡|通宵|太晚睡"), "熬夜"),
    (re.compile(r"加班|加到很晚|工作到很晚"), "加班"),
    (re.compile(r"应酬|饭局|陪客户吃"), "应酬"),
    (re.compile(r"旅行|旅游|度假|出去玩"), "出行"),
    (re.compile(r"久坐|坐一天|不怎么动"), "久坐"),
]


def infer_life_tags(text: str) -> list[LifeTag]:
    """从一句话抽出情绪 + 生活场景标签（可空）。"""
    t = (text or "").strip()
    if not t:
        return []
    out: list[LifeTag] = []
    seen: set[str] = set()
    for pat, label in _EMOTION_RULES:
        if pat.search(t) and label not in seen:
            out.append(LifeTag(kind="emotion", label=label, confidence=0.82))
            seen.add(label)
    for pat, label in _LIFESTYLE_RULES:
        if pat.search(t) and label not in seen:
            out.append(LifeTag(kind="lifestyle", label=label, confidence=0.82))
            seen.add(label)
    return out
