"""2026-10-16 生产回看：体成分对比把日期贴错，饮食回执带了套话。"""
from __future__ import annotations

import re

from ai_platform.generate.generator import ReplyGenerator
from ai_platform.safety_gate.gate import GateAction, GateResult
from shared.schemas.understanding import (
    DietItem, ExtractedData, Intent, Meal, QaSubtype, UnderstandingOutput,
)
from shared.utils.checkin_warmth import strip_input_receipt_praise
from shared.utils.report_text import (
    compare_report_numbers, looks_like_body_comp_compare,
)


def _bullet(text: str, weight: str) -> str:
    pat = re.compile(rf"(?<![\d.]){re.escape(weight)}(?!\d)")
    for line in text.splitlines():
        if line.startswith("·") and pat.search(line):
            return line
    raise AssertionError(text)


def test_ordinal_caption_labels_each_report():
    """第一张 81.65 是昨天 10月15，第二张 81.5 是今天 10月16。"""
    batch = "\n".join([
        "[图片] 体重 81.65 BMI 24.8 体脂率 22.1",
        "[图片] 体重 81.5 BMI 24.7 体脂率 22.0",
        "第一张图是昨天，10月15。第二张图是今天，10月16。帮我对比一下",
    ])
    assert looks_like_body_comp_compare(batch)
    out = compare_report_numbers(batch)
    first = _bullet(out, "81.65")
    second = _bullet(out, "81.5")
    assert "昨天" in first and "10月15" in first
    assert "今天" in second and "10月16" in second
    assert "昨天" not in second and "10月15" not in second
    assert "已记下" not in out
    assert "诊断" not in out
    assert "体重 81.65 → 81.5" in out
    assert "体重 81.5 → 81.65" not in out


def test_ordinal_caption_still_wins_when_glued_to_second_image():
    """说明粘在第二张正文里时，也不能把「昨天」安到 81.5 上。"""
    batch = "\n".join([
        "[图片] 体重 81.65 BMI 24.8 体脂率 22.1",
        "[图片] 昨天 体重 81.5 BMI 24.7 体脂率 22.0 "
        "第一张图是昨天，10月15。第二张图是今天，10月16。帮我对比一下",
    ])
    out = compare_report_numbers(batch)
    assert "昨天" in _bullet(out, "81.65") and "10月15" in _bullet(out, "81.65")
    second = _bullet(out, "81.5")
    assert "今天" in second and "10月16" in second
    assert not second.startswith("· 昨天")


def test_reversed_ordinal_phrases_follow_image_order():
    batch = "\n".join([
        "[图片] 体重 81.65 体脂率 22.1",
        "[图片] 体重 81.5 体脂率 22.0",
        "第二张图是今天，10月16。第一张图是昨天，10月15。",
    ])
    out = compare_report_numbers(batch)
    assert "10月15" in _bullet(out, "81.65")
    assert "10月16" in _bullet(out, "81.5")


def test_digit_ordinal_and_date_only():
    batch = "\n".join([
        "[图片] 体重 81.65",
        "[图片] 体重 81.5",
        "第1张是10月15。第2张是10月16。帮我对比",
    ])
    out = compare_report_numbers(batch)
    assert _bullet(out, "81.65").startswith("· 10月15：")
    assert _bullet(out, "81.5").startswith("· 10月16：")


def test_embedded_dates_inside_chunks_stay():
    batch = "\n".join([
        "[图片] 2026-10-15 体重 81.65 BMI 24.8 体脂率 22.1",
        "[图片] 2026-10-16 体重 81.5 BMI 24.7 体脂率 22.0",
        "帮我对比一下",
    ])
    out = compare_report_numbers(batch)
    assert "2026-10-15" in _bullet(out, "81.65")
    assert "2026-10-16" in _bullet(out, "81.5")
    assert "第1份" not in out


def test_legacy_three_day_batch_keeps_in_chunk_dates():
    batch = "\n".join([
        "[图片] 2026-10-08 体重 70.2 BMI 24.1 体脂率 28.5 内脏脂肪 10",
        "[图片] 2026-10-09 体重 69.8 BMI 23.9 体脂率 28.1 内脏脂肪 9",
        "[图片] 今天 体重 69.4 BMI 23.8 体脂率 27.6 内脏脂肪 9",
        "这个从上到下是三天前，10/08、10/09和今天的，帮我梳理一下对比",
    ])
    out = compare_report_numbers(batch)
    assert "2026-10-08" in _bullet(out, "70.2")
    assert "2026-10-09" in _bullet(out, "69.8")
    assert "今天" in _bullet(out, "69.4")
    assert "三天前" not in _bullet(out, "69.4")


