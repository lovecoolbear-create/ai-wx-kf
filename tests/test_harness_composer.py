"""终审合成黄金集离线回归（假模型，零 DashScope 调用）。"""
from __future__ import annotations

import pytest

from harness import composer_runner as cr

CASES = cr.load_cases()


def test_case_count():
    assert 15 <= len(CASES) <= 25


@pytest.mark.parametrize("case", CASES, ids=[c["case_id"] for c in CASES])
def test_composer_case_offline(case, monkeypatch):
    monkeypatch.delenv("DASHSCOPE_API_KEY", raising=False)
    res = cr.run_case(case, real=False)
    assert res.passed, res.failures


def test_real_mode_requires_explicit_opt_in(monkeypatch):
    monkeypatch.delenv("HARNESS_ALLOW_REAL", raising=False)
    with pytest.raises(SystemExit):
        cr.main(["--real"])
