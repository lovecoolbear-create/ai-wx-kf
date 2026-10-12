"""报告身份不符闸门 + 亲属档容量 + 选择解析（无 DashScope）"""
from __future__ import annotations

from types import SimpleNamespace

from shared.utils.report_identity import (
    MAX_RELATIVES,
    can_accept_relative,
    identity_mismatch,
    report_identity_choice,
)


class _P:
    def __init__(self, age=None, gender=None):
        self.age = age
        self.gender = gender


def test_mismatch_gender():
    m = identity_mismatch(_P(66, "女"), SimpleNamespace(age=70, gender="男", patient_name="张三"))
    assert m is not None
    assert "性别" in (m.reasons[0] if m.reasons else "")
    assert "70" in m.report_who()


def test_mismatch_age_delta():
    m = identity_mismatch(_P(36, "男"), {"age": 70, "gender": "男"})
    assert m is not None
    assert any("年龄" in r for r in (m.reasons or []))


def test_no_mismatch_close_age():
    assert identity_mismatch(_P(66, "女"), {"age": 68, "gender": "女"}) is None


def test_no_mismatch_incomplete_profile():
    assert identity_mismatch(_P(None, None), {"age": 70, "gender": "男"}) is None


def test_no_mismatch_report_without_identity():
    assert identity_mismatch(_P(66, "女"), {"age": None, "gender": None}) is None


def test_choice_parsing():
    assert report_identity_choice("记到亲属档") == "relative"
    assert report_identity_choice("只解读，不建档") == "analyze_only"
    assert report_identity_choice("新建客户") == "new_client"
    assert report_identity_choice("2") == "analyze_only"
    assert report_identity_choice("随便聊聊") is None


def test_relative_capacity():
    assert can_accept_relative([], age=70, gender="男") is True
    one = [{"slot": 1, "age": 70, "gender": "男", "name": "父"}]
    assert can_accept_relative(one, age=65, gender="女") is True
    two = one + [{"slot": 2, "age": 65, "gender": "女", "name": "母"}]
    assert len(two) == MAX_RELATIVES
    assert can_accept_relative(two, age=40, gender="男") is False
    # 对齐已有槽可更新
    assert can_accept_relative(two, age=70, gender="男", name="父") is True


def test_merge_keeps_findings_and_exam_date():
    from ai_platform.understand.report_ocr import merge_report_payload
    old = {
        "metrics": [{"name": "空腹血糖", "type": "blood_glucose", "value": 9.0, "unit": "mmol/L"}],
        "findings": ["肝囊肿"],
        "exam_date": "2025-01-10",
        "patient_name": "张三",
        "summary": "生化",
    }
    new = {
        "metrics": [{"name": "肝内囊性低密度灶长径", "type": "other", "value": 20.0, "unit": "mm"}],
        "findings": ["双肾囊性灶"],
        "summary": "CT",
    }
    merged = merge_report_payload(old, new)
    assert merged["exam_date"] == "2025-01-10"
    assert merged["patient_name"] == "张三"
    assert "肝囊肿" in merged["findings"] and "双肾囊性灶" in merged["findings"]
    names = {m["name"] for m in merged["metrics"]}
    assert "空腹血糖" in names and "肝内囊性低密度灶长径" in names
