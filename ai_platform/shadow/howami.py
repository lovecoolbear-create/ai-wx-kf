"""固定技能「我最近怎么样」：先拉近 14 天影子档案，再生成草稿（默认不发送）

铁律：
- 必须引用档案事实；无数据时明确说「近 14 天还没有足够记录」
- 不诊断、不荐品、不停药；生成后过 SafetyGate
- 只写入 AdviceDraft(kind=howami)，由顾问复制/改写后自行发送
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

from ai_platform.safety_gate.gate import ClientContext, GateAction, SafetyGate
from shared.config.settings import RecordTypeConfig
from shared.schemas.understanding import UnderstandingOutput

WINDOW_DAYS = 14


def _parse_ts(item: dict) -> datetime | None:
    raw = item.get("recorded_at") or item.get("time")
    if not raw or not isinstance(raw, str):
        return None
    # ISO
    try:
        if "T" in raw or raw.count("-") >= 2:
            return datetime.fromisoformat(raw.replace("Z", "+00:00")).replace(tzinfo=None)
    except ValueError:
        pass
    return None


def slice_recent(shadow: dict, *, days: int = WINDOW_DAYS) -> dict:
    """截取近 N 天；无时间戳的条目视为「近期」保留（最多各 20 条）。"""
    cutoff = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=days)
    keys = ("vitals", "meals", "exercise", "safety", "emotion", "lifestyle")
    out: dict[str, list] = {k: [] for k in keys}
    for key in keys:
        dated, undated = [], []
        for item in shadow.get(key) or []:
            if not isinstance(item, dict):
                continue
            ts = _parse_ts(item)
            if ts is None:
                undated.append(item)
            elif ts >= cutoff:
                dated.append(item)
        merged = dated + undated
        out[key] = merged[-20:]
    return out


def build_howami_draft(shadow_slice: dict) -> str:
    """纯模板生成：只陈述档案里有的事实，不做因果/诊断。"""
    vitals = shadow_slice.get("vitals") or []
    meals = shadow_slice.get("meals") or []
    exercise = shadow_slice.get("exercise") or []
    safety = shadow_slice.get("safety") or []
    emotion = shadow_slice.get("emotion") or []
    lifestyle = shadow_slice.get("lifestyle") or []

    if not (vitals or meals or exercise or safety or emotion or lifestyle):
        return (
            f"近 {WINDOW_DAYS} 天档案里还没有足够的体征、饮食或运动记录，"
            "暂时没法概括「最近怎么样」。您方便的话，测到血压/血糖、吃了什么或运动跟我说一声，我帮您记上。"
        )

    parts: list[str] = [f"根据近 {WINDOW_DAYS} 天记下的内容，简单说一下："]

    bp = [v for v in vitals if v.get("type") == "blood_pressure"]
    bg = [v for v in vitals if v.get("type") == "blood_sugar"]
    wt = [v for v in vitals if v.get("type") == "weight"]
    other = [v for v in vitals if v.get("type") not in (
        "blood_pressure", "blood_sugar", "weight")]

    if bp:
        vals = "、".join(f"{v.get('value')}" for v in bp[-5:])
        parts.append(f"· 血压记录过：{vals} mmHg（共 {len(bp)} 次）。")
    if bg:
        vals = "、".join(f"{v.get('value')}" for v in bg[-5:])
        parts.append(f"· 血糖记录过：{vals} mmol/L（共 {len(bg)} 次）。")
    if wt:
        last = wt[-1]
        parts.append(
            f"· 体重最近一次：{last.get('value')} {last.get('unit') or ''}。"
            .rstrip()
        )
    for v in other[-3:]:
        parts.append(
            f"· {v.get('type')}：{v.get('value')} {v.get('unit') or ''}".rstrip()
        )

    if meals:
        texts = [str(m.get("text") or "") for m in meals[-5:] if m.get("text")]
        feats = []
        for m in meals:
            feats.extend(m.get("features") or [])
        feat_note = ""
        if feats:
            # 去重保序
            uniq = list(dict.fromkeys(feats))
            feat_note = f"；提到的口味特征有：{'、'.join(uniq[:5])}"
        parts.append(f"· 饮食随手记：{'；'.join(texts)}{feat_note}。")

    if exercise:
        bits = []
        for e in exercise[-5:]:
            bit = str(e.get("activity") or "")
            if e.get("distance_text"):
                bit = f"{bit} {e['distance_text']}".strip()
            elif e.get("duration_text"):
                bit = f"{bit} {e['duration_text']}".strip()
            if bit:
                bits.append(bit)
        if bits:
            parts.append(f"· 运动随手记：{'；'.join(bits)}。")

    if safety:
        bits = []
        for s in safety[-5:]:
            bits.append(f"{s.get('kind') or ''}·{s.get('text') or ''}".strip("·"))
        parts.append(f"· 已确认需留意：{'；'.join(bits)}。")

    if emotion:
        labs = [str(e.get("label") or "") for e in emotion[-5:] if e.get("label")]
        if labs:
            parts.append(f"· 情绪/状态随手记：{'、'.join(labs)}。")
    if lifestyle:
        labs = [str(e.get("label") or "") for e in lifestyle[-5:] if e.get("label")]
        if labs:
            parts.append(f"· 生活场景随手记：{'、'.join(labs)}。")

    parts.append(
        "这些只是记录摘要，不是诊断或用药建议。"
        "若有不适或指标异常，请及时联系医生。"
    )
    return "\n".join(parts)


def build_howami_from_summary(summary: dict | None, near: dict) -> str:
    """ADR-004：默认吃滚动摘要 + 近窗截断明细，不 dump 全历史。"""
    summary = summary or {}
    head = str(summary.get("text") or "").strip()
    if not head:
        return build_howami_draft(near)

    parts: list[str] = [head, "", "近窗补充："]
    vitals = (near.get("vitals") or [])[-3:]
    meals = (near.get("meals") or [])[-2:]
    exercise = (near.get("exercise") or [])[-2:]
    added = False
    for v in vitals:
        parts.append(
            f"· 最近体征 {v.get('type')} {v.get('value')} "
            f"{v.get('unit') or ''}".rstrip()
        )
        added = True
    for m in meals:
        if m.get("text"):
            parts.append(f"· 最近饮食 {m.get('text')}")
            added = True
    for e in exercise:
        bit = str(e.get("activity") or "")
        if e.get("distance_text"):
            bit = f"{bit} {e['distance_text']}".strip()
        elif e.get("duration_text"):
            bit = f"{bit} {e['duration_text']}".strip()
        if bit:
            parts.append(f"· 最近运动 {bit}")
            added = True
    if not added:
        parts.append("· 近窗暂无比摘要更新的明细。")
    parts.append(
        "这些只是记录摘要，不是诊断或用药建议。"
        "若有不适或指标异常，请及时联系医生。"
    )
    return "\n".join(parts)


def gate_howami_draft(draft: str, *, meds: list | None = None,
                      completeness: float = 0.9) -> tuple[str, list[str]]:
    """草稿过闸门；命中红线则换固定话术。返回 (最终草稿, alerts)。"""
    gate = SafetyGate(RecordTypeConfig())
    out = UnderstandingOutput.model_validate({
        "intent": "qa",
        "qa_subtype": "lifestyle",
        "extracted_data": {"metrics": [], "diet": [], "exercise": [], "symptoms": []},
        "risk_flags": ["NONE"],
        "clarification_needed": False,
        "draft_reply": draft,
    })
    ctx = ClientContext(
        client_id="howami",
        meds=list(meds or []),
        profile_completeness=completeness,
    )
    # 用中性触发句，避免输入侧红线误伤「摘要」本身
    result = gate.run("我最近怎么样", out, ctx)
    alerts = list(result.alerts or [])
    if result.action in (GateAction.REPLACE_REPLY, GateAction.ALERT,
                         GateAction.TRANSFER_HUMAN, GateAction.CLARIFY):
        return result.reply, alerts
    return result.reply or draft, alerts


def generate_howami(shadow: dict, *, meds: list | None = None,
                    completeness: float = 0.9,
                    profile_summary: dict | None = None,
                    newest_record_at: datetime | None = None) -> dict[str, Any]:
    from shared.utils.health_book import summary_is_stale
    sliced = slice_recent(shadow, days=WINDOW_DAYS)
    # 摘要比最新记录旧 / 已出窗口：不再拿旧摘要当开头，直接按近窗明细重写
    stale = summary_is_stale(profile_summary, newest_record_at)
    if stale:
        profile_summary = None
    if profile_summary and str(profile_summary.get("text") or "").strip():
        raw = build_howami_from_summary(profile_summary, sliced)
        used_summary = True
    else:
        raw = build_howami_draft(sliced)
        used_summary = False
    final, alerts = gate_howami_draft(raw, meds=meds, completeness=completeness)
    return {
        "window_days": WINDOW_DAYS,
        "used_summary": used_summary,
        "summary_stale": stale,
        "slice": {
            "vitals_n": len(sliced["vitals"]),
            "meals_n": len(sliced["meals"]),
            "safety_n": len(sliced["safety"]),
        },
        "draft_raw": raw,
        "draft": final,
        "alerts": alerts,
        "gated": final != raw,
    }
