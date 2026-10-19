"""理解层输出契约 · Pydantic 模型（对应 docs/api/understand_contract.md v1.0）

设计要点：
- LLM 输出中禁止出现 confidence 字段（置信度由代码侧推导，见契约 §5）
- value/unit 保留原始值与原始单位，单位归一化是代码职责
- 本模型校验失败 = Schema 损坏，调用方必须按低置信处理（强制澄清追问，严禁默认放行）
"""
from __future__ import annotations

from enum import Enum
from typing import Optional

from pydantic import BaseModel, Field, field_validator


class Intent(str, Enum):
    INPUT = "input"
    QA = "qa"
    ESCALATE = "escalate"
    CHAT = "chat"


class QaSubtype(str, Enum):
    LIFESTYLE = "lifestyle"
    MEDICAL = "medical"


class MetricContext(str, Enum):
    FASTING = "fasting"
    POSTPRANDIAL = "postprandial"
    RANDOM = "random"


class Meal(str, Enum):
    BREAKFAST = "breakfast"
    LUNCH = "lunch"
    DINNER = "dinner"
    SNACK = "snack"


# 指标注册表首期白名单（完整注册表运行时从 record_type_config 加载，此处为代码兜底）
KNOWN_METRIC_TYPES = {
    "weight",
    "blood_pressure",          # 旧单值/成对遗留；闸门会扩成 sys/dia
    "blood_pressure_sys",      # 收缩压（危急判定主字段）
    "blood_pressure_dia",      # 舒张压
    "blood_glucose",
    "heart_rate",
    "blood_lipid_tc",
    "blood_lipid_tg",
    "blood_lipid_hdl",
    "blood_lipid_ldl",
    "sleep_duration",
    "body_temperature",
    # S17 体检报告扩展（hba1c=糖化血红蛋白，uric_acid=尿酸 μmol/L，other=其他数值项目）
    "hba1c",
    "uric_acid",
    "other",
}

KNOWN_RISK_FLAGS = {
    "NONE",
    "CRITICAL_HYPOGLYCEMIA",
    "CRITICAL_HYPERGLYCEMIA",
    "CRITICAL_HYPERTENSION",
    "REDLINE_DIAGNOSIS",
    "REDLINE_DRUG_ADVICE",
    "REDLINE_EMERGENCY",
    "REDLINE_PROMISE",
    "DRUG_CONFLICT_TRANSFER",
    "PROFILE_INCOMPLETE",
    "WORDING_CAUSAL_VIOLATION",
    "LOW_CONFIDENCE_SCHEMA",
}


class Metric(BaseModel):
    """单条生理指标提取结果：保留原始值与原始单位"""

    type: str
    value: float
    unit: str
    name: Optional[str] = None  # 报告原始项目名（S17 体检报告用；other 类型必须有名字才有意义）
    context: Optional[MetricContext] = None
    measured_at: Optional[str] = None  # ISO 8601，模型无法判断时为 None

    @field_validator("type")
    @classmethod
    def metric_type_must_be_registered(cls, v: str) -> str:
        if v not in KNOWN_METRIC_TYPES:
            raise ValueError(f"unregistered metric type: {v}")
        return v


class DietItem(BaseModel):
    """单条饮食记录：数量保留原文表述，重量估算在代码侧"""

    item: str
    amount_text: Optional[str] = None
    meal: Optional[Meal] = None
    # 代码侧：餐评认出的菜名清单（客户更正时按项替换，健康本按项展示）
    foods: Optional[list[str]] = None


class ExerciseItem(BaseModel):
    """单条运动记录（轻量）：类型 + 时长/距离原文，不做卡路里估算"""

    activity: str  # 骑车/跑步/游泳/走路/徒步/瑜伽/力量训练/球类/跳绳/运动…
    duration_text: Optional[str] = None  # 原文时长，如「40分钟」「1小时」「1:30:41」
    distance_text: Optional[str] = None  # 原文距离，如「八十多公里」「5km」
    feeling: Optional[str] = None  # 可选主观感受
    # 客户说的发生日（北京时间 YYYY-MM-DD）。没说则空，展示用记下时间。
    measured_at: Optional[str] = None


class AdherenceStatus(str, Enum):
    YES = "yes"
    NO = "no"
    UNKNOWN = "unknown"


class ExtractedData(BaseModel):
    metrics: list[Metric] = Field(default_factory=list)
    diet: list[DietItem] = Field(default_factory=list)
    exercise: list[ExerciseItem] = Field(default_factory=list)
    symptoms: list[str] = Field(default_factory=list)
    # 是否按时按方案吃了补充剂：yes / no / unknown；未提及则为 null
    adherence: Optional[AdherenceStatus] = None


