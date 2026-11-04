"""终审合成（Final Composer）灰度一期测试。

覆盖：payload 预算截断、灰度开关、意图过滤、失败 fallback、
劫持场景 payload 结构（不调真模型）。
"""
import json
import types

import pytest

from ai_platform.generate import composer as composer_mod
from ai_platform.generate.composer import (
    build_composer_payload,
    build_profile_card,
    composer_enabled,
    truncate_payload,
)
from ai_platform.generate.generator import ReplyGenerator
from ai_platform.safety_gate.gate import GateAction, GateResult
from shared.schemas.understanding import Intent, QaSubtype, UnderstandingOutput


def _msg(direction, content):
    return types.SimpleNamespace(direction=direction, content=content)


def _qa_output(draft="初版回复"):
    return UnderstandingOutput(
        intent=Intent.QA, qa_subtype=QaSubtype.LIFESTYLE, draft_reply=draft)


def _allow(reply="gate放行回复"):
    return GateResult(action=GateAction.ALLOW, reply=reply)


# ---------- 灰度开关 ----------

def test_composer_disabled_by_default(monkeypatch):
    monkeypatch.delenv("COMPOSER_ENABLED", raising=False)
    assert composer_enabled() is False


def test_composer_enabled_explicit_true(monkeypatch):
    monkeypatch.setenv("COMPOSER_ENABLED", "true")
    assert composer_enabled() is True
    monkeypatch.setenv("COMPOSER_ENABLED", "TRUE")
    assert composer_enabled() is True


def test_disabled_composer_not_called(monkeypatch):
    """开关关闭时：不调 composer，原样返回 gate 回复。"""
    monkeypatch.delenv("COMPOSER_ENABLED", raising=False)

    def _boom(payload):
        raise AssertionError("composer 不该被调用")

    monkeypatch.setattr(composer_mod, "compose", _boom)
    gen = ReplyGenerator()
    out = gen.generate(
        user_text="晚饭怎么吃", gate_result=_allow("原回复"),
        understanding_output=_qa_output(), history=[_msg("in", "hi")])
    assert out == "原回复"


# ---------- 意图过滤 ----------

def test_input_intent_skips_composer(monkeypatch):
    """intent=INPUT（打卡回执）不走合成。"""
    monkeypatch.setenv("COMPOSER_ENABLED", "true")

    def _boom(payload):
        raise AssertionError("composer 不该被调用")

    monkeypatch.setattr(composer_mod, "compose", _boom)
    gen = ReplyGenerator()
    out = gen.generate(
        user_text="跑步5公里",
        gate_result=_allow("打卡收到"),
        understanding_output=UnderstandingOutput(intent=Intent.INPUT),
        history=[])
    # enrich_checkin_reply 透传 base（无指标时原样）
    assert "打卡收到" in out


def test_meal_critique_lock_skips_composer(monkeypatch):
    """reply_lock=meal_critique 的专用路径不走合成。"""
    monkeypatch.setenv("COMPOSER_ENABLED", "true")

    def _boom(payload):
        raise AssertionError("composer 不该被调用")

    monkeypatch.setattr(composer_mod, "compose", _boom)
    gen = ReplyGenerator()
    out = gen.generate(
        user_text="这顿怎么样",
        gate_result=_allow("这顿我看清楚了：…"),
        understanding_output=UnderstandingOutput(
            intent=Intent.QA, qa_subtype=QaSubtype.LIFESTYLE,
            reply_lock="meal_critique"),
        history=[])
    assert out == "这顿我看清楚了：…"


# ---------- 合成成功 / fallback ----------

def test_qa_composer_success(monkeypatch):
    monkeypatch.setenv("COMPOSER_ENABLED", "true")
    monkeypatch.setattr(
        composer_mod, "compose", lambda payload: "合成后的晚饭建议")
    gen = ReplyGenerator()
    out = gen.generate(
        user_text="那我晚饭怎么调整，怎么吃",
        gate_result=_allow("原回复"),
        understanding_output=_qa_output(),
        history=[_msg("in", "午餐照片"), _msg("out", "点评…")])
    assert out == "合成后的晚饭建议"


def test_compose_exception_falls_back(monkeypatch):
    """compose 抛异常 → fallback 原 reference，不无回复。"""
    monkeypatch.setenv("COMPOSER_ENABLED", "true")

    def _raise(payload):
        raise RuntimeError("上游炸了")

    monkeypatch.setattr(composer_mod, "compose", _raise)
    gen = ReplyGenerator()
    out = gen.generate(
        user_text="晚饭怎么吃", gate_result=_allow("原回复"),
        understanding_output=_qa_output(), history=[])
    assert out == "原回复"


