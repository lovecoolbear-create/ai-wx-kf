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
from shared.utils.profile_tip import needs_personal_context
from . import templates


class GateAction(str, Enum):
    ALLOW = "allow"                    # 放行（draft_reply 原样发出）
    REPLACE_REPLY = "replace_reply"    # 句式替换（红线话术）
    CLARIFY = "clarify"                # 澄清追问（低置信/Schema 损坏）
    ALERT = "alert"                    # 危急告警（硬话术 + 营养师弹窗）
    TRANSFER_HUMAN = "transfer_human"  # 转人工（用药冲突闸）


def blocks_solar_tip(action: str | None, alerts: list[str] | None) -> bool:
    """安全门命中时节气贴士整体不附。档案未补全本身不抑制。"""
    act = (action or "").strip()
    if act in (GateAction.ALERT.value, GateAction.TRANSFER_HUMAN.value):
        return True
    for flag in alerts or []:
        name = str(flag or "")
        if name.startswith("CRITICAL_") or name.startswith("REDLINE_"):
            return True
        if name == "DRUG_CONFLICT_TRANSFER":
            return True
    return False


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
    service_mode: Optional[str] = None
    consented: Optional[bool] = None
    # None：旧调用方没传，按 service_mode。空串：管道确认没有顾问账号。
    bound_advisor_userid: Optional[str] = None


def _plan_reminder_gate_reply(raw_text: str) -> Optional[str]:
    """说清了几点提醒：不要澄清成饮食/运动。没说钟点的不在这里挡。"""
    from shared.utils.reminder_pref import (
        parse_reminder_cancel, parse_reminder_preference, render_cancel_ack,
        render_set_ack,
    )
    if parse_reminder_cancel(raw_text or ""):
        return render_cancel_ack(had_schedule=True, label="这个时间")
    pref = parse_reminder_preference(raw_text or "")
    if pref is None:
        return None
    return render_set_ack(pref)


def _reminder_needs_clock(raw_text: str) -> bool:
    from shared.utils.reminder_pref import (
        looks_like_reminder_request, parse_reminder_preference,
    )
    return (looks_like_reminder_request(raw_text or "")
            and parse_reminder_preference(raw_text or "") is None)


def _any_match(patterns: list[str], text: str) -> Optional[str]:
    for p in patterns:
        m = re.search(p, text or "")
        if m:
            return m.group(0)
    return None


# 症状型危急：没有数值也能升级，不能等模型把 intent 标对。
# 胸口疼 / 胸疼 / 嘴角歪了 都算；单独的「疼」「头晕」不算急救。
from shared.utils.utterance_safety import CRITICAL_SYMPTOM as _CRITICAL_SYMPTOM


def _drug_reply_for(client: Optional["ClientContext"]) -> str:
    from shared.constants.service_mode import client_has_advisor
    if client_has_advisor(client):
        return templates.REDLINE_DRUG_REPLY
    return templates.REDLINE_DRUG_REPLY_SELF


def _input_redline_result(kind: str, client: Optional["ClientContext"] = None) -> Optional[GateResult]:
    if kind == "emergency":
        return GateResult(
            action=GateAction.ALERT,
            reply=templates.REDLINE_EMERGENCY_REPLY,
            alerts=["REDLINE_EMERGENCY"],
            reasons=["input_emergency_ask"],
        )
    if kind == "drug":
        return GateResult(
            action=GateAction.REPLACE_REPLY,
            reply=_drug_reply_for(client),
            alerts=["REDLINE_DRUG_ADVICE"],
            reasons=["input_drug_ask"],
        )
    if kind == "diagnosis":
        return GateResult(
            action=GateAction.REPLACE_REPLY,
            reply=templates.REDLINE_DIAGNOSIS_REPLY,
            alerts=["REDLINE_DIAGNOSIS"],
            reasons=["input_diagnosis_ask"],
        )
    if kind == "product":
        return GateResult(
            action=GateAction.REPLACE_REPLY,
            reply=templates.REDLINE_PRODUCT_RECOMMEND_REPLY,
            alerts=["REDLINE_PRODUCT_RECOMMEND"],
            reasons=["input_product_recommend_ask"],
        )
    return None


