"""沟通策略草稿：近窗事实打包 + 模板兜底（LLM 用 prompt_advice_strategy_v1.md）

铁律：
- 只陈述档案事实；无数据写「暂无最近记录」
- 默认不发送；落库 AdviceDraft(kind=followup)
- 报告类只提示「由营养师决定是否发、何时发」
- 生成后应过 SafetyGate（调用方负责）
"""
from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

from ai_platform.shadow.howami import WINDOW_DAYS, slice_recent

PROMPT_PATH = Path(__file__).with_name("prompt_advice_strategy_v1.md")

Trigger = Literal[
    "missed_dose",
    "abnormal_vital",
    "new_data",
    "interval_care",
    "report_ready",
    "manual",
]

TRIGGER_LABELS: dict[str, str] = {
    "missed_dose": "漏服或依从缺口",
    "abnormal_vital": "异常体征或不适反馈",
    "new_data": "近窗有新数据",
    "interval_care": "达到关怀间隔",
    "report_ready": "报告草稿就绪，待营养师决定是否发、何时发",
    "manual": "顾问手动生成",
}

_EMPTY = "暂无最近记录"


def load_system_prompt() -> str:
    """从 markdown 取出 System 段（到下一个 ## 为止）。"""
    text = PROMPT_PATH.read_text(encoding="utf-8")
    start = text.find("## System")
    if start < 0:
        return text
    rest = text[start + len("## System"):]
    end = rest.find("\n## ")
    body = rest if end < 0 else rest[:end]
    return body.strip()


def _fmt_item_time(item: dict) -> str:
    raw = item.get("recorded_at") or item.get("time") or ""
    if not isinstance(raw, str) or not raw:
        return ""
    # 取日期部分便于话术引用
    if "T" in raw:
        return raw.split("T", 1)[0]
    return raw[:10] if len(raw) >= 10 else raw


def build_facts_block(shadow_slice: dict) -> str:
    """拼装 User 消息用的【档案事实包】纯文本。"""
    lines: list[str] = []

    # 依从：当前影子结构未必有 adhesion；从 lifestyle/emotion 文本里不做猜，
    # 留给调用方在 extra_adherence 注入。此处只出结构占位。
    lines.append("补充剂/依从：")
    lines.append(f"- {_EMPTY}")

    vitals = shadow_slice.get("vitals") or []
    lines.append("体征：")
    if not vitals:
        lines.append(f"- {_EMPTY}")
    else:
        for v in vitals[-8:]:
            day = _fmt_item_time(v)
            prefix = f"{day} " if day else ""
            name = v.get("name") or v.get("type") or "体征"
            unit = (v.get("unit") or "").strip()
            val = v.get("value")
            bit = f"{prefix}{name} {val}"
            if unit:
                bit = f"{bit} {unit}"
            lines.append(f"- {bit}".rstrip())

    meals = shadow_slice.get("meals") or []
    lines.append("饮食：")
    if not meals:
        lines.append(f"- {_EMPTY}")
    else:
        for m in meals[-5:]:
            day = _fmt_item_time(m)
            prefix = f"{day} " if day else ""
            text = str(m.get("text") or "").strip() or "（无原文）"
            feats = m.get("features") or []
            feat_note = f"；特征：{'、'.join(feats[:5])}" if feats else ""
            lines.append(f"- {prefix}「{text}」{feat_note}".rstrip())

    exercise = shadow_slice.get("exercise") or []
    lines.append("运动：")
    if not exercise:
        lines.append(f"- {_EMPTY}")
    else:
        for e in exercise[-5:]:
            day = _fmt_item_time(e)
            prefix = f"{day} " if day else ""
            bit = str(e.get("activity") or "")
            if e.get("distance_text"):
                bit = f"{bit} {e['distance_text']}".strip()
            elif e.get("duration_text"):
                bit = f"{bit} {e['duration_text']}".strip()
            if bit:
                lines.append(f"- {prefix}{bit}".rstrip())

    emotion = shadow_slice.get("emotion") or []
    lifestyle = shadow_slice.get("lifestyle") or []
    lines.append("情绪/生活：")
    tags = []
    for e in emotion[-5:]:
        if e.get("label"):
            tags.append(str(e["label"]))
    for e in lifestyle[-5:]:
        if e.get("label"):
            tags.append(str(e["label"]))
    if tags:
        lines.append(f"- {'、'.join(dict.fromkeys(tags))}")
    else:
        lines.append(f"- {_EMPTY}")

    return "\n".join(lines)


def build_safety_block(shadow_slice: dict) -> str:
    safety = shadow_slice.get("safety") or []
    if not safety:
        return f"- {_EMPTY}"
    bits = []
    for s in safety[-8:]:
        kind = s.get("kind") or ""
        text = s.get("text") or ""
        bits.append(f"- {kind}·{text}".strip("·"))
    return "\n".join(bits) if bits else f"- {_EMPTY}"


