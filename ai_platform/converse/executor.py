"""执行模型给出的动作。schema、归属、时间窗不通过就跳过，不改档案。"""
from __future__ import annotations

from dataclasses import dataclass, field

from sqlalchemy.orm.attributes import flag_modified

from ai_platform.converse.schema import ConversationAction, parse_action
from shared.constants.redlines import CRITICAL_THRESHOLDS
from shared.schemas.understanding import (
    PLAUSIBLE_RANGES, ExtractedData, ExerciseItem, Metric, MetricContext,
)
from shared.utils.health_context import is_revoked_record

MEAL_EDIT_HOURS = 36
EXERCISE_EDIT_HOURS = 6

_DEFAULT_UNIT = {
    "blood_glucose": "mmol/L",
    "weight": "kg",
    "blood_pressure": "mmHg",
    "blood_pressure_sys": "mmHg",
    "blood_pressure_dia": "mmHg",
    "heart_rate": "次/分",
    "body_temperature": "℃",
    "sleep_duration": "小时",
    "hba1c": "%",
    "uric_acid": "μmol/L",
}


@dataclass
class ExecReport:
    applied: list[str] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)
    alerts: list[str] = field(default_factory=list)
    critical_reply: str | None = None


def execute_actions(raw_actions, *, profile, records, msgid: str = "") -> ExecReport:
    report = ExecReport()
    actions = []
    for raw in list(raw_actions or [])[:3]:
        action = parse_action(raw)
        if action is None:
            report.skipped.append("invalid")
            continue
        if action.op == "none":
            continue
        actions.append(action)
    for action in actions:
        ok = _dispatch(action, profile=profile, records=records, msgid=msgid, report=report)
        if ok:
            report.applied.append(action.op)
        else:
            report.skipped.append(action.op)
    return report


def _dispatch(action: ConversationAction, *, profile, records, msgid: str,
              report: ExecReport) -> bool:
    if action.op == "update_meal_record":
        return _update_meal(action, profile, records)
    if action.op == "log_metric":
        return _log_metric(action, profile, records, msgid, report)
    if action.op == "correct_metric":
        return _correct_metric(action, profile, records)
    if action.op == "revoke_record":
        return _revoke(profile, records)
    if action.op == "log_exercise":
        return _log_exercise(action, profile, records, msgid)
    if action.op == "correct_profile":
        return _correct_profile(action, profile, records)
    return False


def _owned_recent(records, profile, *, hours: int, kind: str | None):
    rec = records.latest_logged(profile.id, hours=hours, kind=kind)
    if rec is None or rec.client_id != profile.id or is_revoked_record(rec):
        return None
    return rec


def _food_bit(amount: str | None, name: str) -> str:
    return f"{amount or ''}{name}".strip()


def _update_meal(action: ConversationAction, profile, records) -> bool:
    rec = _owned_recent(records, profile, hours=MEAL_EDIT_HOURS, kind="diet")
    if rec is None or not rec.diet:
        return False
    diet = [dict(d) for d in rec.diet]
    first = diet[0]
    item = (first.get("item") or "").strip()
    changed = False
    for rename in action.rename:
        if rename.from_name and rename.from_name in item:
            item = item.replace(rename.from_name, rename.to_name)
            changed = True
    for name in action.remove_items:
        if name and name in item:
            item = item.replace(name, "")
            item = item.replace("、、", "、").strip("、 ")
            changed = True
    for add in action.add_items:
        bit = _food_bit(add.amount, add.name)
        if bit and bit not in item:
            item = f"{item}、{bit}" if item else bit
            changed = True
    if action.drink and first.get("drink") != action.drink:
        first["drink"] = action.drink
        if action.drink not in item:
            item = f"{item}、{action.drink}" if item else action.drink
        changed = True
    if action.meal and first.get("meal") != action.meal:
        first["meal"] = action.meal
        changed = True
    if action.amount_text and first.get("amount_text") != action.amount_text:
        first["amount_text"] = action.amount_text
        changed = True
    if action.note:
        piece = action.note if action.note.startswith("客户更正：") else f"客户更正：{action.note}"
        existing = (first.get("note") or "").strip()
        if action.note not in existing:
            first["note"] = f"{existing}；{piece}" if existing else piece
            changed = True
    if item != (first.get("item") or ""):
        first["item"] = item
        changed = True
    if not changed:
        return False
    diet[0] = first
    rec.diet = diet
    flag_modified(rec, "diet")
    from datetime import datetime
    rec.edited_at = datetime.utcnow()
    records.s.commit()
    return True


def _plausible(metric_type: str, value: float) -> bool:
    rng = PLAUSIBLE_RANGES.get(metric_type)
    if rng is None:
        return False
    return rng[0] <= value <= rng[1]


