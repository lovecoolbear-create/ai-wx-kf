"""执行模型给出的动作。schema、归属、时间窗不通过就跳过，不改档案。"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime

from sqlalchemy.orm.attributes import flag_modified

from ai_platform.converse.schema import ConversationAction, parse_action
from persistence.models import HealthRecord
from shared.schemas.understanding import (
    PLAUSIBLE_RANGES, AdherenceStatus, ExtractedData, ExerciseItem, Metric,
    MetricContext,
)
from shared.utils.health_context import is_revoked_record

MEAL_EDIT_HOURS = 36
_RECENT_METRIC_MINUTES = 10
_SPLIT = re.compile(r"[、,，;；]")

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

_METRIC_HINTS = {
    "blood_glucose": {"blood_glucose"},
    "weight": {"weight"},
    "blood_pressure": {
        "blood_pressure", "blood_pressure_sys", "blood_pressure_dia",
    },
    "heart_rate": {"heart_rate"},
}


@dataclass
class ExecReport:
    applied: list[str] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)
    alerts: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)


def execute_actions(
    raw_actions,
    *,
    profile,
    records,
    msgid: str = "",
    user_text: str = "",
    allowed_metric_values: list | None = None,
    allowed_meal_ids: list | None = None,
    allow_revoke: bool = False,
    revoke_metric_hint: str | None = None,
    exercise_correction: bool = False,
    has_active_plan: bool = False,
    block_meal_log: bool = False,
) -> ExecReport:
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
    revoked = 0
    for action in actions:
        ok = _dispatch(
            action, profile=profile, records=records, msgid=msgid,
            report=report, user_text=user_text,
            allowed_metric_values=allowed_metric_values or [],
            allowed_meal_ids=set(allowed_meal_ids or []),
            allow_revoke=allow_revoke and revoked == 0,
            revoke_metric_hint=revoke_metric_hint,
            exercise_correction=exercise_correction,
            has_active_plan=has_active_plan,
            block_meal_log=block_meal_log,
        )
        if ok and action.op == "revoke_record":
            revoked += 1
        if ok:
            report.applied.append(action.op)
        else:
            report.skipped.append(action.op)
    return report


def _dispatch(action: ConversationAction, *, profile, records, msgid: str,
              report: ExecReport, user_text: str, allowed_metric_values,
              allowed_meal_ids: set, allow_revoke: bool,
              revoke_metric_hint: str | None, exercise_correction: bool,
              has_active_plan: bool, block_meal_log: bool) -> bool:
    if action.op == "update_meal_record":
        return _update_meal(action, profile, records, allowed_meal_ids)
    if action.op == "log_metric":
        return _log_metric(
            action, profile, records, msgid, user_text, allowed_metric_values)
    if action.op == "correct_metric":
        return _correct_metric(action, profile, records)
    if action.op == "revoke_record":
        if not allow_revoke:
            report.notes.append("revoke_refused")
            return False
        return _revoke(profile, records, revoke_metric_hint)
    if action.op == "log_exercise":
        return _log_exercise(
            action, profile, records, msgid,
            overwrite=exercise_correction)
    if action.op == "log_meal":
        if block_meal_log:
            report.notes.append("meal_blocked")
            return False
        return _log_meal(action, profile, records, msgid)
    if action.op == "log_adherence":
        if not has_active_plan:
            report.notes.append("no_active_plan")
            return False
        return _log_adherence(action, profile, records, msgid, user_text)
    return False


def _age_hours(rec) -> float | None:
    ts = getattr(rec, "created_at", None)
    if ts is None:
        return None
    if getattr(ts, "tzinfo", None) is not None:
        ts = ts.replace(tzinfo=None)
    return (datetime.utcnow() - ts).total_seconds() / 3600.0


def _parts(item: str) -> list[str]:
    return [p.strip() for p in _SPLIT.split(item or "") if p.strip()]


def _food_bit(amount: str | None, name: str) -> str:
    return f"{amount or ''}{name}".strip()


def _update_meal(action: ConversationAction, profile, records,
                 allowed_meal_ids: set) -> bool:
    target_id = action.meal_id
    if target_id is None and len(allowed_meal_ids) == 1:
        target_id = next(iter(allowed_meal_ids))
    if target_id is None or target_id not in allowed_meal_ids:
        return False
    rec = records.s.get(HealthRecord, int(target_id))
    if rec is None or rec.client_id != profile.id or is_revoked_record(rec):
        return False
    if not rec.diet:
        return False
    age = _age_hours(rec)
    if age is not None and age > MEAL_EDIT_HOURS:
        return False
    diet = [dict(d) for d in rec.diet]
    first = diet[0]
    original = (first.get("item") or "").strip()
    parts = _parts(original)
    if not parts and original:
        parts = [original]
    changed = False
    food_changed = False
    for rename in action.rename:
        src = (rename.from_name or "").strip()
        dst = (rename.to_name or "").strip()
        if src and dst and src in parts:
            parts = [dst if p == src else p for p in parts]
            food_changed = True
    for name in action.remove_items:
        name = (name or "").strip()
        if not name:
            continue
        # 整串等于原文时，是模型把「删掉再加」写错了，不能把这餐清空。
        if name == original:
            continue
        if name in parts:
            parts = [p for p in parts if p != name]
            food_changed = True
    for add in action.add_items:
        bit = _food_bit(add.amount, add.name)
        if bit and bit not in parts:
            parts.append(bit)
            food_changed = True
    # 只改备注时不要把原文里的逗号重拼成顿号。
    item = "、".join(parts) if food_changed else original
    if action.drink and first.get("drink") != action.drink:
        first["drink"] = action.drink
        if action.drink not in parts:
            parts.append(action.drink)
            item = "、".join(parts)
            food_changed = True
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
    if item != original:
        first["item"] = item
        changed = True
    if not changed:
        return False
    diet[0] = first
    rec.diet = diet
    flag_modified(rec, "diet")
    rec.edited_at = datetime.utcnow()
    records.s.commit()
    return True


def _plausible(metric_type: str, value: float) -> bool:
    rng = PLAUSIBLE_RANGES.get(metric_type)
    if rng is None:
        return False
    return rng[0] <= value <= rng[1]


def _value_allowed(metric_type: str, value: float, allowed) -> bool:
    for typ, val in allowed or []:
        if typ != metric_type:
            continue
        if abs(float(val) - float(value)) <= max(0.05, abs(float(val)) * 0.02):
            return True
    return False


def _stated_context(user_text: str, context: str | None) -> str | None:
    if context == "fasting" and "空腹" in (user_text or ""):
        return context
    if context == "postprandial" and "餐后" in (user_text or ""):
        return context
    if context == "random" and "随机" in (user_text or ""):
        return context
    return None


def _recent_same(records, profile, metric_type: str, value: float) -> bool:
    now = datetime.utcnow()
    for rec in records.list_for_client(profile.id, limit=8):
        ts = rec.created_at
        if ts is not None:
            if getattr(ts, "tzinfo", None) is not None:
                ts = ts.replace(tzinfo=None)
            if (now - ts).total_seconds() > _RECENT_METRIC_MINUTES * 60:
                continue
        for m in rec.metrics or []:
            if m.get("type") != metric_type:
                continue
            try:
                old = float(m.get("value"))
            except (TypeError, ValueError):
                continue
            if abs(old - float(value)) <= max(0.05, abs(old) * 0.02):
                return True
    return False


def _fresh_msgid(records, msgid: str) -> str | None:
    if not msgid or records.already_saved(msgid):
        return None
    return msgid


def _log_metric(action: ConversationAction, profile, records, msgid: str,
                user_text: str, allowed) -> bool:
    if action.type is None or action.value is None:
        return False
    if action.type == "blood_pressure":
        return False
    if not _value_allowed(action.type, action.value, allowed):
        return False
    if not _plausible(action.type, float(action.value)):
        return False
    if _recent_same(records, profile, action.type, float(action.value)):
        return True
    unit = action.unit or _DEFAULT_UNIT.get(action.type) or ""
    if not unit:
        return False
    ctx_name = _stated_context(user_text, action.context)
    ctx = MetricContext(ctx_name) if ctx_name else None
    extracted = ExtractedData(metrics=[Metric(
        type=action.type, value=float(action.value), unit=unit, context=ctx)])
    records.save_input(
        client_id=profile.id, raw_text=f"{action.type} {action.value}",
        extracted=extracted, normalized_metrics=None,
        confidence=0.9, msgid=_fresh_msgid(records, msgid))
    return True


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


def _newest_with_types(records, profile_id: int, types: set[str]):
    for rec in records.list_for_client(profile_id, limit=20):
        if is_revoked_record(rec):
            continue
        if any((m.get("type") in types) for m in (rec.metrics or [])):
            return rec
    return None


def _revoke(profile, records, metric_hint: str | None) -> bool:
    types = _METRIC_HINTS.get(metric_hint or "")
    if types:
        rec = _newest_with_types(records, profile.id, types)
    else:
        rec = records.latest(profile.id, since_days=1)
    if rec is None or rec.client_id != profile.id:
        return False
    records.soft_delete_record(rec)
    return True


def _log_exercise(action: ConversationAction, profile, records, msgid: str,
                  *, overwrite: bool) -> bool:
    if not action.activity and not action.distance_text and not action.duration_text:
        return False
    if overwrite:
        from datetime import timedelta
        since = datetime.utcnow() - timedelta(hours=6)
        rows = records.list_for_client(profile.id, limit=8)
        rec = None
        for row in rows:
            if is_revoked_record(row) or not row.exercise:
                continue
            ts = row.created_at
            if ts is not None and getattr(ts, "tzinfo", None) is not None:
                ts = ts.replace(tzinfo=None)
            if ts is not None and ts < since:
                continue
            rec = row
            break
        if rec is not None:
            items = [dict(e) for e in rec.exercise]
            first = items[0]
            if action.activity:
                first["activity"] = action.activity
            if action.distance_text:
                first["distance_text"] = action.distance_text
            if action.duration_text:
                first["duration_text"] = action.duration_text
            items[0] = first
            rec.exercise = items
            flag_modified(rec, "exercise")
            rec.edited_at = datetime.utcnow()
            records.s.commit()
            return True
    activity = action.activity or "运动"
    extracted = ExtractedData(exercise=[ExerciseItem(
        activity=activity,
        distance_text=action.distance_text,
        duration_text=action.duration_text,
    )])
    records.save_input(
        client_id=profile.id, raw_text=activity,
        extracted=extracted, normalized_metrics=[],
        confidence=0.85, msgid=_fresh_msgid(records, msgid))
    return True


def _log_meal(action: ConversationAction, profile, records, msgid: str) -> bool:
    bits = []
    for add in action.add_items:
        bit = _food_bit(add.amount, add.name)
        if bit:
            bits.append(bit)
    if action.drink:
        bits.append(action.drink)
    if not bits and not action.amount_text:
        return False
    item = "、".join(bits) or (action.amount_text or "饮食")
    from shared.schemas.understanding import DietItem
    extracted = ExtractedData(diet=[DietItem(
        item=item,
        amount_text=action.amount_text,
        meal=action.meal,
    )])
    rec = records.save_input(
        client_id=profile.id, raw_text=item,
        extracted=extracted, normalized_metrics=[],
        confidence=0.85, msgid=_fresh_msgid(records, msgid))
    if action.drink and rec.diet:
        diet = [dict(d) for d in rec.diet]
        diet[0]["drink"] = action.drink
        rec.diet = diet
        flag_modified(rec, "diet")
        records.s.commit()
    return True


def _log_adherence(action: ConversationAction, profile, records, msgid: str,
                   user_text: str) -> bool:
    taken = action.taken
    if taken is None:
        taken = "没" not in (user_text or "")
    status = AdherenceStatus.YES if taken else AdherenceStatus.NO
    extracted = ExtractedData(adherence=status)
    records.save_input(
        client_id=profile.id, raw_text=user_text or ("吃了" if taken else "没吃"),
        extracted=extracted, normalized_metrics=[],
        confidence=0.8, msgid=_fresh_msgid(records, msgid))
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
