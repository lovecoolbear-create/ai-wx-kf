"""顾问侧禁忌冲突检测（Phase 1.6）

只给顾问看：草稿/饮食/待确认文本撞上已确认过敏、在服药+补充剂提及等。
不对客户自动说教；不改写客户可见回执。
"""
from __future__ import annotations

import re
from dataclasses import asdict, dataclass
from typing import Iterable

from shared.constants import redlines

# 常见过敏原/忌口词（出现在已确认 allergy 文本中则纳入比对）
_COMMON_ALLERGENS = (
    "青霉素", "头孢", "阿莫西林", "阿司匹林", "磺胺",
    "花生", "坚果", "海鲜", "虾", "蟹", "贝类", "鱼虾",
    "牛奶", "乳糖", "鸡蛋", "小麦", "大豆",
    "花粉", "尘螨", "芒果", "菠萝",
)

_ALLERGY_EXTRACT = re.compile(
    r"(?:对|过敏)[^，。；;\n]{0,12}|"
    r"[^，。；;\n]{1,8}过敏"
)


@dataclass(frozen=True)
class ConflictFlag:
    kind: str          # allergy_hit | meds_supplement | medication_in_draft
    title: str
    detail: str
    source: str        # meal | draft | pending | safety

    def to_dict(self) -> dict:
        return asdict(self)


def _norm(text: str) -> str:
    return (text or "").strip()


def _join_corpus(parts: Iterable[str]) -> str:
    return "\n".join(p for p in (_norm(x) for x in parts) if p)


def allergen_tokens(safety: list[dict] | None) -> list[str]:
    """从已确认 safety 抽出可比对的过敏原关键词。"""
    found: list[str] = []
    for s in safety or []:
        if not isinstance(s, dict):
            continue
        if str(s.get("kind") or "") != "allergy":
            continue
        text = _norm(str(s.get("text") or ""))
        if not text:
            continue
        for a in _COMMON_ALLERGENS:
            if a in text and a not in found:
                found.append(a)
        # 兜底：整段过敏描述里再抓一次常见词前后
        m = _ALLERGY_EXTRACT.search(text)
        if m:
            frag = m.group(0)
            for a in _COMMON_ALLERGENS:
                if a in frag and a not in found:
                    found.append(a)
    return found


def _meds_list(meds: list | None, safety: list[dict] | None) -> list[str]:
    out: list[str] = []
    for m in meds or []:
        t = _norm(str(m))
        if t and t not in out:
            out.append(t)
    for s in safety or []:
        if not isinstance(s, dict):
            continue
        if str(s.get("kind") or "") != "medication":
            continue
        t = _norm(str(s.get("text") or ""))
        if t and t not in out:
            out.append(t)
    return out


def _any_supplement(text: str) -> bool:
    if not text:
        return False
    for pat in redlines.SUPPLEMENT_PATTERNS:
        if re.search(pat, text, re.I):
            return True
    return False


def _meal_texts(meals: list[dict] | None) -> list[str]:
    out = []
    for m in meals or []:
        if not isinstance(m, dict):
            continue
        bits = [str(m.get("text") or "")]
        feats = m.get("features") or []
        if isinstance(feats, list):
            bits.extend(str(f) for f in feats)
        blob = " ".join(bits).strip()
        if blob:
            out.append(blob)
    return out


def _pending_texts(pending: list | None) -> list[str]:
    out = []
    for p in pending or []:
        ed = getattr(p, "extracted_data", None)
        if ed is None and isinstance(p, dict):
            ed = p.get("extracted_data") or p
        if not isinstance(ed, dict):
            continue
        t = _norm(str(ed.get("text") or ""))
        if t:
            out.append(t)
    return out


