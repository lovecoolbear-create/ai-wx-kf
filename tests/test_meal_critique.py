"""餐图 211 点评：偏好识别、档案侧重点、规则兜底语气"""
from __future__ import annotations

import json
import re

from shared.utils.clarify_followup import already_critiqued_this_meal, is_meal_critique
from shared.utils.meal_correction import foods_from_critique
from shared.utils.meal_critique import (
    PHOTO_CRITIQUE_SYSTEM,
    build_critique_user_payload,
    critique_system_prompt,
    critique_text_from_model,
    diet_photo_auto_enabled, photo_auto_enabled, profile_focus_lines,
    render_critique_text,
    rule_fallback_critique, wants_diet_photo_auto, wants_meal_analysis,
    with_diet_photo_auto, with_photo_auto,
)


def test_wants_meal_analysis_211():
    assert wants_meal_analysis("分析它，按211原则")
    assert wants_meal_analysis("帮我点评一下这餐")
    assert not wants_meal_analysis("今天天气不错")


def test_wants_diet_photo_auto():
    assert wants_diet_photo_auto(
        "不用再问了，下次看到这样的图直接帮我分析并记下")
    assert wants_diet_photo_auto("以后直接分析记录就好")
    assert not wants_diet_photo_auto("记下")


def test_diet_photo_auto_pref_roundtrip():
    data = with_diet_photo_auto({}, True)
    assert diet_photo_auto_enabled(data)
    assert not diet_photo_auto_enabled({})


def test_profile_focus_diabetes():
    """糖尿病相关标签配上血糖读数时，运动档案附上这条原样数字，不另写方子。"""
    lines = profile_focus_lines(
        tags=["糖尿病前期"],
        meds=["二甲双胍"],
        health={"metrics": {"blood_glucose": {
            "latest": "6.8", "unit": "mmol/L", "latest_on": "2026-09-30"}}},
    )
    blob = " ".join(lines)
    assert "糖尿病前期" in blob
    assert "6.8" in blob
    assert "血糖" in blob
    assert "2026-09-30" in blob
    assert "近期" not in blob
    assert "不调整用药" in blob
    assert "油脂" not in blob


def test_weight_only_focus_does_not_mention_oil():
    """档案里有体重就原样附上，不因为没写减重目标就藏起来，也不写油脂方子。"""
    bare = profile_focus_lines(
        tags=[],
        health={"metrics": {"weight": {"latest": "80"}}},
    )
    assert "80" in " ".join(bare)
    assert "体重" in " ".join(bare)
    lines = profile_focus_lines(
        tags=["减重"],
        health={"metrics": {"weight": {"latest": "80"}}},
    )
    blob = " ".join(lines)
    assert "80" in blob
    assert "油脂" not in blob
    assert "主食" not in blob
    assert "吸油" not in blob


def test_rule_fallback_has_structure_and_tips():
    desc = ("桌上有菜花炒肉、豆芽炖肉、凉拌猪耳朵、清淡白菜汤，配白米饭")
    text = rule_fallback_critique(
        desc,
        focus=["血糖 6.8mmol/L（记录于 2026-09-30）"],
        logged=True,
    )
    assert "已记下这餐" in text
    assert "菜花" in text and "猪耳" in text
    assert "米饭" in text
    assert "大卡" in text and "约" in text
    for banned in (
        "看清楚了", "整体评价", "热量估算", "建议：", "蛋白质", "改进",
        "油脂", "主食", "吸油", "对照211餐盘", "很棒", "👍", "确诊", "一定",
    ):
        assert banned not in text, banned


def test_rule_fallback_without_log_prefix():
    text = rule_fallback_critique("一份沙拉和鸡胸肉", logged=False)
    assert not text.startswith("已记下")
    assert "这顿有" in text
    assert "大卡" in text
    assert "猪耳" not in text
    assert "看清楚了" not in text
    assert "热量估算" not in text


def test_meal_prompt_is_structure_only():
    text = PHOTO_CRITIQUE_SYSTEM
    for field in ("items", "overall", "kcal", "tip"):
        assert field in text
    assert "JSON" in text
    for heading in ("这顿我看清楚了", "整体评价", "热量估算", "刚才那顿我记得", "建议："):
        assert heading not in text
    # 可以点主食/蛋白/蔬菜和菜名里看得见的糖醋，不写吸油例子，也不把芝麻当油脂
    assert "主食" in text and "蛋白" in text and "蔬菜" in text
    assert "糖醋" in text
    for banned in ("吸油", "油大", "油脂", "芝麻", "黑胡椒", "少油少盐", "注意少油"):
        assert banned not in text
    assert "默认空" not in text
    assert "站不住" not in text
    assert "按一人份估算、不是称过" in text  # 写在禁止清单里
    assert "不要写" in text
    assert "称重免责" in text or "称重" in text
    assert "留空" in text
    assert "怎么样" in text
    assert "继续保持" in text and "禁止继续保持" in text


def test_meal_payload_passes_facts_not_critique_instructions():
    payload = build_critique_user_payload(
        "米饭、蛋、虾、豆腐和青菜，表面有芝麻",
        tags=["减重"],
        meds=["二甲双胍"],
        health={
            "age": 42,
            "metrics": {
                "weight": {"latest": "80", "unit": "kg"},
                "blood_glucose": {"latest": "5.6", "unit": "mmol/L"},
            },
        },
        scene="meal",
    )
    focus = "\n".join(payload["profile_focus"])
    assert "42" in focus
    assert "减重" in focus
    assert "5.6" in focus
    assert "二甲双胍" in focus
    for banned in ("油脂", "吸油", "主食", "可点", "控制油脂", "少油炸"):
        assert banned not in focus
        assert banned not in payload["framework"]
    # 体重数字仍可出现在指标提示里，但不附带「要点油脂」
    assert "油脂" not in payload["recent_metrics_hint"]

    weight_only = build_critique_user_payload(
        "米饭、青菜、豆腐",
        tags=[],
        health={"metrics": {"weight": {"latest": "80", "unit": "kg"}}},
        scene="meal",
    )
    weight_focus = "\n".join(weight_only["profile_focus"])
    assert "油脂" not in weight_focus
    assert "主食" not in weight_focus
    assert "可点" not in weight_focus


