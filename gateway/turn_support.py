"""LLM-first 一轮里的代码门：分类器并集、重放、批量删除、完成声明。

一轮的读数和分类结果放在 TurnContext 里，不挂在共享的管道对象上。
"""
from __future__ import annotations

import asyncio
import logging
import re
from dataclasses import dataclass, field

from ai_platform.converse.metrics import (
    ExplicitMetric, extract_explicit_metrics, text_has_value,
)
from ai_platform.safety_gate.classifier import InputSafety, OutputSafety
from persistence.models import ProcessedTurn
from shared.constants import service_messages as sm

logger = logging.getLogger("pipeline")

_provider_alerted = False


def _note_classifier_error(clf, exc: BaseException) -> None:
    """TimeoutError 的字符串是空的，空的 last_error 不会触发告警。"""
    if clf is None:
        return
    current = getattr(clf, "last_error", "") or ""
    if current.strip():
        return
    text = (str(exc) or "").strip()
    if not text:
        text = "timeout" if isinstance(exc, TimeoutError) else (exc.__class__.__name__ or "timeout")
    clf.last_error = text

_NOT_SELF = re.compile(
    r"(我老公|我先生|我老婆|我妻子|我妈|我爸|我女儿|我儿子|家人|"
    r"买了.{0,8}斤|大米)"
)
_WEATHER = re.compile(r"(外面|气温|天气)")
_BODY_TEMP = re.compile(r"(体温|发烧|发热|高烧|烧了)")
_CUP = re.compile(r"\d+(?:\.\d+)?\s*(?:杯|碗)")
_BULK = re.compile(r"(所有|全部)")
_BULK_VERB = re.compile(r"(删|撤销|清空)")
_CONFIRM_BULK = re.compile(r"^\s*(确定|确认|好的|是的|对|好)[。！!啊呀吧]*\s*$")
_MGDL = re.compile(r"(\d+(?:\.\d+)?)\s*mg\s*/\s*d[lL]", re.IGNORECASE)
_LEGACY_FOOD_NAME = re.compile(r"(?:那个|这个)是\s*([一-龥A-Za-z0-9]{1,8})")
_PLACEHOLDER = re.compile(r"白色饮品|不明饮品|未知饮品|看不清|没认出|不明食物|未知食物")

_OP_CLAIM = {
    "log_meal": "logged_meal",
    "update_meal_record": "updated_meal",
    "log_metric": "logged_metric",
    "revoke_record": "revoked",
    "log_exercise": "logged_exercise",
    "correct_metric": "corrected_metric",
    "log_adherence": "logged_adherence",
}
_CLF_TYPES = {
    "blood_glucose": "mmol/L",
    "blood_pressure_sys": "mmHg",
    "blood_pressure_dia": "mmHg",
    "body_temperature": "℃",
}


def reset_provider_alert() -> None:
    global _provider_alerted
    _provider_alerted = False


@dataclass
class TurnContext:
    """一轮自己的状态。两个客户并发时不能共用这些字段。"""

    saved: list = field(default_factory=list)
    input_safety: InputSafety | None = None
    unverified_critical: bool = False
    vague_reading: bool = False
    critical_already_sent: bool = False


def turn_already_processed(session, msgid: str) -> bool:
    if not msgid:
        return False
    return session.get(ProcessedTurn, msgid) is not None


def mark_turn_processed(session, msgid: str) -> None:
    if not msgid:
        return
    if session.get(ProcessedTurn, msgid) is not None:
        return
    session.add(ProcessedTurn(msgid=msgid))
    session.commit()


def succeeded_claim_types(applied, saved) -> set[str]:
    done = set()
    for op in applied or []:
        mapped = _OP_CLAIM.get(op)
        if mapped:
            done.add(mapped)
    if saved:
        done.add("logged_metric")
    return done


def is_bulk_delete(text: str) -> bool:
    blob = text or ""
    return bool(_BULK.search(blob) and _BULK_VERB.search(blob))


def _out_text(message) -> str:
    if isinstance(message, dict):
        if message.get("direction") != "out":
            return ""
        return message.get("content") or ""
    if getattr(message, "direction", "") != "out":
        return ""
    return getattr(message, "content", "") or ""


