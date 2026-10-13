"""画像事实注入与「有却说没有」兜底"""
from __future__ import annotations

from types import SimpleNamespace

from shared.utils.portrait import (
    asks_profile_fact,
    build_portrait_facts,
    guard_portrait_reply,
    render_portrait_answer,
    reply_denies_known_portrait,
)
from ai_platform.generate.composer import build_profile_card


def _client(**kw):
    base = dict(age=45, gender="男", tags=[], meds=[],
                profile_completeness=1.0, service_mode="self",
                consented_at="2026-09-30")
    base.update(kw)
    return SimpleNamespace(**base)


def test_portrait_marks_filled_and_empty():
    p = build_portrait_facts(
        _client(), {"recent_diet": ["白米饭"], "metrics": {}},
        service_mode="self", consented=True)
    assert p["age"] == 45
    assert p["fields"]["age"]["status"] == "有"
    assert p["fields"]["tags"]["status"] == "暂无"
    assert p["fields"]["meds"]["status"] == "暂无"
    assert "年龄 45" in p["summary_line"]
    assert p["recent_records"]["diet"] == "有"
    assert p["recent_records"]["metrics"] == "暂无"


def test_composer_card_includes_age():
    card = build_profile_card(
        _client(), {"recent_diet": ["清汤"]},
        service_mode="self", consented=True)
    assert card.get("age") == 45
    assert card["portrait"]["fields"]["age"]["status"] == "有"
    assert "年龄 45" in card["summary_line"]
    assert card["recent_diet"]


def test_empty_age_says_absent():
    p = build_portrait_facts(_client(age=None, gender=None, profile_completeness=0.0))
    assert p["fields"]["age"]["status"] == "暂无"
    ans = render_portrait_answer("你知道我的年龄吗", p)
    assert "暂无" in ans
    assert "年龄是" not in ans  # 不得编造具体年龄


def test_guard_rewrites_false_missing_age():
    p = build_portrait_facts(_client())
    bad = "我目前没有看到您的年龄信息。如果您愿意分享（比如“45岁”），我可以帮您匹配建议。"
    assert asks_profile_fact("你知道我的年龄吗")
    assert reply_denies_known_portrait(bad, p)
    out = guard_portrait_reply("你知道我的年龄吗", bad, p)
    assert "45" in out
    assert "没有" not in out or "没有看到" not in out
    assert "年龄是 45" in out


def test_guard_rewrites_false_no_profile():
    p = build_portrait_facts(_client(), {"recent_diet": ["清汤", "牛奶"]})
    bad = ("目前系统里只保留了您近期几餐的饮食描述，"
           "但像年龄、目标、慢病史、用药等关键信息，还没有录入进来。")
    out = guard_portrait_reply("你没有我的档案吗？我和你聊天第一天就填写了", bad, p)
    assert "有的" in out
    assert "45" in out
    assert "还没有录入" not in out


def test_guard_keeps_honest_empty():
    p = build_portrait_facts(_client(age=None, gender=None, profile_completeness=0.0))
    ok = "档案里年龄这一项暂无。您可以直接告诉我。"
    assert guard_portrait_reply("你知道我的年龄吗", ok, p) == ok


def test_howami_style_not_forced_when_no_denial():
    """「我最近怎么样」若未否认画像，不强制改写（留给 health 摘要）。"""
    p = build_portrait_facts(_client(), {
        "recent_diet": ["白米饭"],
        "metrics": {"weight": {"latest": 70, "count": 1}},
    })
    reply = "近两周有饮食打卡，体重最近一次 70kg。慢病和用药档案里暂无记录。"
    # 问法不算画像事实题，或问了但不否认 → 原样
    assert guard_portrait_reply("我最近怎么样", reply, p) == reply


def test_guard_rewrites_duoda_age_ask():
    """「你知道我多大吗」「多大」与「几岁/年龄」同路径改口。"""
    p = build_portrait_facts(_client())
    bad = "我目前没有看到您的年龄信息。如果您愿意分享，我可以帮您匹配建议。"
    for ask in ("你知道我多大吗", "多大", "我多大了", "知道我多大吗"):
        assert asks_profile_fact(ask), ask
        out = guard_portrait_reply(ask, bad, p)
        assert "45" in out, ask
        assert "没有看到" not in out, ask
        assert "年龄是 45" in out, ask


def test_duoda_empty_age_honest():
    p = build_portrait_facts(_client(age=None, gender=None, profile_completeness=0.0))
    ans = render_portrait_answer("你知道我多大吗", p)
    assert "暂无" in ans
    assert "45" not in ans