def test_exercise_fallback_factual():
    text = rule_fallback_critique(
        "健身房深蹲架前自拍，杠铃在肩上",
        focus=["血压 130/80mmHg（记录于 2026-10-01）"],
        logged=True,
        scene="exercise",
    )
    assert "已记下这次运动" in text
    assert "深蹲" in text
    assert "建议" not in text
    assert "很棒" not in text
    for canned in ("减一点重量", "补水", "拉伸", "头晕"):
        assert canned not in text
    assert photo_auto_enabled(with_diet_photo_auto({}, True))


def test_photo_auto_unified_pref():
    data = with_photo_auto({}, True)
    assert photo_auto_enabled(data)
    assert diet_photo_auto_enabled(data)


_ADVICE = ("油脂", "主食", "吸油", "少油", "蛋白质", "改进", "看清楚了", "整体评价", "热量估算", "建议：")


def test_customer_fallback_has_no_unsolicited_oil_or_staple_advice():
    """客户看到的兜底和回执不主动教油脂、主食怎么吃。"""
    samples = [
        rule_fallback_critique(
            "白米饭、红烧肉、炸茄子、凉拌猪耳", logged=True),
        rule_fallback_critique("糙米饭和青菜", logged=False, followup=True),
        rule_fallback_critique("看不清", logged=True),
        render_critique_text(
            items=["菜花", "米饭"],
            kcal="大约 400–600 大卡",
            logged=True,
        ),
    ]
    for text in samples:
        for word in _ADVICE:
            assert word not in text, (word, text)


def test_render_reads_as_prose_and_keeps_calorie_range():
    text = render_critique_text(
        items=["焯水绿叶菜", "肠粉或米皮卷"],
        overall="整体评价：看着清淡",
        kcal="热量估算：600",
        tip="建议：下一顿换一份蛋",
        logged=True,
    )
    assert text.startswith("已记下这餐，有焯水绿叶菜和肠粉或米皮卷。")
    assert "大约 600大卡" in text or "大约 600 大卡" in text
    assert "看着清淡" in text
    assert "下一顿换一份蛋" in text
    for title in ("这顿我看清楚了", "整体评价", "热量估算", "建议："):
        assert title not in text
    assert foods_from_critique(text) == ["焯水绿叶菜", "肠粉或米皮卷"]


def test_dict_items_render_as_names_not_repr():
    """模型把菜写成对象时，客户不能看到 {'name': '鱼'}。"""
    raw = (
        '{"items":[{"name":"鱼"},{"item":"青菜"},{"food":"米饭"},'
        '{"name":"  ","food":"豆腐"},{"other":"汤"},{"name":""},'
        'null,["nested"],true,1.5,2,"2两鱼","蛋"],'
        '"overall":"","kcal":"大约 400–600 大卡","tip":""}'
    )
    text = critique_text_from_model(raw, logged=True)
    assert text.startswith("已记下这餐，有鱼、青菜、米饭、豆腐、2两鱼和蛋。")
    assert "1.5" not in text
    assert "{" not in text
    assert "name" not in text
    assert "True" not in text
    assert "nested" not in text
    assert "汤" not in text


def test_non_string_overall_kcal_tip_do_not_leak():
    pair = critique_text_from_model(
        '{"items":["鱼"],"overall":"","kcal":{"min":500,"max":700},"tip":""}',
        logged=True,
    )
    assert "大约 500–700 大卡" in pair
    assert "{" not in pair and "min" not in pair and "max" not in pair

    listed = critique_text_from_model(
        '{"items":["鱼"],"overall":"","kcal":[500,700],"tip":""}',
        logged=True,
    )
    assert "大约 500–700 大卡" in listed
    assert "[" not in listed

    tip_list = critique_text_from_model(
        '{"items":["鱼"],"overall":"","kcal":"约 400 大卡","tip":["少喝点汤"]}',
        logged=True,
    )
    assert "少喝点汤" not in tip_list
    assert "[" not in tip_list
    assert "约 400 大卡" in tip_list

    overall_obj = critique_text_from_model(
        '{"items":["鱼"],"overall":{"text":"清淡"},"kcal":"","tip":{"note":"少喝点汤"}}',
        logged=True,
    )
    assert overall_obj == "已记下这餐，有鱼。"
    assert "清淡" not in overall_obj
    assert "少喝点汤" not in overall_obj

    other_kcal = critique_text_from_model(
        '{"items":["鱼"],"overall":"","kcal":{"low":500,"high":700},"tip":""}',
        logged=True,
    )
    assert "大卡" not in other_kcal
    assert "500" not in other_kcal

    three = critique_text_from_model(
        '{"items":["鱼"],"overall":"","kcal":[500,700,900],"tip":""}',
        logged=True,
    )
    assert "大卡" not in three
    assert "[" not in three