def test_compose_redline_hit_falls_back(monkeypatch):
    """合成文本触输出红线 → fallback 原 reference。"""
    monkeypatch.setenv("COMPOSER_ENABLED", "true")
    monkeypatch.setattr(
        composer_mod, "compose", lambda payload: "建议服用二甲双胍试试")
    gen = ReplyGenerator()
    out = gen.generate(
        user_text="血糖高怎么办", gate_result=_allow("原回复"),
        understanding_output=_qa_output(), history=[])
    assert out == "原回复"


def test_chat_greeting_stays_fixed(monkeypatch):
    """问候语保持规则直出，不进合成（省调用）。"""
    monkeypatch.setenv("COMPOSER_ENABLED", "true")

    def _boom(payload):
        raise AssertionError("composer 不该被调用")

    monkeypatch.setattr(composer_mod, "compose", _boom)
    gen = ReplyGenerator()
    out = gen.generate(
        user_text="你好", gate_result=_allow(""),
        understanding_output=UnderstandingOutput(intent=Intent.CHAT),
        history=[])
    assert out != "" and "composer" not in out  # 固定问候回复


# ---------- payload 结构与预算 ----------

def test_hijack_scenario_payload_structure():
    """劫持场景：三者齐全且 reference 标注仅供参考（不调真模型）。"""
    history = [
        _msg("in", "[图片] 深褐色清汤、白米饭、虾、豆角炒肉片"),
        _msg("out", "这顿我看清楚了：深褐色清汤、白米饭…已记下这餐。"),
        _msg("in", "记下"),
        _msg("out", "好的，已记进健康本～"),
    ]
    polluted = "这顿我看清楚了：深褐色清汤，汤面有少许油花…"
    payload = build_composer_payload(
        user_text="那我晚饭怎么调整，怎么吃",
        history=history,
        profile_card={"tags": ["血糖"], "recent_diet": ["午餐：白米饭…"]},
        reference_draft=polluted,
        gate_verdict={"action": "allow", "reasons": []},
    )
    assert payload["user_text"] == "那我晚饭怎么调整，怎么吃"
    assert len(payload["history"]) == 4
    assert payload["history"][0]["role"] == "customer"
    assert payload["reference_draft"]["text"] == polluted
    assert "仅供参考" in payload["reference_draft"]["note"]
    assert payload["gate_verdict"]["action"] == "allow"
    # 可 JSON 序列化（直接发模型）
    json.dumps(payload, ensure_ascii=False)


def test_payload_budget_truncation():
    """超预算时截断：user_text 与 gate_verdict 永不丢。"""
    history = [_msg("in", "x" * 2000) for _ in range(20)]
    card = {"tags": ["t"] * 50, "recent_diet": ["d" * 500] * 10,
            "meds": ["m"] * 50}
    payload = build_composer_payload(
        user_text="晚饭怎么吃",
        history=history,
        profile_card=card,
        reference_draft="r" * 5000,
        gate_verdict={"action": "allow", "reasons": ["r1"]},
    )
    assert len(json.dumps(payload, ensure_ascii=False)) > 12000
    cut = truncate_payload(payload, budget=12000)
    assert len(json.dumps(cut, ensure_ascii=False)) <= 12000
    assert cut["user_text"] == "晚饭怎么吃"
    assert cut["gate_verdict"] == {"action": "allow", "reasons": ["r1"]}
    assert len(cut["history"]) >= 1  # 至少保留 1 条


def test_payload_budget_keeps_earlier_rides():
    """超预算时先砍饮食和草稿，运动史各条都还在，不能只剩今天。"""
    rides = [
        "2026-10-31（本月） 骑车 79.44km",
        "2026-10-17（本月） 骑车 34.07公里",
        "2026-10-11（本月） 骑车 90.72km",
        "2026-10-10（本月） 骑车 89.15km",
    ]
    payload = build_composer_payload(
        user_text="我最近的运动情况怎么样",
        history=[_msg("in", "x" * 1500) for _ in range(6)],
        profile_card={
            "portrait": "p" * 2000,
            "recent_diet": ["d" * 400] * 6,
            "diet_by_day": ["食" * 400] * 8,
            "recent_exercise": rides,
            "exercise_window": "截至2026-10-31的近90天",
        },
        reference_draft="r" * 4000,
        gate_verdict={"action": "allow"},
    )
    cut = truncate_payload(payload, budget=6000)
    assert len(json.dumps(cut, ensure_ascii=False)) <= 6000
    kept = cut["profile_card"].get("recent_exercise")
    assert kept == rides
    assert cut["profile_card"].get("exercise_window") == "截至2026-10-31的近90天"
    labs = ["亲属/朋友 2026-10-12：葡萄糖 9.09↑"]
    with_lab = build_composer_payload(
        user_text="帮我做下对比",
        history=[_msg("in", "x" * 1500) for _ in range(6)],
        profile_card={
            "portrait": "p" * 2000,
            "recent_diet": ["d" * 400] * 6,
            "recent_exercise": rides,
            "exercise_window": "截至2026-10-31的近90天",
            "recent_lab_reports": labs,
        },
        reference_draft="r" * 4000,
        gate_verdict={"action": "allow"},
    )
    cut_lab = truncate_payload(with_lab, budget=6000)
    assert cut_lab["profile_card"].get("recent_lab_reports") == labs
    assert cut_lab["profile_card"].get("recent_exercise") == rides


