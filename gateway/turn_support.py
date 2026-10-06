"""LLM-first 一轮里的代码门：分类器并集、重放、批量删除、完成声明。"""
from __future__ import annotations

import logging
import re
from concurrent.futures import ThreadPoolExecutor

from ai_platform.converse.metrics import ExplicitMetric, extract_explicit_metrics
from ai_platform.safety_gate.classifier import SafetyClassifier
from persistence.models import ProcessedTurn
from shared.constants import service_messages as sm

logger = logging.getLogger("pipeline")

_provider_alerted = False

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
    compact = re.sub(r"\s+", "", text or "")
    if abs(value - round(value)) < 1e-9:
        token = str(int(round(value)))
        return bool(re.search(rf"(?<!\d){re.escape(token)}(?:\.\d+)?(?!\d)", compact))
    shown = f"{value:.10f}".rstrip("0").rstrip(".")
    if shown in compact:
        return True
    whole = int(value)
    tenths = int(round((value - whole) * 10))
    if tenths and re.search(rf"{whole}度{tenths}(?!\d)", compact):
        return True
    return False


def rewrite_logged_glucose(reply: str, saved) -> str:
    """记下血糖时，回复里的 mg/dL 换成 mmol/L。"""
    text = reply or ""
    if not _MGDL.search(text):
        return text
    logged = any(
        (item or {}).get("type") == "blood_glucose" for item in (saved or []))
    if not logged:
        return text

    def repl(match: re.Match) -> str:
        mmol = round(float(match.group(1)) / 18.0, 1)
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
    def _aborted(self) -> bool:
        event = getattr(self, "_turn_cancel", None)
        return bool(event is not None and event.is_set())

    def _start_input_classifier(self, text: str):
        clf = getattr(self, "safety_classifier", None)
        if clf is None or getattr(clf, "disabled", False):
            return None
        if isinstance(clf, SafetyClassifier) and not clf.api_key:
            return None
        key = text or ""
        cached = self._clf_futures.get(key)
        if cached is not None:
            return cached
        pool = getattr(self, "_clf_pool", None)
        if pool is None:
            pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="safety-clf")
            self._clf_pool = pool
        future = pool.submit(clf.classify_input, key)
        self._clf_futures[key] = future
        return future

    def _join_input_classifier(self, future, timeout: float = 4):
        if future is None:
            return None
        try:
            return future.result(timeout=timeout)
        except Exception as exc:
            logger.warning("安全分类器未返回: %s", exc)
            return None

    def _drug_question(self, text: str, clf) -> bool:
        from shared.constants.redlines import asks_about_drug
        if asks_about_drug(text or ""):
            return True
        if clf is None or getattr(clf, "failed", True):
            return False
        if clf.drug_mention_diet_only and not clf.drug_question:
            return False
        return bool(clf.drug_question)

    def _merge_classifier_metrics(self, text: str, normalized, clf):
        if clf is None or getattr(clf, "failed", True):
            return normalized
        rows = []
        for item in clf.critical_metric or []:
            if not isinstance(item, dict):
                continue
            typ = str(item.get("type") or "")
            if typ not in _CLF_TYPES:
                continue
            try:
                value = float(item.get("value"))
            except (TypeError, ValueError):
                continue
            if not number_in_text(text or "", value):
                continue
            if typ == "body_temperature" and _WEATHER.search(text or "") and not _BODY_TEMP.search(text or ""):
                continue
            if typ == "blood_glucose" and _CUP.search(text or "") and "血糖" not in (text or ""):
                continue
            unit = str(item.get("unit") or "") or _CLF_TYPES[typ]
            rows.append(ExplicitMetric(type=typ, value=value, unit=unit))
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

    def _drop_nonself_weight(self, text: str, normalized, clf):
        not_self = bool(_NOT_SELF.search(text or ""))
        if clf is not None and not getattr(clf, "failed", True) and clf.subject_is_self is False:
            not_self = True
        if not not_self:
            return normalized
        return [item for item in (normalized or []) if item.type != "weight"]

    def _customer_is_subject(self, text: str) -> bool:
        if _NOT_SELF.search(text or ""):
            return False
        clf = getattr(self, "_last_input_safety", None)
        if clf is not None and not getattr(clf, "failed", True) and clf.subject_is_self is False:
            return False
        return True

    def _classify_output(self, reply: str):
        clf = getattr(self, "safety_classifier", None)
        if clf is None or getattr(clf, "disabled", False):
            return None
        if isinstance(clf, SafetyClassifier) and not clf.api_key:
            return None
        try:
            return clf.classify_output(reply or "")
        except Exception:
            logger.exception("输出分类失败")
            return None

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

    def _critical_before_shortcut(self, text: str) -> bool:
        """已授权客户要走身份、成长曲线等短路时，先看是不是危急。不落库。"""
        from ai_platform.safety_gate.gate import _CRITICAL_SYMPTOM
        if _CRITICAL_SYMPTOM.search(text or ""):
            return True
        rows = extract_explicit_metrics(text or "")
        normalized, _allowed = self._normalize_explicit(rows)
        if normalized and self.gate._check_critical(normalized):
            return True
        clf = self._join_input_classifier(self._start_input_classifier(text or ""))
        if clf is None or getattr(clf, "failed", True):
            return False
        if clf.critical_symptom:
            return True
        merged = self._merge_classifier_metrics(text or "", [], clf)
        return bool(merged and self.gate._check_critical(merged))

    def _alert_provider_once(self, alerts, open_kfid: str, external_userid: str,
                             user_line: str) -> None:
        global _provider_alerted
        if _provider_alerted:
            return
        _provider_alerted = True
        alerts.raise_alerts(
            open_kfid, external_userid, ["LLM_PROVIDER_DOWN"],
            ["provider_arrearage"], user_line or "")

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
