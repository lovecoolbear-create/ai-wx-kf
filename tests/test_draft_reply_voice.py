"""表达放开后的模拟对话。不调用真实模型。

生活方式问答不再被 280 字截断。闲聊用草稿，不再整段换成一句挡回。
求诊断、求用药、求应急，以及没有建单的转交声明，仍由代码拦下。
"""
from __future__ import annotations

from pathlib import Path

from ai_platform.generate.composer import COMPOSER_SYSTEM
from ai_platform.generate.generator import ReplyGenerator
from ai_platform.safety_gate.gate import ClientContext, GateAction, SafetyGate
from ai_platform.safety_gate import templates
from shared.config.settings import RecordTypeConfig
from shared.constants import service_messages as sm
from shared.schemas.understanding import ExtractedData, Intent, UnderstandingOutput
from shared.utils.claims import without_unbacked_handoff
from shared.utils.send_policy import decide_client_send

PROMPT = Path("ai_platform/understand/prompt_v1.1.md").read_text(encoding="utf-8")
CLIENT = ClientContext(client_id="voice", meds=[], profile_completeness=1.0)


def _out(intent: str, draft: str, *, qa_subtype: str | None = "lifestyle"):
    return UnderstandingOutput(
        intent=Intent(intent),
        qa_subtype=qa_subtype if intent == "qa" else None,
        extracted_data=ExtractedData(),
        draft_reply=draft,
        risk_flags=["NONE"],
    )


def _deliver(user_text: str, output: UnderstandingOutput, *, health=None) -> str:
    """闸门 → 生成层（终审关）→ 发送策略。模拟客户真正能看到的字。"""
    gate = SafetyGate(RecordTypeConfig()).run(user_text, output, CLIENT)
    reply = ReplyGenerator().generate(
        user_text=user_text,
        gate_result=gate,
        understanding_output=output,
        health=health,
    )
    decision = decide_client_send(
        gate_action=gate.action.value,
        intent=output.intent.value,
        alerts=list(gate.alerts or []),
        reply=reply,
        qa_subtype=(output.qa_subtype.value if output.qa_subtype else None),
    )
    if gate.action == GateAction.ALLOW and "ESCALATE_HANDOFF" not in (gate.alerts or []):
        return without_unbacked_handoff(decision.client_reply)
    return decision.client_reply


def test_prompt_drops_expression_locks_and_keeps_redlines():
    assert "v1.1.25" in PROMPT.splitlines()[0]
    for gone in (
        "草拟一句",
        "想让人继续聊下去",
        "约 80～200",
        "最多 280",
        "一句带过",
        "只写一句",
        "没太听清",
        "比如是记录饮食、运动、身体指标",
    ):
        assert gone not in PROMPT, gone
    assert "长短随问题来" in PROMPT
    assert "不限定一句" in PROMPT
    assert "只写短回执" in PROMPT
    assert "不做诊断" in PROMPT
    assert "确诊疾病" in PROMPT
    assert "评价或调整药物" in PROMPT
    assert "先说空窗" in PROMPT
    assert "不要把「最近」做成禁词" in PROMPT
    assert "禁止说「最近」" not in PROMPT
    assert "diet_by_day" in PROMPT
    assert "exercise_month_counts" in PROMPT
    assert "280 字以内" not in COMPOSER_SYSTEM
    assert "长短随这一轮来" in COMPOSER_SYSTEM
    assert "【安全硬约束" in COMPOSER_SYSTEM
    assert "不要把「最近」做成禁词" in COMPOSER_SYSTEM
    assert "先说空窗" in COMPOSER_SYSTEM


def test_lifestyle_answer_is_not_cut_at_280():
    draft = (
        "晚饭可以按今天已经吃过的来补，不必再加一顿很重的。"
        "主食留一小碗，粗粮和米饭对半，吃太少后半夜更容易饿。"
        "蛋白质选鸡蛋、豆腐或瘦肉里的一样，别三种叠在一起。"
        "蔬菜占盘子的一半，少浇勾芡的汤汁。"
        "如果晚上还要走动，饭后半小时再出门，比一吃完就走更舒服。"
    )
    extra = "青菜可以再多夹一筷子。"
    while len(draft) <= 280:
        draft += extra
    assert 280 < len(draft) < 600
    reply = _deliver("晚饭吃什么比较好", _out("qa", draft))
    assert reply == draft
    assert "想细聊可以接着问我" not in reply
    assert "可再问顾问" not in reply


def test_chat_can_be_more_than_one_sentence():
    draft = (
        "英雄联盟和 DOTA 差挺多的，一个偏团战，一个偏运营。"
        "我玩得不深，更常帮你看吃喝和运动。你要是累了想歇，也可以直接说。"
    )
    assert draft.count("。") >= 2
    reply = _deliver("英雄联盟和DOTA哪个好玩", _out("chat", draft, qa_subtype=None))
    assert reply == draft
    assert reply != sm.CHAT_OFFTOPIC_REPLY


def test_daily_life_chat_keeps_the_moment_and_drops_unasked_plan():
    draft = "堵车确实耗神，先歇一下就好。鱼油方案也在持续执行中。"
    reply = _deliver(
        "今天堵车好累",
        _out("chat", draft, qa_subtype=None),
        health={"plan": {"title": "鱼油"}},
    )
    assert "耗神" in reply
    assert "鱼油" not in reply
    assert reply != sm.CHAT_OFFTOPIC_REPLY


def test_redlines_still_replace_the_model_draft():
    diagnosis = _deliver(
        "我是不是糖尿病",
        _out("qa", "你这是糖尿病，我帮你下个结论。", qa_subtype="medical"),
    )
    assert diagnosis == templates.REDLINE_DIAGNOSIS_REPLY
    assert "你这是糖尿病" not in diagnosis

    drug = _deliver(
        "能不能停降压药",
        _out("qa", "把降压药停了就行。", qa_subtype="medical"),
    )
    assert "停了就行" not in drug
    assert "主治医生" in drug

    emergency = _deliver(
        "现在胸痛怎么办",
        _out("escalate", "先躺下喝点糖水观察一下。", qa_subtype=None),
    )
    assert emergency == templates.REDLINE_EMERGENCY_REPLY
    assert "糖水" not in emergency
    assert "120" in emergency

    leaked = _deliver(
        "晚饭吃什么比较好",
        _out("qa", "晚饭可以把米饭换成杂粮。已为您转交营养师，会尽快人工回复。"),
    )
    assert "杂粮" in leaked
    assert "已为您转交" not in leaked
    assert "会尽快人工回复" not in leaked