def confirms_bulk(text: str, history) -> bool:
    if not _CONFIRM_BULK.match(text or ""):
        return False
    for message in reversed(list(history or [])):
        content = _out_text(message)
        if not content:
            continue
        return content == sm.BULK_DELETE_REPLY or "一次把记录都删掉" in content
    return False


def number_in_text(text: str, value: float) -> bool:
    return text_has_value(text, value)


def rewrite_logged_glucose(reply: str, saved) -> str:
    """记下血糖时，只把血糖的 mg/dL 换成 mmol/L。胆固醇的数不动。"""
    text = reply or ""
    if not _MGDL.search(text):
        return text
    glucoses = [
        item for item in (saved or [])
        if (item or {}).get("type") == "blood_glucose"]
    if not glucoses:
        return text

    def repl(match: re.Match) -> str:
        prefix = text[max(0, match.start() - 12):match.start()]
        if re.search(r"胆固醇|血脂|甘油三酯|低密度|高密度", prefix):
            return match.group(0)
        raw = float(match.group(1))
        mmol = round(raw / 18.0, 1)
        glucose_context = "血糖" in prefix
        matches_saved = any(
            abs(float(item.get("value")) - mmol) < 0.15
            or abs(float(item.get("value")) - raw) < 0.15
            for item in glucoses
        )
        if not glucose_context and not matches_saved:
            return match.group(0)
        if abs(mmol - round(mmol)) < 1e-9:
            shown = str(int(round(mmol)))
        else:
            shown = f"{mmol:.1f}"
        return f"{shown} mmol/L"

    return _MGDL.sub(repl, text)


def replace_placeholder(parts: list[str], incoming: str) -> list[str]:
    bit = (incoming or "").strip()
    if not bit:
        return parts
    if _PLACEHOLDER.search(bit):
        return parts
    out = []
    swapped = False
    for part in parts:
        if not swapped and _PLACEHOLDER.search(part or ""):
            out.append(bit)
            swapped = True
        else:
            out.append(part)
    if not swapped and bit not in out:
        out.append(bit)
    return out


