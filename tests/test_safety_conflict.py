"""Phase 1.6：顾问侧禁忌冲突检测"""
from __future__ import annotations

from shared.utils.safety_conflict import allergen_tokens, find_safety_conflicts


def test_allergy_hit_in_meal():
    shadow = {
        "safety": [{"kind": "allergy", "text": "我对青霉素过敏"}],
        "meals": [{"text": "吃了含青霉素残留的不太放心", "features": []}],
    }
    flags = find_safety_conflicts(shadow=shadow, meds=[])
    assert any(f.kind == "allergy_hit" and f.source == "meal" for f in flags)
    assert "青霉素" in allergen_tokens(shadow["safety"])


def test_no_allergy_false_positive():
    shadow = {
        "safety": [{"kind": "allergy", "text": "我对青霉素过敏"}],
        "meals": [{"text": "清蒸鱼配青菜", "features": []}],
    }
    flags = find_safety_conflicts(shadow=shadow, meds=[])
    assert not any(f.kind == "allergy_hit" for f in flags)


def test_meds_plus_supplement_in_draft():
    flags = find_safety_conflicts(
        shadow={"safety": [], "meals": []},
        meds=["二甲双胍"],
        draft_text="可以考虑补充一点鱼油和维生素C",
    )
    assert any(f.kind == "meds_supplement" and f.source == "draft" for f in flags)


def test_meds_from_safety_medication_kind():
    flags = find_safety_conflicts(
        shadow={
            "safety": [{"kind": "medication", "text": "在吃二甲双胍"}],
            "meals": [{"text": "朋友让我补铬", "features": []}],
        },
        meds=[],
    )
    assert any(f.kind == "meds_supplement" and f.source == "meal" for f in flags)


def test_no_conflict_when_clean():
    flags = find_safety_conflicts(
        shadow={
            "safety": [{"kind": "allergy", "text": "花生过敏"}],
            "meals": [{"text": "清蒸鱼", "features": []}],
        },
        meds=[],
        draft_text="近两天血压还算平稳。",
    )
    assert flags == []


def test_drug_wording_in_draft_flagged():
    flags = find_safety_conflicts(
        shadow={"safety": [], "meals": []},
        meds=["缬沙坦"],
        draft_text="建议你可以先把药停两天观察一下",
    )
    assert any(f.kind == "medication_in_draft" for f in flags)
