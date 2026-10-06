"""把档案、近期记录和弱提示装成一次模型调用的上下文。

提示只是提示。是否改档案由模型的动作决定，再由执行器校验。
"""
from __future__ import annotations

import re
from datetime import datetime, timezone

from ai_platform.converse.nutrients import estimates_for_text
from shared.utils.clarify_followup import (
    _latest_meal_image, is_fact_correction, is_meal_annotation, meal_slot_correction,
)
from shared.utils.correction import detect_correction
from shared.utils.health_context import is_revoked_record
from shared.utils.selfquery import is_trend_request, parse_query, render_answer

THIS_MEAL_HOURS = 36


def _turn_line(message) -> str | None:
    direction = getattr(message, "direction", None)
    content = (getattr(message, "content", None) or "").strip()
    if direction not in ("in", "out") or not content:
        return None
    who = "客户" if direction == "in" else "助手"
    return f"{who}: {content[:800]}"


def _as_utc(ts):
    if ts is None:
        return None
    if getattr(ts, "tzinfo", None) is None:
        return ts.replace(tzinfo=timezone.utc)
    return ts.astimezone(timezone.utc)


def _age_hours(ts) -> float | None:
    moment = _as_utc(ts)
    if moment is None:
        return None
    delta = datetime.now(timezone.utc) - moment
    return round(delta.total_seconds() / 3600.0, 1)


def utterance_meal_patch(text: str) -> dict:
    """待确认餐的下一句里，把「是牛奶 / 一大碗粥」收成可以写入记录的补丁。"""
    t = text or ""
    if not re.search(r"(是|没说|没认出|漏了|记下)", t):
        return {}
    patch: dict = {}
    if "牛奶" in t:
        patch["drink"] = "牛奶"
    m = re.search(
        r"(一大碗|一碗|小半碗|半碗|一小碗|一小口)\s*(白粥|杂粮粥|粥|米饭|牛肉面)", t)
    if m:
        patch["add_amount"] = m.group(1)
        patch["add_name"] = m.group(2)
    return patch


def apply_meal_patch(item: str, patch: dict) -> tuple[str, str | None]:
    from gateway.turn_support import replace_placeholder
    text = (item or "").strip()
    parts = [p.strip() for p in re.split(r"[、,，]", text) if p.strip()]
    name = patch.get("add_name")
    if name:
        bit = f"{patch.get('add_amount') or ''}{name}"
        parts = replace_placeholder(parts, bit)
    drink = patch.get("drink")
    if drink:
        parts = replace_placeholder(parts, drink)
    return "、".join(parts), drink


def _meal_view(record) -> dict:
    diet = list(getattr(record, "diet", None) or [])
    first = dict(diet[0]) if diet else {}
    summary = (first.get("item") or "")[:200]
    age = _age_hours(getattr(record, "created_at", None))
    created = getattr(record, "created_at", None)
    return {
        "id": getattr(record, "id", None),
        "created_at": created.isoformat() if created is not None else None,
        "age_hours": age,
        "this_meal": False,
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
        "summary": summary,
        "item_estimates": estimates_for_text(
            " ".join(filter(None, [summary, first.get("drink") or ""]))),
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
                        records, external_userid: str = "",
                        persisted_metrics: list | None = None,
                        utterance_metrics: list | None = None,
                        focus_meal_id: int | None = None,
                        extra_hints: dict | None = None) -> dict:
    """近期对话从旧到新；餐和运动最新在前。当前句单独放在 user_text。"""
    health = health or {}
    current_bits = {
        line.strip() for line in (user_text or "").splitlines() if line.strip()
    }
    current_bits.add((user_text or "").strip())
    turns = []
    for message in list(history or [])[-12:]:
        content = (getattr(message, "content", None) or "")
        if isinstance(message, dict):
            content = message.get("content") or ""
        if content.strip() in current_bits:
            continue
        line = _turn_line(message)
        if line:
            turns.append(line)
    current_line = f"客户: {(user_text or '')[:800]}"
    if turns and turns[-1] == current_line:
        turns = turns[:-1]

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
        _prefer_newer_photo(meals, history)
        _mark_only_newest_meal(meals)
        if focus_meal_id is not None:
            for meal in meals:
                meal["this_meal"] = meal.get("id") == focus_meal_id

    goals = [str(t) for t in (getattr(profile, "tags", None) or []) if t]
    shadow = getattr(profile, "shadow_data", None) or {}
    extra_goals = shadow.get("goals") if isinstance(shadow, dict) else None
    if isinstance(extra_goals, list):
        for g in extra_goals:
            if g and str(g) not in goals:
                goals.append(str(g))

    hints = conversation_hints(
        user_text, records=records, profile=profile,
        external_userid=external_userid)
    hints.update(_service_hints(
        user_text=user_text, profile=profile, health=health, records=records,
        external_userid=external_userid))
    if extra_hints:
        hints.update(extra_hints)
    plan = health.get("plan") if isinstance(health, dict) else None
    return {
        "user_text": user_text,
        "prior_turns": turns,
        "prior_turns_note": (
            "这些是已经回复过的旧对话，只帮你理解「这顿」「刚才」。"
            "不要回答它们，不要把它们的动作再做一遍。"
            "当前要回答的只有 user_text，历史不会再出现第二遍。"
        ),
        "recent_meals": meals,
        "recent_exercise": exercise,
        "profile": {
            "age": getattr(profile, "age", None),
            "gender": getattr(profile, "gender", None),
            "tags": list(getattr(profile, "tags", None) or []),
            "meds_on_file": bool(getattr(profile, "meds", None)),
            "weight_kg": (health.get("metrics") or {}).get("weight"),
        },
        "goals": goals,
        "latest_metrics": health.get("metrics") or {},
        "open_metric_record": open_metrics,
        "persisted_metrics": list(persisted_metrics or []),
        "utterance_metrics": list(utterance_metrics or []),
        "plan": plan,
        "has_active_plan": bool(plan),
        "focus_meal_id": focus_meal_id,
        "hints": hints,
    }