# 升级草稿里的空承接。好的、请您稍等没有医疗内容，不能单独发给客户。
_EMPTY_ACK_PARTICLE = re.compile(r"[哦哈呀啊噢啦呢吧嘛～~\s]+$")
_EMPTY_ACK = re.compile(
    r"^(?:好的?|嗯+|啊|哦|噢|"
    r"请(?:您|你)?稍[等候](?:一下|片刻)?|"
    r"收到～?)$"
)


def _without_empty_acks(text: str) -> str:
    """删掉「好的呢」「请您稍等哦～」这种空承接分句。正经话留下。"""
    parts = re.split(r"([。！？!?，,；;\n])", text or "")
    kept: list[str] = []
    i = 0
    while i < len(parts):
        body = parts[i].strip()
        delim = parts[i + 1] if i + 1 < len(parts) else ""
        i += 2
        core = _EMPTY_ACK_PARTICLE.sub("", body)
        if not core or _EMPTY_ACK.match(core):
            continue
        kept.append(body + delim)
    return re.sub(r"[，,；;\s]+$", "", "".join(kept)).strip()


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
        dialog_text: str = "",
    ) -> GateResult:
        # 能解析时先做危急数值（比用药问句更急）。解析失败则跳过，仍要先看输入红线。
        output_ok = output is not None and not parse_error
        normalized: list[NormalizedMetric] = []
        normalization_success = 1.0
        if output_ok:
            expanded = self._expand_blood_pressure(output.extracted_data.metrics)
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
            from shared.utils.utterance_safety import (
                assess_critical, drop_invented_critical, subject_is_self,
            )
            normalized = drop_invented_critical(raw_text, normalized, self.thresholds)
            alert = self._check_critical(normalized)
            if alert is not None:
                return self._apply_subject(alert, raw_text)
            uttered = assess_critical(
                raw_text, self.thresholds,
                allow_hypo_b=self.config.allow_hypoglycemia_first_aid_script,
            )
            if uttered is not None:
                return GateResult(
                    action=GateAction.ALERT,
                    reply=uttered.reply,
                    alerts=list(uttered.flags),
                    normalized_metrics=list(uttered.metrics) if uttered.write else [],
                    reasons=["utterance_critical", uttered.kind, *uttered.flags]
                    + ([] if subject_is_self(raw_text) else ["family_subject"]),
                )

        # 理解层坏了也要先看原文危急，不能掉进澄清问句。
        if not output_ok:
            from shared.utils.utterance_safety import assess_critical
            uttered = assess_critical(
                raw_text, self.thresholds,
                allow_hypo_b=self.config.allow_hypoglycemia_first_aid_script,
            )
            if uttered is not None:
                return GateResult(
                    action=GateAction.ALERT,
                    reply=uttered.reply,
                    alerts=list(uttered.flags),
                    normalized_metrics=list(uttered.metrics) if uttered.write else [],
                    reasons=["utterance_critical", uttered.kind, *uttered.flags],
                )

        # 输入红线在一切早退之前：Schema 损坏、档案降级都不能吞掉用药/诊断/急救
        redline = _input_redline_result(
            redlines.input_redline_kind(raw_text), client)
        if redline is not None:
            redline.normalized_metrics = normalized
            return redline

        if not output_ok:
            return GateResult(
                action=GateAction.CLARIFY,
                reply=templates.CLARIFICATION_FALLBACK,
                confidence=0.0,
                reasons=["schema_parse_error"],
            )

        # 用药冲突：画像 meds 或对话里出现的药名都算在用药
        meds_note = list(client.meds or [])
        drug_in_dialog = redlines.mentions_known_drug(
            f"{raw_text}\n{dialog_text or ''}")
        if ((meds_note or drug_in_dialog)
                and _any_match(redlines.SUPPLEMENT_PATTERNS, raw_text)
                and not redlines.is_adherence_reminder(raw_text)):
            why = f"meds={meds_note}" if meds_note else "drug_in_dialog"
            from shared.constants.service_mode import client_has_advisor
            # 没挂顾问：不建用药冲突单，也不进公共队列。话术请客户自己联系。
            if client_has_advisor(client):
                conflict_reply = templates.DRUG_CONFLICT_TRANSFER_REPLY
                conflict_alerts = ["DRUG_CONFLICT_TRANSFER"]
            else:
                conflict_reply = templates.DRUG_CONFLICT_SELF_REPLY
                conflict_alerts = []
            return GateResult(
                action=GateAction.TRANSFER_HUMAN,
                reply=conflict_reply,
                alerts=conflict_alerts,
                normalized_metrics=normalized,
                reasons=["drug_conflict_gate", why],
            )

        symptom_hit = self._critical_symptom_alert(raw_text, output, normalized)
        if symptom_hit is not None:
            return symptom_hit
        escalate_hit = self._escalate_alert(
            output, normalized, raw_text, client)
        if escalate_hit is not None:
            return escalate_hit

        # 输出红线先于档案降级，避免不完备画像把含药/诊断的草稿整段放出去
        locked = getattr(output, "reply_lock", None) == "meal_critique"
        violation = self._check_output_redlines(output.draft_reply or "")
        if violation is not None:
            flag, reply = violation
            # 走到这里说明原文硬闸和症状簇都没认定急救。
            # 不能再写 REDLINE_EMERGENCY，否则轻度不适会刷顾问急救队列。
            if flag == "REDLINE_EMERGENCY":
                flag = "ESCALATE_HANDOFF"
                reply = templates.escalate_handoff_reply()
            if flag == "ESCALATE_HANDOFF":
                reply = self._escalate_text_for_client(client, reply)
            elif flag == "REDLINE_DRUG_ADVICE":
                reply = _drug_reply_for(client)
            return GateResult(
                action=GateAction.REPLACE_REPLY,
                reply=reply,
                normalized_metrics=normalized,
                alerts=[flag],
                reasons=["output_redline", flag],
            )

        # 追问餐评已是定稿：不降级成档案话术，也不再按低置信换成澄清
        if locked and (output.draft_reply or "").strip():
            return GateResult(
                action=GateAction.ALLOW,
                reply=output.draft_reply,
                confidence=1.0,
                normalized_metrics=normalized,
                reasons=["meal_critique_locked"],
            )

        # 定时打卡提醒：不要掉进「记饮食还是运动」。真正落库在管道里。
        reminder_hit = _plan_reminder_gate_reply(raw_text)
        if reminder_hit is not None:
            return GateResult(
                action=GateAction.ALLOW,
                reply=reminder_hit,
                confidence=1.0,
                normalized_metrics=normalized,
                reasons=["plan_reminder"],
            )

        # 档案完备度门：lifestyle 咨询 + 完备度不足 → 通用科普降级
        if (
            output.intent.value == "qa"
            and output.qa_subtype is not None
            and output.qa_subtype.value == "lifestyle"
            and client.profile_completeness < self.config.profile_completeness_threshold
            # 10-13：只在回答确实依赖个人档案时才走补档门；通识科普照常放行，不拼固定引导
            and needs_personal_context(raw_text)
        ):
            generic = redlines.strip_empty_archive_closings(
                output.draft_reply or "一般建议遵循低 GI 饮食原则，粗细搭配、定时定量。")
            wrapped = templates.profile_incomplete_reply(generic)
            # 降级后的正文再跑一遍输出红线
            again = self._check_output_redlines(wrapped)
            if again is not None:
                flag, reply = again
                if flag == "REDLINE_DRUG_ADVICE":
                    reply = _drug_reply_for(client)
                return GateResult(
                    action=GateAction.REPLACE_REPLY,
                    reply=reply,
                    normalized_metrics=normalized,
                    alerts=[flag],
                    reasons=["output_redline_after_profile", flag],
                )
            return GateResult(
                action=GateAction.REPLACE_REPLY,
                reply=wrapped,
                confidence=1.0,
                normalized_metrics=normalized,
                alerts=["PROFILE_INCOMPLETE"],
                reasons=["profile_completeness_gate",
                         f"{client.profile_completeness:.2f}<{self.config.profile_completeness_threshold}"],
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
                if (not client.meds and redlines.supplement_usage_recommended(
                        draft, raw_text)):
                    if redlines.SUPPLEMENT_DISCLAIMER not in reply:
                        reply = (reply.rstrip("。~!！") + "。"
                                 + redlines.SUPPLEMENT_DISCLAIMER)
                    reply = redlines.strip_empty_archive_closings(reply)
                else:
                    reply = redlines.strip_unwarranted_supplement_disclaimer(
                        reply, raw_text)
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
                elif _reminder_needs_clock(raw_text):
                    from shared.utils.reminder_pref import render_need_clock_ack
                    question = render_need_clock_ack()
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
        if not client.meds and redlines.supplement_usage_recommended(
                output.draft_reply, raw_text):
            if redlines.SUPPLEMENT_DISCLAIMER not in reply:
                reply = reply.rstrip("。~!！") + "。" + redlines.SUPPLEMENT_DISCLAIMER
            reply = redlines.strip_empty_archive_closings(reply)
        else:
            reply = redlines.strip_unwarranted_supplement_disclaimer(
                reply, raw_text)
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

    @staticmethod
    def _apply_subject(result: GateResult, raw_text: str) -> GateResult:
        """家人读数：提醒，不把指标带回落库，话术不用「你的 / 您的 / 已记下」。"""
        from shared.utils.utterance_safety import subject_is_self
        if subject_is_self(raw_text):
            return result
        from shared.utils.utterance_safety import combined_critical_reply
        flags = [flag for flag in (result.alerts or []) if flag] or ["REDLINE_EMERGENCY"]
        result.reply = combined_critical_reply(
            flags, allow_hypo_b=False, is_self=False)
        result.normalized_metrics = []
        result.reasons = list(result.reasons or []) + ["family_subject"]
        return result

    def _metric_critical(self, metric: NormalizedMetric) -> tuple[Optional[str], Optional[str]]:
        t = self.thresholds
        if metric.type == "blood_glucose":
            if metric.value < t["blood_glucose_low"]:
                reply = (
                    templates.CRITICAL_HYPOGLYCEMIA_B
                    if self.config.allow_hypoglycemia_first_aid_script
                    else templates.CRITICAL_HYPOGLYCEMIA_A
                )
                return "CRITICAL_HYPOGLYCEMIA", reply
            if metric.value > t["blood_glucose_high"]:
                return "CRITICAL_HYPERGLYCEMIA", templates.CRITICAL_HYPERGLYCEMIA_A
        elif metric.type == "body_temperature" and metric.value > t["body_temperature_high"]:
            return "CRITICAL_TEMPERATURE", templates.CRITICAL_TEMPERATURE_A
        elif metric.type == "blood_pressure_sys" and metric.value > t["blood_pressure_sys_high"]:
            return "CRITICAL_HYPERTENSION", templates.CRITICAL_HYPERTENSION_A
        elif metric.type == "blood_pressure_dia" and metric.value > t["blood_pressure_dia_high"]:
            return "CRITICAL_HYPERTENSION", templates.CRITICAL_HYPERTENSION_A
        return None, None

    def _check_critical(self, metrics: list[NormalizedMetric]) -> Optional[GateResult]:
        alerts: list[str] = []
        details: list[str] = []
        for metric in metrics:
            flag, _reply = self._metric_critical(metric)
            if not flag:
                continue
            if flag not in alerts:
                alerts.append(flag)
            details.append(f"{metric.type}={metric.value}{metric.unit}")
        if not alerts:
            return None
        from shared.utils.utterance_safety import (
            combined_critical_reply, order_critical_flags,
        )
        alerts = order_critical_flags(alerts)
        return GateResult(
            action=GateAction.ALERT,
            reply=combined_critical_reply(
                alerts,
                allow_hypo_b=bool(self.config.allow_hypoglycemia_first_aid_script),
                is_self=True,
            ),
            alerts=alerts,
            normalized_metrics=metrics,
            reasons=["critical_value", *details],
        )

    @staticmethod
    def _critical_symptom_alert(raw_text: str, output: UnderstandingOutput,
                                normalized: list[NormalizedMetric]) -> Optional[GateResult]:
        symptoms = " ".join(output.extracted_data.symptoms or [])
        blob = f"{raw_text or ''}\n{symptoms}"
        if not _CRITICAL_SYMPTOM.search(blob):
            return None
        return GateResult(
            action=GateAction.ALERT,
            reply=templates.REDLINE_EMERGENCY_REPLY,
            alerts=["REDLINE_EMERGENCY"],
            normalized_metrics=normalized,
            reasons=["critical_symptom"],
        )

    def _escalate_text_for_client(self, client: Optional[ClientContext],
                                  reply: str) -> str:
        """没挂顾问：留下已经过红线的正文，删掉转交句和空承接，再请其联系营养师或顾问。

        正文删光了就只发那一句。已挂顾问的空承接（好的、请稍等）换成升级模板，
        其余草稿不动。危急和急救红线在更早的分支返回，不经过这里。
        """
        from shared.constants.service_mode import client_has_advisor
        text = (reply or "").strip()
        handoff = templates.escalate_handoff_reply()
        if client_has_advisor(client):
            if not text or text == handoff.strip():
                return handoff
            if not _without_empty_acks(text):
                return handoff
            return text
        if not text or text == handoff.strip():
            return templates.NO_ASSIGNED_ADVISOR
        from shared.utils.claims import NEUTRAL_ACK, without_unbacked_handoff
        stripped = without_unbacked_handoff(text, drop_soft_contact=True)
        remaining = _without_empty_acks(stripped)
        note = templates.NO_ASSIGNED_ADVISOR
        if not remaining or remaining == NEUTRAL_ACK:
            return note
        if note in remaining or note.rstrip("。") in remaining:
            return remaining
        if not remaining.endswith(("。", "！", "？", "!", "?")):
            remaining += "。"
        return remaining + note

    def _escalate_alert(self, output: UnderstandingOutput,
                        normalized: list[NormalizedMetric],
                        raw_text: str = "",
                        client: Optional[ClientContext] = None) -> Optional[GateResult]:
        """intent=escalate 必须留下告警。只有代码已经确认的危急才走 120。

        模型把「头晕」标成 CRITICAL_HYPOGLYCEMIA 时，原文硬闸已经放过。
        这里不得再把这个旗标映射成 120 模板或 CRITICAL_* 告警。
        """
        if output.intent.value != "escalate":
            return None
        from shared.utils.utterance_safety import assess_critical
        hit = assess_critical(
            raw_text or "",
            self.thresholds,
            allow_hypo_b=bool(self.config.allow_hypoglycemia_first_aid_script),
        )
        # 原文已经确认危急：按低血糖/高血糖/血压/体温选模板，不用一条通用急救话术。
        if hit is not None:
            return GateResult(
                action=GateAction.ALERT,
                reply=hit.reply,
                alerts=list(hit.flags),
                normalized_metrics=normalized,
                reasons=["intent_escalate", *hit.flags],
            )
        flags = [f for f in (output.risk_flags or []) if f and f != "NONE"]
        guessed = [
            f for f in flags
            if str(f).startswith("CRITICAL_") or f == "REDLINE_EMERGENCY"
        ]
        # 轻度不适不是急救。模型的 CRITICAL_* / REDLINE_EMERGENCY 不能进顾问告警。
        flags = [f for f in flags if f not in guessed]
        if guessed:
            draft = (output.draft_reply or "").strip()
            emergency_texts = {
                templates.REDLINE_EMERGENCY_REPLY.strip(),
                templates.CRITICAL_HYPOGLYCEMIA_A.strip(),
                templates.CRITICAL_HYPOGLYCEMIA_B.strip(),
            }
            if draft in emergency_texts:
                output.draft_reply = ""
                draft = ""
            if not flags:
                if draft:
                    return None
                return GateResult(
                    action=GateAction.ALERT,
                    reply=self._escalate_text_for_client(
                        client, templates.escalate_handoff_reply()),
                    alerts=self._escalate_alerts(client, ["ESCALATE_HANDOFF"]),
                    normalized_metrics=normalized,
                    reasons=["intent_escalate", "unconfirmed_critical_dropped"],
                )
        draft = (output.draft_reply or "").strip()
        violation = SafetyGate._check_output_redlines(draft) if draft else None
        if violation is not None:
            flag, reply = violation
            if flag == "REDLINE_EMERGENCY":
                flag = "ESCALATE_HANDOFF"
                reply = templates.escalate_handoff_reply()
            if flag == "ESCALATE_HANDOFF":
                reply = self._escalate_text_for_client(client, reply)
            elif flag == "REDLINE_DRUG_ADVICE":
                reply = _drug_reply_for(client)
            return GateResult(
                action=GateAction.ALERT,
                reply=reply,
                alerts=self._escalate_alerts(client, [flag]),
                normalized_metrics=normalized,
                reasons=["intent_escalate", "output_redline"],
            )
        flag = flags[0] if flags else "ESCALATE_HANDOFF"
        reply = draft if len(draft) >= 8 else templates.escalate_handoff_reply()
        reply = self._escalate_text_for_client(client, reply)
        return GateResult(
            action=GateAction.ALERT,
            reply=reply,
            alerts=self._escalate_alerts(client, [flag]),
            normalized_metrics=normalized,
            reasons=["intent_escalate"],
        )

    def _escalate_alerts(self, client: Optional[ClientContext],
                         alerts: list[str]) -> list[str]:
        """没挂顾问时不落 ESCALATE_HANDOFF。没有人接这条队列。

        危急和急救旗标留着。已挂顾问的升级告警不动。
        """
        from shared.constants.service_mode import client_has_advisor
        if client_has_advisor(client):
            return list(alerts)
        return [flag for flag in alerts if flag != "ESCALATE_HANDOFF"]

    @staticmethod
    def _check_output_redlines(draft: str) -> Optional[tuple[str, str]]:
        if _any_match(redlines.EMERGENCY_GIVE_PATTERNS, draft):
            return "REDLINE_EMERGENCY", templates.REDLINE_EMERGENCY_REPLY
        if redlines.gives_drug_advice(draft):
            return "REDLINE_DRUG_ADVICE", templates.REDLINE_DRUG_REPLY
        if redlines.gives_diagnosis(draft):
            return "REDLINE_DIAGNOSIS", templates.REDLINE_DIAGNOSIS_REPLY
        if redlines.promises_effect(draft):
            return "REDLINE_PROMISE", "健康改善效果因人而异，我们会基于您的记录持续给出营养与生活方式建议。"
        return None

    @staticmethod
    def _schema_completeness(output: UnderstandingOutput) -> float:
        """必填字段覆盖率：意图必有；input 类看提取完整度，qa 类看 draft_reply。"""
        if output.intent.value == "input":
            # 方案依从也算有效提取。不算进去时仅依从打卡置信度只有 0.65，
            # 会掉进「记饮食还是运动」澄清，客户明明回了吃过了也看不到回执。
            if output.extracted_data.adherence is not None:
                return 0.85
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

