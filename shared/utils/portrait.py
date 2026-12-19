"""客户画像事实块：注入理解层/终审，并兜底纠错「有却说没有」。

工作台能看见的年龄/性别等，客服回复也必须能看见；不能靠模型自己「注意」到。
"""
from __future__ import annotations

import re
from typing import Any, Optional


_PROFILE_FACT_ASK = re.compile(
    r"(年龄|几岁|岁数|多大|性别|男女|我的档案|有(?:没有|没)档案|档案吗|我的信息|"
    r"我的资料|档案里|知道我的|了解我的|完善度|授权|基本信息|填写过)"
)

# 回复在否认已知画像字段
_DENY_AGE = re.compile(
    r"(没有|未|没)[^。\n]{0,16}年龄"
    r"|年龄[^。\n]{0,12}(没有|未录入|未填写|不清楚|不知道|没看到|未看到)"
)
_DENY_GENDER = re.compile(
    r"(没有|未|没)[^。\n]{0,16}性别"
    r"|性别[^。\n]{0,12}(没有|未录入|未填写|不清楚|不知道)"
)
_DENY_PROFILE = re.compile(
    r"(没有|未|没)[^。\n]{0,16}档案"
    r"|档案[^。\n]{0,16}(没有|未|还没|未同步|没同步|未录入)"
    r"|关键信息还没有"
    r"|还没有录入"
    r"|只(?:保留|记录)了您?近期"
)


def _field(status_value) -> dict:
    has = status_value not in (None, "", [], {})
    return {"status": "有" if has else "暂无", "value": status_value if has else None}


def build_portrait_facts(
    client=None,
    health: Optional[dict] = None,
    *,
    service_mode: Optional[str] = None,
    consented: Optional[bool] = None,
    completeness: Optional[float] = None,
) -> dict[str, Any]:
    """紧凑、诚实的画像块。每个关键字段都标 有/暂无，避免模型把空 tags 说成「没档案」。"""
    age = getattr(client, "age", None) if client is not None else None
    gender = getattr(client, "gender", None) if client is not None else None
    tags = list(getattr(client, "tags", None) or []) if client is not None else []
    meds = list(getattr(client, "meds", None) or []) if client is not None else []
    if completeness is None and client is not None:
        completeness = getattr(client, "profile_completeness", None)
    if service_mode is None and client is not None:
        service_mode = getattr(client, "service_mode", None)
    if consented is None and client is not None:
        consented = bool(getattr(client, "consented_at", None) or getattr(client, "consented", None))

    health = health or {}
    plan = health.get("plan") or {}
    if not isinstance(plan, dict):
        plan = {}
    from shared.utils.health_book import customer_plan_label, looks_internal_plan_title
    raw_title = str(plan.get("title") or "").strip()
    explicit_goal = str(plan.get("goal") or "").strip()
    # 客户可见方案名沿用 customer_plan_label：人话标题优先，内部代号换成品名。
    # 方案名不是客户目标。只有档案里另写、且不同于方案名的目标原文才算目标。
    plan_title = customer_plan_label(raw_title, plan.get("items") or []) or None
    goal = None
    if (explicit_goal
            and explicit_goal != raw_title
            and explicit_goal != (plan_title or "")
            and not looks_internal_plan_title(explicit_goal)):
        goal = explicit_goal
    metrics = health.get("metrics") or {}
    recent_diet = health.get("recent_diet") or []
    recent_timeline = health.get("recent_timeline") or []

    fields = {
        "age": _field(age),
        "gender": _field(gender),
        "tags": _field(tags),
        "meds": _field(meds),
        "plan": _field(plan_title),
        "goal": _field(goal),
    }
    bits = []
    bits.append(f"年龄 {age}" if age is not None else "年龄 暂无")
    bits.append(f"性别 {gender}" if gender else "性别 暂无")
    bits.append("慢病 " + ("、".join(str(t) for t in tags[:6]) if tags else "暂无"))
    bits.append("用药 " + ("、".join(str(m) for m in meds[:6]) if meds else "暂无"))
    if plan_title:
        bits.append(f"方案 {plan_title}")
    if goal:
        bits.append(f"目标 {goal}")
    elif not plan_title:
        bits.append("目标 暂无")
    if completeness is not None:
        try:
            bits.append(f"完善度 {int(round(float(completeness) * 100))}%")
        except (TypeError, ValueError):
            pass
    if service_mode:
        bits.append(f"模式 {service_mode}")
    advisor_userid = ""
    if client is not None:
        advisor_userid = (
            getattr(client, "bound_advisor_userid", None) or "").strip()
    if advisor_userid:
        bits.append(f"归属顾问 {advisor_userid}")
        ownership = "advisor"
    else:
        bits.append("归属 散户")
        ownership = "walk_in"
    fields["advisor"] = _field(advisor_userid or None)
    if consented is not None:
        bits.append("授权 是" if consented else "授权 否")

    return {
        "age": age,
        "gender": gender,
        "tags": tags[:8],
        "meds": meds[:8],
        "plan_title": (str(plan_title)[:60] if plan_title else None),
        "goal": (str(goal)[:60] if goal else None),
        "completeness": completeness,
        "service_mode": service_mode,
        "bound_advisor_userid": advisor_userid or None,
        "ownership": ownership,
        "consented": consented,
        "fields": fields,
        "summary_line": " · ".join(bits),
        "recent_records": {
            "diet": "有" if recent_diet else "暂无",
            "metrics": "有" if metrics else "暂无",
            "timeline": "有" if recent_timeline else "暂无",
            # 条数不裸露。要看列表长度，连同 diet_span 的起止和是否封顶一起看。
            "diet_span": health.get("diet_span"),
            "diet_stale": bool(health.get("diet_stale")),
            "metric_types": list(metrics.keys())[:8],
        },
        "note": "以上为系统档案事实。问年龄/性别/档案/信息时必须按 fields 回答；"
                "status=有 时禁止说没有/未录入；status=暂无 时说暂无，禁止编造。"
                "方案名是正在执行的补充方案，不是已经完成的目标。"
                "今天吃没吃只表示当天有没有按方案吃，不等于目标完成。"
                "归属是代码事实：有顾问就只能说这位，没有就说散户、没有顾问归属，"
                "不要说成另一位顾问。",
    }