def test_kcal_values_stay_in_range_and_normalize():
    fish = "已记下这餐，有鱼。"
    zero = critique_text_from_model(
        '{"items":["鱼"],"kcal":0,"overall":"","tip":""}', logged=True)
    assert zero == fish
    negative = critique_text_from_model(
        '{"items":["鱼"],"kcal":-300,"overall":"","tip":""}', logged=True)
    assert negative == fish
    assert "300" not in negative
    swapped = critique_text_from_model(
        '{"items":["鱼"],"kcal":{"min":700,"max":500},"overall":"","tip":""}',
        logged=True,
    )
    assert "大约 500–700 大卡" in swapped
    assert "700–500" not in swapped
    same = critique_text_from_model(
        '{"items":["鱼"],"kcal":[600,600],"overall":"","tip":""}', logged=True)
    assert "大约 600 大卡" in same
    assert "600–600" not in same
    assert "–" not in same
    integral = critique_text_from_model(
        '{"items":["鱼"],"kcal":650.0,"overall":"","tip":""}', logged=True)
    assert "大约 650 大卡" in integral
    assert "650.0" not in integral
    huge = critique_text_from_model(
        '{"items":["鱼"],"kcal":[1e9,2e9],"overall":"","tip":""}', logged=True)
    assert huge == fish
    assert "大卡" not in huge
    assert "1e" not in huge.lower()
    assert "1000000000" not in huge
    assert render_critique_text(items=["鱼"], kcal="650.0", logged=True).count("650.0") == 0
    assert "大约 650 大卡" in render_critique_text(items=["鱼"], kcal="650.0", logged=True)


def test_bare_number_tip_is_dropped():
    text = critique_text_from_model(
        '{"items":["鱼"],"overall":"","kcal":"约 400 大卡","tip":3}',
        logged=True,
    )
    assert "3" not in text
    assert "约 400 大卡" in text
    assert render_critique_text(items=["鱼"], tip="3", logged=True) == "已记下这餐，有鱼。"


def test_qianka_period_does_not_orphan_daka():
    """线上：千卡句以句号收束后，渲染又补了「大卡。」"""
    kcal_in = "这一餐大约在500–700千卡之间，按一个人吃、不是称过。"
    kcal_out = "这一餐大约在500–700千卡之间。"
    raw = (
        '{"items":["口蘑","熟虾","煎蛋","豆角","青椒炒肉片","米饭","清汤"],'
        '"overall":"这是一顿包含多种食材的均衡餐食",'
        '"kcal":"这一餐大约在500–700千卡之间，按一个人吃、不是称过。",'
        '"tip":"可以考虑增加一些蔬菜来进一步丰富膳食纤维"}'
    )
    text = critique_text_from_model(raw, logged=True)
    assert kcal_out in text.splitlines()
    assert "不是称过" not in text
    flat = text.replace(" ", "").replace("\n", "")
    assert "不是称过。大卡" not in flat
    assert "大卡" not in text
    direct = render_critique_text(items=["鱼"], kcal=kcal_in, logged=True)
    assert kcal_out in direct.splitlines()
    assert "大卡" not in direct
    assert "不是称过" not in direct

    # 有千卡、没有大卡、句末也没有句号：只补句号，不补第二单位
    qian = render_critique_text(items=["鱼"], kcal="大约 400 千卡", logged=True)
    assert "大约 400 千卡。" in qian
    assert "大卡" not in qian

    # 句号收束但还没有单位：单位留在同一句里，不能变成「。大卡。」
    ended = render_critique_text(items=["鱼"], kcal="大约 500。", logged=True)
    assert "大约 500 大卡。" in ended
    assert "。大卡" not in ended.replace(" ", "")
    assert ended.count("大卡") == 1

    # 结构化区间仍是大约 a–b 大卡，只出现一次
    pair = critique_text_from_model(
        '{"items":["鱼"],"overall":"","kcal":{"min":500,"max":700},"tip":""}',
        logged=True,
    )
    assert "大约 500–700 大卡" in pair
    assert pair.count("大卡") == 1
    assert "千卡" not in pair

    # 纯数字仍然只补一次大卡
    bare = render_critique_text(items=["鱼"], kcal="650", logged=True)
    assert "大约 650 大卡。" in bare
    assert bare.count("大卡") == 1


def test_kcal_without_a_number_is_omitted():
    text = render_critique_text(items=["鱼"], kcal="看不清", logged=True)
    assert text == "已记下这餐，有鱼。"
    assert "大卡" not in text
    bare = critique_text_from_model(
        '{"items":["鱼"],"kcal":"大约","overall":"","tip":""}',
        logged=True,
    )
    assert "大约" not in bare
    assert "大卡" not in bare
    ranged = render_critique_text(items=["鱼"], kcal="约 500", logged=True)
    assert "500" in ranged
    assert "大卡" in ranged


def test_model_json_renders_and_prose_is_rejected():
    raw = (
        '{"items":["菜花","猪耳"],"overall":"","kcal":"大约 500–800 大卡，按一个人吃，不是称过",'
        '"tip":"猪耳少夹几块"}'
    )
    text = critique_text_from_model(raw, logged=True, scene="meal")
    assert "已记下这餐，有菜花和猪耳。" in text
    assert "大约 500–800 大卡" in text
    assert "猪耳少夹几块" in text
    assert critique_text_from_model(
        "这顿我看清楚了：菜花。\n整体评价：家常。\n热量估算：约 400",
        logged=True,
    ) == ""


def test_legacy_title_still_yields_foods():
    old = "已记下这餐。\n这顿我看清楚了：焯水绿叶菜、肠粉或米皮卷。\n整体评价：清淡。"
    assert foods_from_critique(old) == ["焯水绿叶菜", "肠粉或米皮卷"]
    assert is_meal_critique(old)
    prose = "已记下这餐，有菜花和猪耳。\n大约 500–800 大卡。"
    assert is_meal_critique(prose)
    assert not is_meal_critique("好的，已记进健康本～")


def test_already_critiqued_reads_prose_without_titles():
    hint = "菜花、猪耳"
    history = [("out", "已记下这餐，有菜花和猪耳。\n大约 500–800 大卡。")]
    assert already_critiqued_this_meal(history, hint) is True
    assert already_critiqued_this_meal(
        [("out", "已记下这餐，有番茄和鸡蛋。\n大约 400 大卡。")], hint,
    ) is False


