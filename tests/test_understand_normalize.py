"""理解层 JSON 归一化：diet 字符串元素 / meal=\"null\" 等瑕疵"""
from __future__ import annotations

from ai_platform.understand.understander import Understander
from shared.schemas.understanding import UnderstandingOutput


def test_normalize_diet_string_elements_and_null_meal():
    raw = {
        "intent": "input",
        "qa_subtype": "null",
        "extracted_data": {
            "metrics": [],
            "diet": [
                '{"item":"米饭","amount_text":"一碗","meal":"null"}',
                {"item": "黄瓜", "amount_text": "若干", "meal": "null"},
                '{"item":"鸡蛋",',  # 截断坏串 → 丢弃
            ],
            "symptoms": [],
            "adherence": "null",
        },
        "risk_flags": ["NONE"],
        "clarification_needed": False,
        "clarification_question": None,
        "draft_reply": "已记下饮食",
    }
    data = Understander._normalize(raw)
    out = UnderstandingOutput.model_validate(data)
    assert out.intent.value == "input"
    assert out.qa_subtype is None
    assert out.extracted_data.adherence is None
    assert len(out.extracted_data.diet) == 2
    assert out.extracted_data.diet[0].item == "米饭"
    assert out.extracted_data.diet[0].meal is None
    assert out.extracted_data.diet[1].item == "黄瓜"


def test_parse_accepts_normalized_plus_style():
    raw = """{
  "intent": "input",
  "qa_subtype": null,
  "extracted_data": {
    "metrics": [],
    "diet": [
      {"item": "米饭", "amount_text": "一碗", "meal": "null"},
      {"item": "鸡蛋", "amount_text": "适量", "meal": "lunch"}
    ],
    "symptoms": [],
    "adherence": null
  },
  "risk_flags": ["NONE"],
  "clarification_needed": false,
  "clarification_question": null,
  "draft_reply": "已记下蛋炒饭"
}"""
    r = Understander._parse(raw, "qwen-plus")
    assert not r.parse_error
    assert r.output is not None
    assert r.output.extracted_data.diet[0].meal is None
    assert r.output.extracted_data.diet[1].meal.value == "lunch"