def asks_profile_fact(text: str) -> bool:
    return bool(_PROFILE_FACT_ASK.search(text or ""))


def reply_denies_known_portrait(reply: str, portrait: dict | None) -> bool:
    """回复是否在否认 portrait 里已经有的事实。"""
    if not portrait:
        return False
    text = reply or ""
    fields = portrait.get("fields") or {}
    if (fields.get("age") or {}).get("status") == "有" and _DENY_AGE.search(text):
        return True
    if (fields.get("gender") or {}).get("status") == "有" and _DENY_GENDER.search(text):
        return True
    # 「没档案 / 关键信息未录入」——只要有任一画像字段或完善度>0 就不成立
    has_any = any(
        (fields.get(k) or {}).get("status") == "有"
        for k in ("age", "gender", "tags", "meds", "goal", "plan")
    )
    try:
        comp = float(portrait.get("completeness") or 0)
    except (TypeError, ValueError):
        comp = 0.0
    if (has_any or comp > 0) and _DENY_PROFILE.search(text):
        return True
    return False


def render_portrait_answer(user_text: str, portrait: dict) -> str:
    """画像事实题的代码兜底答法（不问模型）。"""
    fields = portrait.get("fields") or {}
    age = (fields.get("age") or {}).get("value")
    gender = (fields.get("gender") or {}).get("value")
    tags = portrait.get("tags") or []
    meds = portrait.get("meds") or []
    goal = portrait.get("goal")
    plan_title = portrait.get("plan_title")
    recent = portrait.get("recent_records") or {}
    blob = user_text or ""

    if re.search(r"年龄|几岁|岁数|多大", blob):
        if age is not None:
            return f"知道，档案里您的年龄是 {age} 岁。"
        return "档案里年龄这一项暂无。您可以直接告诉我，比如「今年三十五」，我帮您记下。"

    if re.search(r"性别|男女", blob):
        if gender:
            return f"档案里您的性别是 {gender}。"
        return "档案里性别这一项暂无。您可以说「男」或「女」，我帮您记下。"

    # 有没有档案 / 我的信息 / 知道我吗
    lines = ["有的，系统里有您的档案。"]
    filled = []
    if age is not None:
        filled.append(f"年龄 {age} 岁")
    if gender:
        filled.append(f"性别 {gender}")
    if tags:
        filled.append("慢病 " + "、".join(str(t) for t in tags[:6]))
    if meds:
        filled.append("用药 " + "、".join(str(m) for m in meds[:6]))
    if plan_title:
        filled.append(f"方案 {plan_title}")
    if goal:
        filled.append(f"目标 {goal}")
    empty = []
    if age is None:
        empty.append("年龄")
    if not gender:
        empty.append("性别")
    if not tags:
        empty.append("慢病标签")
    if not meds:
        empty.append("用药")
    if not goal and not plan_title:
        empty.append("目标")
    if filled:
        lines.append("目前已有：" + "；".join(filled) + "。")
    if empty:
        lines.append("暂无：" + "、".join(empty) + "。")
    diet_s = recent.get("diet")
    met_s = recent.get("metrics")
    if diet_s == "有" or met_s == "有":
        bits = []
        diet_stale = bool(recent.get("diet_stale"))
        if diet_s == "有":
            bits.append("更早的饮食打卡" if diet_stale else "饮食打卡")
        if met_s == "有":
            bits.append("体征记录")
        lead = "另外还有" if diet_stale else "另外还有近期的"
        lines.append(lead + "、".join(bits) + "。")
    return "\n".join(lines)


def guard_portrait_reply(user_text: str, reply: str, portrait: dict | None) -> str:
    """画像题若模型否认已知事实，改用代码答法。"""
    if not portrait or not asks_profile_fact(user_text):
        return reply
    if reply_denies_known_portrait(reply, portrait):
        return render_portrait_answer(user_text, portrait)
    return reply
