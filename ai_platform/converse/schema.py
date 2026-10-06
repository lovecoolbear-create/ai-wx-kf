"""模型动作的 schema。校验失败的动作直接丢掉，不当成已执行。"""
from __future__ import annotations

from typing import Optional

from pydantic import BaseModel, Field, field_validator

OPS = {
    "update_meal_record",
    "log_metric",
    "correct_profile",
    "revoke_record",
    "log_exercise",
    "correct_metric",
    "none",
}

_MEALS = {"breakfast", "lunch", "dinner", "snack"}
_METRIC_TYPES = {
    "weight", "blood_pressure", "blood_pressure_sys", "blood_pressure_dia",
    "blood_glucose", "heart_rate", "sleep_duration", "body_temperature",
    "hba1c", "uric_acid",
}
_CONTEXTS = {"fasting", "postprandial", "random"}


class MealAdd(BaseModel):
    name: str = Field(min_length=1, max_length=40)
    amount: Optional[str] = Field(default=None, max_length=20)

    @field_validator("name", "amount")
    @classmethod
    def _strip(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return None
        v = v.strip()
        return v or None


class Rename(BaseModel):
    from_name: str = Field(alias="from", min_length=1, max_length=40)
    to_name: str = Field(alias="to", min_length=1, max_length=40)

    model_config = {"populate_by_name": True}


class ConversationAction(BaseModel):
    op: str
    add_items: list[MealAdd] = Field(default_factory=list)
    remove_items: list[str] = Field(default_factory=list)
    rename: list[Rename] = Field(default_factory=list)
    drink: Optional[str] = Field(default=None, max_length=30)
    meal: Optional[str] = None
    amount_text: Optional[str] = Field(default=None, max_length=40)
    note: Optional[str] = Field(default=None, max_length=80)
    type: Optional[str] = None
    value: Optional[float] = None
    value_dia: Optional[float] = None
    unit: Optional[str] = Field(default=None, max_length=16)
    context: Optional[str] = None
    activity: Optional[str] = Field(default=None, max_length=20)
    distance_text: Optional[str] = Field(default=None, max_length=20)
    duration_text: Optional[str] = Field(default=None, max_length=20)
    age: Optional[int] = None
    gender: Optional[str] = Field(default=None, max_length=8)

    @field_validator("op")
    @classmethod
    def _op(cls, v: str) -> str:
        v = (v or "").strip()
        if v not in OPS:
            raise ValueError("unknown op")
        return v

    @field_validator("meal")
    @classmethod
    def _meal(cls, v: Optional[str]) -> Optional[str]:
        if v is None or v == "":
            return None
        if v not in _MEALS:
            raise ValueError("bad meal")
        return v

    @field_validator("type")
    @classmethod
    def _type(cls, v: Optional[str]) -> Optional[str]:
        if v is None or v == "":
            return None
        if v not in _METRIC_TYPES:
            raise ValueError("bad metric")
        return v

    @field_validator("context")
    @classmethod
    def _ctx(cls, v: Optional[str]) -> Optional[str]:
        if v is None or v == "" or v == "null":
            return None
        if v not in _CONTEXTS:
            raise ValueError("bad context")
        return v

    @field_validator("drink", "amount_text", "note", "activity", "distance_text",
                     "duration_text", "gender", "unit")
    @classmethod
    def _strip_opt(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return None
        v = str(v).strip()
        return v or None

    @field_validator("remove_items")
    @classmethod
    def _remove(cls, v: list[str]) -> list[str]:
        out = []
        for item in v or []:
            text = str(item).strip()
            if text and len(text) <= 40:
                out.append(text)
        return out[:8]

    @field_validator("age")
    @classmethod
    def _age(cls, v: Optional[int]) -> Optional[int]:
        if v is None:
            return None
        if not 1 <= int(v) <= 120:
            raise ValueError("bad age")
        return int(v)


def parse_action(raw) -> Optional[ConversationAction]:
    """单条动作不合法就当没说，不抛给调用方。"""
    if not isinstance(raw, dict):
        return None
    try:
        return ConversationAction.model_validate(raw)
    except (ValueError, TypeError):
        return None
