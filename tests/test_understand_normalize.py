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


def test_normalize_bp_name_and_legacy_pair():
    raw = {
        "intent": "input",
        "qa_subtype": None,
        "extracted_data": {
            "metrics": [
                {"type": "blood_pressure", "value": 135, "unit": "mmHg",
                 "name": "血压（收缩压）"},
                {"type": "blood_pressure", "value": 88, "unit": "mmHg",
                 "name": "血压（舒张压）"},
            ],
            "diet": [],
            "symptoms": [],
        },
        "risk_flags": ["NONE"],
        "clarification_needed": False,
        "draft_reply": "已记下血压",
    }
    data = Understander._normalize(raw)
    types = [m["type"] for m in data["extracted_data"]["metrics"]]
    assert types == ["blood_pressure_sys", "blood_pressure_dia"]
    out = UnderstandingOutput.model_validate(data)
    assert out.extracted_data.metrics[0].type == "blood_pressure_sys"


def test_normalize_legacy_bp_pair_without_name():
    raw = {
        "intent": "input",
        "extracted_data": {
            "metrics": [
                {"type": "blood_pressure", "value": 200, "unit": "mmHg"},
                {"type": "blood_pressure", "value": 110, "unit": "mmHg"},
            ],
            "diet": [],
            "symptoms": [],
        },
        "risk_flags": ["NONE"],
        "draft_reply": "ok",
    }
    data = Understander._normalize(raw)
    types = [m["type"] for m in data["extracted_data"]["metrics"]]
    assert types == ["blood_pressure_sys", "blood_pressure_dia"]


def test_understand_no_key_failure_kind():
    u = Understander(api_key="")
    r = u.understand(["空腹血糖 7.8"], {})
    assert r.parse_error and r.failure_kind == "no_key"


def test_understand_upstream_then_fallback(monkeypatch):
    """主模型上游失败 → 降级 plus 成功。"""
    import json

    import httpx

    u = Understander(api_key="k", max_retries=1)
    calls: list[str] = []

    def fake_post(payload, retries=1):
        model = payload.get("model")
        calls.append(model)
        if model == "qwen-max":
            raise httpx.ReadTimeout("timeout")
        return json.dumps({
            "intent": "input",
            "qa_subtype": None,
            "extracted_data": {"metrics": [], "diet": [], "symptoms": []},
            "risk_flags": ["NONE"],
            "clarification_needed": False,
            "draft_reply": "ok",
        })

    monkeypatch.setattr(u, "_post_content", fake_post)
    r = u.understand(["你好"], {})
    assert not r.parse_error
    assert "qwen-max" in calls and "qwen-plus" in calls


def test_guard_weight_not_hijacked_by_session_glucose():
    """原文写体重时，丢掉模型误抽的血糖（会话串味）。"""
    from shared.schemas.understanding import (
        ExtractedData, Metric, UnderstandingOutput,
    )
    from ai_platform.understand.understander import UnderstandResult

    poisoned = UnderstandingOutput(
        intent="input",
        extracted_data=ExtractedData(metrics=[
            Metric(type="blood_glucose", value=6.8, unit="mmol/L",
                   context="fasting"),
        ]),
        draft_reply="已记下空腹血糖 6.8",
    )
    r = Understander._guard_metrics_against_utterance(
        ["我今天体重是70公斤"],
        UnderstandResult(output=poisoned, parse_error=False, model="stub"),
    )
    assert not r.parse_error
    metrics = r.output.extracted_data.metrics
    assert len(metrics) == 1
    assert metrics[0].type == "weight"
    assert metrics[0].value == 70.0
    assert "体重" in r.output.draft_reply
    assert "血糖" not in r.output.draft_reply


def test_guard_ignores_lab_caption_glucose():
    """图上的空腹/餐后血糖不能被纠偏写成客户自己的打卡。"""
    from shared.schemas.understanding import ExtractedData, UnderstandingOutput
    from ai_platform.understand.understander import UnderstandResult

    seen = UnderstandingOutput(
        intent="chat",
        extracted_data=ExtractedData(),
        draft_reply="看到一张化验单。",
    )
    r = Understander._guard_metrics_against_utterance(
        ["[图片] 空腹血糖5.09，餐后血糖5.70"],
        UnderstandResult(output=seen, parse_error=False, model="stub"),
    )
    assert r.output.extracted_data.metrics == []
    assert r.output.intent == "chat"
    assert "已记下" not in (r.output.draft_reply or "")


def test_meal_action_unknown_does_not_break_parse():
    raw = """{
      "intent": "input",
      "qa_subtype": null,
      "extracted_data": {"metrics": [], "diet": [{"item": "苹果", "amount_text": "一个", "meal": null}], "symptoms": [], "adherence": null},
      "risk_flags": ["NONE"],
      "clarification_needed": false,
      "clarification_question": null,
      "draft_reply": "加上了",
      "meal_action": "APPEND",
      "needs_human": false,
      "needs_human_reason": ""
    }"""
    parsed = Understander._parse(raw, "stub")
    assert not parsed.parse_error
    assert parsed.output.meal_action == "append"
    junk = Understander._parse(raw.replace('"APPEND"', '"maybe"'), "stub")
    assert not junk.parse_error
    assert junk.output.meal_action is None
