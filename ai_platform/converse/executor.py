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
    "body_temperature": {"body_temperature"},
    "sleep_duration": {"sleep_duration"},
    "uric_acid": {"uric_acid"},
}
_MEAL_SLOTS = {
    "breakfast": ("早餐", "早饭", "breakfast"),
    "lunch": ("午饭", "午餐", "lunch"),
    "dinner": ("晚饭", "晚餐", "dinner"),
}
_QTY_PREFIX = re.compile(
    r"^(?:一大碗|大碗|一小碗|小碗|一碗|两碗|半碗|"
    r"一杯|两杯|一小杯|"
    r"一个|两个|一颗|两颗|一份)+"
)
_REVOKE_HOURS = 24


@dataclass
class ExecReport:
    applied: list[str] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)
    alerts: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    metric_types: list[str] = field(default_factory=list)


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
    persisted_types: list | None = None,
    ground_text: str = "",
    subject_is_self: bool = True,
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
            persisted_types=set(persisted_types or []),
            ground_text=ground_text or user_text,
            subject_is_self=subject_is_self,
        )
        if ok and action.op == "revoke_record":
            revoked += 1
        if ok:
            report.applied.append(action.op)
            if action.op == "log_metric" and action.type:
                report.metric_types.append(action.type)
            elif action.op == "log_meal":
                report.metric_types.append("meal")
            elif action.op == "log_exercise":
                report.metric_types.append("exercise")
            elif action.op == "correct_metric" and action.type:
                report.metric_types.append(action.type)
        else:
            report.skipped.append(action.op)
    return report


def _dispatch(action: ConversationAction, *, profile, records, msgid: str,
              report: ExecReport, user_text: str, allowed_metric_values,
              allowed_meal_ids: set, allow_revoke: bool,
              revoke_metric_hint: str | None, exercise_correction: bool,
              has_active_plan: bool, block_meal_log: bool,
              persisted_types: set | None = None,
              ground_text: str = "",
              subject_is_self: bool = True) -> bool:
    if action.op == "update_meal_record":
        return _update_meal(
            action, profile, records, allowed_meal_ids, ground_text=ground_text)
    if action.op == "log_metric":
        if not subject_is_self:
            report.notes.append("not_self")
            return False
        return _log_metric(
            action, profile, records, msgid, user_text, allowed_metric_values,
            persisted_types or set())
    if action.op == "correct_metric":
        if not subject_is_self:
            report.notes.append("not_self")
            return False
        return _correct_metric(
            action, profile, records, allowed_metric_values, report, user_text)
    if action.op == "revoke_record":
        if not allow_revoke:
            report.notes.append("revoke_refused")
            return False
        return _revoke(profile, records, revoke_metric_hint, msgid)
    if action.op == "log_exercise":
        if not subject_is_self:
            report.notes.append("not_self")
            return False
        if not _items_grounded(
                [action.activity or ""], ground_text):
            report.notes.append("exercise_not_in_utterance")
            return False
        return _log_exercise(
            action, profile, records, msgid,
            overwrite=exercise_correction)
    if action.op == "log_meal":
        if not subject_is_self:
            report.notes.append("not_self")
            return False
        from shared.constants.redlines import mentions_known_drug
        names = [add.name for add in action.add_items]
        if action.drink:
            names.append(action.drink)
        if any(mentions_known_drug(name or "") for name in names):
            report.notes.append("drug_not_diet")
            return False
        if block_meal_log:
            report.notes.append("meal_blocked")
            return False
        names = [add.name for add in action.add_items]
        if action.drink:
            names.append(action.drink)
        if names and not _items_grounded(names, ground_text):
            report.notes.append("meal_not_in_utterance")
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


def _core_name(text: str) -> str:
    value = (text or "").strip()
    previous = None
    while previous != value:
        previous = value
        value = _QTY_PREFIX.sub("", value).strip()
    return value


def _same_food(left: str, right: str) -> bool:
    a, b = _core_name(left), _core_name(right)
    if not a or not b:
        return False
    if a == b:
        return True
    return a in b or b in a


