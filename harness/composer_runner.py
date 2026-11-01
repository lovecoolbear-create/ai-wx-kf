"""终审合成（composer）场景黄金集 runner：多轮指代 / 个性化举证 / 后处理 / 红线回落 / 日常闲聊不挂钩方案。

默认离线：把 composer.compose 换成假模型（读 CSV 的 fake_model_reply），回归的是
确定性部分——payload 里有没有带上历史与档案证据、合成后的剥离/守卫/去重/红线回落、
哪些路径根本不该进合成。零 DashScope 调用。

可选真模型（只在需要时手动跑一次，耗额度）：
    HARNESS_ALLOW_REAL=1 python -m harness.composer_runner --real
真模型模式：payload 与「不得出现」断言仍为硬断言；「须出现」只记录不判失败（措辞会变）。
结果写 harness/reports/composer_real_<时间>.json；同一天已有报告时拒跑，除非 --force。

运行：python -m harness.composer_runner  （退出码 0=全部通过，1=有失败）
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import sys
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace

from ai_platform.generate import composer as composer_mod
from ai_platform.generate.generator import ReplyGenerator
from ai_platform.safety_gate.gate import GateAction
from shared.schemas.understanding import ExtractedData, Intent, QaSubtype, UnderstandingOutput
from shared.utils.health_context import guard_false_empty_exercise
from shared.utils.portrait import build_portrait_facts, guard_portrait_reply

HERE = Path(__file__).resolve().parent
GOLDEN = HERE / "golden_set" / "composer_golden_v1.csv"
REPORTS = HERE / "reports"


@dataclass
class CaseResult:
    case_id: str
    passed: bool
    reply: str = ""
    compose_calls: int = 0
    failures: list[str] = field(default_factory=list)
    soft: list[str] = field(default_factory=list)


def _split(cell: str) -> list[str]:
    return [x for x in (cell or "").split("|") if x.strip()]


def load_cases(path: Path = GOLDEN) -> list[dict]:
    with open(path, encoding="utf-8", newline="") as f:
        return list(csv.DictReader(f))


@contextmanager
def _composer_on():
    old = os.environ.get("COMPOSER_ENABLED")
    os.environ["COMPOSER_ENABLED"] = "true"
    try:
        yield
    finally:
        if old is None:
            os.environ.pop("COMPOSER_ENABLED", None)
        else:
            os.environ["COMPOSER_ENABLED"] = old


def run_case(case: dict, *, real: bool = False) -> CaseResult:
    profile = json.loads(case["profile_json"] or "{}")
    health = json.loads(case["health_json"] or "{}")
    history = [SimpleNamespace(direction=d, content=t)
               for d, t in json.loads(case["history_json"] or "[]")]
    client = SimpleNamespace(
        age=profile.get("age"), gender=profile.get("gender"),
        tags=profile.get("tags") or [], meds=profile.get("meds") or [],
        profile_completeness=None, service_mode=None, consented=True)
    intent = Intent(case["intent"])
    output = UnderstandingOutput(
        intent=intent,
        qa_subtype=QaSubtype.LIFESTYLE if intent == Intent.QA else None,
        extracted_data=ExtractedData(), draft_reply=case["gate_reply"])
    gate = SimpleNamespace(action=GateAction.ALLOW, reply=case["gate_reply"], reasons=[])

    payloads: list[dict] = []
    real_compose = composer_mod.compose

    def fake_compose(payload, *a, **k):
        payloads.append(payload)
        if real:
            return real_compose(payload, *a, **k)
        return composer_mod._clean_composed(case["fake_model_reply"]) or None

    composer_mod.compose = fake_compose
    try:
        with _composer_on():
            reply = ReplyGenerator().generate(
                user_text=case["user_text"], gate_result=gate,
                understanding_output=output, client=client,
                health=health, history=history)
    finally:
        composer_mod.compose = real_compose
    # 与 pipeline 同序：发送前画像守卫，再拦运动史空档
    portrait = build_portrait_facts(client, health)
    reply = guard_portrait_reply(case["user_text"], reply or "", portrait)
    reply = guard_false_empty_exercise(
        case["user_text"], reply or "", health)

    res = CaseResult(case["case_id"], True, reply, len(payloads))
    want_calls = case["expect_compose_called"].strip()
    if want_calls == "0" and payloads:
        res.failures.append("不该进终审合成却调用了")
    if want_calls == "1" and not payloads:
        res.failures.append("应进终审合成却没调用")
    blob = json.dumps(payloads, ensure_ascii=False)
    for s in _split(case["expect_payload_contains"]):
        if s not in blob:
            res.failures.append(f"payload 缺证据: {s}")
    for s in _split(case["expect_reply_not_contains"]):
        if s in reply:
            res.failures.append(f"回复不得出现: {s}")
    for s in _split(case["expect_reply_contains"]):
        if s not in reply:
            (res.soft if real else res.failures).append(f"回复缺: {s}")
    res.passed = not res.failures
    return res


def run_all(*, real: bool = False, path: Path = GOLDEN) -> list[CaseResult]:
    return [run_case(c, real=real) for c in load_cases(path)]


def _guard_real(force: bool) -> Path:
    if os.environ.get("HARNESS_ALLOW_REAL") != "1":
        sys.exit("真模型模式需显式 HARNESS_ALLOW_REAL=1（会消耗 DashScope 额度）")
    REPORTS.mkdir(parents=True, exist_ok=True)
    today = time.strftime("%Y%m%d")
    if not force and list(REPORTS.glob(f"composer_real_{today}*.json")):
        sys.exit(f"今天已跑过真模型（harness/reports/composer_real_{today}*），加 --force 才重跑")
    return REPORTS / f"composer_real_{time.strftime('%Y%m%d_%H%M%S')}.json"


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--real", action="store_true", help="调用真实终审模型（耗额度，手动跑一次）")
    ap.add_argument("--force", action="store_true")
    args = ap.parse_args(argv)
    out = _guard_real(args.force) if args.real else None
    results = run_all(real=args.real)
    bad = [r for r in results if not r.passed]
    for r in results:
        mark = "PASS" if r.passed else "FAIL"
        print(f"[{mark}] {r.case_id} calls={r.compose_calls} {'; '.join(r.failures + r.soft)}")
    print(f"\n{len(results) - len(bad)}/{len(results)} 通过")
    if out is not None:
        out.write_text(json.dumps([r.__dict__ for r in results], ensure_ascii=False, indent=2),
                       encoding="utf-8")
        print(f"报告：{out}")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