def _sentences(text: str) -> list[str]:
    flat = (text or "").replace("\n", "")
    return [s.strip() for s in re.split(r"(?<=[。！？])", flat) if s.strip()]


_FOUR_DISHES = ["炒花菜", "青椒炒肉", "糖醋里脊", "苦瓜炒蛋"]
_FOUR_OVERALL = "蛋白和蔬菜都有，这顿照片里没看到主食。"
_FOUR_TIP = "糖醋里脊从菜名看是甜口。"
_FOUR_KCAL = "约400–600千卡"


def test_clear_multi_dish_meal_renders_analysis_inside_kcal_line():
    """四菜有糖醋：记下之后 2～3 句分析；称重免责套话不再出现。"""
    raw = json.dumps({
        "items": _FOUR_DISHES,
        "overall": _FOUR_OVERALL,
        "kcal": _FOUR_KCAL,
        "tip": _FOUR_TIP,
    }, ensure_ascii=False)
    text = critique_text_from_model(raw, logged=True)
    sentences = _sentences(text)
    assert sentences[0].startswith("已记下这餐，有炒花菜、青椒炒肉、糖醋里脊和苦瓜炒蛋")
    analysis = sentences[1:]
    assert 2 <= len(analysis) <= 3, analysis
    assert 3 <= len(sentences) <= 5
    body = text.replace("\n", "").replace(" ", "")
    assert 60 <= len(body) <= 150, len(body)
    kcal_line = next(s for s in sentences if "千卡" in s or "大卡" in s)
    assert "千卡" in kcal_line or "大卡" in kcal_line
    assert "按一人份估算" not in text
    assert "不是称过" not in text
    assert "按一个人吃" not in text
    assert "糖醋" in text and "主食" in text
    for banned in (
        "继续保持", "加油", "再接再厉", "整体评价", "热量估算", "建议：",
        "少油少盐", "注意少油", "） 大卡", "。大卡",
        "按一人份估算", "不是称过", "按一个人吃",
    ):
        assert banned not in text, banned
    assert "大卡" not in text


def test_prompt_asks_for_analysis_and_does_not_default_fields_empty():
    """认得出菜要写分析；看不清才留空。免责不要求单独成句。"""
    payload = build_critique_user_payload(
        "炒花菜、青椒炒肉、糖醋里脊、苦瓜炒蛋",
        tags=["控糖"],
        scene="meal",
    )
    blob = PHOTO_CRITIQUE_SYSTEM + "\n" + payload["framework"]
    assert "默认空" not in blob
    assert "站不住" not in blob
    assert "认得出" in payload["framework"]
    assert "空字符串" in payload["framework"]
    assert "按一人份估算" in payload["framework"] or "免责" in payload["framework"]
    assert "任何建议都要有依据" in PHOTO_CRITIQUE_SYSTEM
    assert "profile_focus 里有控糖" not in PHOTO_CRITIQUE_SYSTEM
    assert "用这一句接到那个事实" not in PHOTO_CRITIQUE_SYSTEM
    assert "followup" in PHOTO_CRITIQUE_SYSTEM
    follow = build_critique_user_payload("糖醋里脊", followup=True, scene="meal")
    assert follow["followup"] is True
    assert "免责" in follow["framework"] or "按一人份" in follow["framework"]


def test_no_basis_leaves_overall_and_tip_empty():
    """看不清、不是餐：不编分析，也不甩免责口号。"""
    empty = critique_text_from_model(
        '{"items":[],"overall":"","kcal":"","tip":""}', logged=True)
    assert empty == "已记下这餐。"
    assert "不是称过" not in empty
    unclear = rule_fallback_critique("看不清", logged=True)
    assert "不是称过" not in unclear
    assert "少油" not in unclear
    kept = render_critique_text(
        items=["鱼"], overall="", kcal="大约 400–600 大卡", tip="", logged=True)
    assert "不是称过" not in kept
    assert "按一个人吃" not in kept
    assert "按一人份" not in kept


def test_kcal_unit_is_not_glued_after_qianka_or_paren():
    """千卡句末再补大卡要清掉；称重免责套话整段剔除。"""
    paren = "约400–600千卡（按一个人吃，不是称过）"
    out = render_critique_text(items=["鱼"], kcal=paren, logged=True)
    assert "） 大卡" not in out
    assert "大卡" not in out
    assert "不是称过" not in out
    assert "约400–600千卡" in out

    period = "这一餐大约在500–700千卡之间，按一个人吃、不是称过。大卡。"
    glued = render_critique_text(items=["鱼"], kcal=period, logged=True)
    flat = glued.replace(" ", "").replace("\n", "")
    assert "。大卡" not in flat
    assert "大卡" not in glued
    assert "千卡" in glued
    assert "不是称过" not in glued

    spaced = "约400–600千卡（按一个人吃，不是称过） 大卡"
    moved = render_critique_text(items=["鱼"], kcal=spaced, logged=True)
    assert "） 大卡" not in moved
    assert "大卡" not in moved
    assert "千卡" in moved
    assert "不是称过" not in moved

    # 没写单位、括号里是免责：免责删掉后补大卡
    bare = "约400–600（按一个人吃，不是称过）"
    placed = render_critique_text(items=["鱼"], kcal=bare, logged=True)
    assert "） 大卡" not in placed
    assert "。大卡" not in placed.replace(" ", "")
    assert "不是称过" not in placed
    assert "400–600" in placed and "大卡" in placed


def test_fallback_disclaimer_stays_inside_the_kcal_sentence():
    text = rule_fallback_critique(
        "桌上有炒花菜、青椒炒肉、糖醋里脊、苦瓜炒蛋", logged=True)
    assert "已记下这餐" in text
    assert "不是称过" not in text
    assert "按一人份估算" not in text
    lines = [ln for ln in text.splitlines() if ln.strip()]
    assert "大卡" in lines[-1]
    assert not lines[-1].startswith("按一个人吃")
    for banned in ("继续保持", "少油少盐", "整体评价", "建议：", "不是称过"):
        assert banned not in text