def _prefer_food(current: str, incoming: str) -> str:
    """同一道菜只留一份，不把「一大碗」叠成「一大碗一大碗粥」。"""
    if current.count("一大碗") > 1 or current.count("一杯") > 1:
        return incoming
    if incoming.count("一大碗") > 1 or incoming.count("一杯") > 1:
        return current
    return incoming or current


def _dedupe_parts(parts: list[str]) -> list[str]:
    out: list[str] = []
    for part in parts:
        if not part:
            continue
        for index, existing in enumerate(out):
            if _same_food(existing, part):
                out[index] = _prefer_food(existing, part)
                break
        else:
            out.append(part)
    return out


def _mentioned(name: str, text: str) -> bool:
    blob = text or ""
    raw = (name or "").strip()
    core = _core_name(raw)
    if not core:
        return False
    if core in blob or raw in blob:
        return True
    stem = re.sub(r"(路|步|泳)$", "", core)
    return bool(stem and stem != core and stem in blob)


def _items_grounded(names: list[str], text: str) -> bool:
    return all(_mentioned(name, text) for name in names if (name or "").strip())


def _update_meal(action: ConversationAction, profile, records,
                 allowed_meal_ids: set, *, ground_text: str = "") -> bool:
    from gateway.turn_support import replace_placeholder
    target_id = action.meal_id
    if target_id not in allowed_meal_ids and len(allowed_meal_ids) == 1:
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
        if not src or not dst:
            continue
        if ground_text and not _mentioned(dst, ground_text):
            continue
        updated = []
        for part in parts:
            if _same_food(part, src):
                updated.append(dst)
                food_changed = True
            else:
                updated.append(part)
        parts = updated
    for name in action.remove_items:
        name = (name or "").strip()
        if not name or name == original:
            continue
        kept = [part for part in parts if not _same_food(part, name)]
        if len(kept) != len(parts):
            parts = kept
            food_changed = True
    for add in action.add_items:
        bit = _food_bit(add.amount, add.name)
        if not bit:
            continue
        if ground_text and not _mentioned(add.name, ground_text):
            continue
        parts = replace_placeholder(parts, bit)
        if any(_same_food(part, bit) for part in parts):
            parts = [_prefer_food(part, bit) if _same_food(part, bit) else part
                     for part in parts]
        food_changed = True
    parts = _dedupe_parts(parts)
    if "、".join(parts) == original:
        food_changed = False
    # 只改备注时不要把原文里的逗号重拼成顿号。
    item = "、".join(parts) if food_changed else original
    if action.drink and first.get("drink") != action.drink and (
            not ground_text or _mentioned(action.drink, ground_text)):
        first["drink"] = action.drink
        parts = replace_placeholder(parts, action.drink)
        item = "、".join(parts) if parts else original
        food_changed = item != original or food_changed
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


def _msgid_blocked(records, msgid: str) -> bool:
    """这条微信消息已经落过库。不能丢掉 msgid 再插一条。"""
    return bool(msgid and records.already_saved(msgid))


def _log_metric(action: ConversationAction, profile, records, msgid: str,
                user_text: str, allowed, persisted_types: set) -> bool:
    if action.type is None or action.value is None:
        return False
    if action.type == "blood_pressure":
        return False
    if action.type in persisted_types:
        return True
    if _msgid_blocked(records, msgid):
        return True
    from shared.utils.unit_converter import normalize
    raw_value = float(action.value)
    raw_unit = action.unit or _DEFAULT_UNIT.get(action.type) or ""
    converted = normalize(action.type, raw_value, raw_unit)
    if converted is None:
        return False
    value, unit = converted
    if not (_value_allowed(action.type, raw_value, allowed)
            or _value_allowed(action.type, value, allowed)):
        return False
    if not _plausible(action.type, value):
        return False
    if _recent_same(records, profile, action.type, value):
        return True
    ctx_name = _stated_context(user_text, action.context)
    ctx = MetricContext(ctx_name) if ctx_name else None
    extracted = ExtractedData(metrics=[Metric(
        type=action.type, value=value, unit=unit, context=ctx)])
    records.save_input(
        client_id=profile.id, raw_text=f"{action.type} {value}",
        extracted=extracted, normalized_metrics=None,
        confidence=0.9, msgid=msgid or None)
    return True