def find_safety_conflicts(
    *,
    shadow: dict | None = None,
    meds: list | None = None,
    draft_text: str = "",
    pending: list | None = None,
    extra_texts: list[str] | None = None,
) -> list[ConflictFlag]:
    """扫描影子档案 + 草稿 + 近窗原文，返回顾问可见冲突列表（去重）。"""
    shadow = shadow or {}
    safety = list(shadow.get("safety") or [])
    meals = list(shadow.get("meals") or [])
    meal_blobs = _meal_texts(meals)
    meal_corpus = _join_corpus(meal_blobs)
    draft = _norm(draft_text)
    pend_blobs = _pending_texts(pending)
    pend_corpus = _join_corpus(pend_blobs)
    extra_blobs = [_norm(x) for x in (extra_texts or []) if _norm(x)]
    extra_corpus = _join_corpus(extra_blobs)

    flags: list[ConflictFlag] = []
    seen: set[tuple[str, str]] = set()

    def add(flag: ConflictFlag) -> None:
        key = (flag.kind, flag.detail)
        if key in seen:
            return
        seen.add(key)
        flags.append(flag)

    # 1) 过敏原出现在饮食 / 草稿 / 近窗原文
    tokens = allergen_tokens(safety)
    for token in tokens:
        for blob in meal_blobs:
            if token in blob:
                add(ConflictFlag(
                    kind="allergy_hit",
                    title="饮食可能撞过敏",
                    detail=f"已确认过敏含「{token}」，最近饮食提到：{blob[:40]}",
                    source="meal",
                ))
        if token and token in draft:
            add(ConflictFlag(
                kind="allergy_hit",
                title="草稿可能撞过敏",
                detail=f"已确认过敏含「{token}」，回复草稿中出现该词",
                source="draft",
            ))
        for blob in extra_blobs:
            if token in blob:
                add(ConflictFlag(
                    kind="allergy_hit",
                    title="近窗对话可能撞过敏",
                    detail=f"已确认过敏含「{token}」，近窗消息：{blob[:40]}",
                    source="recent",
                ))
                break

    # 2) 在服药（画像 meds 或已确认 medication）+ 文本提到补充剂
    med_list = _meds_list(meds, safety)
    if med_list:
        med_note = "、".join(med_list[:5])
        if _any_supplement(meal_corpus):
            add(ConflictFlag(
                kind="meds_supplement",
                title="在服药 × 补充剂提及",
                detail=f"客户在服/已确认用药：{med_note}；最近饮食语境提到保健品/营养素",
                source="meal",
            ))
        if _any_supplement(draft):
            add(ConflictFlag(
                kind="meds_supplement",
                title="在服药 × 草稿提补充剂",
                detail=f"客户在服/已确认用药：{med_note}；草稿提到保健品/营养素——请人工改写后再发",
                source="draft",
            ))
        if _any_supplement(pend_corpus):
            add(ConflictFlag(
                kind="meds_supplement",
                title="在服药 × 待确认含补充剂",
                detail=f"客户在服/已确认用药：{med_note}；待确认条目含补充剂相关描述",
                source="pending",
            ))
        if _any_supplement(extra_corpus):
            add(ConflictFlag(
                kind="meds_supplement",
                title="在服药 × 近窗提补充剂",
                detail=f"客户在服/已确认用药：{med_note}；近窗对话提到保健品/营养素",
                source="recent",
            ))

    # 3) 已确认用药禁忌出现在草稿里的「停/换药」措辞（顾问自检）
    if med_list and draft:
        for pat in redlines.DRUG_GIVE_PATTERNS + redlines.DRUG_ASK_PATTERNS:
            if re.search(pat, draft):
                add(ConflictFlag(
                    kind="medication_in_draft",
                    title="草稿含用药调整措辞",
                    detail="草稿疑似涉及停药/换药/调剂量，请勿直接发给客户",
                    source="draft",
                ))
                break

    return flags


def conflicts_as_dicts(**kwargs) -> list[dict]:
    return [f.to_dict() for f in find_safety_conflicts(**kwargs)]
