"""回复后处理（strip / guard / dedupe）统一登记表。

只登记、不改调用：每个函数仍在原模块、原调用点生效，行为与登记前完全一致。
新增或改动一个「代码兜底」时，先在这里加一条，写清：

- target      函数/正则的导入路径 ``module:attr``
- stage       作用在哪一层（generator / composer / gate / pipeline / safety_gate）
- purpose     它管哪句话
- trigger     什么时候动手（以及什么时候不动）
- call_sites  在哪调用（``path:片段``，测试会核对片段确实还在源码里）
- tests       主要覆盖的测试文件

测试 ``tests/test_postprocess_registry.py`` 校验：target 能导入、call_sites 片段仍存在、
源码里新增的 strip_/guard_/_dedup_ 后处理函数都已登记（防止半年后没人记得）。
"""
from __future__ import annotations

import importlib
from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class PostProcessor:
    name: str
    target: str
    stage: str
    purpose: str
    trigger: str
    call_sites: tuple[str, ...] = ()
    tests: tuple[str, ...] = ()
    added: str = ""
    notes: str = ""

    def resolve(self) -> Any:
        mod, _, attr = self.target.partition(":")
        obj: Any = importlib.import_module(mod)
        for part in attr.split("."):
            obj = getattr(obj, part)
        return obj


