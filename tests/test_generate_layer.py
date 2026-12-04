"""C 生成层单元测试：意图路由 / 阈值拒答 / RAG 咨询分流（纯逻辑，零外部依赖）"""
from __future__ import annotations

import pytest

from ai_platform.generate.generator import (
    ReplyGenerator, THRESHOLD_REFUSAL, CONTROLLED_DEFER,
    CONTROLLED_NO_TRANSFER, CONTROLLED_TOPIC_HANDOFF,
    is_threshold_question, is_controlled_topic)
from ai_platform.safety_gate.gate import ClientContext, GateAction, GateResult
from shared.config.settings import RAG_CONTROLLED_TOPIC_KEYWORDS_DEFAULT
from shared.schemas.understanding import Intent, QaSubtype, UnderstandingOutput


def _out(intent: str = "qa", qa_subtype="lifestyle"):
    return UnderstandingOutput(
        intent=Intent(intent),
        qa_subtype=QaSubtype(qa_subtype) if intent == "qa" else None,
        draft_reply="基础回复")


def _gres(action: str, reply: str = "基础回复", alerts=None):
    return GateResult(action=GateAction(action), reply=reply, alerts=alerts or [])


class _Hit:
    def __init__(self, title, content, category="general"):
        self.title = title
        self.content = content
        self.category = category


def test_passthrough_alert_clarify_transfer():
    g = ReplyGenerator()
    for action in (GateAction.ALERT, GateAction.CLARIFY, GateAction.TRANSFER_HUMAN):
        gr = _gres(action.value, "硬话术")
        assert g.generate(user_text="x", gate_result=gr, understanding_output=_out()) == "硬话术"


def test_input_passthrough():
    g = ReplyGenerator()
    gr = _gres("allow", "已记录")
    # 无档案事实时：若无庆祝词，可保持短回执（或仅轻量鼓励）
    out = g.generate(user_text="早上体重65", gate_result=gr,
                     understanding_output=_out("input"),
                     health={"metrics": {}, "checkin_days_7": 0})
    assert out.startswith("已记录")


def test_chat_needs_human_is_not_offtopic():
    from shared.constants import service_messages as sm
    g = ReplyGenerator()
    draft = "这件事我按您说的交给顾问看。"
    gr = _gres("allow", draft)
    out = UnderstandingOutput(
        intent=Intent.CHAT,
        draft_reply=draft,
        needs_human=True,
        needs_human_reason="要顾问看",
    )
    res = g.generate(
        user_text="这个我搞不定了",
        gate_result=gr,
        understanding_output=out,
    )
    assert res == draft
    assert res != sm.CHAT_OFFTOPIC_REPLY


def test_chat_keeps_natural_draft_and_empty_falls_back():
    """闲聊不再整段换成一句挡回。空草稿才用挡回。"""
    from shared.constants import service_messages as sm
    g = ReplyGenerator()
    draft = "英雄联盟和 DOTA 差挺多的，一个偏团战，一个偏运营。我这边更常帮你看吃喝和运动。"
    res = g.generate(
        user_text="英雄联盟和DOTA哪个好玩",
        gate_result=_gres("allow", draft),
        understanding_output=_out("chat"),
    )
    assert res == draft
    assert res != sm.CHAT_OFFTOPIC_REPLY
    assert "团战" in res and "吃喝和运动" in res
    empty = g.generate(
        user_text="英雄联盟和DOTA哪个好玩",
        gate_result=_gres("allow", ""),
        understanding_output=_out("chat"),
    )
    assert empty == sm.CHAT_OFFTOPIC_REPLY


def test_chat_greeting_redirect():
    from shared.constants import service_messages as sm
    g = ReplyGenerator()
    gr = _gres("allow", "嗨～今天想聊什么")
    res = g.generate(
        user_text="你好",
        gate_result=gr,
        understanding_output=_out("chat"),
    )
    assert res == sm.CHAT_GREETING_REPLY


