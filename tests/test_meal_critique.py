"""餐图 211 点评：偏好识别、档案侧重点、规则兜底语气"""
from __future__ import annotations

from shared.utils.clarify_followup import already_critiqued_this_meal, is_meal_critique
from shared.utils.meal_correction import foods_from_critique
from shared.utils.meal_critique import (
    PHOTO_CRITIQUE_SYSTEM,
    build_critique_user_payload,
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
    lines = profile_focus_lines(
        tags=["糖尿病前期"],
        meds=[],
        health={"metrics": {"blood_glucose": {
            "latest": "6.8", "unit": "mmol/L"}}},
    )
    assert any("血糖" in x or "餐后" in x for x in lines)


def test_weight_only_focus_does_not_mention_oil():
    lines = profile_focus_lines(
        tags=[],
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
    # 结构骨架，不写油脂/吸油/主食的内容提示，也不把芝麻当油脂例子
    for banned in ("吸油", "油大", "油脂", "主食", "芝麻", "黑胡椒"):
        assert banned not in text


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
    kcal = "这一餐大约在500–700千卡之间，按一个人吃、不是称过。"
    raw = (
        '{"items":["口蘑","熟虾","煎蛋","豆角","青椒炒肉片","米饭","清汤"],'
        '"overall":"这是一顿包含多种食材的均衡餐食",'
        '"kcal":"这一餐大约在500–700千卡之间，按一个人吃、不是称过。",'
        '"tip":"可以考虑增加一些蔬菜来进一步丰富膳食纤维"}'
    )
    text = critique_text_from_model(raw, logged=True)
    assert kcal in text.splitlines()
    flat = text.replace(" ", "").replace("\n", "")
    assert "不是称过。大卡" not in flat
    assert "大卡" not in text
    direct = render_critique_text(items=["鱼"], kcal=kcal, logged=True)
    assert kcal in direct.splitlines()
    assert "大卡" not in direct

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
    assert "2026-09-30" in joined
    assert "近期" not in joined
    assert "少油" not in joined and "主食" not in joined