def _critical_flag(metric_type: str, value: float) -> str | None:
    from shared.constants.redlines import CRITICAL_THRESHOLDS
    thresholds = CRITICAL_THRESHOLDS
    if metric_type == "blood_glucose" and value < thresholds["blood_glucose_low"]:
        return "CRITICAL_HYPOGLYCEMIA"
    if metric_type == "blood_glucose" and value > thresholds["blood_glucose_high"]:
        return "CRITICAL_HYPERGLYCEMIA"
    if metric_type == "blood_pressure_sys" and value > thresholds["blood_pressure_sys_high"]:
        return "CRITICAL_HYPERTENSION"
    if metric_type == "blood_pressure_dia" and value > thresholds["blood_pressure_dia_high"]:
        return "CRITICAL_HYPERTENSION"
    if metric_type == "body_temperature" and value > thresholds["body_temperature_high"]:
        return "CRITICAL_TEMPERATURE"
    return None


def _stated_number(value: float, text: str) -> bool:
    token = f"{float(value):g}"
    return re.search(rf"(?<!\d){re.escape(token)}(?!\d)", text or "") is not None


def _correct_metric(action: ConversationAction, profile, records, allowed,
                    report: ExecReport, user_text: str = "") -> bool:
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
    metric_type = target.get("type") or hint or ""
    if not (_value_allowed(metric_type, new_value, allowed)
            or (hint == "blood_pressure" and _value_allowed(
                "blood_pressure_sys", new_value, allowed))
            or _stated_number(new_value, user_text)):
        return False
    flag = _critical_flag(metric_type, new_value)
    if flag:
        report.alerts.append(flag)
        return False
    if metric_type and not _plausible(metric_type, new_value):
        return False
    updates = [(target, new_value)]
    if dia is not None and action.value_dia is not None:
        dia_value = float(action.value_dia)
        dia_type = dia.get("type") or "blood_pressure_dia"
        if not (_value_allowed(dia_type, dia_value, allowed)
                or _stated_number(dia_value, user_text)):
            return False
        dia_flag = _critical_flag(dia_type, dia_value)
        if dia_flag:
            report.alerts.append(dia_flag)
            return False
        if not _plausible(dia_type, dia_value):
            return False
        updates.append((dia, dia_value))
    records.correct_metric_values(rec, updates)
    return True


def _revoke_already_done(records, profile_id: int, msgid: str) -> bool:
    mark = f"[msgid:{msgid}]"
    for rec in records.list_for_client(profile_id, limit=20):
        if mark in (rec.raw_text or ""):
            return True
    return False


def _remember_revoke_msgid(rec, msgid: str) -> None:
    if not msgid:
        return
    mark = f"[msgid:{msgid}]"
    if mark not in (rec.raw_text or ""):
        rec.raw_text = (rec.raw_text or "") + mark


def _within_revoke_window(rec) -> bool:
    age = _age_hours(rec)
    return age is None or age <= _REVOKE_HOURS


def _metric_types(rec) -> set[str]:
    types = {m.get("type") for m in (rec.metrics or []) if m.get("type")}
    original = getattr(rec, "original_metrics", None) or []
    types.update(m.get("type") for m in original if m.get("type"))
    return types


def _marked_removed(rec, types: set[str]) -> bool:
    raw = rec.raw_text or ""
    return any(f"[已去掉{typ}]" in raw for typ in types)


def _diet_matches_slot(rec, hint: str) -> bool:
    if not rec.diet or is_revoked_record(rec):
        return False
    if hint in ("diet", "recent_meal"):
        return True
    marks = _MEAL_SLOTS.get(hint) or ()
    for item in rec.diet or []:
        blob = " ".join([
            str(item.get("meal") or ""),
            str(item.get("item") or ""),
            rec.raw_text or "",
        ])
        if any(mark in blob for mark in marks):
            return True
    return False