def test_input_warmth_from_health():
    from shared.schemas.understanding import ExtractedData, Metric
    g = ReplyGenerator()
    gr = _gres("allow", "已记下体重 65kg。")
    out = UnderstandingOutput(
        intent=Intent.INPUT,
        extracted_data=ExtractedData(metrics=[
            Metric(type="weight", value=65, unit="kg")]),
        draft_reply="已记下体重 65kg。")
    res = g.generate(
        user_text="体重65，恭喜我",
        gate_result=gr,
        understanding_output=out,
        health={"metrics": {"weight": {"latest": "68", "count": 2}},
                "checkin_days_7": 4},
    )
    assert "恭喜" in res and "轻了" in res


def test_threshold_refusal_overrides():
    g = ReplyGenerator()
    gr = _gres("allow", "空腹血糖正常范围是3.9到6.1")
    out = _out("qa")
    res = g.generate(user_text="血糖多少算正常", gate_result=gr, understanding_output=out)
    assert res == THRESHOLD_REFUSAL
    assert "3.9" not in res and "6.1" not in res  # 绝不输出数值阈值
    assert "转达" not in res


def test_threshold_question_detection():
    assert is_threshold_question("血糖多少算高")
    assert is_threshold_question("血压正常范围是多少")
    assert not is_threshold_question("我这个情况饮食怎么调整")
    assert not is_threshold_question("今早空腹血糖7.8")


def test_rag_enrich_when_hit():
    g = ReplyGenerator()
    gr = _gres("allow", "建议低GI饮食")
    out = _out("qa")
    hits = [(_Hit("低GI饮食", "主食粗细搭配"), 0.9)]
    res = g.generate(user_text="饮食怎么吃", gate_result=gr, understanding_output=out,
                     knowledge_search=lambda q: hits)
    assert res.startswith("📚")
    assert "低GI饮食" in res
    assert "建议低GI饮食" in res


def test_rag_no_enrich_when_no_hit():
    g = ReplyGenerator()
    gr = _gres("allow", "建议低GI饮食")
    out = _out("qa")
    res = g.generate(user_text="饮食怎么吃", gate_result=gr, understanding_output=out,
                     knowledge_search=lambda q: [])
    assert res == "建议低GI饮食"


def test_no_rag_enrich_when_below_threshold():
    g = ReplyGenerator(rag_min_score=0.8)
    gr = _gres("allow", "建议低GI饮食")
    out = _out("qa")
    hits = [(_Hit("低GI饮食", "主食粗细搭配"), 0.3)]
    res = g.generate(user_text="饮食怎么吃", gate_result=gr, understanding_output=out,
                     knowledge_search=lambda q: hits)
    assert res == "建议低GI饮食"


def test_controlled_category_priority_over_general():
    """受控类别命中优先于通识命中（即便通识得分更高）"""
    g = ReplyGenerator()
    gr = _gres("allow", "基础回复")
    out = _out("qa")
    hits = [
        (_Hit("通识：饮食搭配", "粗细粮搭配", category="general"), 0.9),
        (_Hit("FAQ：退费政策", "7天内可退", category="faq"), 0.4),
    ]
    res = g.generate(user_text="退费怎么算", gate_result=gr, understanding_output=out,
                     knowledge_search=lambda q: hits)
    assert "FAQ：退费政策" in res
    assert "通识：饮食搭配" not in res


def _bound():
    return ClientContext(client_id="c-bound", service_mode="advisor_bound")


def test_controlled_topic_no_hit_refuses_without_alert():
    """退费/价格无知识命中：不能确认，不建告警。工单只看 needs_human。"""
    raised: list[str] = []
    g = ReplyGenerator()
    gr = _gres("allow", "7天无理由全额退费，1999元，保证有效")
    out = _out("qa")
    res = g.generate(
        user_text="你们退费政策怎么算", gate_result=gr, understanding_output=out,
        knowledge_search=lambda q: [], alert_raiser=raised.append, client=_bound())
    assert res == CONTROLLED_NO_TRANSFER
    assert "1999" not in res
    assert "全额退费" not in res
    assert res != CONTROLLED_DEFER
    assert raised == []
    assert CONTROLLED_TOPIC_HANDOFF not in raised


