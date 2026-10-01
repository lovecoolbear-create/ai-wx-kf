"""影子提取：规则版（联调/演示）+ 应用写入

正式上线可再接 LLM（prompt 见同目录 prompt_shadow_v1.md）；
规则版保证无 Key、无存档 SDK 也能打通侧边栏与 pending。
"""
from __future__ import annotations

import re
from typing import Optional

from shared.schemas.shadow_extract import (
    EmotionTag, ExerciseExtract, LifestyleTag, MealExtract,
    SafetyCandidate, ShadowExtraction, VitalExtract,
)
from shared.utils.exercise import infer_exercise
from shared.utils.life_context import infer_life_tags

# 低于此置信度的体征/饮食丢弃；安全字段一律进 pending（不看阈值自动入档）
AUTO_WRITE_MIN_CONF = 0.75
DISCARD_BELOW = 0.40

_VITAL_NOISE = ("血压", "血糖", "体重", "心率", "体温", "高压", "低压", "空腹", "餐后")


def _looks_like_vital(text: str) -> bool:
    t = text or ""
    if any(k in t for k in _VITAL_NOISE):
        return True
    if re.search(r"\d{2,3}\s*[~/／/]\s*\d{2,3}", t):
        return True
    return False


def _meal_from_match(full: str, m: re.Match, meal_text: str) -> MealExtract:
    features = []
    if any(x in meal_text for x in ("面", "粉", "饭", "米")):
        features.append("高碳水")
    if any(x in meal_text for x in ("炸", "油", "肥")):
        features.append("高油")
    if any(x in meal_text for x in ("咸", "酱", "腌")):
        features.append("高盐")
    when = None
    prefix = full[max(0, m.start() - 4): m.start() + 4]
    for label, keys in (
        ("午饭", ("中午", "午饭", "午餐")),
        ("晚饭", ("晚上", "晚饭", "晚餐")),
        ("早饭", ("早上", "早饭", "早餐")),
    ):
        if any(k in prefix or k in m.group(0) for k in keys):
            when = label
            break
    return MealExtract(
        text=meal_text, features=features, time=when, confidence=0.8,
    )


