"""把档案、近期记录和弱提示装成一次模型调用的上下文。

提示只是提示。是否改档案由模型的动作决定，再由执行器校验。
"""
from __future__ import annotations

from shared.utils.clarify_followup import (
    is_fact_correction, is_meal_annotation, meal_slot_correction,
)
from shared.utils.correction import detect_correction
from shared.utils.health_context import is_revoked_record
from shared.utils.selfquery import is_trend_request, parse_query, render_answer


def _turn_line(message) -> str | None:
    direction = getattr(message, "direction", None)
    content = (getattr(message, "content", None) or "").strip()
    if direction not in ("in", "out") or not content:
        return None
    who = "客户" if direction == "in" else "助手"
    return f"{who}: {content[:800]}"


def _meal_view(record) -> dict:
    diet = list(getattr(record, "diet", None) or [])
    first = dict(diet[0]) if diet else {}
    return {
        "items": [
            {
                "name": (d.get("item") or ""),
                "amount_text": d.get("amount_text"),
                "meal": d.get("meal"),
                "drink": d.get("drink"),
                "note": d.get("note"),
            }
            for d in diet
        ],
        "drink": first.get("drink"),
        "meal": first.get("meal"),
        "amount_text": first.get("amount_text"),
        "summary": (first.get("item") or "")[:200],
    }


def _exercise_view(record) -> dict:
    rows = list(getattr(record, "exercise", None) or [])
    first = dict(rows[0]) if rows else {}
    return {
        "activity": first.get("activity"),
        "distance_text": first.get("distance_text"),
        "duration_text": first.get("duration_text"),
        "feeling": first.get("feeling"),
    }


def _metric_view(record) -> dict:
    types = []
    values = []
    for m in (getattr(record, "metrics", None) or []):
        types.append(m.get("type"))
        values.append({"type": m.get("type"), "value": m.get("value"), "unit": m.get("unit")})
    return {"types": [t for t in types if t], "values": values}


def conversation_hints(user_text: str, records=None, profile=None,
                      external_userid: str = "") -> dict:
    """关键词分类器的输出。调用方只放进上下文，不能据此直接回模板。"""
    text = user_text or ""
    hints: dict = {}
    if is_fact_correction(text):
        hints["possible_fact_correction"] = True
    slot = meal_slot_correction(text)
    if slot:
        hints["possible_meal_slot"] = slot
    if is_meal_annotation(text):
        hints["possible_meal_annotation"] = True
    spec = detect_correction(text)
    if spec is not None:
        hints["possible_record_change"] = {
            "action": spec.action,
            "metric_hint": spec.metric_hint,
            "has_value": spec.value is not None or spec.value_dia is not None,
        }
    query = parse_query(text)
    if query is not None and records is not None and profile is not None:
        rows = records.list_since(profile.id, query.since)
        block = {
            "metric": query.metric,
            "time_label": query.time_label,
            "computed_answer": render_answer(query, rows),
        }
        if is_trend_request(text) and external_userid:
            try:
                from h5.sign import trend_url
                block["trend_url"] = trend_url(
                    external_userid, query.metric,
                    query.since.isoformat(), query.time_label)
            except Exception:
                pass
        hints["self_query"] = block
    if hints:
        hints["how_to_use"] = (
            "这些是弱提示，经常把闲聊和打卡误判成更正。"
            "以客户这句话为准；不该改档案就不要给动作。"
        )
    return hints


def build_turn_context(*, user_text: str, history: list, profile, health: dict | None,
                        records, external_userid: str = "") -> dict:
    """近期对话从旧到新；餐和运动最新在前。"""
    health = health or {}
    turns = []
    for message in list(history or [])[-12:]:
        line = _turn_line(message)
        if line:
            turns.append(line)

    meals = []
    exercise = []
    open_metrics = None
    if records is not None and profile is not None:
        recent = records.list_for_client(profile.id, limit=12)
        for rec in recent:
            if is_revoked_record(rec):
                continue
            if rec.client_id != profile.id:
                continue
            if rec.diet and len(meals) < 6:
                meals.append(_meal_view(rec))
            if rec.exercise and len(exercise) < 6:
                exercise.append(_exercise_view(rec))
            if rec.metrics and open_metrics is None:
                open_metrics = _metric_view(rec)

    goals = [str(t) for t in (getattr(profile, "tags", None) or []) if t]
    shadow = getattr(profile, "shadow_data", None) or {}
    extra_goals = shadow.get("goals") if isinstance(shadow, dict) else None
    if isinstance(extra_goals, list):
        for g in extra_goals:
            if g and str(g) not in goals:
                goals.append(str(g))

    return {
        "user_text": user_text,
        "recent_turns": turns,
        "recent_meals": meals,
        "recent_exercise": exercise,
        "profile": {
            "age": getattr(profile, "age", None),
            "gender": getattr(profile, "gender", None),
            "tags": list(getattr(profile, "tags", None) or []),
            "meds_on_file": bool(getattr(profile, "meds", None)),
        },
        "goals": goals,
        "latest_metrics": health.get("metrics") or {},
        "open_metric_record": open_metrics,
        "plan": health.get("plan"),
        "hints": conversation_hints(
            user_text, records=records, profile=profile,
            external_userid=external_userid),
    }
