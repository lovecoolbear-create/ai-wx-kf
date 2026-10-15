"""10-13：回复里不要固定模板（红线除外）。收尾可以有，但要落在本轮对话/真实档案事实上。"""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from ai_platform.safety_gate.gate import ClientContext, GateAction, SafetyGate
from ai_platform.safety_gate import templates as gate_templates
from shared.config.settings import RecordTypeConfig
from shared.constants import redlines
from shared.constants.redlines import (
    strip_generic_closings, strip_unwarranted_supplement_disclaimer as strip)
from shared.schemas.understanding import UnderstandingOutput
from shared.utils.profile_tip import (
    TIP_KEY, mark_tip_shown, needs_personal_context, tip_due)

# 10-13 14:56 线上原样回复（message_log id=538）
COQ10_PROD = (
    "辅酶Q10是一种人体自身能合成的脂溶性物质，主要参与细胞能量产生过程，也具有抗氧化作用。\n\n"
    "· 它广泛存在于心脏、肝脏、肾脏等代谢活跃的组织中；\n"
    "· 随着年龄增长，体内含量可能自然下降；\n"
    "· 日常食物中，牛肉、沙丁鱼、花生、菠菜等含有少量；\n"
    "· 它不是药品，属于膳食补充成分范畴。\n\n"
    "你今年45岁，目前档案中暂无慢病和用药记录。如需长期服用，建议与医生确认是否适合你的具体情况。"
)


def test_prod_coq10_generic_closing_stripped():
    out = strip(COQ10_PROD, "辅酶Q10有什么作用")
    assert "暂无慢病" not in out
    assert "长期服用" not in out
    assert "45岁" not in out
    assert out.endswith("它不是药品，属于膳食补充成分范畴。")


# 10-13 线上 USANA 品牌问答收尾（慢病在「暂无」前面）
USANA_PROD = (
    "USANA 是膳食补充剂品牌，常见产品是复合维生素和矿物质配方，具体以包装说明为准。\n\n"
    "你今年45岁，目前档案中慢病、用药、健康目标均暂无记录。"
    "如需长期服用，建议与医生确认是否适合你的具体情况。"
)


def test_prod_usana_empty_archive_closing_stripped():
    out = strip(USANA_PROD, "USANA这个品牌怎么样")
    assert "均暂无" not in out
    assert "健康目标" not in out
    assert "45岁" not in out
    assert "长期服用" not in out
    assert "复合维生素" in out


def test_empty_archive_stripped_even_when_usage_recommended():
    """给了剂量建议时仍要剥空项念读，但长期服用免责声明留着。"""
    r = (
        "辅酶Q10一般建议每天吃100mg，随餐服用。"
        "你今年45岁，目前档案中慢病、用药、健康目标均暂无记录。"
        "如需长期服用，请与您的医生确认。"
    )
    out = strip(r, "辅酶Q10怎么吃")
    assert "暂无" not in out
    assert "45岁" not in out
    assert "100mg" in out
    assert "请与您的医生确认" in out


def test_empty_field_variants_slow_disease_before_zanwu():
    for tail in (
        "你今年45岁，目前档案中暂无慢病和用药记录。",
        "你今年45岁，目前档案中慢病、用药、健康目标均暂无记录。",
        "档案里健康目标均暂无。",
        "目前档案中均暂无记录。",
        "档案中没有糖尿病，用药暂无记录。",
    ):
        out = strip_generic_closings("绿茶含茶多酚。" + tail)
        assert out == "绿茶含茶多酚。", tail


def test_grounded_fact_with_empty_phrase_kept():
    r = "鱼油主要含Omega-3。你在吃阿托伐他汀，档案里暂无其他慢病记录，复诊时可以问问医生。"
    assert strip_generic_closings(r) == r


def test_real_condition_kept_when_meds_empty():
    """病情是事实：有病名 / 患有 / 档案显示有 的整句留下，不能连病一起删。"""
    body = "辅酶Q10参与细胞能量产生。"
    for fact in (
        "档案中慢病有糖尿病，用药暂无记录。",
        "档案显示你有高血压，暂无用药记录。",
        "你患有痛风，档案里用药暂无记录。",
    ):
        out = strip_generic_closings(body + fact)
        assert out == body + fact, fact
        assert strip(body + fact, "辅酶Q10有什么作用") == body + fact


def test_pure_empty_closing_still_stripped_beside_real_condition():
    body = "辅酶Q10参与细胞能量产生。"
    fact = "档案显示你有高血压，暂无用药记录。"
    empty = "你今年45岁，目前档案中暂无慢病和用药记录。"
    out = strip_generic_closings(body + fact + empty)
    assert fact in out
    assert "45岁" not in out
    assert "暂无慢病和用药" not in out
    assert strip(COQ10_PROD, "辅酶Q10有什么作用").endswith("它不是药品，属于膳食补充成分范畴。")
    assert "均暂无" not in strip(USANA_PROD, "USANA这个品牌怎么样")