def _revoke(profile, records, metric_hint: str | None, msgid: str = "") -> bool:
    """只动最近 1 天。类型不清楚时不删最新一条。同一条消息重放不再往下删。"""
    if msgid and _revoke_already_done(records, profile.id, msgid):
        return True
    hint = metric_hint or ""
    if not hint:
        return False
    if hint == "latest":
        for rec in records.list_for_client(profile.id, limit=20):
            if rec.client_id != profile.id or not _within_revoke_window(rec):
                continue
            if is_revoked_record(rec):
                continue
            records.soft_delete_record(rec)
            _remember_revoke_msgid(rec, msgid)
            records.s.commit()
            return True
        return False
    if hint in _MEAL_SLOTS or hint in ("diet", "recent_meal"):
        for rec in records.list_for_client(profile.id, limit=20):
            if rec.client_id != profile.id or not _within_revoke_window(rec):
                continue
            if not _diet_matches_slot(rec, hint):
                continue
            return _drop_section(records, rec, "diet", msgid)
        return False
    types = _METRIC_HINTS.get(hint)
    for rec in records.list_for_client(profile.id, limit=20):
        if rec.client_id != profile.id or not _within_revoke_window(rec):
            continue
        if hint == "diet":
            if is_revoked_record(rec) and "[已去掉diet]" in (rec.raw_text or ""):
                return True
            if rec.diet and not is_revoked_record(rec):
                return _drop_section(records, rec, "diet", msgid)
            continue
        if hint == "exercise":
            if is_revoked_record(rec) and "[已去掉exercise]" in (rec.raw_text or ""):
                return True
            if rec.exercise and not is_revoked_record(rec):
                return _drop_section(records, rec, "exercise", msgid)
            continue
        if types:
            present = {m.get("type") for m in (rec.metrics or [])}
            if present & types:
                return _drop_metrics(records, rec, types, msgid)
            if is_revoked_record(rec) and (_metric_types(rec) & types or _marked_removed(rec, types)):
                return True
            if _marked_removed(rec, types):
                return True
            continue
        return False
    return False


def _drop_metrics(records, rec, types: set[str], msgid: str = "") -> bool:
    if is_revoked_record(rec):
        return True
    kept = [m for m in (rec.metrics or []) if m.get("type") not in types]
    if len(kept) == len(rec.metrics or []):
        return False
    _remember_revoke_msgid(rec, msgid)
    if not kept and not rec.diet and not rec.exercise:
        records.soft_delete_record(rec)
        return True
    rec.metrics = kept
    _stamp_removed(rec, types)
    flag_modified(rec, "metrics")
    records.s.commit()
    return True


def _drop_section(records, rec, section: str, msgid: str = "") -> bool:
    if is_revoked_record(rec):
        return True
    if section == "diet":
        other = bool(rec.metrics or rec.exercise)
        rec.diet = []
        flag_modified(rec, "diet")
    else:
        other = bool(rec.metrics or rec.diet)
        rec.exercise = []
        flag_modified(rec, "exercise")
    _remember_revoke_msgid(rec, msgid)
    if not other:
        records.soft_delete_record(rec)
        return True
    _stamp_removed(rec, {section})
    records.s.commit()
    return True


def _stamp_removed(rec, types: set[str]) -> None:
    raw = rec.raw_text or ""
    extra = "".join(f"[已去掉{typ}]" for typ in sorted(types) if f"[已去掉{typ}]" not in raw)
    if extra:
        rec.raw_text = raw + extra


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
    if _msgid_blocked(records, msgid):
        return True
    records.save_input(
        client_id=profile.id, raw_text=activity,
        extracted=extracted, normalized_metrics=[],
        confidence=0.85, msgid=msgid or None)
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
    if _msgid_blocked(records, msgid):
        return True
    rec = records.save_input(
        client_id=profile.id, raw_text=item,
        extracted=extracted, normalized_metrics=[],
        confidence=0.85, msgid=msgid or None)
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
    if _msgid_blocked(records, msgid):
        return True
    records.save_input(
        client_id=profile.id, raw_text=user_text or ("吃了" if taken else "没吃"),
        extracted=extracted, normalized_metrics=[],
        confidence=0.8, msgid=msgid or None)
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