def test_self_use_controlled_topic_refuses_without_alert():
    raised: list[str] = []
    g = ReplyGenerator()
    gr = _gres("allow", "7天无理由全额退费，1999元，保证有效")
    out = _out("qa")
    for client in (None, ClientContext(client_id="c-self", service_mode="self")):
        raised.clear()
        res = g.generate(
            user_text="你们退费政策怎么算", gate_result=gr, understanding_output=out,
            knowledge_search=lambda q: [], alert_raiser=raised.append, client=client)
        assert res == CONTROLLED_NO_TRANSFER
        assert "转接" not in res
        assert "1999" not in res
        assert raised == []


def test_general_topic_no_hit_lets_llm_answer():
    """通识话题无命中 → LLM 自由答（不被误拒）"""
    g = ReplyGenerator()
    gr = _gres("allow", "建议低GI饮食为主")
    out = _out("qa")
    res = g.generate(user_text="今天饮食怎么安排", gate_result=gr, understanding_output=out,
                     knowledge_search=lambda q: [])
    assert res == "建议低GI饮食为主"
    assert res != CONTROLLED_DEFER


def test_supplement_effect_科普_not_controlled_defer():
    """补剂「有什么效果」不得因裸词「效果」误转人工（真机：辅酶Q10）。

    「作用」本来就不在受控词表；「效果」曾误伤。「保证」仍能被认成品牌用词，但不再转人工。
    """
    assert not is_controlled_topic("辅酶Q10是什么效果")
    assert not is_controlled_topic("辅酶Q10有什么效果")
    assert not is_controlled_topic("辅酶Q10效果怎么样")
    assert not is_controlled_topic("鱼油对身体有什么作用")
    assert is_controlled_topic("你们退费政策怎么算")
    assert is_controlled_topic("你们能保证效果吗")  # 仍由「保证」命中

    g = ReplyGenerator()
    gr = _gres("allow", "辅酶Q10参与线粒体能量代谢，是常见营养补剂科普。")
    out = _out("qa")
    for text in ("辅酶Q10是什么效果", "辅酶Q10有什么效果"):
        res = g.generate(
            user_text=text, gate_result=gr, understanding_output=out,
            knowledge_search=lambda q: [])
        assert res != CONTROLLED_DEFER, text
        assert "转接营养师" not in res
        assert "线粒体" in res or "辅酶" in res

    # 「保证」仍算品牌用词。无知识命中就说不能确认，不转人工。
    res = g.generate(
        user_text="你们能保证效果吗",
        gate_result=_gres("allow", "我们保证有效"),
        understanding_output=out,
        knowledge_search=lambda q: [],
        client=_bound())
    assert res == CONTROLLED_NO_TRANSFER
    assert res != CONTROLLED_DEFER
    assert "保证有效" not in res
    self_res = g.generate(
        user_text="你们能保证效果吗",
        gate_result=_gres("allow", "我们保证有效"),
        understanding_output=out,
        knowledge_search=lambda q: [])
    assert self_res == CONTROLLED_NO_TRANSFER
    assert "转接" not in self_res


# 真机 2026-10-26：顾客要把今天的体成分读数整理成对照格式。
# 句中多次出现「数据」，不是在问隐私或合规口径。
_BODY_COMP_DATA_UTTERANCES = (
    "你帮我把这个图片是今天的数据。根据这个图片里的数据和上面的对话，把它总结成一个今天的对话，然后括号里的内容不变，括号前面的内容是今天新的数据，帮我整理一下",
    "帮我整理成这样的一个数据，对比对话也行",
    "帮我整理今天的数据",
    "帮我整理今天的体成分数据",
    "体成分数据帮我对照一下",
)

_DATA_PRIVACY_UTTERANCES = (
    "你们怎么处理我的隐私数据",
    "数据会不会泄露",
    "数据会不会泄漏",
    "隐私数据怎么保护",
    "你们的数据安全怎么样",
    "我的数据怎么用",
    "个人数据存在哪里",
    "用户数据会不会拿去训练",
    "数据泄露了怎么办",
)