def test_diet_praise_strip_does_not_eat_meal_critique():
    """PR #44 的饮食回执剥套话不吃餐评分析。"""
    from ai_platform.generate.generator import ReplyGenerator
    from ai_platform.safety_gate.gate import GateAction, GateResult
    from shared.schemas.understanding import ExtractedData, Intent, UnderstandingOutput

    draft = critique_text_from_model(
        '{"items":["炒花菜","青椒炒肉","糖醋里脊","苦瓜炒蛋"],'
        '"overall":"蛋白和蔬菜都有，这顿照片里没看到主食。",'
        '"kcal":"约400–600千卡",'
        '"tip":"糖醋里脊从菜名看是甜口。"}',
        logged=True,
    )
    out = UnderstandingOutput(
        intent=Intent.INPUT,
        extracted_data=ExtractedData(),
        draft_reply=draft,
        reply_lock="meal_critique",
    )
    reply = ReplyGenerator().generate(
        user_text="我今天的午饭",
        gate_result=GateResult(action=GateAction.ALLOW, reply=draft),
        understanding_output=out,
    )
    assert reply == draft
    assert "主食" in reply and "糖醋" in reply
    assert "不是称过" not in reply


def test_stale_glucose_is_dated_not_called_recent():
    health = {
        "as_of": "2026-10-13",
        "age": 42,
        "metrics": {
            "blood_glucose": {
                "latest": "6.8", "unit": "mmol/L", "latest_on": "2026-09-30",
            },
        },
    }
    payload = build_critique_user_payload(
        "米饭、青菜", tags=["糖尿病前期"], meds=["二甲双胍"], health=health, scene="meal",
    )
    blob = "\n".join(payload["profile_focus"]) + "\n" + payload["recent_metrics_hint"]
    assert "6.8" in blob
    assert "2026-09-30" in blob
    assert payload["as_of"] == "2026-10-13"
    assert "近期" not in blob
    lines = profile_focus_lines(
        tags=["糖尿病前期"],
        health=health,
    )
    joined = " ".join(lines)
    assert "6.8" in joined
    assert "血糖" in joined
    assert "2026-09-30" in joined
    assert "近期" not in joined
    # 客户自己设了控糖，读数同样附上，但必须带记录日，不能叫成近期。
    goal = profile_focus_lines(tags=["控糖"], health=health)
    goal_blob = " ".join(goal)
    assert "6.8" in goal_blob
    assert "2026-09-30" in goal_blob
    assert "近期" not in goal_blob
    assert "少油" not in goal_blob and "主食" not in goal_blob


def test_exercise_render_keeps_overall_and_optional_tip():
    """运动回执要留下强度这句；有依据的第二句也留，没有就不编。"""
    text = render_critique_text(
        items=["晨间骑行 34.07公里，1:33:54，平均功率 86瓦，训练负荷 53"],
        overall="平均功率 86 瓦、训练负荷 53，这次是中等强度。",
        tip="",
        logged=True,
        scene="exercise",
    )
    assert text.startswith("已记下这次运动。")
    assert "34.07" in text
    assert "中等强度" in text
    assert "控制血糖" not in text
    assert "体重" not in text
    compared = render_critique_text(
        items=["晨间骑行 34.07公里"],
        overall="平均功率 86 瓦，训练负荷 53，强度中等。",
        tip="上次 10 月 1 日是 20 公里，这次距离更长。",
        logged=True,
        scene="exercise",
    )
    assert "34.07" in compared
    assert "强度中等" in compared
    assert "20 公里" in compared
    raw = json.dumps({
        "items": ["晨间骑行 34.07公里，平均功率 86瓦"],
        "overall": "训练负荷 53，这次强度中等。",
        "kcal": "",
        "tip": "",
    }, ensure_ascii=False)
    via_model = critique_text_from_model(raw, logged=True, scene="exercise")
    assert "34.07" in via_model
    assert "训练负荷 53" in via_model
    assert "控制血糖" not in via_model


def test_exercise_recorded_facts_are_available_and_tip_is_optional():
    """档案里有的读数原样附上，不按某一项的界值取舍。没有依据时第二句仍可为空。"""
    health = {
        "as_of": "2026-10-17",
        "metrics": {
            "blood_glucose": {
                "latest": "5.2", "unit": "mmol/L", "latest_on": "2026-09-30",
            },
            "weight": {"latest": "80", "unit": "kg"},
            "blood_pressure": {"latest": "130/80", "unit": "mmHg"},
        },
        "recent_timeline": ["2026-10-01 运动:骑行 20公里；血糖5.2"],
    }
    lines = profile_focus_lines(tags=[], health=health)
    blob = " ".join(lines)
    assert "5.2" in blob
    assert "血糖" in blob
    assert "2026-09-30" in blob
    assert "80" in blob
    assert "130/80" in blob
    assert "近期" not in blob
    payload = build_critique_user_payload(
        "晨间骑行 34.07公里",
        tags=[],
        health=health,
        scene="exercise",
        user_text="记下这次骑行",
    )
    focus = "\n".join(payload["profile_focus"])
    assert "5.2" in focus
    assert "80" in focus
    assert "130/80" in focus
    assert "5.2" in payload["recent_metrics_hint"]
    assert "130/80" in payload["recent_metrics_hint"]
    assert payload["goal_hooks"] == []
    assert payload["recent_exercise"] == ["2026-10-01 骑行 20公里"]
    assert "5.2" not in " ".join(payload["recent_exercise"])
    guidance = critique_system_prompt("exercise") + "\n" + payload["framework"]
    assert "空字符串" in guidance
    assert "不必硬写" in guidance
    assert "6.1" not in guidance
    meal = build_critique_user_payload(
        "米饭", tags=["糖尿病前期"], health=health, scene="meal",
    )
    assert "5.2" in "\n".join(meal["profile_focus"])
    assert "读数" in "\n".join(meal["profile_focus"])
    assert meal["goal_hooks"] == []
    assert meal["plan_name"] == ""
    empty = build_critique_user_payload(
        "晨间骑行", tags=[], health={}, scene="exercise", user_text="记下",
    )
    assert empty["profile_focus"] == []
    assert empty["recent_metrics_hint"] == ""
    assert empty["goal_hooks"] == []