def test_unordered_reports_keep_appearance_labels():
    batch = "\n".join([
        "[图片] 体重 81.65 体脂率 22.1",
        "[图片] 体重 81.5 体脂率 22.0",
        "帮我对比一下",
    ])
    out = compare_report_numbers(batch)
    assert _bullet(out, "81.65").startswith("· 第1份：")
    assert _bullet(out, "81.5").startswith("· 第2份：")
    assert "昨天" not in out and "今天" not in out


def test_unordered_relative_words_do_not_stick_to_last_report():
    batch = "\n".join([
        "[图片] 体重 81.65 体脂率 22.1",
        "[图片] 体重 81.5 体脂率 22.0",
        "昨天和今天的，帮我对比一下",
    ])
    out = compare_report_numbers(batch)
    assert _bullet(out, "81.65").startswith("· 第1份：")
    assert _bullet(out, "81.5").startswith("· 第2份：")


def test_single_report_without_date_says_first():
    out = compare_report_numbers("[图片] 体重 81.65 体脂率 22.1")
    assert "第1份" in out
    assert "81.65" in out
    assert "已记下" not in out
    assert "前后变化" not in out


_DIET_DRAFT = (
    "好的，已经记下了您10月16日的三餐。"
    "您的饮食结构看起来比较均衡，继续保持哦！"
)
_BANNED = ("继续保持", "均衡", "加油", "再接再厉", "点赞", "看起来比较")


def _diet_output(draft: str) -> UnderstandingOutput:
    return UnderstandingOutput(
        intent=Intent.INPUT,
        extracted_data=ExtractedData(diet=[
            DietItem(item="燕麦", meal=Meal.BREAKFAST),
            DietItem(item="米饭", meal=Meal.LUNCH),
            DietItem(item="沙拉", meal=Meal.DINNER),
        ]),
        draft_reply=draft,
    )


def _allow(reply: str) -> GateResult:
    return GateResult(action=GateAction.ALLOW, reply=reply)


def test_multimeal_receipt_strips_praise():
    cleaned = strip_input_receipt_praise(_DIET_DRAFT)
    assert "记下" in cleaned
    assert "10月16" in cleaned
    assert "三餐" in cleaned
    for word in _BANNED:
        assert word not in cleaned


def test_multimeal_receipt_keeps_kcal():
    draft = (
        "好的，已经记下了您10月16日的三餐，大约 1460 大卡。"
        "您的饮食结构看起来比较均衡，继续保持哦！加油！"
    )
    cleaned = strip_input_receipt_praise(draft)
    assert "1460" in cleaned and "大卡" in cleaned
    assert "10月16" in cleaned
    for word in _BANNED:
        assert word not in cleaned


def test_generator_diet_log_receipt_is_factual():
    reply = ReplyGenerator().generate(
        user_text="10月16 早餐燕麦，午餐米饭，晚餐沙拉",
        gate_result=_allow(_DIET_DRAFT),
        understanding_output=_diet_output(_DIET_DRAFT),
    )
    assert "记下" in reply and "10月16" in reply and "三餐" in reply
    for word in _BANNED:
        assert word not in reply


def test_all_praise_diet_draft_falls_back_to_foods():
    draft = "您的饮食结构看起来比较均衡，继续保持哦！加油！"
    reply = ReplyGenerator().generate(
        user_text="早餐燕麦，午餐米饭，晚餐沙拉",
        gate_result=_allow(draft),
        understanding_output=_diet_output(draft),
    )
    assert "已记下" in reply
    assert "燕麦" in reply and "米饭" in reply and "沙拉" in reply
    for word in _BANNED:
        assert word not in reply


def test_diet_qa_may_still_comment_on_structure():
    draft = "10月16日这三餐有蔬菜和蛋白，结构比较均衡。可以继续保持。"
    out = UnderstandingOutput(
        intent=Intent.QA,
        qa_subtype=QaSubtype.LIFESTYLE,
        draft_reply=draft,
    )
    reply = ReplyGenerator().generate(
        user_text="分析一下这个饮食",
        gate_result=_allow(draft),
        understanding_output=out,
    )
    assert "均衡" in reply
    assert "继续保持" in reply


def test_meal_critique_lock_keeps_lifestyle_line():
    draft = "这顿蛋白和蔬菜都有，结构比较均衡。热量大约 600 大卡。"
    out = UnderstandingOutput(
        intent=Intent.QA,
        qa_subtype=QaSubtype.LIFESTYLE,
        reply_lock="meal_critique",
        draft_reply=draft,
    )
    reply = ReplyGenerator().generate(
        user_text="这顿饭怎么样",
        gate_result=_allow(draft),
        understanding_output=out,
    )
    assert reply == draft