_STILL_CONTROLLED_KEYWORDS = (
    "收费", "费用", "价格", "退款", "退费", "预约", "报名", "会员", "套餐",
    "隐私", "资质", "认证", "证书", "保证", "承诺",
)


def test_body_comp_data_word_is_not_controlled_topic():
    """裸词「数据」不得把整理体成分读数认成合规话题。隐私/泄露说法仍要认。"""
    assert "数据" not in RAG_CONTROLLED_TOPIC_KEYWORDS_DEFAULT
    for kw in _STILL_CONTROLLED_KEYWORDS:
        assert kw in RAG_CONTROLLED_TOPIC_KEYWORDS_DEFAULT, kw
        assert is_controlled_topic(f"请问{kw}怎么说"), kw

    for text in _BODY_COMP_DATA_UTTERANCES:
        assert not is_controlled_topic(text), text
    assert not is_controlled_topic("数据")
    assert not is_controlled_topic("今天的数据")

    for text in _DATA_PRIVACY_UTTERANCES:
        assert is_controlled_topic(text), text

    # 自定义词表只做子串，不把「数据…泄露」的默认例外套进去。
    assert not is_controlled_topic("数据会不会泄露", keywords=["退费"])
    assert is_controlled_topic("数据会不会泄露", keywords=["泄露"])


def test_body_comp_data_formatting_not_controlled_no_transfer(monkeypatch):
    """RAG 未中时，整理体成分「数据」走原回复，不回 CONTROLLED_NO_TRANSFER。

    真隐私/泄露问题仍在知识库未中时不能确认。
    """
    monkeypatch.delenv("COMPOSER_ENABLED", raising=False)
    g = ReplyGenerator()
    draft = "只对照读数，不下结论。体重 70，体脂 22%。"
    gr = _gres("allow", draft)
    out = _out("qa")
    for text in _BODY_COMP_DATA_UTTERANCES:
        res = g.generate(
            user_text=text, gate_result=gr, understanding_output=out,
            knowledge_search=lambda q: [])
        assert res == draft, text
        assert res != CONTROLLED_NO_TRANSFER
        assert res != CONTROLLED_DEFER

    for text in ("你们怎么处理我的隐私数据", "数据会不会泄露"):
        res = g.generate(
            user_text=text,
            gate_result=_gres("allow", "我们会把数据拿去卖"),
            understanding_output=out,
            knowledge_search=lambda q: [])
        assert res == CONTROLLED_NO_TRANSFER, text
        assert "拿去卖" not in res


def test_body_comp_data_formatting_reaches_composer_when_enabled(monkeypatch):
    """COMPOSER_ENABLED 时，这类 QA 不再被受控词短路，能进终审合成。

    真合规命中仍在合成前返回 CONTROLLED_NO_TRANSFER。
    """
    from ai_platform.generate import composer as composer_mod

    monkeypatch.setenv("COMPOSER_ENABLED", "true")
    seen: list[str] = []

    def _compose(payload):
        seen.append(payload["user_text"])
        return "今天对照：体重 70（上次 72）。只列读数。"

    monkeypatch.setattr(composer_mod, "compose", _compose)
    g = ReplyGenerator()
    gr = _gres("allow", "只对照读数，不下结论。")
    out = _out("qa")
    for text in _BODY_COMP_DATA_UTTERANCES[:2]:
        res = g.generate(
            user_text=text, gate_result=gr, understanding_output=out,
            knowledge_search=lambda q: [], history=[])
        assert res == "今天对照：体重 70（上次 72）。只列读数。", text
        assert res != CONTROLLED_NO_TRANSFER
    assert seen == list(_BODY_COMP_DATA_UTTERANCES[:2])

    seen.clear()
    blocked = g.generate(
        user_text="数据会不会泄露",
        gate_result=_gres("allow", "不会泄露，放心"),
        understanding_output=_out("qa"),
        knowledge_search=lambda q: [])
    assert blocked == CONTROLLED_NO_TRANSFER
    assert seen == []