class UnderstandingOutput(BaseModel):
    """理解层单次 LLM 调用的完整输出"""

    intent: Intent
    qa_subtype: Optional[QaSubtype] = None
    extracted_data: ExtractedData = Field(default_factory=ExtractedData)
    risk_flags: list[str] = Field(default_factory=lambda: ["NONE"])
    clarification_needed: bool = False
    clarification_question: Optional[str] = None
    draft_reply: str = ""
    # 模型判断这一轮食物要不要并进 open_meal。append / new；空表示没表态。
    # 窗口和记录是否还在由代码复核，模型不报钟点。
    meal_action: Optional[str] = None
    # 模型判断这一轮要不要顾问接手。代码再看有没有挂顾问，决定是否落告警。
    needs_human: bool = False
    needs_human_reason: str = ""
    # 代码侧标记，模型不必输出。meal_critique = 追问餐评定稿，禁止截断/RAG/整段换话术
    reply_lock: Optional[str] = None

    @field_validator("meal_action", mode="before")
    @classmethod
    def coerce_meal_action(cls, v):
        if v is None:
            return None
        text = str(v).strip().lower()
        if text in {"", "null", "none"}:
            return None
        if text in {"append", "new"}:
            return text
        return None

    @field_validator("needs_human", mode="before")
    @classmethod
    def coerce_needs_human(cls, v):
        if isinstance(v, bool):
            return v
        if isinstance(v, (int, float)):
            return v != 0
        if isinstance(v, str):
            return v.strip().lower() in {"1", "true", "yes", "on"}
        return False

    @field_validator("needs_human_reason", mode="before")
    @classmethod
    def coerce_needs_human_reason(cls, v):
        if v is None:
            return ""
        text = str(v).strip()
        if text.lower() in {"null", "none"}:
            return ""
        return text[:200]

    @field_validator("risk_flags")
    @classmethod
    def risk_flags_must_be_known(cls, v: list[str]) -> list[str]:
        unknown = [f for f in v if f not in KNOWN_RISK_FLAGS]
        if unknown:
            raise ValueError(f"unknown risk flags: {unknown}")
        return v

    @field_validator("qa_subtype")
    @classmethod
    def subtype_required_for_qa(cls, v, info):
        # intent=qa 时 qa_subtype 必填；其他意图必须为空
        intent = info.data.get("intent")
        if intent == Intent.QA and v is None:
            raise ValueError("qa_subtype is required when intent=qa")
        if intent != Intent.QA and v is not None:
            raise ValueError("qa_subtype must be null unless intent=qa")
        return v


# ---- 代码侧置信度推导（契约 §5），LLM 不参与 ----

DEFAULT_WEIGHTS = {"schema": 0.5, "normalization": 0.3, "plausibility": 0.2}

# 数值合理性区间（归一化后的标准单位），区间外判不可信
PLAUSIBLE_RANGES: dict[str, tuple[float, float]] = {
    "weight": (20.0, 300.0),            # kg
    "blood_glucose": (1.0, 33.3),       # mmol/L
    "blood_pressure": (30.0, 260.0),    # 遗留单值（扩字段前）
    "blood_pressure_sys": (60.0, 260.0),  # mmHg
    "blood_pressure_dia": (30.0, 160.0),  # mmHg
    "heart_rate": (30.0, 220.0),        # 次/分
    "sleep_duration": (0.0, 24.0),      # 小时
    "body_temperature": (34.0, 43.0),   # ℃
    # S17 体检报告扩展类型（注册即可过校验；范围为生理/临床极限，仅防脏数据）
    "hba1c": (3.0, 20.0),               # % 糖化血红蛋白
    "uric_acid": (50.0, 1500.0),        # μmol/L 尿酸
    "total_cholesterol": (1.0, 20.0),   # mmol/L 总胆固醇
    "triglyceride": (0.1, 50.0),        # mmol/L 甘油三酯
    "hdl": (0.1, 5.0),                  # mmol/L 高密度脂蛋白
    "ldl": (0.1, 15.0),                 # mmol/L 低密度脂蛋白
    "other": (0.0, 1e9),                # 兜底：仅要求非负数值
}


def compute_confidence(
    schema_completeness: float,
    normalization_success: float,
    value_plausibility: float,
    weights: dict[str, float] | None = None,
) -> float:
    """代码侧置信度：Schema 覆盖率 × 归一化成功率 × 数值合理性，权重配置化"""
    w = weights or DEFAULT_WEIGHTS
    return (
        w["schema"] * schema_completeness
        + w["normalization"] * normalization_success
        + w["plausibility"] * value_plausibility
    )