def inject_adherence(facts_block: str, adherence_lines: list[str] | None) -> str:
    """用调用方提供的依从行替换事实包里的占位。"""
    if not adherence_lines:
        return facts_block
    marker = "补充剂/依从：\n- " + _EMPTY
    replacement = "补充剂/依从：\n" + "\n".join(
        f"- {ln}" if not ln.startswith("-") else ln for ln in adherence_lines
    )
    if marker in facts_block:
        return facts_block.replace(marker, replacement, 1)
    return facts_block


def build_user_payload(
    *,
    facts_block: str,
    safety_block: str,
    pending_safety_block: str = "",
    trigger: Trigger | str = "manual",
    client_name: str = "您",
    window_days: int = WINDOW_DAYS,
    days_since_last_draft: int | None = None,
    today: str | None = None,
) -> str:
    if today is None:
        # 北京时间日期
        from datetime import timedelta
        bj = datetime.now(timezone.utc) + timedelta(hours=8)
        today = bj.strftime("%Y-%m-%d")
    since = "无" if days_since_last_draft is None else str(days_since_last_draft)
    pending = pending_safety_block.strip() or f"- {_EMPTY}"
    trigger_label = TRIGGER_LABELS.get(str(trigger), str(trigger))
    return (
        f"今日：{today}（北京时间）\n"
        f"客户称呼可用：{client_name}\n"
        f"触发原因：{trigger}（{trigger_label}）\n"
        f"距上次沟通策略草稿：{since} 天\n"
        f"窗口：近 {window_days} 天\n\n"
        f"【档案事实包】（唯一事实来源；未列出的一律视为「暂无」）\n"
        f"{facts_block}\n\n"
        f"【已确认安全信息】（只提醒，不指导用药）\n"
        f"{safety_block}\n\n"
        f"【待确认安全候选】（尚未写入正式档案；勿当作已确认事实写进话术）\n"
        f"{pending}\n\n"
        "请按 System 规定的格式输出沟通策略草稿。"
    )


def _priority_for(trigger: str, shadow_slice: dict) -> str:
    if trigger in ("missed_dose", "abnormal_vital", "report_ready"):
        return "高"
    has_data = any(
        shadow_slice.get(k)
        for k in ("vitals", "meals", "exercise", "emotion", "lifestyle")
    )
    if trigger == "new_data" and has_data:
        return "中"
    return "低" if not has_data else "中"