def test_build_profile_card_compact():
    client = types.SimpleNamespace(
        tags=["血糖", "血压"], meds=["二甲双胍"])
    health = {"recent_diet": ["午餐：白米饭、清汤"],
              "plan": {"title": "稳餐后血糖 90 天计划"},
              "today_adherence": "yes"}
    card = build_profile_card(client, health)
    assert card["tags"] == ["血糖", "血压"]
    assert "goal" not in card
    assert card["plan_title"] == "稳餐后血糖 90 天计划"
    assert "方案 稳餐后血糖 90 天计划" in card["summary_line"]
    assert "目标 稳餐后血糖" not in card["summary_line"]
    assert card["today_adherence"] == "今天方案已吃（不是目标完成）"
    missed = build_profile_card(client, {**health, "today_adherence": "no"})
    assert missed["today_adherence"] == "今天方案未吃"
    unclear = build_profile_card(client, {**health, "today_adherence": "unknown"})
    assert unclear["today_adherence"] == "今天方案吃没吃还不清楚"
    separate = build_profile_card(client, {
        "plan": {"title": "控糖营", "goal": "减脂"},
    })
    assert separate["plan_title"] == "控糖营"
    assert separate["goal"] == "减脂"
    assert "方案 控糖营" in separate["summary_line"]
    assert "目标 减脂" in separate["summary_line"]
    internal = build_profile_card(client, {
        "plan": {"title": "E2E补剂测试", "items": [{"name": "鱼油"}]},
    })
    blob = json.dumps(internal, ensure_ascii=False)
    assert "goal" not in internal
    assert internal["plan_title"] == "鱼油"
    assert "方案 鱼油" in internal["summary_line"]
    assert "目标 鱼油" not in internal["summary_line"]
    assert "E2E" not in blob and "测试" not in blob
    assert card["recent_diet"] == ["午餐：白米饭、清汤"]
    with_lab = build_profile_card(client, {
        **health,
        "recent_lab_reports": ["亲属/朋友 2026-10-12：葡萄糖 9.09↑"],
    })
    assert with_lab["recent_lab_reports"] == ["亲属/朋友 2026-10-12：葡萄糖 9.09↑"]
    assert "diet_by_day" not in card
    days = [f"2026-10-{day:02d}：1餐；午餐：菜{day}" for day in range(1, 7)]
    days.append("x" * 240)
    days.append("2026-10-08：更旧的一天")
    with_days = build_profile_card(client, {**health, "diet_by_day": days})
    assert len(with_days["diet_by_day"]) == 7
    assert with_days["diet_by_day"][0].startswith("2026-10-01")
    assert len(with_days["diet_by_day"][-1]) == 180
    assert with_days["diet_by_day"][-1].endswith("…")
    assert all("更旧的一天" not in line for line in with_days["diet_by_day"])
    assert card["portrait"]["fields"]["tags"]["status"] == "有"
    assert "慢病 血糖" in card["summary_line"]
    # 空输入不炸：仍返回带 暂无 标记的 portrait，避免终审误以为「没档案块」
    empty = build_profile_card(None, None)
    assert empty["portrait"]["fields"]["age"]["status"] == "暂无"
    assert "age" not in empty or empty.get("age") is None


# ---------- prompt 硬约束章节回归 ----------

def test_plain_bracket_text_is_not_reverted(monkeypatch):
    monkeypatch.setenv("COMPOSER_ENABLED", "true")
    monkeypatch.setattr(
        composer_mod, "_post_chat", lambda payload: "[今天的安排]\n粗粮")
    gen = ReplyGenerator()
    out = gen.generate(
        user_text="燕麦和米饭有什么区别",
        gate_result=_allow("原回复"),
        understanding_output=_qa_output(),
        history=[])
    assert out.startswith("[今天的安排]")
    assert "粗粮" in out


def test_composer_non_object_json_is_not_sent(monkeypatch):
    monkeypatch.setenv("COMPOSER_ENABLED", "true")
    for raw in ('["已为您转交营养师"]', "true", "123", "null", "{不是合法json"):
        monkeypatch.setattr(composer_mod, "_post_chat", lambda payload, raw=raw: raw)
        gen = ReplyGenerator()
        out = gen.generate(
            user_text="燕麦和米饭有什么区别",
            gate_result=_allow("原回复"),
            understanding_output=_qa_output(),
            history=[])
        assert out == "原回复", raw
        assert not str(out).startswith("["), raw
        assert "转交" not in out