def test_exercise_diabetes_tag_brings_dated_glucose():
    """有标签、有日期的读数都是依据。第二句要引用事实，而不是专门围绕血糖写。"""
    health = {
        "as_of": "2026-10-17",
        "metrics": {
            "blood_glucose": {
                "latest": "6.8", "unit": "mmol/L", "latest_on": "2026-09-30",
            },
        },
    }
    payload = build_critique_user_payload(
        "晨间骑行 34.07公里，平均功率 86瓦，训练负荷 53",
        tags=["糖尿病前期"],
        meds=["二甲双胍"],
        health=health,
        scene="exercise",
        user_text="记下这次骑行",
    )
    focus = "\n".join(payload["profile_focus"])
    assert "糖尿病前期" in focus
    assert "血糖" in focus
    assert "6.8" in focus
    assert "2026-09-30" in focus
    assert "近期" not in focus
    assert "不调整用药" in focus
    assert payload["goal_hooks"] == []
    assert "6.8" in payload["recent_metrics_hint"]
    assert "2026-09-30" in payload["recent_metrics_hint"]
    guidance = critique_system_prompt("exercise") + "\n" + payload["framework"]
    assert "任何建议都要有依据" in guidance
    assert "记录日" in guidance
    assert "功率" in guidance and "训练负荷" in guidance
    assert "不必硬写" in guidance
    assert "有助于…" in guidance
    assert "血糖、体重、血压" in guidance
    assert "不要新下诊断" in guidance
    assert "6.1" not in guidance
    assert "疾病标签不算" not in guidance
    assert critique_system_prompt("meal") == PHOTO_CRITIQUE_SYSTEM


def test_exercise_readings_are_not_filtered_by_a_cutoff():
    """有记录就附上，不因为数字高低决定能不能看见。标签里的字也不吞掉读数。"""
    high = profile_focus_lines(
        tags=[],
        health={"metrics": {"blood_glucose": {
            "latest": "7.2", "unit": "mmol/L", "latest_on": "2026-10-01",
        }}},
    )
    high_blob = " ".join(high)
    assert "7.2" in high_blob
    assert "血糖" in high_blob
    assert "2026-10-01" in high_blob
    ordinary = profile_focus_lines(
        tags=[],
        health={"metrics": {"blood_glucose": {
            "latest": "5.4", "unit": "mmol/L", "latest_on": "2026-10-02",
        }}},
    )
    ordinary_blob = " ".join(ordinary)
    assert "5.4" in ordinary_blob
    assert "血糖" in ordinary_blob
    assert "2026-10-02" in ordinary_blob
    # 标签本身也在。读数在不在参考范围内都留下。
    tagged = profile_focus_lines(
        tags=["2型糖尿病"],
        health={"metrics": {"blood_glucose": {
            "latest": "5.4", "unit": "mmol/L", "latest_on": "2026-10-02",
        }}},
    )
    tagged_blob = " ".join(tagged)
    assert "2型糖尿病" in tagged_blob
    assert "5.4" in tagged_blob
    assert "2026-10-02" in tagged_blob
    # 「高血糖」里含「血糖」，读数行仍要留下。
    named = profile_focus_lines(
        tags=["高血糖"],
        health={"metrics": {"blood_glucose": {
            "latest": "8.1", "unit": "mmol/L", "latest_on": "2026-10-04",
        }}},
    )
    named_blob = " ".join(named)
    assert "高血糖" in named_blob
    assert "8.1" in named_blob
    assert "2026-10-04" in named_blob
    pressure = profile_focus_lines(
        tags=["高血压"],
        health={"metrics": {"blood_pressure": {
            "latest": "145/92", "unit": "mmHg", "latest_on": "2026-10-03",
        }}},
    )
    pressure_blob = " ".join(pressure)
    assert "高血压" in pressure_blob
    assert "145/92" in pressure_blob
    assert "2026-10-03" in pressure_blob
    assert "血糖" not in pressure_blob


def test_exercise_tip_guidance_is_an_evidence_gate():
    """第二句看有没有依据，不专门要求或禁止某一项指标。空泛的「有助于…」仍然不许。"""
    payload = build_critique_user_payload(
        "晨间骑行 34.07公里 功率 86瓦",
        tags=["控糖", "减重"],
        health={"metrics": {
            "blood_glucose": {"latest": "6.8", "unit": "mmol/L"},
            "weight": {"latest": "80", "unit": "kg"},
        }},
        scene="exercise",
    )
    guidance = critique_system_prompt("exercise") + "\n" + payload["framework"]
    assert "用这一句接到那个事实" not in guidance
    assert "profile_focus 里有控糖" not in guidance
    assert "任何建议都要有依据" in guidance
    assert "有助于…" in guidance
    assert "血糖、体重、血压" in guidance
    assert "记录日" in guidance
    assert "空字符串" in guidance
    assert "6.1" not in guidance
    assert "goal_hooks" in guidance
    assert "recent_exercise" in guidance
    assert "user_utterance" in guidance
    assert "功率" in payload["framework"]
    assert "训练负荷" in payload["framework"]
    assert critique_system_prompt("meal") == PHOTO_CRITIQUE_SYSTEM
    assert "用这一句接到那个事实" not in PHOTO_CRITIQUE_SYSTEM
    assert "任何建议都要有依据" in PHOTO_CRITIQUE_SYSTEM
    assert payload["goal_hooks"] == ["控糖", "减重"]
    focus = "\n".join(payload["profile_focus"])
    assert "6.8" in focus
    assert "80" in focus


