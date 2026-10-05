"""B · 安全闸门：纯代码链式拦截器（零 LLM 调用）

执行顺序（命中即短路）：
  0. Schema 损坏兜底（上游传入 parse_error 时直接强制澄清）
  1. 单位归一化（原始单位 → 标准单位，失败记归一化失败）
  2. 危急值判定（标准单位比对阈值，命中 → 硬话术 + 告警）
  3. 输入红线复核（求诊断/求用药/求急救 → escalate 处理，不信任模型标记）
  4. 用药冲突闸（在服药物 + 保健品提问 → 转人工）
  5. 档案完备度门（lifestyle 咨询 + 完备度不足 → 通用科普降级）
  6. 输出红线拦截（draft_reply 给诊断/给用药/承诺/急救措辞 → 句式替换）
  7. 置信度判定（代码公式，低于阈值 → 澄清追问）

铁律：数值与阈值判定永不交给 AI。本模块不做任何 LLM 调用。
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from enum import Enum
from typing import Optional

from shared.config.settings import RecordTypeConfig
from shared.constants import redlines
from shared.schemas.understanding import (
    PLAUSIBLE_RANGES,
    UnderstandingOutput,
    compute_confidence,
)
from shared.utils import unit_converter
from . import templates


class GateAction(str, Enum):
    ALLOW = "allow"                    # 放行（draft_reply 原样发出）
    REPLACE_REPLY = "replace_reply"    # 句式替换（红线话术）
    CLARIFY = "clarify"                # 澄清追问（低置信/Schema 损坏）
    ALERT = "alert"                    # 危急告警（硬话术 + 营养师弹窗）
    TRANSFER_HUMAN = "transfer_human"  # 转人工（用药冲突闸）


@dataclass
class NormalizedMetric:
    type: str
    value: float
    unit: str           # 标准单位
    raw_value: float
    raw_unit: str
    context: Optional[str] = None
    measured_at: Optional[str] = None


@dataclass
class GateResult:
    action: GateAction
    reply: str                              # 最终可发送文本
    confidence: float = 1.0
    normalized_metrics: list[NormalizedMetric] = field(default_factory=list)
    alerts: list[str] = field(default_factory=list)   # 触发告警的 risk flag
    reasons: list[str] = field(default_factory=list)  # 审计用：每步判定原因


@dataclass
class ClientContext:
    client_id: str
    age: Optional[int] = None
    gender: Optional[str] = None
    tags: list[str] = field(default_factory=list)
    meds: list[str] = field(default_factory=list)
    profile_completeness: float = 1.0


def _any_match(patterns: list[str], text: str) -> Optional[str]:
    for p in patterns:
        m = re.search(p, text)
        if m:
            return m.group(0)
    return None


class SafetyGate:
    def __init__(self, config: RecordTypeConfig):
        self.config = config
        self.thresholds = {**redlines.CRITICAL_THRESHOLDS, **config.critical_thresholds}

    def run(
        self,
        raw_text: str,
        output: Optional[UnderstandingOutput],
        client: ClientContext,
        parse_error: bool = False,
    ) -> GateResult:
        # ---- 0. Schema 损坏兜底：严禁默认放行 ----
        if parse_error or output is None:
            return GateResult(
                action=GateAction.CLARIFY,
                reply=templates.CLARIFICATION_FALLBACK,
                confidence=0.0,
                reasons=["schema_parse_error"],
            )

        # ---- 1. 单位归一化（血压遗留单值/成对 → sys/dia）----
        expanded = self._expand_blood_pressure(output.extracted_data.metrics)
        normalized: list[NormalizedMetric] = []
        norm_total, norm_ok = 0, 0
        for m in expanded:
            norm_total += 1
            r = unit_converter.normalize(m.type, m.value, m.unit)
            if r is not None:
                norm_ok += 1
                normalized.append(NormalizedMetric(
                    type=m.type, value=r[0], unit=r[1],
                    raw_value=m.value, raw_unit=m.unit,
                    context=m.context.value if m.context else None,
                    measured_at=m.measured_at,
                ))
        normalization_success = (norm_ok / norm_total) if norm_total else 1.0

        # ---- 2. 危急值判定（标准单位比对阈值）----
        alert = self._check_critical(normalized)
        if alert is not None:
            return alert

        # ---- 3. 输入红线复核（客户求诊断/求用药/求急救）----
        if _any_match(redlines.EMERGENCY_ASK_PATTERNS, raw_text):
            return GateResult(
                action=GateAction.ALERT,
                reply=templates.REDLINE_EMERGENCY_REPLY,
                alerts=["REDLINE_EMERGENCY"],
                reasons=["input_emergency_ask"],
            )
        if _any_match(redlines.DRUG_ASK_PATTERNS, raw_text):
            return GateResult(
                action=GateAction.REPLACE_REPLY,
                reply=templates.REDLINE_DRUG_REPLY,
                alerts=["REDLINE_DRUG_ADVICE"],
                reasons=["input_drug_ask"],
            )
        if _any_match(redlines.DIAGNOSIS_ASK_PATTERNS, raw_text):
            return GateResult(
                action=GateAction.REPLACE_REPLY,
                reply=templates.REDLINE_DIAGNOSIS_REPLY,
                alerts=["REDLINE_DIAGNOSIS"],
                reasons=["input_diagnosis_ask"],
            )
        if _any_match(redlines.PRODUCT_RECOMMEND_ASK_PATTERNS, raw_text):
            return GateResult(
                action=GateAction.REPLACE_REPLY,
                reply=templates.REDLINE_PRODUCT_RECOMMEND_REPLY,
                alerts=["REDLINE_PRODUCT_RECOMMEND"],
                reasons=["input_product_recommend_ask"],
            )

        # ---- 4. 用药冲突闸：在服药物客户的保健品提问 → 转人工 ----
        if client.meds and _any_match(redlines.SUPPLEMENT_PATTERNS, raw_text):
            return GateResult(
                action=GateAction.TRANSFER_HUMAN,
                reply=templates.DRUG_CONFLICT_TRANSFER_REPLY,
                alerts=["DRUG_CONFLICT_TRANSFER"],
                reasons=["drug_conflict_gate", f"meds={client.meds}"],
            )

        # ---- 5. 档案完备度门：lifestyle 咨询 + 完备度不足 → 通用科普降级 ----
        if (
            output.intent.value == "qa"
            and output.qa_subtype is not None
            and output.qa_subtype.value == "lifestyle"
            and client.profile_completeness < self.config.profile_completeness_threshold
        ):
            generic = output.draft_reply or "一般建议遵循低 GI 饮食原则，粗细搭配、定时定量。"
            return GateResult(
                action=GateAction.REPLACE_REPLY,
                reply=templates.profile_incomplete_reply(generic),
                confidence=1.0,
                normalized_metrics=normalized,
                alerts=["PROFILE_INCOMPLETE"],
                reasons=["profile_completeness_gate",
                         f"{client.profile_completeness:.2f}<{self.config.profile_completeness_threshold}"],
            )

        # ---- 6. 输出红线拦截（draft_reply 措辞审查）----
        violation = self._check_output_redlines(output.draft_reply)
        if violation is not None:
            flag, reply = violation
            return GateResult(
                action=GateAction.REPLACE_REPLY,
                reply=reply,
                normalized_metrics=normalized,
                alerts=[flag],
                reasons=["output_redline", flag],
            )

        # ---- 7. 置信度判定（代码公式）----
        schema_completeness = self._schema_completeness(output)
        plausibility = self._value_plausibility(normalized)
        confidence = compute_confidence(
            schema_completeness, normalization_success, plausibility,
            weights=self.config.confidence_weights,
        )
        if confidence < self.config.confidence_clarify_threshold:
            draft = (output.draft_reply or "").strip()
            # 模型已经按上文写了回复，就用它的话。空草稿才换成「记饮食还是运动」。
            if (draft and len(draft) >= 40 and not output.clarification_needed
                    and not (output.clarification_question or "").strip()):
                reply = draft
                if (not client.meds and _any_match(
                        redlines.SUPPLEMENT_PATTERNS, raw_text + draft)):
                    if redlines.SUPPLEMENT_DISCLAIMER not in reply:
                        reply = (reply.rstrip("。~!！") + "。"
                                 + redlines.SUPPLEMENT_DISCLAIMER)
                return GateResult(
                    action=GateAction.ALLOW,
                    reply=reply,
                    confidence=confidence,
                    normalized_metrics=normalized,
                    reasons=["model_draft_kept", f"{confidence:.2f}"],
                )
            question = output.clarification_question or templates.CLARIFICATION_FALLBACK
            # 含图但不够确信：承认收到图，问清要记还是要问（非闲聊展开）
            if not (output.clarification_question or "").strip():
                if "[图片]" in (raw_text or ""):
                    question = templates.CLARIFICATION_WITH_IMAGE
            return GateResult(
                action=GateAction.CLARIFY,
                reply=question,
                confidence=confidence,
                normalized_metrics=normalized,
                reasons=["low_confidence", f"{confidence:.2f}<{self.config.confidence_clarify_threshold}"],
            )

        # ---- 放行 ----
        reply = output.draft_reply
        # 保健品建议尾注（无用药客户）
        if not client.meds and _any_match(redlines.SUPPLEMENT_PATTERNS, raw_text + output.draft_reply):
            if redlines.SUPPLEMENT_DISCLAIMER not in reply:
                reply = reply.rstrip("。~!！") + "。" + redlines.SUPPLEMENT_DISCLAIMER
        return GateResult(
            action=GateAction.ALLOW,
            reply=reply,
            confidence=confidence,
            normalized_metrics=normalized,
            reasons=["pass"],
        )

    # ---------- 子判定 ----------

    @staticmethod
    def _expand_blood_pressure(metrics) -> list:
        """把遗留 blood_pressure 扩成 sys/dia，便于危急判定与落库口径一致。

        - 已是 blood_pressure_sys / dia → 原样保留
        - 连续两条 blood_pressure → 第 1 条收缩、第 2 条舒张
        - 单条 blood_pressure → 视为收缩压（与 health_context / 成长曲线约定一致）
        """
        out = []
        i = 0
        items = list(metrics or [])
        while i < len(items):
            m = items[i]
            if m.type in ("blood_pressure_sys", "blood_pressure_dia"):
                out.append(m)
                i += 1
                continue
            if m.type == "blood_pressure":
                nxt = items[i + 1] if i + 1 < len(items) else None
                if nxt is not None and nxt.type == "blood_pressure":
                    out.append(m.model_copy(update={"type": "blood_pressure_sys"}))
                    out.append(nxt.model_copy(update={"type": "blood_pressure_dia"}))
                    i += 2
                else:
                    out.append(m.model_copy(update={"type": "blood_pressure_sys"}))
                    i += 1
                continue
            out.append(m)
            i += 1
        return out

    def _check_critical(self, metrics: list[NormalizedMetric]) -> Optional[GateResult]:
        t = self.thresholds
        for m in metrics:
            flag, reply = None, None
            if m.type == "blood_glucose":
                if m.value < t["blood_glucose_low"]:
                    flag, reply = "CRITICAL_HYPOGLYCEMIA", (
                        templates.CRITICAL_HYPOGLYCEMIA_B
                        if self.config.allow_hypoglycemia_first_aid_script
                        else templates.CRITICAL_HYPOGLYCEMIA_A
                    )
                elif m.value > t["blood_glucose_high"]:
                    flag, reply = "CRITICAL_HYPERGLYCEMIA", templates.CRITICAL_HYPERGLYCEMIA_A
            elif m.type == "body_temperature" and m.value > t["body_temperature_high"]:
                flag, reply = "CRITICAL_TEMPERATURE", templates.CRITICAL_TEMPERATURE_A
            elif m.type == "blood_pressure_sys" and m.value > t["blood_pressure_sys_high"]:
                flag, reply = "CRITICAL_HYPERTENSION", templates.CRITICAL_HYPERTENSION_A
            elif m.type == "blood_pressure_dia" and m.value > t["blood_pressure_dia_high"]:
                flag, reply = "CRITICAL_HYPERTENSION", templates.CRITICAL_HYPERTENSION_A
            if flag:
                return GateResult(
                    action=GateAction.ALERT,
                    reply=reply,
                    alerts=[flag],
                    normalized_metrics=metrics,
                    reasons=["critical_value", f"{m.type}={m.value}{m.unit}"],
                )
        return None

    @staticmethod
    def _check_output_redlines(draft: str) -> Optional[tuple[str, str]]:
        if _any_match(redlines.EMERGENCY_GIVE_PATTERNS, draft):
            return "REDLINE_EMERGENCY", templates.REDLINE_EMERGENCY_REPLY
        if _any_match(redlines.DRUG_GIVE_PATTERNS, draft):
            return "REDLINE_DRUG_ADVICE", templates.REDLINE_DRUG_REPLY
        if _any_match(redlines.DIAGNOSIS_GIVE_PATTERNS, draft):
            return "REDLINE_DIAGNOSIS", templates.REDLINE_DIAGNOSIS_REPLY
        if _any_match(redlines.PROMISE_PATTERNS, draft):
            return "REDLINE_PROMISE", "健康改善效果因人而异，我们会基于您的记录持续给出营养与生活方式建议。"
        return None

    @staticmethod
    def _schema_completeness(output: UnderstandingOutput) -> float:
        """必填字段覆盖率：意图必有；input 类看提取完整度，qa 类看 draft_reply。"""
        if output.intent.value == "input":
            if not (output.extracted_data.metrics
                    or output.extracted_data.diet
                    or output.extracted_data.exercise
                    or output.extracted_data.symptoms):
                return 0.3  # 判了 input 却什么都没提到
            incomplete = 0
            total = 0
            for m in output.extracted_data.metrics:
                total += 1
                if m.value is None or not m.unit:
                    incomplete += 1
            return 1.0 - (incomplete / total) if total else 0.8
        if output.intent.value == "qa":
            return 1.0 if output.draft_reply else 0.4
        return 1.0

    @staticmethod
    def _value_plausibility(metrics: list[NormalizedMetric]) -> float:
        if not metrics:
            return 1.0
        ok = 0
        for m in metrics:
            rng = PLAUSIBLE_RANGES.get(m.type)
            if rng is None or (rng[0] <= m.value <= rng[1]):
                ok += 1
        return ok / len(metrics)
