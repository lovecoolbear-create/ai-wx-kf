"""生活闲聊不要用「刚完成…目标」收尾。

2026-10-22：客户说徐浦大桥堵，回复先接住堵车，再硬接方案进度。
方案标题不是已完成的目标。客户没问方案时，这句钩子拿掉。
"""
import json
from pathlib import Path

from ai_platform.generate.composer import COMPOSER_SYSTEM, build_profile_card
from ai_platform.generate.generator import ReplyGenerator
from ai_platform.safety_gate.gate import GateAction, GateResult
from shared.schemas.understanding import Intent, QaSubtype, UnderstandingOutput
from shared.utils.advice_evidence import ADVICE_EVIDENCE_RULE
from shared.utils.plan_progress_hook import strip_unrelated_plan_progress
from shared.utils.portrait import build_portrait_facts


TRAFFIC = "今天浦东到浦西徐浦大桥好堵"
TRAFFIC_REPLY = (
    "堵车确实挺耗神的，尤其在徐浦大桥这种关键节点。"
    "要是赶时间，可以试试错峰或查下实时路况——"
    "不过你刚完成 E2E 补剂测试目标，节奏稳着呢，路上慢点也别太急。"
)
OVERTIME = "加班到一点，脑子转不动"
OVERTIME_REPLY = (
    "加班到这么晚，人容易耗神，注意力也不集中。"
    "不过你刚完成鱼油方案目标，节奏稳着呢。"
)


def test_traffic_hook_drops_plan_progress_and_keeps_the_situation():
    out = strip_unrelated_plan_progress(
        TRAFFIC_REPLY, TRAFFIC, plan_title="E2E补剂测试")
    assert "刚完成" not in out
    assert "E2E" not in out
    assert "节奏稳" not in out
    assert "堵车确实挺耗神" in out
    assert "徐浦大桥" in out
    assert "错峰" in out
    assert "路上慢点也别太急" in out
    assert "——" not in out


def test_other_life_talk_also_drops_the_goal_hook():
    out = strip_unrelated_plan_progress(OVERTIME_REPLY, OVERTIME)
    assert "刚完成" not in out
    assert "鱼油" not in out
    assert "节奏稳" not in out
    assert "耗神" in out
    assert "注意力" in out


def test_plan_question_keeps_completion_sentence():
    reply = "你刚完成 E2E 补剂测试目标，今天这顿算吃过了。"
    asked = strip_unrelated_plan_progress(
        reply, "今天补剂目标完成了吗", plan_title="E2E补剂测试")
    assert asked == reply
    named = strip_unrelated_plan_progress(
        reply, "E2E补剂测试今天吃了没", plan_title="E2E 补剂测试")
    assert named == reply


def test_health_reply_without_hook_stays():
    reply = "堵车容易让人耗神，注意力也容易散。到了先歇一下再开工。"
    assert strip_unrelated_plan_progress(reply, TRAFFIC) == reply


def test_exercise_completion_is_not_a_plan_hook():
    reply = "你刚完成骑车四十公里，肩颈可以放松一下。"
    assert strip_unrelated_plan_progress(reply, "今天骑车四十公里") == reply


def test_title_without_the_word_goal_still_drops_on_chitchat():
    reply = "堵车是挺耗神的。不过你刚完成E2E补剂测试，节奏稳着呢。"
    out = strip_unrelated_plan_progress(
        reply, TRAFFIC, plan_title="E2E补剂测试")
    assert "E2E" not in out
    assert "刚完成" not in out
    assert "耗神" in out


def test_line_breaks_stay_when_there_is_no_hook():
    reply = "已记下这餐，有炒花菜。\n约400–600千卡。\n蛋白和蔬菜都有。"
    assert strip_unrelated_plan_progress(reply, "我今天的午饭") == reply


def test_only_the_hook_is_kept_so_the_reply_is_not_empty():
    reply = "不过你刚完成 E2E 补剂测试目标，节奏稳着呢。"
    assert strip_unrelated_plan_progress(reply, TRAFFIC) == reply


def test_plan_title_is_not_labeled_as_a_finished_goal():
    health = {
        "plan": {"title": "E2E补剂测试", "items": [{"name": "鱼油"}]},
        "today_adherence": "yes",
    }
    portrait = build_portrait_facts(None, health)
    assert portrait["plan_title"] == "E2E补剂测试"
    assert portrait["goal"] is None
    assert "目标 E2E" not in portrait["summary_line"]
    assert "方案 E2E补剂测试" in portrait["summary_line"]
    assert "不是已经完成的目标" in portrait["note"]
    card = build_profile_card(None, health)
    assert card["plan_title"] == "E2E补剂测试"
    assert "goal" not in card
    assert "不是目标完成" in card["today_adherence"]
    separate = build_portrait_facts(
        None, {"plan": {"title": "鱼油方案", "goal": "控糖"}})
    assert separate["plan_title"] == "鱼油方案"
    assert separate["goal"] == "控糖"


def test_prompts_do_not_ask_for_a_plan_progress_closer():
    prompt = Path("ai_platform/understand/prompt_v1.1.md").read_text(encoding="utf-8")
    assert "v1.1.19" in prompt.splitlines()[0]
    assert ADVICE_EVIDENCE_RULE in prompt
    assert ADVICE_EVIDENCE_RULE in COMPOSER_SYSTEM
    assert "不是每轮都要提" in ADVICE_EVIDENCE_RULE
    assert "短挡拉回健康话题" not in prompt
    assert "刚完成…目标" in prompt
    assert "刚完成…目标" in COMPOSER_SYSTEM
    assert "不是已经完成的目标" in COMPOSER_SYSTEM
    assert "会影响到身体状态" in prompt
    assert "会影响到身体状态" in COMPOSER_SYSTEM


def _allow(reply: str) -> GateResult:
    return GateResult(action=GateAction.ALLOW, reply=reply)


def test_composer_traffic_reply_loses_the_hook(monkeypatch):
    monkeypatch.setenv("COMPOSER_ENABLED", "true")
    from ai_platform.generate import composer as composer_mod
    monkeypatch.setattr(
        composer_mod, "_post_chat", lambda payload: TRAFFIC_REPLY)
    out = ReplyGenerator().generate(
        user_text=TRAFFIC,
        gate_result=_allow("堵车挺耗神的。"),
        understanding_output=UnderstandingOutput(
            intent=Intent.CHAT, draft_reply="堵车挺耗神的。"),
        health={"plan": {"title": "E2E补剂测试", "items": [{"name": "鱼油"}]}},
    )
    assert "刚完成" not in out
    assert "E2E" not in out
    assert "堵车" in out


def test_qa_draft_loses_the_hook_without_composer(monkeypatch):
    monkeypatch.delenv("COMPOSER_ENABLED", raising=False)
    out = ReplyGenerator().generate(
        user_text=OVERTIME,
        gate_result=_allow(OVERTIME_REPLY),
        understanding_output=UnderstandingOutput(
            intent=Intent.QA, qa_subtype=QaSubtype.LIFESTYLE,
            draft_reply=OVERTIME_REPLY),
        health={"plan": {"title": "鱼油方案"}},
    )
    assert "刚完成" not in out
    assert "鱼油" not in out
    assert "耗神" in out
    json.dumps({"reply": out}, ensure_ascii=False)
