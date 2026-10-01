"""影子提取 Schema（主路径 Phase 1）：vitals / meals / safety_candidates

与 Path-KF 的 UnderstandingOutput.metrics/diet 并行存在；
存档链路写入 ClientProfile.shadow_data + ProfilePending，不自动回客户。
"""
from __future__ import annotations

from typing import Literal, Optional

from pydantic import BaseModel, Field


VitalType = Literal[
    "blood_pressure", "blood_sugar", "weight", "heart_rate", "temperature", "other"
]
SafetyKind = Literal[
    "medication", "allergy", "chronic_disease", "abnormal_vital"
]


class VitalExtract(BaseModel):
    type: VitalType = "other"
    value: str
    unit: str = ""
    time: Optional[str] = None
    confidence: float = Field(ge=0.0, le=1.0, default=0.8)
    name: Optional[str] = None  # 体检项目名等（type=other 时侧边栏优先展示）


class MealExtract(BaseModel):
    text: str
    features: list[str] = Field(default_factory=list)
    time: Optional[str] = None
    confidence: float = Field(ge=0.0, le=1.0, default=0.8)


class ExerciseExtract(BaseModel):
    activity: str
    duration_text: Optional[str] = None
    distance_text: Optional[str] = None
    feeling: Optional[str] = None
    confidence: float = Field(ge=0.0, le=1.0, default=0.8)


class SafetyCandidate(BaseModel):
    kind: SafetyKind
    text: str
    confidence: float = Field(ge=0.0, le=1.0, default=0.5)
    needs_confirm: bool = True


class EmotionTag(BaseModel):
    """情绪与生活状态（轻量，非诊断）。"""
    label: str
    confidence: float = Field(ge=0.0, le=1.0, default=0.8)
    time: Optional[str] = None


class LifestyleTag(BaseModel):
    """生活场景（外卖/出差等），让建议可执行。"""
    label: str
    confidence: float = Field(ge=0.0, le=1.0, default=0.8)
    time: Optional[str] = None


class ShadowExtraction(BaseModel):
    vitals: list[VitalExtract] = Field(default_factory=list)
    meals: list[MealExtract] = Field(default_factory=list)
    exercise: list[ExerciseExtract] = Field(default_factory=list)
    safety_candidates: list[SafetyCandidate] = Field(default_factory=list)
    emotion: list[EmotionTag] = Field(default_factory=list)
    lifestyle: list[LifestyleTag] = Field(default_factory=list)

    def is_empty(self) -> bool:
        return not (self.vitals or self.meals or self.exercise
                    or self.safety_candidates or self.emotion or self.lifestyle)