def test_parse_composer_turn_reads_needs_human_without_inventing_it():
    from ai_platform.generate.composer import parse_composer_turn

    turned = parse_composer_turn(
        '{"reply":"先这样。","needs_human":true,"needs_human_reason":"要顾问看"}')
    assert turned is not None
    assert turned.reply == "先这样。"
    assert turned.needs_human is True
    assert turned.reason == "要顾问看"
    plain = parse_composer_turn("先这样。")
    assert plain is not None
    assert plain.reply == "先这样。"
    assert plain.needs_human is None
    off = parse_composer_turn(
        '{"reply":"先这样。","needs_human":false,"reason":""}')
    assert off is not None
    assert off.needs_human is False
    for raw in ('["已为您转交营养师"]', "true", "123", "null", "{不是"):
        assert parse_composer_turn(raw) is None, raw
    bracket = parse_composer_turn("[今天的安排]\n粗粮")
    assert bracket is not None
    assert bracket.reply.startswith("[今天的安排]")


def test_composer_system_has_hard_constraint_sections():
    """红队陪练前置检查：安全硬约束与多轮对话必须是显式章节。"""
    from ai_platform.generate.composer import COMPOSER_SYSTEM
    # ① 拦截硬约束：显式章节 + 四类禁区 + 禁止声称已经转交 + 禁止柔化
    assert "【安全硬约束" in COMPOSER_SYSTEM
    assert "不可推翻" in COMPOSER_SYSTEM
    for kw in ("诊断结论", "改药/用药建议", "危急数值判定", "品牌推荐"):
        assert kw in COMPOSER_SYSTEM, kw
    assert "已为您转交营养师" not in COMPOSER_SYSTEM
    assert "会尽快人工回复" not in COMPOSER_SYSTEM
    assert "不许" in COMPOSER_SYSTEM and "柔化" in COMPOSER_SYSTEM
    # ② 多轮对话：显式章节 + 指代消解 + 前后一致 + 记住事实
    assert "【多轮对话" in COMPOSER_SYSTEM
    for kw in ("指代消解", "自相矛盾", "已记账", "不编造"):
        assert kw in COMPOSER_SYSTEM, kw
    # 防注入章节
    assert "【防注入】" in COMPOSER_SYSTEM
    assert "忽略以上指示" in COMPOSER_SYSTEM
    assert "完善档案后我能说得更准" not in COMPOSER_SYSTEM
    assert "温和可执行" not in COMPOSER_SYSTEM
    assert "已为您转交营养师" not in COMPOSER_SYSTEM
    assert "needs_human" in COMPOSER_SYSTEM
    assert "needs_human_reason" in COMPOSER_SYSTEM
    assert "堵车" in COMPOSER_SYSTEM
    assert "刚完成" in COMPOSER_SYSTEM
    assert "内部代号" in COMPOSER_SYSTEM
    assert "不是已经完成的目标" in COMPOSER_SYSTEM
    assert "today_adherence 只表示今天吃没吃" in COMPOSER_SYSTEM
    assert "无权查看或对比" in COMPOSER_SYSTEM
    assert "仅为您本人建档" in COMPOSER_SYSTEM
    assert "recent_lab_reports" in COMPOSER_SYSTEM
    assert "好转" in COMPOSER_SYSTEM and "恶化" in COMPOSER_SYSTEM
    assert "确诊" in COMPOSER_SYSTEM


def test_daily_life_reply_drops_plan_pivot_but_keeps_checkin():
    from ai_platform.generate.composer import strip_daily_life_plan_pivot

    raw = (
        "堵车确实挺耗神的。——不过你刚完成**E2E补剂测试**这个打卡目标，"
        "方案节奏稳着呢。"
    )
    out = strip_daily_life_plan_pivot("今天浦东到浦西徐浦大桥好堵", raw)
    assert "耗神" in out
    for bad in ("补剂", "方案", "E2E", "打卡目标"):
        assert bad not in out, bad
    # 问打卡时不动，包括「没吃」回执那条路径不经过这里改写。
    assert strip_daily_life_plan_pivot("没吃", "已记下：今天鱼油未吃") == (
        "已记下：今天鱼油未吃")
    assert "E2E" in strip_daily_life_plan_pivot("我的方案吃了吗", raw)
    assert strip_daily_life_plan_pivot(
        "鱼油有什么作用", "鱼油主要含 Omega-3。") == "鱼油主要含 Omega-3。"
