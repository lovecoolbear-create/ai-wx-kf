"""模型动作的 schema。校验失败的动作直接丢掉，不当成已执行。"""
from __future__ import annotations

from typing import Optional

from pydantic import BaseModel, Field, field_validator

OPS = {
    "update_meal_record",
    "log_metric",
    "revoke_record",
    "log_exercise",
    "correct_metric",
    "log_meal",
    "log_adherence",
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
    meal_id: Optional[int] = None
    taken: Optional[bool] = None
    correction: Optional[bool] = None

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

    @field_validator("meal_id", mode="before")
    @classmethod
    def _meal_id(cls, v):
        if v is None or v == "" or v == "null":
            return None
        try:
            return int(v)
        except (TypeError, ValueError):
            raise ValueError("bad meal_id")

    @field_validator("drink", "amount_text", "note", "activity", "distance_text",
                     "duration_text", "unit")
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

def _loads_list(text: str):
    import json
    s = (text or "").strip()
    if not s:
        return []
    if "[" in s and not s.startswith("["):
        s = s[s.find("["):]
    s = s.replace("'", '"')
    try:
        val = json.loads(s)
    except json.JSONDecodeError:
        return []
    if isinstance(val, dict):
        return [val]
    return val if isinstance(val, list) else []


def parse_action(raw) -> Optional[ConversationAction]:
    """单条动作不合法就当没说，不抛给调用方。"""
    if not isinstance(raw, dict):
        return None
    raw = dict(raw)
    for key in ("add_items", "rename", "remove_items"):
        if isinstance(raw.get(key), str):
            raw[key] = _loads_list(raw[key])
    try:
        return ConversationAction.model_validate(raw)
    except (ValueError, TypeError):
        return None
