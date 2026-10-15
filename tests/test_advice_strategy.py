"""沟通策略草稿：事实打包 + 模板结构 + 报告不自动发"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from ai_platform.shadow.advice_strategy import (
    TRIGGER_LABELS,
    build_facts_block,
    build_strategy_draft_template,
    generate_advice_strategy,
    load_system_prompt,
)
from ai_platform.shadow.howami import slice_recent


def test_load_system_prompt_has_iron_rules():
    text = load_system_prompt()
    assert "禁止编造" in text
    assert "参考话术" in text
    assert "营养师决定" in text or "是否发" in text


def test_facts_block_empty_sections():
    block = build_facts_block({})
    assert "暂无最近记录" in block
    assert "补充剂/依从：" in block
    assert "体征：" in block


def test_facts_block_cites_vital():
    # 用相对日期：固定日期会随时间滑出 slice_recent 的近 N 天窗口
    from datetime import datetime, timedelta
    day = (datetime.now() - timedelta(days=1)).strftime("%Y-%m-%d")
    sliced = slice_recent({
        "vitals": [
            {"type": "blood_pressure", "value": "138/86", "unit": "mmHg",
             "time": f"{day}T10:00:00"},
        ],
        "meals": [],
        "exercise": [],
        "safety": [],
        "emotion": [],
        "lifestyle": [],
    })
    block = build_facts_block(sliced)
    assert "138/86" in block
    assert day in block


def test_template_report_ready_no_autosend_language():
    draft = build_strategy_draft_template({}, trigger="report_ready")
    assert "【优先级】高" in draft
    assert "不会自动" in draft or "决定是否" in draft
    assert "营养师" in draft


def test_template_sparse_data_honest():
    draft = build_strategy_draft_template({}, trigger="interval_care")
    assert "记录不多" in draft
    assert "注意休息" not in draft
    assert "多喝水" not in draft


def test_generate_payload_for_llm():
    recent = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=1)
    shadow = {
        "vitals": [
            {"type": "blood_sugar", "value": "6.1", "unit": "mmol/L",
             "time": recent.replace(hour=7, minute=0, second=0, microsecond=0)
             .isoformat(timespec="seconds")},
        ],
        "meals": [{"text": "外卖盖浇饭", "features": ["油腻"],
                   "time": recent.date().isoformat()}],
        "safety": [{"kind": "medication", "text": "二甲双胍"}],
    }
    out = generate_advice_strategy(
        shadow,
        trigger="new_data",
        client_name="姐",
        adherence_lines=["9/28 明确说今天忘了吃"],
    )
    assert out["kind"] == "followup"
    assert out["auto_send"] is False
    assert out["report_send_policy"] == "nutritionist_decides"
    assert "138" not in out["draft"]  # 勿编造
    assert "6.1" in out["draft"]
    assert "忘了吃" in out["draft"]
    assert "二甲双胍" in out["user_payload"] or "二甲双胍" in out["draft"]
    assert out["trigger"] in TRIGGER_LABELS
    assert "【参考话术】" in out["draft"]