REGISTRY: tuple[PostProcessor, ...] = (
    PostProcessor(
        name="strip_unwarranted_supplement_disclaimer",
        target="shared.constants.redlines:strip_unwarranted_supplement_disclaimer",
        stage="generator / composer / gate",
        purpose="纯科普回复里剥掉模型自贴的「如需长期服用，请与您的医生确认」、"
                "开脱前言（_SUPPLEMENT_HEDGE_RE）和「这是通用健康知识」收尾。",
        trigger="回复非空且 supplement_usage_recommended() 为 False（没在推荐服用/剂量）。"
                "真给了服用建议时原样返回，短免责声明仍由闸门按需追加。删空则保留原文。",
        call_sites=(
            "ai_platform/generate/generator.py:_rl.strip_unwarranted_supplement_disclaimer(",
            "ai_platform/safety_gate/gate.py:redlines.strip_unwarranted_supplement_disclaimer(",
        ),
        tests=("tests/test_disclaimer_scope.py",),
        added="2026-10",
    ),
    PostProcessor(
        name="_GENERIC_KNOWLEDGE_TAIL_RE",
        target="shared.constants.redlines:_GENERIC_KNOWLEDGE_TAIL_RE",
        stage="（被 strip_unwarranted_supplement_disclaimer 调用）",
        purpose="「这是通用健康知识。你档案里暂无…」「需要说明的是…不构成对你个人…判断」"
                "整段脚本式收尾。",
        trigger="随 strip_unwarranted_supplement_disclaimer 一起生效（同样的「非服用建议」前提）。"
                "10-12 起 prompt 不再强制加这句，由代码剥。",
        call_sites=("shared/constants/redlines.py:_GENERIC_KNOWLEDGE_TAIL_RE.sub(",),
        added="2026-10-12",
    ),
    PostProcessor(
        name="strip_empty_archive_closings",
        target="shared.constants.redlines:strip_empty_archive_closings",
        stage="generator / composer / gate（出站模型文本）",
        purpose="剥念档案空项：「档案中暂无慢病和用药」「慢病、用药、健康目标均暂无记录」"
                "以及「健康目标均暂无」。与有没有给服用建议无关。",
        trigger="出站模型/终审文本始终调用。整句写了真实病情（有病名/患有/档案显示有）"
                "或在吃/确诊则保留；只有整句都是空档案收尾才剥。删空保留原文。",
        call_sites=(
            "shared/constants/redlines.py:return strip_empty_archive_closings(reply)",
            "ai_platform/safety_gate/gate.py:reply = redlines.strip_empty_archive_closings(reply)",
            "ai_platform/safety_gate/gate.py:generic = redlines.strip_empty_archive_closings(",
        ),
        tests=("tests/test_no_template_closings.py",),
        added="2026-10-14",
    ),
    PostProcessor(
        name="strip_generic_closings",
        target="shared.constants.redlines:strip_generic_closings",
        stage="（被 strip_unwarranted_supplement_disclaimer 调用）",
        purpose="剥与本轮无关的套话收尾：念档案空项（含「慢病…均暂无」），以及"
                "没给服用建议时的「长期服用/长期吃…与医生确认/咨询」任意措辞。",
        trigger="长期服用问医生仍仅在 supplement_usage_recommended 为 False 时剥。"
                "念空项另外由 strip_empty_archive_closings 在给出服用建议时也会剥。"
                "引用本轮话题或具体档案事实（如在吃某药）的收尾不匹配、保留；删空保留原文。",
        call_sites=("shared/constants/redlines.py:cleaned = strip_generic_closings(cleaned)",),
        tests=("tests/test_no_template_closings.py",),
        added="2026-10-13",
    ),
    PostProcessor(
        name="profile_tip_throttle",
        target="shared.utils.profile_tip:tip_due",
        stage="safety_gate（needs_personal_context）+ pipeline（发送层）",
        purpose="补档引导：只在回答依赖个人档案的提问时出现，同一客户 7 天最多一次带真实链接；"
                "其余回复不拼固定引导句。",
        trigger="闸门：qa/lifestyle + 完备度不足 + needs_personal_context(原话)。"
                "发送层：PROFILE_INCOMPLETE 且 shadow_data.profile_tip_last_shown 超过 7 天。",
        call_sites=(
            "ai_platform/safety_gate/gate.py:and needs_personal_context(raw_text)",
            "gateway/pipeline.py:if tip_due(getattr(profile, \"shadow_data\", None)):",
        ),
        tests=("tests/test_no_template_closings.py",),
        added="2026-10-13",
    ),
    PostProcessor(
        name="guard_portrait_reply",
        target="shared.utils.portrait:guard_portrait_reply",
        stage="pipeline（发送前，resolve_false_claims 之后）",
        purpose="画像题里模型否认档案已有的年龄/性别/档案时，改用代码答法 render_portrait_answer。",
        trigger="asks_profile_fact(user_text) 且 reply_denies_known_portrait()；"
                "闸门 action=allow 时才跑。否则原样返回。",
        call_sites=("gateway/pipeline.py:final_reply = guard_portrait_reply(",),
        tests=("tests/test_portrait_facts.py",),
        added="2026-10-11",
    ),
    PostProcessor(
        name="_dedup_encouragement",
        target="ai_platform.generate.generator:_dedup_encouragement",
        stage="generator（QA/CHAT 终审合成或 reference 出口）",
        purpose="上一轮助手已说过「继续保持/坚持下去/为你加油/再接再厉」时，删掉本轮重复的鼓励句。",
        trigger="history 里最近一条 out 命中 _ENCOURAGEMENT_RE；按句删，删空保留原文。",
        call_sites=("ai_platform/generate/generator.py:return _dedup_encouragement(",),
        added="2026-10-11",
    ),
    PostProcessor(
        name="strip_exercise_receipt",
        target="shared.utils.exercise_dedup:strip_exercise_receipt",
        stage="pipeline（运动重复打卡）",
        purpose="同一运动当天已记过时，去掉「已记下今天的××记录：…」回执前缀，只留闲聊部分。",
        trigger="is_duplicate_exercise() 判定为重复且无新证据（has_new_exercise_evidence 为 False）。",
        call_sites=("gateway/pipeline.py:strip_exercise_receipt(result.output.draft_reply)",),
        tests=("tests/test_exercise_dedup.py",),
    ),
    PostProcessor(
        name="strip_input_receipt_praise",
        target="shared.utils.checkin_warmth:strip_input_receipt_praise",
        stage="generator（input 饮食打卡回执）",
        purpose="饮食打卡回执只留记下了什么（已有热量可留），剥掉均衡判断和继续保持/加油类收尾。",
        trigger="intent=input、抽出了饮食、且没有指标或运动、也不是餐评锁。"
                "饮食问答和餐评不经过这里。剥空则用食材拼一句事实回执。",
        call_sites=(
            "ai_platform/generate/generator.py:base = diet_log_receipt_text(base, ex.diet if ex else [])",
        ),
        tests=("tests/test_prod_review_1016.py",),
        added="2026-10-16",
    ),
    PostProcessor(
        name="resolve_false_claims",
        target="shared.utils.claims:resolve_false_claims",
        stage="pipeline（发送前）",
        purpose="回复声称「已记下/已经记下/已改/已删」但动作没成功，或声称转交但没有告警、也不是顾问暂缓草稿时，终审开着就重写一次，否则删那一句。点名骑行或运动档案时必须有 logged_exercise。说已经记录运动数据时，必须真有时长或距离。",
        trigger="unmet_claims() 非空，或转交句没有 handoff_ok；闸门 action=allow。用药打卡一律不允许声称已记录。",
        call_sites=("gateway/pipeline.py:final_reply = resolve_false_claims(",),
        tests=("tests/test_hard_gates_1011.py", "tests/test_exercise_archive_claim.py"),
        notes="内部用 without_false_claims 兜底删句；一句不剩回 NEUTRAL_ACK。",
    ),
    PostProcessor(
        name="drop_unmeasured_exercise_data_claim",
        target="shared.utils.claims:drop_unmeasured_exercise_data_claim",
        stage="pipeline（resolve_false_claims 内，发送前）",
        purpose="没读到时长或距离时，删掉「已经记录下今天的运动数据」那一句。只记下活动名不算读到数据。",
        trigger="succeeded 里没有 logged_exercise_data。有时长或距离原文时不删。"
                "否定句（没有记录下运动数据）不删。删空则回「收到～」。",
        call_sites=(
            "shared/utils/claims.py:reply = drop_unmeasured_exercise_data_claim(reply)",
        ),
        tests=("tests/test_exercise_archive_claim.py",),
        added="2026-12-17",
    ),
    PostProcessor(
        name="strip_profile_incomplete_tip",
        target="ai_platform.safety_gate.templates:strip_profile_incomplete_tip",
        stage="pipeline（发送层）",
        purpose="去掉闸门/旧版「点这里补全健康档案」引导句，发送层再拼带真实链接的版本。",
        trigger="发送前总是调用（文本里没有该句时无副作用）。",
        call_sites=("gateway/pipeline.py:gate_templates.strip_profile_incomplete_tip(",),
    ),
    PostProcessor(
        name="_clean_composed",
        target="ai_platform.generate.composer:_clean_composed",
        stage="composer",
        purpose="去掉终审模型偶尔包的代码块/引号，压缩 3+ 连续空行。",
        trigger="每次终审合成返回后。",
        call_sites=("ai_platform/generate/composer.py:text = _clean_composed(raw)",),
    ),
    PostProcessor(
        name="composer_output_redline_fallback",
        target="ai_platform.safety_gate.gate:SafetyGate._check_output_redlines",
        stage="generator._try_compose",
        purpose="终审合成文本命中输出红线（用药/诊断等）时整段丢弃，回落闸门放行过的 reference。",
        trigger="_check_output_redlines(text) 非 None。",
        call_sites=("ai_platform/generate/generator.py:hit = SafetyGate._check_output_redlines(text)",),
    ),
    PostProcessor(
        name="drop_old_dish_calorie_lines",
        target="shared.utils.meal_correction:drop_old_dish_calorie_lines",
        stage="pipeline（餐评纠正重算）",
        purpose="客户纠正菜名后重算点评，丢掉仍在报旧菜热量的行（新名含旧字如「糙米饭」的保留）。",
        trigger="餐评纠正路径重算后。",
        call_sites=("gateway/pipeline.py:redo = drop_old_dish_calorie_lines(",),
    ),
    PostProcessor(
        name="drop_invented_critical",
        target="shared.utils.utterance_safety:drop_invented_critical",
        stage="safety_gate（入库前，作用于抽取指标而非回复）",
        purpose="理解层编出的危急读数（原话里没有）丢掉，防止误报危急值。",
        trigger="指标达到危急阈值且 explicit_supports(原话) 为 False。非危急指标不动。",
        call_sites=("ai_platform/safety_gate/gate.py:drop_invented_critical(raw_text, normalized",),
        notes="与硬闸「记录须与原话一致」同源。",
    ),
    PostProcessor(
        name="strip_daily_life_plan_pivot",
        target="ai_platform.generate.composer:strip_daily_life_plan_pivot",
        stage="generator（终审合成出口）",
        purpose="日常闲聊去掉方案、补剂、打卡、目标和内部代号收尾。",
        trigger="daily_life_chat_not_plan_ask 为真（堵车、累这类日常，且不是在问方案、补剂或打卡）。"
                "问方案或打卡时原样返回。整段都是挂钩时返回空串，调用方不把内部代号发出去。",
        call_sites=(
            "ai_platform/generate/generator.py:composer_mod.strip_daily_life_plan_pivot(user_text, text)",
        ),
        tests=("tests/test_composer.py",),
        added="2026-10",
    ),
    PostProcessor(
        name="strip_unasked_plan_name",
        target="ai_platform.generate.composer:strip_unasked_plan_name",
        stage="generator（终审合成出口，日常闲聊剥离之后）",
        purpose="客户没问方案时，去掉回复里点名该方案的句子。残留网，不是主修。",
        trigger="user_asked_plan 为 False，且回复里出现方案标题（至少两个字）。"
                "没传入原话、或原话在问方案/补剂/鱼油/吃了没/打卡时原样返回。"
                "主修是终审卡片不放方案名；这里只清还漏出来的名字。",
        call_sites=(
            "ai_platform/generate/generator.py:composer_mod.strip_unasked_plan_name(user_text, text, plan_title)",
        ),
        tests=("tests/test_stale_recent.py", "tests/test_composer.py"),
        added="2026-11-27",
    ),
    PostProcessor(
        name="guard_false_empty_exercise",
        target="shared.utils.health_context:guard_false_empty_exercise",
        stage="pipeline（发送前，画像守卫之后）",
        purpose="档案里已有更早的运动时，删掉「暂无其他运动记录」「没有其他记录」"
                "「只有这一次」，并补上这些行。上个月被说成没有、但该月对得上时同样改。",
        trigger="客户原话在问运动或骑行，recent_exercise 里有不在 as_of 当天的行，"
                "且回复命中空档说法。只有当天一条时不动。"
                "饮食/用药开头的「没有其他记录」不动。该月没有对得上的活动时，上个月的否定句不动。",
        call_sites=(
            "gateway/pipeline.py:final_reply = guard_false_empty_exercise(",
            "harness/composer_runner.py:reply = guard_false_empty_exercise(",
        ),
        tests=("tests/test_exercise_history_qa.py",),
        added="2026-10-31",
    ),
    PostProcessor(
        name="guard_solar_term_reply",
        target="shared.solar.facts:guard_solar_term_reply",
        stage="generator（终审出口）+ pipeline（节气层之前，发送前）",
        purpose="正文把当天节气说成与 term_on 不一致时，改成代码日历答法。"
                "节气问答还须说到当天节气；问到的节气若不是当天，须写明交节日期。",
        trigger="客户在问今天/当前节气，或正文把当天说成另一个节气。"
                "节日习俗闲聊且没有说错当天节气时原文留下。不改贴士触发。",
        call_sites=(
            "ai_platform/generate/generator.py:text = guard_solar_term_reply(user_text, text or \"\")",
            "gateway/pipeline.py:reply = guard_solar_term_reply(user_text, reply or \"\")",
        ),
        tests=("tests/test_solar_term_facts.py",),
        added="2026-12-22",
    ),
    PostProcessor(
        name="strip_unverified_notice",
        target="shared.solar.policy:strip_unverified_notice",
        stage="pipeline（节气层定稿，发送前）",
        purpose="黄/红且代码核实未通过时，删掉「已通知顾问」一类句子。",
        trigger="本轮是黄或红，告警未落库或客户没有绑定顾问，且回复不是已锁定的代码模板。"
                "删空则换成不声称已通知的短句。绿级回复和代码模板不动。",
        call_sites=(
            "shared/solar/policy.py:stripped = strip_unverified_notice(text)",
        ),
        tests=("tests/test_solar_term.py",),
        added="2026-12-10",
    ),
)

# 源码扫描时认作「后处理」的函数名前缀；新增同类函数须登记或列入 IGNORED
SCAN_PREFIXES = ("strip_", "guard_", "_dedup_", "dedup_", "drop_")
# 名字像但不是回复后处理的函数（解析/工具类）
IGNORED: frozenset[str] = frozenset({
    "_strip_negation_tail",   # 菜名解析
    "strip_meal_vl_mark",     # 去掉内部「餐食图」标记，不是出站回复后处理
})


def by_name(name: str) -> PostProcessor:
    for item in REGISTRY:
        if item.name == name:
            return item
    raise KeyError(name)


def describe() -> str:
    """人读清单（工作台/文档用）。"""
    lines = []
    for item in REGISTRY:
        lines.append(f"- {item.name} [{item.stage}]\n  管：{item.purpose}\n  触发：{item.trigger}")
    return "\n".join(lines)