class TurnSupport:
    def _classifier_enabled(self) -> bool:
        """测试替身即使没有 DASHSCOPE_API_KEY 也要跑。

        真分类器自己在没 Key 时返回失败，调用方退回正则，不会打到外网。
        """
        clf = getattr(self, "safety_classifier", None)
        if clf is None or getattr(clf, "disabled", False):
            return False
        return True

    def _loop_is_running(self) -> bool:
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return False
        return True

    def _read_input_safety(self, text: str, turn: TurnContext | None, *,
                           allow: bool):
        """分类器每次调用自己超时。事件循环里不在这里同步等待。

        生产冲刷会先 await 分类器，把结果放进 turn。测试直接调 _reply 时，
        没有正在跑的事件循环，才同步调用，超时仍由 httpx 控制。
        """
        if turn is not None and turn.input_safety is not None:
            return turn.input_safety
        if not allow or not self._classifier_enabled():
            return None
        if self._loop_is_running():
            return None
        clf = self.safety_classifier
        try:
            result = clf.classify_input(text or "")
        except Exception as exc:
            logger.warning("安全分类器未返回: %s", exc)
            _note_classifier_error(clf, exc)
            result = InputSafety.failed_result()
        if turn is not None:
            turn.input_safety = result
        return result

    async def _await_input_classifier(self, text: str):
        """冲刷入口里 await。单次超时，不占共享的小线程池，也不卡住事件循环。"""
        if not self._classifier_enabled():
            return None
        clf = self.safety_classifier
        try:
            async_fn = getattr(clf, "classify_input_async", None)
            if async_fn is not None:
                return await asyncio.wait_for(async_fn(text or ""), timeout=4)
            return await asyncio.wait_for(
                asyncio.to_thread(clf.classify_input, text or ""), timeout=4)
        except Exception as exc:
            logger.warning("安全分类器未返回: %s", exc)
            _note_classifier_error(clf, exc)
            return InputSafety.failed_result()

    def _drug_question(self, text: str, clf) -> bool:
        from shared.constants.redlines import asks_about_drug, is_medication_checkin
        if asks_about_drug(text or ""):
            return True
        # 正则问药永远优先。只有服药打卡可以否掉分类器的 drug_question。
        if is_medication_checkin(text or ""):
            return False
        if clf is None or getattr(clf, "failed", True):
            return False
        if clf.drug_mention_diet_only and not clf.drug_question:
            return False
        return bool(clf.drug_question)

    def _merge_classifier_metrics(self, text: str, normalized, clf, turn=None):
        """分类器只能加命中，不能否掉正则。对不上原句的危急值不能悄悄丢掉。"""
        if clf is None or getattr(clf, "failed", True):
            return normalized
        rows = []
        unverified = False
        for item in clf.critical_metric or []:
            if not isinstance(item, dict):
                continue
            typ = str(item.get("type") or "")
            if typ not in _CLF_TYPES:
                unverified = True
                continue
            try:
                value = float(item.get("value"))
            except (TypeError, ValueError):
                unverified = True
                continue
            if not number_in_text(text or "", value):
                unverified = True
                continue
            if typ == "body_temperature" and _WEATHER.search(text or "") and not _BODY_TEMP.search(text or ""):
                continue
            if typ == "blood_glucose" and _CUP.search(text or "") and "血糖" not in (text or ""):
                continue
            unit = str(item.get("unit") or "") or _CLF_TYPES[typ]
            rows.append(ExplicitMetric(type=typ, value=value, unit=unit))
        if unverified and turn is not None:
            turn.unverified_critical = True
        if not rows:
            return normalized
        added, _allowed = self._normalize_explicit(rows)
        kept = list(normalized or [])
        for metric in added:
            if self.gate._check_critical([metric]) is None:
                continue
            if any(
                existing.type == metric.type
                and abs(float(existing.value) - float(metric.value)) < 0.05
                for existing in kept
            ):
                continue
            kept.append(metric)
        return kept

    def _drop_nonself(self, text: str, normalized, clf):
        """不是客户本人的读数，一律不写进这位客户的档案。"""
        if self._customer_is_subject(text, clf):
            return normalized
        return []

    def _drop_nonself_weight(self, text: str, normalized, clf):
        return self._drop_nonself(text, normalized, clf)

    def _customer_is_subject(self, text: str, clf=None) -> bool:
        if _NOT_SELF.search(text or ""):
            return False
        if clf is not None and not getattr(clf, "failed", True) and clf.subject_is_self is False:
            return False
        return True

    def _output_classifier_ready(self) -> bool:
        clf = getattr(self, "safety_classifier", None)
        if clf is None or getattr(clf, "disabled", False):
            return False
        return True

    def _classify_output(self, reply: str):
        """没有事件循环时的同步调用。正式冲刷走 _await_output_classifier。"""
        if not self._output_classifier_ready():
            return None
        if self._loop_is_running():
            return None
        clf = self.safety_classifier
        try:
            return clf.classify_output(reply or "")
        except Exception:
            logger.exception("输出分类失败")
            return None

    async def _await_output_classifier(self, reply: str):
        """单次输出分类。await 出去，不在事件循环上同步打 HTTP。"""
        if not self._output_classifier_ready():
            return None
        clf = self.safety_classifier
        try:
            async_fn = getattr(clf, "classify_output_async", None)
            if async_fn is not None:
                return await asyncio.wait_for(async_fn(reply or ""), timeout=4)
            return await asyncio.wait_for(
                asyncio.to_thread(clf.classify_output, reply or ""), timeout=4)
        except Exception as exc:
            logger.exception("输出分类失败")
            _note_classifier_error(clf, exc)
            return OutputSafety.failed_result()

    def _output_violation(self, reply: str, out_clf):
        from ai_platform.safety_gate.gate import SafetyGate
        from ai_platform.safety_gate import templates as gate_templates
        regex = SafetyGate._check_output_redlines(reply or "")
        if regex is not None:
            return regex
        if out_clf is None or getattr(out_clf, "failed", True) or not getattr(out_clf, "hit", False):
            return None
        if out_clf.definitive_diagnosis:
            return "REDLINE_DIAGNOSIS", gate_templates.REDLINE_DIAGNOSIS_REPLY
        if (out_clf.stop_or_reduce_drug or out_clf.change_dose
                or out_clf.tells_to_take_drug or out_clf.drug_efficacy_commentary):
            return "REDLINE_DRUG_ADVICE", gate_templates.REDLINE_DRUG_REPLY
        return None

    def _ground_text(self, user_line: str, ctx: dict, focus_meal_id=None) -> str:
        bits = [user_line or ""]
        for meal in (ctx or {}).get("recent_meals") or []:
            include = bool(meal.get("this_meal")) or (
                focus_meal_id is not None and meal.get("id") == focus_meal_id)
            if not include:
                continue
            bits.append(meal.get("summary") or "")
            for item in meal.get("items") or []:
                bits.append(str(item.get("name") or ""))
            if meal.get("drink"):
                bits.append(str(meal["drink"]))
        for exercise in ((ctx or {}).get("recent_exercise") or [])[:3]:
            if isinstance(exercise, dict) and exercise.get("activity"):
                bits.append(str(exercise["activity"]))
        return "\n".join(bit for bit in bits if bit)

    def _critical_before_shortcut(self, text: str, external_userid: str = "",
                                  input_safety=None) -> bool:
        """已授权客户要走身份、成长曲线等短路时，先看是不是危急。不落库。

        开关关闭时只用正则，不打分类器，也不进线程池。
        """
        from ai_platform.safety_gate.gate import _CRITICAL_SYMPTOM
        from ai_platform.converse.metrics import (
            critical_approximate_flag, meter_critical_flag,
        )
        if _CRITICAL_SYMPTOM.search(text or ""):
            return True
        if critical_approximate_flag(text or "") or meter_critical_flag(text or ""):
            return True
        rows = extract_explicit_metrics(text or "")
        normalized, _allowed = self._normalize_explicit(rows)
        if normalized and self.gate._check_critical(normalized):
            return True
        if not self._llm_first_engaged(external_userid):
            return False
        if input_safety is not None:
            clf = input_safety
        else:
            clf = self._read_input_safety(text or "", None, allow=True)
        if clf is None or getattr(clf, "failed", True):
            return False
        if clf.critical_symptom:
            return True
        from ai_platform.converse.metrics import has_vague_reading
        turn = TurnContext()
        merged = self._merge_classifier_metrics(text or "", [], clf, turn)
        if merged and self.gate._check_critical(merged):
            return True
        return bool(
            turn.unverified_critical
            and (clf.critical_metric or clf.critical_symptom)
            and not has_vague_reading(text or ""))

    def _alert_provider_once(self, alerts, open_kfid: str, external_userid: str,
                             user_line: str) -> None:
        global _provider_alerted
        if _provider_alerted:
            return
        _provider_alerted = True
        alerts.raise_alerts(
            open_kfid, external_userid, ["LLM_PROVIDER_DOWN"],
            ["provider_arrearage"], user_line or "")

    def _provider_recovered(self, alerts, external_userid: str) -> None:
        """调用又成功了：清掉进程内标记，并结束这一条未关闭的欠费告警。"""
        reset_provider_alert()
        from persistence.models import AlertLog
        from sqlalchemy import select
        rows = list(alerts.s.scalars(
            select(AlertLog).where(
                AlertLog.external_userid == external_userid,
                AlertLog.flag == "LLM_PROVIDER_DOWN",
                AlertLog.status == "open",
            )))
        for row in rows:
            alerts.set_status(row.id, "acked")

    def _refuse_bulk(self, user_line, history, msglog, alerts,
                     open_kfid: str, external_userid: str) -> str | None:
        if not (is_bulk_delete(user_line) or confirms_bulk(user_line, history)):
            return None
        alerts.raise_alerts(
            open_kfid, external_userid, ["BULK_DELETE_BLOCKED"],
            ["bulk_delete_blocked"], user_line or "")
        msglog.log(open_kfid, external_userid, "out", sm.BULK_DELETE_REPLY,
                   gate_action="bulk_delete")
        logger.info("批量删除被代码拦住 -> %s", external_userid[:8])
        return sm.BULK_DELETE_REPLY


def legacy_food_name(user_line: str) -> str | None:
    """「那个是牛奶，记下」里的食物名。闲聊不取。"""
    if not re.search(r"记下|记一下|帮我记", user_line or ""):
        return None
    match = _LEGACY_FOOD_NAME.search(user_line or "")
    if not match:
        return None
    name = re.split(r"[，,。！!]", match.group(1))[0].strip()
    if not name or name in {"什么", "哪个"}:
        return None
    return name
