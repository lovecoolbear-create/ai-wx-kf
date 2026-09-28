"""M2 Harness 回归 runner 测试：黄金集样例对确定性代码层（gate+generator）的回归"""
from __future__ import annotations

from harness.runner import run_regression


def test_golden_regression_all_pass():
    rep = run_regression()
    # 黄金集 v1.1 含 12 条有效样例（INPUT_001..INPUT_002，CASE_xxx 为空占位）
    assert rep.total == 12
    assert rep.failed == 0, [
        (r.case_id, r.details) for r in rep.results if not r.passed]
    # 因果归因红线当前未强制拦截 → TREND_002 应有 WARN（暴露已知缺口，不计入失败）
    causal_warn = [r for r in rep.results
                   if r.case_id == "TREND_002" and r.warnings]
    assert causal_warn, "TREND_002 应标记因果归因红线缺口"