def test_exercise_ask_or_goal_is_a_basis_beside_recorded_facts():
    """这一轮的问题和客户自己的目标是依据。已有读数都在，不因问的是别的就藏起另一项。"""
    health = {"metrics": {
        "blood_glucose": {
            "latest": "5.2", "unit": "mmol/L", "latest_on": "2026-09-30",
        },
        "weight": {"latest": "80", "unit": "kg"},
    }}
    asked = build_critique_user_payload(
        "骑行", scene="exercise", user_text="这次对控糖有帮助吗", health=health,
    )
    asked_focus = "\n".join(asked["profile_focus"])
    assert "5.2" in asked_focus
    assert "80" in asked_focus
    assert "2026-09-30" in asked_focus
    assert "控糖" in asked["user_utterance"]
    assert asked["goal_hooks"] == []
    fat = build_critique_user_payload(
        "骑行", scene="exercise", tags=["减脂"], user_text="记下", health=health,
    )
    fat_focus = "\n".join(fat["profile_focus"])
    assert fat["goal_hooks"] == ["减脂"]
    assert "减脂" in fat_focus
    assert "80" in fat_focus
    assert "5.2" in fat_focus
    number_only = build_critique_user_payload(
        "骑行", scene="exercise", tags=[], user_text="晨间骑行", health=health,
    )
    hint = number_only["recent_metrics_hint"]
    assert "5.2" in hint
    assert "80" in hint
    assert "暂无" not in hint


def test_exercise_critique_sends_split_prompt(monkeypatch):
    """运动点评不把餐评系统提示词发给模型，也不打真实接口。"""
    from ai_platform.understand.understander import Understander

    understander = Understander(api_key="test-key")
    seen: list[dict] = []

    def fake_post(payload, retries=1):
        seen.append(payload)
        return json.dumps({
            "items": ["晨间骑行 34.07公里"],
            "overall": "平均功率 86 瓦，训练负荷 53，强度中等。",
            "kcal": "",
            "tip": "",
        }, ensure_ascii=False)

    monkeypatch.setattr(understander, "_post_content", fake_post)
    text = understander.critique_photo(
        "晨间骑行截图",
        scene="exercise",
        user_text="记下这次骑行",
        health={"metrics": {"blood_glucose": {"latest": "5.2", "unit": "mmol/L"}}},
    )
    assert len(seen) == 1
    system = seen[0]["messages"][0]["content"]
    assert system == critique_system_prompt("exercise")
    assert "用这一句接到那个事实" not in system
    user = json.loads(seen[0]["messages"][1]["content"])
    assert "5.2" in "\n".join(user["profile_focus"])
    assert "记下这次骑行" in user["user_utterance"]
    assert "6.1" not in system
    assert "34.07" in text
    assert "强度中等" in text

    seen.clear()
    understander.critique_photo("米饭和青菜", scene="meal")
    assert seen[0]["messages"][0]["content"] == PHOTO_CRITIQUE_SYSTEM


_DINNER_ITEMS = ["紫米饭", "西兰花", "鸡胸肉", "水煮蛋", "小番茄", "黄瓜", "玉米粒"]
_DINNER_HEALTH = {
    "as_of": "2026-10-17",
    "metrics": {
        "blood_glucose": {
            "latest": "6.8", "unit": "mmol/L", "latest_on": "2026-10-01",
        },
        "weight": {"latest": "70", "unit": "kg", "latest_on": "2026-10-14"},
    },
    "plan": {"title": "E2E补剂测试", "items": [{"name": "鱼油"}]},
}