def test_gate_strips_empty_archive_even_with_usage_advice():
    draft = (
        "辅酶Q10一般建议每天吃100mg，随餐服用。"
        "你今年45岁，目前档案中慢病、用药、健康目标均暂无记录。"
    )
    r = _gate().run("辅酶Q10怎么吃", _out(draft), THIN)
    assert "暂无" not in r.reply
    assert "45岁" not in r.reply
    assert "100mg" in r.reply


def test_real_usage_advice_keeps_disclaimer():
    r = "辅酶Q10一般建议每天吃100mg，随餐服用。如需长期服用，请与您的医生确认。"
    assert strip(r, "辅酶Q10怎么吃") == r


def test_grounded_closing_kept_profile_fact():
    r = ("鱼油主要含Omega-3脂肪酸。你档案里在吃阿托伐他汀，"
         "想吃鱼油可以下次复诊时顺便问问医生。")
    assert strip(r, "鱼油有什么用") == r


def test_grounded_closing_kept_conversation():
    r = "燕麦膳食纤维多。你刚说早上常来不及吃饭，可以前一晚泡好隔夜燕麦。"
    assert strip(r, "燕麦有什么好处") == r


def test_variants_of_longterm_doctor_line_stripped():
    for tail in ("如果打算长期吃，最好先咨询医生。",
                 "长期补充的话建议和医生沟通确认。",
                 "建议与医生确认是否适合你的具体情况。"):
        r = "维生素D和钙吸收有关。" + tail
        assert strip(r, "维生素D有什么用") == "维生素D和钙吸收有关。", tail


def test_empty_field_readout_stripped_alone():
    r = "绿茶含茶多酚。你档案里暂无慢病和用药记录。"
    assert strip_generic_closings(r) == "绿茶含茶多酚。"


def test_never_strip_to_empty():
    r = "如需长期服用，建议与医生确认是否适合你的具体情况。"
    assert strip_generic_closings(r) == r


# ---- 补档引导：只在个性化提问 + 7 天一次 ----

def _gate():
    return SafetyGate(RecordTypeConfig())


def _out(draft):
    return UnderstandingOutput.model_validate({
        "intent": "qa", "qa_subtype": "lifestyle", "confidence": 0.95,
        "extracted": {}, "draft_reply": draft})


THIN = ClientContext(client_id="t", meds=[], profile_completeness=0.2)


def test_general_knowledge_no_profile_tip():
    r = _gate().run("辅酶Q10有什么作用", _out("辅酶Q10参与细胞能量代谢，也有抗氧化作用。"), THIN)
    assert r.action == GateAction.ALLOW
    assert "PROFILE_INCOMPLETE" not in r.alerts
    assert "补全健康档案" not in r.reply


def test_personalised_question_flags_profile_incomplete():
    r = _gate().run("给我配一份控糖食谱", _out("一般建议主食粗细搭配、定时定量。"), THIN)
    assert "PROFILE_INCOMPLETE" in r.alerts


def test_needs_personal_context():
    assert needs_personal_context("我能吃榴莲吗")
    assert needs_personal_context("帮我制定减脂计划")
    assert not needs_personal_context("辅酶Q10有什么作用")
    assert not needs_personal_context("燕麦和大米哪个GI低")


def test_tip_throttled_7_days():
    now = datetime(2026, 10, 13, tzinfo=timezone.utc)
    assert tip_due({}, now)
    p = SimpleNamespace(shadow_data={"x": 1})
    mark_tip_shown(p, now)
    assert p.shadow_data["x"] == 1 and TIP_KEY in p.shadow_data
    assert not tip_due(p.shadow_data, now + timedelta(days=6, hours=23))
    assert tip_due(p.shadow_data, now + timedelta(days=7))


def test_link_tip_still_builds_with_url():
    out = gate_templates.profile_incomplete_reply("正文", url="https://h5/x")
    assert "https://h5/x" in out


def test_redline_templates_untouched():
    assert gate_templates.escalate_handoff_reply()
    assert gate_templates.REDLINE_PRODUCT_RECOMMEND_REPLY
    assert redlines.SUPPLEMENT_DISCLAIMER == "如需长期服用，请与您的医生确认。"
    from shared.utils.report_text import __file__ as f
    assert "正式结论须顾问复核" in open(f, encoding="utf-8").read()


def test_grounded_longterm_doctor_line_kept():
    r = "鱼油主要含Omega-3。你在吃阿托伐他汀，如果想长期吃鱼油，复诊时问问医生。"
    assert strip(r, "鱼油有什么用") == r


# ---- Alex B1：就医急症句不可被「长期…医生」剥离 ----

def test_urgency_stomachache_jiuyi_kept():
    """长期吃 + 出现症状 + 尽快就医：整句保留（Alex B1 复现）。"""
    r = "燕麦膳食纤维多。长期吃的话如果出现胃痛黑便，请尽快就医并告诉医生。"
    out = strip(r, "燕麦有什么好处")
    assert out == r
    assert "就医" in out and "胃痛黑便" in out


def test_urgency_dizziness_timely_doctor_kept():
    """长期使用后若头晕心慌，请及时找医生：保留。"""
    r = "鱼油主要含Omega-3。长期使用后若头晕心慌，请及时找医生。"
    out = strip(r, "鱼油有什么用")
    assert out == r
    assert "及时找医生" in out
