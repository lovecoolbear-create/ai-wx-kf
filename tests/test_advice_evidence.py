"""对客户的建议都要有依据。餐评、终审合成、理解层草稿共用同一段。"""
from pathlib import Path

from ai_platform.generate.composer import COMPOSER_SYSTEM
from shared.utils.advice_evidence import ADVICE_EVIDENCE_RULE
from shared.utils.meal_critique import (
    PHOTO_CRITIQUE_SYSTEM,
    build_critique_user_payload,
    critique_system_prompt,
)


def test_advice_evidence_rule_is_shared_and_forbids_invented_goals():
    prompt = Path("ai_platform/understand/prompt_v1.1.md").read_text(encoding="utf-8")
    meal = build_critique_user_payload("紫米饭", tags=[], scene="meal")
    for text in (
        ADVICE_EVIDENCE_RULE,
        PHOTO_CRITIQUE_SYSTEM,
        meal["framework"],
        COMPOSER_SYSTEM,
        prompt,
    ):
        assert "任何建议都要有依据" in text
        assert "控制目标" in text
        assert "有助于…" in text
        assert "血糖、体重、血压" in text
    assert ADVICE_EVIDENCE_RULE in PHOTO_CRITIQUE_SYSTEM
    assert ADVICE_EVIDENCE_RULE in meal["framework"]
    assert ADVICE_EVIDENCE_RULE in COMPOSER_SYSTEM
    assert ADVICE_EVIDENCE_RULE in prompt
    assert "血糖均值偏高" not in prompt
    assert "profile_focus 里有控糖" not in PHOTO_CRITIQUE_SYSTEM
    assert "这周血糖一直偏高怎么办" not in COMPOSER_SYSTEM
    # 运动评保持 #53 的原文约束，不把餐评字段名套进去。
    exercise = critique_system_prompt("exercise")
    assert "任何建议都要有依据" in exercise
    assert "有助于…" in exercise
    assert "goal_hooks" in exercise
    assert "recent_exercise" in exercise
    assert "用这一句接到那个事实" not in exercise
    assert "plan_name" not in exercise