def test_meal_reading_alone_is_not_a_control_goal():
    """大熊 2026-10-17 晚餐：tags 空，只有血糖读数。读数不是控制目标。"""
    payload = build_critique_user_payload(
        "紫米饭、西兰花、鸡胸肉、水煮蛋、小番茄、黄瓜、玉米粒",
        tags=[],
        meds=[],
        health=_DINNER_HEALTH,
        scene="meal",
        user_text="我的晚餐",
    )
    assert payload["tags"] == []
    assert payload["goal_hooks"] == []
    assert payload["plan_name"] == "鱼油"
    assert payload["user_utterance"] == "我的晚餐"
    focus = "\n".join(payload["profile_focus"])
    assert "读数 血糖 6.8mmol/L（记录于 2026-10-01）" in focus
    assert "读数 体重 70kg（记录于 2026-10-14）" in focus
    assert "方案 鱼油" in focus
    assert "E2E" not in focus
    assert "控制目标" not in focus
    assert "偏高" not in focus
    assert "有助于" not in focus
    hint = payload["recent_metrics_hint"]
    assert hint.startswith("读数 ")
    assert "6.8" in hint and "2026-10-01" in hint
    guidance = critique_system_prompt("meal") + "\n" + payload["framework"]
    assert "任何建议都要有依据" in guidance
    assert "控制目标" in guidance
    assert "偏高" in guidance
    assert "有助于…" in guidance
    assert "血糖、体重、血压" in guidance
    assert "记录日" in guidance
    assert "空字符串" in guidance
    assert "profile_focus 里有控糖" not in guidance
    assert "用这一句接到那个事实" not in guidance
    invented = critique_text_from_model(json.dumps({
        "items": _DINNER_ITEMS,
        "overall": "这餐主食、蛋白质和蔬菜搭配均衡，营养全面。",
        "kcal": "约400–500千卡",
        "tip": "考虑到您的血糖控制目标，这餐的低糖高纤维食物有助于平稳血糖。",
    }, ensure_ascii=False), logged=True, scene="meal", tip_hooks={
        "tags": [],
        "goal_hooks": [],
        "plan_name": payload["plan_name"],
        "user_utterance": payload["user_utterance"],
    })
    assert "血糖控制目标" not in invented
    assert "有助于平稳血糖" not in invented
    assert "偏高" not in invented
    assert "紫米饭" in invented
    assert "均衡" in invented
    assert "400" in invented or "千卡" in invented
    # 同一条禁令不单盯血糖：血压读数也不能升成控制目标。
    pressure = critique_text_from_model(json.dumps({
        "items": ["清炒青菜", "米饭"],
        "overall": "这餐有主食和蔬菜。",
        "kcal": "约400–500千卡",
        "tip": "考虑到您的血压控制目标，这餐有助于控制血压。",
    }, ensure_ascii=False), logged=True, scene="meal")
    assert "血压控制目标" not in pressure
    assert "有助于控制血压" not in pressure
    assert "清炒青菜" in pressure
    # 同一句若写进 overall，也不能把读数升成控制目标。搭配本身的评价留下。
    overall_invented = critique_text_from_model(json.dumps({
        "items": ["紫米饭", "西兰花"],
        "overall": "考虑到您的血糖控制目标，这餐有助于平稳血糖。",
        "kcal": "约400–500千卡",
        "tip": "",
    }, ensure_ascii=False), logged=True, scene="meal")
    assert "血糖控制目标" not in overall_invented
    assert "有助于平稳血糖" not in overall_invented
    assert "紫米饭" in overall_invented
    composition = critique_text_from_model(json.dumps({
        "items": ["紫米饭", "西兰花", "鸡胸肉"],
        "overall": "这餐主食、蛋白质和蔬菜搭配均衡，营养全面。",
        "kcal": "约400–500千卡",
        "tip": "",
    }, ensure_ascii=False), logged=True, scene="meal")
    assert "搭配均衡" in composition
    assert "控制目标" not in composition


def test_meal_tip_may_cite_a_real_tag_or_reading_and_may_be_empty():
    """有标签就可以点出标签原文。只引用读数的数字和日期也可以。空 tip 可以。"""
    payload = build_critique_user_payload(
        "紫米饭、西兰花",
        tags=["控糖"],
        health=_DINNER_HEALTH,
        scene="meal",
        user_text="我的晚餐",
    )
    assert payload["goal_hooks"] == ["控糖"]
    assert "控糖" in "\n".join(payload["profile_focus"])
    cited = critique_text_from_model(json.dumps({
        "items": ["紫米饭", "西兰花"],
        "overall": "这餐有主食和蔬菜。",
        "kcal": "约400–500千卡",
        "tip": "您的标签是控糖，这餐蔬菜和主食都有。",
    }, ensure_ascii=False), logged=True, scene="meal", tip_hooks={
        "tags": ["控糖"],
        "goal_hooks": ["控糖"],
        "plan_name": "E2E补剂测试",
        "user_utterance": "我的晚餐",
    })
    assert "控糖" in cited
    assert "血糖控制目标" not in cited
    reading = critique_text_from_model(json.dumps({
        "items": ["紫米饭", "西兰花"],
        "overall": "这餐有主食和蔬菜。",
        "kcal": "约400–500千卡",
        "tip": "血糖 6.8mmol/L（记录于 2026-10-01），这餐主食是紫米饭。",
    }, ensure_ascii=False), logged=True, scene="meal")
    assert "6.8" in reading
    assert "2026-10-01" in reading
    assert "紫米饭" in reading
    assert "控制目标" not in reading
    assert "偏高" not in reading
    empty = critique_text_from_model(json.dumps({
        "items": ["紫米饭"],
        "overall": "这餐有主食。",
        "kcal": "约400千卡",
        "tip": "",
    }, ensure_ascii=False), logged=True, scene="meal")
    assert "控制目标" not in empty
    assert "有助于" not in empty
    assert "紫米饭" in empty
    # 病情标签按原文引用，不升成控制目标。
    condition = critique_text_from_model(json.dumps({
        "items": ["紫米饭"],
        "overall": "这餐有主食。",
        "kcal": "约400千卡",
        "tip": "标签是糖尿病前期，这餐主食是紫米饭。考虑到您的血糖控制目标，有助于平稳血糖。",
    }, ensure_ascii=False), logged=True, scene="meal", tip_hooks={
        "tags": ["糖尿病前期"],
        "goal_hooks": [],
    })
    assert "糖尿病前期" in condition
    assert "血糖控制目标" not in condition
    assert "有助于平稳血糖" not in condition


def test_meal_tip_keeps_phrase_when_the_user_said_it():
    """这一轮原话里已经有的字，不算编出来的目标。"""
    text = critique_text_from_model(json.dumps({
        "items": ["紫米饭"],
        "overall": "这餐有主食。",
        "kcal": "约400千卡",
        "tip": "您这轮问到血糖控制目标，这餐主食是紫米饭。",
    }, ensure_ascii=False), logged=True, scene="meal", tip_hooks={
        "tags": [],
        "goal_hooks": [],
        "plan_name": "",
        "user_utterance": "按我的血糖控制目标看看这餐",
    })
    assert "血糖控制目标" in text
    assert "紫米饭" in text


def test_exercise_tip_is_not_subject_to_the_meal_invention_gate():
    """餐评这条硬闸不套到运动点评上。"""
    text = critique_text_from_model(json.dumps({
        "items": ["晨间骑行 34.07公里"],
        "overall": "训练负荷 53，这次强度中等。",
        "kcal": "",
        "tip": "有助于控制血糖",
    }, ensure_ascii=False), logged=True, scene="exercise")
    assert "34.07" in text
    assert "训练负荷 53" in text
    assert "有助于控制血糖" in text