def extract_shadow_rules(text: str) -> ShadowExtraction:
    """从单条中文对话规则抽取 vitals / meals / safety。"""
    t = (text or "").strip()
    if not t:
        return ShadowExtraction()

    vitals: list[VitalExtract] = []
    meals: list[MealExtract] = []
    safety: list[SafetyCandidate] = []

    for m in re.finditer(
        r"(?:血压|BP|bp)[^\d]{0,6}(\d{2,3})\s*[~/／/]\s*(\d{2,3})", t, re.I
    ):
        vitals.append(VitalExtract(
            type="blood_pressure",
            value=f"{m.group(1)}/{m.group(2)}",
            unit="mmHg",
            confidence=0.9,
        ))

    for m in re.finditer(
        r"(?:血糖|空腹|餐后)[^\d]{0,8}(\d{1,2}(?:\.\d{1,2})?)\s*(?:mmol)?", t
    ):
        vitals.append(VitalExtract(
            type="blood_sugar",
            value=m.group(1),
            unit="mmol/L",
            confidence=0.88,
        ))

    for m in re.finditer(
        r"(?:体重|称了)[^\d]{0,6}(\d{2,3}(?:\.\d)?)\s*(?:公斤|kg|斤)?", t, re.I
    ):
        unit = "kg"
        if "斤" in t[m.start(): m.end() + 2]:
            unit = "斤"
        vitals.append(VitalExtract(
            type="weight", value=m.group(1), unit=unit, confidence=0.85,
        ))

    for m in re.finditer(
        r"(?:中午|午饭|午餐|晚上|晚饭|晚餐|早上|早饭|早餐|刚)?[^\n]{0,4}"
        r"(?:吃了|吃的是|吃完)\s*([^，。！？\n]{2,40})",
        t,
    ):
        meal_text = m.group(1).strip(" 了的")
        if len(meal_text) >= 2 and not _looks_like_vital(meal_text):
            meals.append(_meal_from_match(t, m, meal_text))

    # 「午饭面条 / 中午清蒸鱼」无「吃了」也可
    for m in re.finditer(
        r"(?:午饭|午餐|晚饭|晚餐|早饭|早餐|中午|早上|晚上)\s*"
        r"([^，。！？\n血压血糖体重]{2,30})",
        t,
    ):
        meal_text = m.group(1).strip(" 了的是")
        if (len(meal_text) >= 2
                and not _looks_like_vital(meal_text)
                and not any(meal_text in (x.text or "") or (x.text or "") in meal_text
                            for x in meals)):
            meals.append(_meal_from_match(t, m, meal_text))

    if re.search(r"过敏", t):
        allergy = re.search(
            r"(?:对|有)?\s*([^，。！？\n]{1,20}?)\s*过敏", t
        )
        if allergy:
            name = allergy.group(1).strip()
            name = re.sub(r"^(我对|我有|对|有)", "", name).strip() or allergy.group(0)
            label = name[:40]
        else:
            label = t[:80]
        safety.append(SafetyCandidate(
            kind="allergy",
            text=label,
            confidence=0.55,
            needs_confirm=True,
        ))

    if re.search(r"(在吃|服用|吃着).{0,10}(药|片|胶囊|二甲双胍|降压|他汀|胰岛素)", t):
        med = re.search(
            r"(?:在吃|服用|吃着)\s*([^，。！？\n]{1,30}?(?:药|片|胶囊|二甲双胍|降压|他汀|胰岛素)[^，。！？\n]{0,10})",
            t,
        )
        safety.append(SafetyCandidate(
            kind="medication",
            text=(med.group(1).strip() if med else t)[:80],
            confidence=0.6,
            needs_confirm=True,
        ))

    if re.search(r"(高血压|糖尿病|痛风|冠心病|肾病)", t) and re.search(
        r"(有|得了|确诊|患)", t
    ):
        safety.append(SafetyCandidate(
            kind="chronic_disease",
            text=t[:80],
            confidence=0.55,
            needs_confirm=True,
        ))

    vitals = [v for v in vitals if v.confidence >= DISCARD_BELOW]
    meals = [m for m in meals if m.confidence >= DISCARD_BELOW]
    safety = [s for s in safety if s.confidence >= DISCARD_BELOW]

    exercise: list[ExerciseExtract] = []
    guessed = infer_exercise(t)
    if guessed:
        for g in guessed:
            exercise.append(ExerciseExtract(
                activity=g.activity,
                duration_text=g.duration_text,
                distance_text=g.distance_text,
                feeling=g.feeling,
                confidence=0.85,
            ))

    emotion: list[EmotionTag] = []
    lifestyle: list[LifestyleTag] = []
    for tag in infer_life_tags(t):
        if tag.confidence < DISCARD_BELOW:
            continue
        if tag.kind == "emotion":
            emotion.append(EmotionTag(
                label=tag.label, confidence=tag.confidence))
        else:
            lifestyle.append(LifestyleTag(
                label=tag.label, confidence=tag.confidence))

    return ShadowExtraction(
        vitals=vitals, meals=meals, exercise=exercise,
        safety_candidates=safety, emotion=emotion, lifestyle=lifestyle)


def parse_shadow_json(data: dict) -> ShadowExtraction:
    return ShadowExtraction.model_validate(data or {})


def filter_for_auto_write(ext: ShadowExtraction) -> ShadowExtraction:
    """仅返回可自动入档的体征/饮食/运动/情绪场景；安全字段清空（应走 pending）。"""
    return ShadowExtraction(
        vitals=[v for v in ext.vitals if v.confidence >= AUTO_WRITE_MIN_CONF],
        meals=[m for m in ext.meals if m.confidence >= AUTO_WRITE_MIN_CONF],
        exercise=[e for e in ext.exercise if e.confidence >= AUTO_WRITE_MIN_CONF],
        emotion=[x for x in ext.emotion if x.confidence >= AUTO_WRITE_MIN_CONF],
        lifestyle=[x for x in ext.lifestyle if x.confidence >= AUTO_WRITE_MIN_CONF],
        safety_candidates=[],
    )