def _mark_only_newest_meal(meals: list) -> None:
    """「这一餐」只指最新的一餐，不是 36 小时里的每一餐。"""
    if any(meal.get("this_meal") for meal in meals):
        seen = False
        for meal in meals:
            if meal.get("this_meal") and not seen:
                seen = True
            else:
                meal["this_meal"] = False
        return
    chosen = False
    for meal in meals:
        age = meal.get("age_hours")
        if (not chosen and meal.get("id") is not None
                and age is not None and age <= THIS_MEAL_HOURS):
            meal["this_meal"] = True
            chosen = True
        else:
            meal["this_meal"] = False


def _prefer_newer_photo(meals: list, history: list) -> None:
    """会话里更新的餐图才是「这顿」，盖过更早的饮食记录。"""
    image, image_at = _latest_meal_image(history or [])
    if not image:
        return
    photo_age = _age_hours(image_at)
    diet_age = meals[0].get("age_hours") if meals else None
    if meals and photo_age is not None and diet_age is not None and photo_age >= diet_age:
        return
    photo = {
        "id": None,
        "source": "session_photo",
        "created_at": image_at.isoformat() if image_at is not None else None,
        "age_hours": photo_age,
        "this_meal": photo_age is None or photo_age <= THIS_MEAL_HOURS,
        "summary": image[:200],
        "items": [{"name": image[:200]}],
        "item_estimates": estimates_for_text(image),
    }
    meals.insert(0, photo)
    for meal in meals[1:]:
        meal["this_meal"] = False


def _service_hints(*, user_text: str, profile, health, records,
                   external_userid: str) -> dict:
    """方案、档案、健康本在模型在线时不再直接发模板，改成提示。"""
    from shared.constants import service_messages as sm
    hints: dict = {}
    text = user_text or ""
    try:
        from shared.utils.plan_status import is_plan_status_query, render_plan_status
        if is_plan_status_query(text):
            plan = None
            today = None
            if records is not None and profile is not None:
                from persistence.repositories import PlanRepository
                plan = PlanRepository(records.s).get_active(profile.id)
                today = records.today_adherence(profile.id)
            hints["plan_status"] = render_plan_status(plan, today_adh=today)
    except Exception:
        pass
    if any(re.search(p, text) for p in sm.PROFILE_ASK_PATTERNS):
        try:
            from h5.sign import profile_url
            hints["profile_link"] = profile_url(external_userid)
        except Exception:
            hints["profile_link"] = ""
    if any(re.search(p, text) for p in sm.ME_BOOK_ASK_PATTERNS):
        try:
            from h5.sign import me_url
            hints["health_notebook"] = me_url(external_userid)
        except Exception:
            hints["health_notebook"] = ""
    return hints