def build_strategy_draft_template(
    shadow_slice: dict,
    *,
    trigger: Trigger | str = "manual",
    client_name: str = "您",
    adherence_lines: list[str] | None = None,
    window_days: int = WINDOW_DAYS,
) -> str:
    """零 LLM 模板兜底：结构与 Prompt 一致，只引用事实。"""
    facts = inject_adherence(build_facts_block(shadow_slice), adherence_lines)
    safety = build_safety_block(shadow_slice)
    priority = _priority_for(str(trigger), shadow_slice)
    trigger_label = TRIGGER_LABELS.get(str(trigger), str(trigger))

    vitals = shadow_slice.get("vitals") or []
    meals = shadow_slice.get("meals") or []
    has_any = bool(
        vitals or meals or shadow_slice.get("exercise")
        or shadow_slice.get("emotion") or shadow_slice.get("lifestyle")
        or adherence_lines
    )

    # 简要三行：从事实包抽，避免模型幻觉
    adhere_brief = (
        "；".join(adherence_lines[:3]) if adherence_lines else _EMPTY
    )
    if vitals:
        v = vitals[-1]
        day = _fmt_item_time(v)
        vital_brief = (
            f"{day + ' ' if day else ''}"
            f"{v.get('name') or v.get('type')} {v.get('value')}"
            f"{(' ' + v['unit']) if v.get('unit') else ''}"
        ).rstrip()
        if len(vitals) > 1:
            vital_brief += f"（近窗共 {len(vitals)} 条）"
    else:
        vital_brief = _EMPTY

    other_bits = []
    if meals:
        texts = [str(m.get("text") or "") for m in meals[-2:] if m.get("text")]
        if texts:
            other_bits.append("饮食：" + "；".join(texts))
    for key, label in (("exercise", "运动"), ("emotion", "状态"), ("lifestyle", "生活")):
        items = shadow_slice.get(key) or []
        labs = []
        for it in items[-3:]:
            labs.append(str(it.get("activity") or it.get("label") or it.get("text") or ""))
        labs = [x for x in labs if x]
        if labs:
            other_bits.append(f"{label}：{'、'.join(labs)}")
    other_brief = "；".join(other_bits) if other_bits else _EMPTY

    if str(trigger) == "report_ready":
        topics = [
            "提醒自己：报告/小结草稿已在工作台，由你决定是否发给客户、何时发",
        ]
        script = (
            f"（本条不发给客户）工作台里已有报告相关草稿。"
            f"请营养师/顾问决定是否发送、何时发送；系统不会自动发。"
        )
        notes = [
            "报告不会自动发；最终由营养师决定",
            "本草稿仅待办提示，勿一键群发",
        ]
    elif not has_any:
        topics = [
            "最近记录不多，先开放式关心整体感觉",
        ]
        script = (
            f"{client_name}最近还好吗？"
            f"这阵子档案里记录不多，有空的话跟我随便说说最近身体感觉就行。"
        )
        notes = [
            "近窗数据少，勿编造指标或养生口号",
            "本草稿默认不发送，由你决定是否发、怎么改",
        ]
    else:
        topics = []
        if adherence_lines or str(trigger) == "missed_dose":
            topics.append("关心服用是否跟得上，不说教")
        if vitals or str(trigger) == "abnormal_vital":
            topics.append("基于已记体征问问主观感觉（不解读成疾病）")
        if not topics:
            topics.append("基于近窗真实记录聊 1 个最相关点")
        topics = topics[:2]

        script_parts = []
        if adherence_lines:
            script_parts.append("最近服用还顺利吗？有哪天不太方便吃上也可以跟我说一声")
        if vitals:
            v = vitals[-1]
            day = _fmt_item_time(v)
            script_parts.append(
                f"看到{day + '记过' if day else '记过'}一次"
                f"{v.get('name') or v.get('type')} {v.get('value')}"
                f"{(' ' + v['unit']) if v.get('unit') else ''}，"
                f"这几天自己感觉怎么样？"
            )
        if meals and not script_parts:
            t = str(meals[-1].get("text") or "最近饮食")
            script_parts.append(f"看到你提过「{t}」，最近吃得还习惯吗？")
        if not script_parts:
            script_parts.append("最近怎么样？有空跟我说说就行")
        script = f"{client_name}，" + "".join(script_parts)
        if not script.endswith("？") and not script.endswith("。"):
            script += "。"

        notes = [
            "只引用档案事实；无记录处勿脑补",
            "勿诊断、勿改药、勿荐品、勿承诺疗效",
            "本草稿默认不发送，由你决定是否发、怎么改",
        ]
        if safety and _EMPTY not in safety:
            notes.insert(0, "见下方已确认安全信息：只提醒，不指导用药或停药")

    topic_lines = "\n".join(f"{i}. {t}" for i, t in enumerate(topics, 1))
    note_lines = "\n".join(f"- {n}" for n in notes)

    # 把事实包嵌进简要，方便顾问扫一眼核对
    return (
        f"【优先级】{priority}\n"
        f"【触发】{trigger_label}\n\n"
        f"【近期情况简要】\n"
        f"- 补充剂/依从：{adhere_brief}\n"
        f"- 体征/反馈：{vital_brief}\n"
        f"- 饮食/运动/其他：{other_brief}\n\n"
        f"【可聊话题建议】（仅 1～2 条）\n"
        f"{topic_lines}\n\n"
        f"【参考话术】\n"
        f"「{script}」\n\n"
        f"【注意事项】\n"
        f"{note_lines}\n\n"
        f"── 事实核对（近 {window_days} 天）──\n"
        f"{facts}\n\n"
        f"── 已确认安全 ──\n"
        f"{safety}"
    )


def generate_advice_strategy(
    shadow: dict,
    *,
    trigger: Trigger | str = "manual",
    client_name: str = "您",
    adherence_lines: list[str] | None = None,
    pending_safety_block: str = "",
    days_since_last_draft: int | None = None,
    window_days: int = WINDOW_DAYS,
    profile_summary: dict | None = None,
) -> dict[str, Any]:
    """打包事实 + 模板草稿；LLM 接入时用 system/user 字段即可。"""
    sliced = slice_recent(shadow, days=window_days)
    facts = inject_adherence(build_facts_block(sliced), adherence_lines)
    if profile_summary and str(profile_summary.get("text") or "").strip():
        facts = (
            facts
            + "\n滚动摘要（若有，ADR-004）：\n- "
            + str(profile_summary.get("text")).strip()
        )
    safety = build_safety_block(sliced)
    user = build_user_payload(
        facts_block=facts,
        safety_block=safety,
        pending_safety_block=pending_safety_block,
        trigger=trigger,
        client_name=client_name,
        window_days=window_days,
        days_since_last_draft=days_since_last_draft,
    )
    draft = build_strategy_draft_template(
        sliced,
        trigger=trigger,
        client_name=client_name,
        adherence_lines=adherence_lines,
        window_days=window_days,
    )
    return {
        "kind": "followup",
        "window_days": window_days,
        "trigger": trigger,
        "priority": _priority_for(str(trigger), sliced),
        "system_prompt": load_system_prompt(),
        "user_payload": user,
        "draft": draft,
        "auto_send": False,
        "report_send_policy": "nutritionist_decides",
        "slice": {
            "vitals_n": len(sliced.get("vitals") or []),
            "meals_n": len(sliced.get("meals") or []),
            "safety_n": len(sliced.get("safety") or []),
        },
    }