def _log_metric(action: ConversationAction, profile, records, msgid: str,
                report: ExecReport) -> bool:
    if action.type is None or action.value is None:
        return False
    if action.type == "blood_pressure":
        return False
    if not _plausible(action.type, action.value):
        return False
    if msgid and records.already_saved(msgid):
        return False
    unit = action.unit or _DEFAULT_UNIT.get(action.type) or ""
    if not unit:
        return False
    ctx = MetricContext(action.context) if action.context else None
    extracted = ExtractedData(metrics=[Metric(
        type=action.type, value=float(action.value), unit=unit, context=ctx)])
    records.save_input(
        client_id=profile.id, raw_text=f"{action.type} {action.value}",
        extracted=extracted, normalized_metrics=None,
        confidence=0.9, msgid=msgid or None)
    _maybe_critical(action, report)
    return True


def _maybe_critical(action: ConversationAction, report: ExecReport) -> None:
    from ai_platform.safety_gate import templates
    if action.type != "blood_glucose" or action.value is None:
        return
    if action.value < CRITICAL_THRESHOLDS["blood_glucose_low"]:
        report.critical_reply = templates.CRITICAL_HYPOGLYCEMIA_A
        report.alerts.append("CRITICAL_HYPOGLYCEMIA")
    elif action.value > CRITICAL_THRESHOLDS["blood_glucose_high"]:
        report.critical_reply = templates.CRITICAL_HYPERGLYCEMIA_A
        report.alerts.append("CRITICAL_HYPERGLYCEMIA")


def _correct_metric(action: ConversationAction, profile, records) -> bool:
    if action.value is None:
        return False
    rec = records.latest(profile.id, since_days=1)
    if rec is None or rec.client_id != profile.id or not rec.metrics:
        return False
    hint = action.type
    if hint == "blood_pressure_sys":
        hint = "blood_pressure"
    target, dia = _pick_metric_targets(rec.metrics, hint)
    if target is None and hint is None and len(rec.metrics) == 1:
        target = rec.metrics[0]
    if target is None:
        return False
    if hint and hint != "blood_pressure" and target.get("type") != hint:
        return False
    new_value = float(action.value)
    metric_type = target.get("type") or hint
    if metric_type and not _plausible(metric_type, new_value):
        return False
    updates = [(target, new_value)]
    if dia is not None and action.value_dia is not None:
        if not _plausible(dia.get("type") or "blood_pressure_dia", float(action.value_dia)):
            return False
        updates.append((dia, float(action.value_dia)))
    records.correct_metric_values(rec, updates)
    return True


def _revoke(profile, records) -> bool:
    rec = records.latest(profile.id, since_days=1)
    if rec is None or rec.client_id != profile.id:
        return False
    records.soft_delete_record(rec)
    return True


def _log_exercise(action: ConversationAction, profile, records, msgid: str) -> bool:
    if not action.activity and not action.distance_text and not action.duration_text:
        return False
    rec = _owned_recent(records, profile, hours=EXERCISE_EDIT_HOURS, kind="exercise")
    if rec is not None and rec.exercise:
        rows = [dict(e) for e in rec.exercise]
        first = rows[0]
        if action.activity:
            first["activity"] = action.activity
        if action.distance_text:
            first["distance_text"] = action.distance_text
        if action.duration_text:
            first["duration_text"] = action.duration_text
        rows[0] = first
        rec.exercise = rows
        flag_modified(rec, "exercise")
        from datetime import datetime
        rec.edited_at = datetime.utcnow()
        records.s.commit()
        return True
    activity = action.activity or "运动"
    if msgid and records.already_saved(msgid):
        return False
    extracted = ExtractedData(exercise=[ExerciseItem(
        activity=activity,
        distance_text=action.distance_text,
        duration_text=action.duration_text,
    )])
    records.save_input(
        client_id=profile.id, raw_text=activity,
        extracted=extracted, normalized_metrics=[],
        confidence=0.85, msgid=msgid or None)
    return True


def _correct_profile(action: ConversationAction, profile, records) -> bool:
    changed = False
    if action.age is not None and profile.age != action.age:
        profile.age = action.age
        changed = True
    if action.gender and profile.gender != action.gender:
        profile.gender = action.gender
        changed = True
    if not changed:
        return False
    if hasattr(profile, "recompute_completeness"):
        profile.recompute_completeness()
    records.s.commit()
    return True


def _pick_metric_targets(metrics, hint: str | None):
    """血压必须落到 sys/dia。和管道里的选择规则一致，避免循环导入。"""
    metrics = list(metrics or [])
    if hint == "blood_pressure":
        sys_m = dia_m = legacy = None
        for m in metrics:
            t = m.get("type")
            if t in ("blood_pressure_sys", "systolic"):
                sys_m = m
            elif t in ("blood_pressure_dia", "diastolic"):
                dia_m = m
            elif t == "blood_pressure" and legacy is None:
                legacy = m
        return (sys_m or legacy), dia_m
    if hint:
        for m in metrics:
            if m.get("type") == hint:
                return m, None
        return None, None
    return None, None
