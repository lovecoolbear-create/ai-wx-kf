"""C · 生成层：意图路由 / 阈值拒答 / RAG 咨询分流

位置：安全闸门(gate) 之后、发送之前。纯逻辑、零 LLM 调用、零外部依赖。

- 意图路由：input→确认回执透传；qa→咨询类（走阈值拒答 / RAG 分流）；
  escalate/chat→透传（危急/澄清/转人工已由闸门定调，生成层不动）。
- 阈值拒答：识别「指标多少算异常/达标/正常」类问题，硬拒答并引导就医/营养师，
  绝不输出数值阈值（与 B 闸门的求诊断红线互补：闸门拦「我是不是得了X」，
  本层拦「X 多少算高」这类求数值阈值）。
- RAG 咨询分流：qa 类问题若知识库有相关条目（本地 embedding 余弦检索，
  复用 N6 的 KnowledgeRepository），则注入知识要点，丰富回复。

铁律：数值阈值判定 / 诊断结论 / 用药建议永不从此层产出。
"""
from __future__ import annotations

import logging
import os
import re

from ai_platform.safety_gate.gate import GateAction, SafetyGate
from shared.config.settings import (
    KB_CONTROLLED_CATEGORIES,
    RAG_CONTROLLED_TOPIC_KEYWORDS_DEFAULT,
)
from shared.constants import service_messages as sm
from shared.schemas.understanding import UnderstandingOutput
from shared.utils.checkin_warmth import diet_log_receipt_text, enrich_checkin_reply

logger = logging.getLogger(__name__)

# 简短寒暄（可回一句引导，不展开闲聊）
_GREETING_PATTERNS = [
    r"^\s*(你好|您好|嗨|hi|hello|在吗|在不在|早上好|晚上好|午安)[啊呀吗？?~～！!。.\s]*$",
]

# 鼓励句去重：模型会从 history 学上一轮的结尾（"继续保持"），每轮都来一句变复读机。
# 2026-10-11：上一轮已鼓励过 → 本轮删掉重复的鼓励句。
_ENCOURAGEMENT_RE = re.compile(r"(继续保持|坚持下去|为你(点赞|加油)|再接再厉)")


def _dedup_encouragement(reply: str, history) -> str:
    """去掉与上一轮重复的鼓励句。删完若为空则保留原文。"""
    if not reply or not history:
        return reply
    last_out = ""
    for m in reversed(history):
        d = getattr(m, "direction", None) or (m[0] if isinstance(m, tuple) else "")
        c = getattr(m, "content", None) or (m[1] if isinstance(m, tuple) else "")
        if d == "out" and (c or "").strip():
            last_out = c
            break
    if not last_out or not _ENCOURAGEMENT_RE.search(last_out):
        return reply
    parts = re.split(r"(?<=[。！？~～])", reply)
    kept = [p for p in parts if not _ENCOURAGEMENT_RE.search(p)]
    out = "".join(kept).strip()
    if out != reply.strip():
        logger.info("去重重复鼓励句")
    return out if out else reply

# 阈值拒答：识别「求数值阈值」类问题（不含「确诊/得了」等求诊断措辞，那由 B 闸门拦）
THRESHOLD_PATTERNS = [
    r"多少算(高|低|正常|达标|异常|不合格|危险)",
    r"(正常|达标|合格|安全|危险).*(范围|区间|值|标准|是多少|是多少钱|线)",
    r"(高于|低于|超过|小于|大于|≥|≤|以上|以下).*(算|是|算高|算低|正常)",
    r"(血糖|血压|尿酸|血脂|糖化|hba1c|体重|心率|体温).*(多少算|正常范围|标准值|达标线|临界)",
]

THRESHOLD_REFUSAL = (
    "关于具体指标的正常范围或诊断阈值，不同人群、不同检测方法的判断标准并不相同，"
    "为避免误导，这里不给出具体数值。建议您以医院检查和主治医生的判断为准；"
    "如果您愿意，我也可以帮您持续记录相关数据。"
)

# 受控话题、知识库没命中：只回不能确认，不建告警。
# CONTROLLED_DEFER / CONTROLLED_TOPIC_HANDOFF 是旧的关键词转人工，生成层不再发出。
# 要不要顾问只看 needs_human。alert_raiser 仍留给调用方，这里不再因词表调用。
CONTROLLED_TOPIC_HANDOFF = "CONTROLLED_TOPIC_HANDOFF"
CONTROLLED_DEFER = (
    "这个问题涉及我们的服务或合规具体口径，为避免信息不准确，"
    "我帮您转接营养师为您确认，请稍候～"
)
CONTROLLED_NO_TRANSFER = (
    "这个问题涉及我们的服务或合规具体口径，为避免信息不准确，"
    "我这边不能替您确认。建议您向购买渠道或客服核实。"
)


def _diet_log_receipt(output) -> bool:
    """纯饮食打卡回执。有指标或运动时留给原来的回执；餐评不在这里改。"""
    if output is None or getattr(output, "reply_lock", None) == "meal_critique":
        return False
    ex = getattr(output, "extracted_data", None)
    if ex is None or not ex.diet:
        return False
    if ex.metrics or ex.exercise:
        return False
    return True


def is_threshold_question(text: str) -> bool:
    return any(re.search(p, text, re.IGNORECASE) for p in THRESHOLD_PATTERNS)


def is_controlled_topic(text: str, keywords=None) -> bool:
    """品牌/合规词是否出现。没命中知识库时换成不能确认，不因此建告警。

    裸词「数据」不算：体成分、体检读数里的「今天的数据」是整理请求。
    「数据」和「泄露/泄漏」同时出现（如「数据会不会泄露」）仍算合规话题。
    传入自定义 keywords 时只做子串匹配，不再套这条默认例外。
    """
    blob = text or ""
    kws = keywords if keywords is not None else RAG_CONTROLLED_TOPIC_KEYWORDS_DEFAULT
    if any(kw in blob for kw in kws):
        return True
    if keywords is not None:
        return False
    return "数据" in blob and ("泄露" in blob or "泄漏" in blob)


def composer_enabled() -> bool:
    """终审合成灰度开关：唯一口径在 composer 模块，此处直接复用。"""
    from ai_platform.generate.composer import composer_enabled as _flag
    return _flag()


class ReplyGenerator:
    """生成层：把闸门结果 + 理解输出 + 知识检索整合成最终可发送文本。

    knowledge_search: 可选 callable(question: str) -> list[(KnowledgeItem, score)]，
    用于 RAG 咨询分流；不传则不启用检索（保持透传，零副作用）。
    rag_min_score: 相似度低于此值视为无近邻，不注入。
    """

    def __init__(self, knowledge_search=None, rag_min_score: float = 0.25):
        self.knowledge_search = knowledge_search
        self.rag_min_score = rag_min_score

    def generate(
        self,
        *,
        user_text: str,
        gate_result,
        understanding_output: UnderstandingOutput | None,
        client=None,
        knowledge_search=None,
        health: dict | None = None,
        history: list | None = None,
        alert_raiser=None,
    ) -> str:
        action = gate_result.action
        # 危急 / 澄清 / 转人工：已由闸门定调，生成层不改动
        if action in (GateAction.ALERT, GateAction.CLARIFY, GateAction.TRANSFER_HUMAN):
            return gate_result.reply

        intent = understanding_output.intent.value if understanding_output else None
        # 追问餐评是定稿：不注入 RAG，也不被受控话题话术整段换掉
        if (understanding_output is not None
                and getattr(understanding_output, "reply_lock", None) == "meal_critique"
                and action == GateAction.ALLOW):
            return gate_result.reply

        # 闲聊：问候仍用产品介绍。症状叙述保留模型原文。
        # 其他闲聊用闸门放行过的草稿，不再整段换成一句挡回。
        # 终审开着时仍可先合成。草稿空了，或只剩未问的方案名，才用挡回。
        if intent == "chat" and action == GateAction.ALLOW:
            if any(re.search(p, user_text or "", re.I) for p in _GREETING_PATTERNS):
                return sm.CHAT_GREETING_REPLY
            from shared.utils.utterance_safety import symptom_topic
            if symptom_topic(user_text or ""):
                return gate_result.reply or ""
            if composer_enabled():
                composed = self._try_compose(
                    user_text=user_text, history=history, client=client,
                    health=health, reference_draft=gate_result.reply or "",
                    gate_result=gate_result,
                    understanding_output=understanding_output)
                if composed:
                    return _dedup_encouragement(composed, history)
            # 模型或代码已经标了要顾问：不要再挡成跑题。转交句由管道核对。
            if (understanding_output is not None
                    and getattr(understanding_output, "needs_human", False)):
                return gate_result.reply or ""
            return _dedup_encouragement(
                self._chat_from_draft(user_text, gate_result.reply or "", health),
                history)

        # 打卡回执：基于档案事实补一句情绪价值（不另调 LLM）
        if intent == "input" and action == GateAction.ALLOW:
            ex = understanding_output.extracted_data if understanding_output else None
            base = gate_result.reply or ""
            # 纯饮食打卡：事实留下，模型自加的均衡/鼓励收尾拿掉。餐评锁在上面已返回。
            if _diet_log_receipt(understanding_output):
                base = diet_log_receipt_text(base, ex.diet if ex else [])
            return enrich_checkin_reply(
                base=base,
                user_text=user_text,
                metrics=list(ex.metrics) if ex else [],
                exercise=list(ex.exercise) if ex else [],
                health=health,
            )

        # 仅在「qa 且闸门放行(ALLOW)」时做咨询类增强，避免覆盖红线/告警话术
        if intent == "qa" and action == GateAction.ALLOW:
            # 1) 阈值拒答：求数值阈值 → 硬拒答（不输出数字）【确定性，不进合成】
            if is_threshold_question(user_text):
                return THRESHOLD_REFUSAL
            # 2) RAG 咨询分流（受控内容优先）：知识库命中 → 注入知识要点
            #    reference 即"规则按老逻辑会发出的文本"，合成成功则被终审措辞替代
            reference = gate_result.reply or ""
            search = knowledge_search or self.knowledge_search
            if search is not None:
                try:
                    hits = search(user_text) or []
                except Exception:
                    hits = []
                hits = [(it, s) for it, s in hits if s >= self.rag_min_score]
                if hits:
                    # 受控类别（品牌合规/FAQ/高风险立场）优先于通识命中
                    controlled = [h for h in hits
                                  if h[0].category in KB_CONTROLLED_CATEGORIES]
                    pick = (controlled or hits)[0]
                    enriched = self._rag_enrich([pick], gate_result.reply)
                    reference = self._rescan_rag_output(enriched, gate_result.reply)
                elif is_controlled_topic(user_text):
                    # 知识库没命中：不把模型编的退费、价格、保证发出去。
                    # 不调用 alert_raiser。工单只看 needs_human。
                    return CONTROLLED_NO_TRANSFER
            # 3) 终审合成（灰度）：无 reply_lock 的 QA 由模型做最终措辞；
            #    失败/命中红线 → fallback 上面算好的 reference
            if composer_enabled():
                composed = self._try_compose(
                    user_text=user_text, history=history, client=client,
                    health=health, reference_draft=reference,
                    gate_result=gate_result,
                    understanding_output=understanding_output)
                if composed:
                    return _dedup_encouragement(composed, history)
            from shared.constants import redlines as _rl
            reference = _rl.strip_unwarranted_supplement_disclaimer(
                reference, user_text)
            return _dedup_encouragement(reference, history)
        # 兜底：其他意图/裁决组合原样透传闸门回复（与重构前一致）
        return gate_result.reply

    @staticmethod
    def _chat_from_draft(user_text: str, draft: str, health) -> str:
        """闲聊用闸门放行过的草稿。

        未问的方案名、日常摩擦收尾到补剂，仍按已有规则剥掉。
        剥完没有正文，或草稿本来就是空的，才用固定挡回。
        """
        from ai_platform.generate import composer as composer_mod
        text = (draft or "").strip()
        if not text:
            return sm.CHAT_OFFTOPIC_REPLY
        text = composer_mod.strip_daily_life_plan_pivot(user_text, text)
        plan = (health or {}).get("plan") if isinstance(health, dict) else None
        plan_title = plan.get("title") if isinstance(plan, dict) else None
        text = composer_mod.strip_unasked_plan_name(user_text, text, plan_title)
        return (text or "").strip() or sm.CHAT_OFFTOPIC_REPLY

    def _try_compose(self, *, user_text: str, history, client,
                     health: dict | None, reference_draft: str,
                     gate_result, understanding_output=None) -> str | None:
        """终审合成：成功返回合成文本；失败/空/触输出红线 → None（调用方 fallback）。

        灰度期仅 QA/CHAT 且无 reply_lock 的调用方会走到这里；meal_critique
        等专用路径在 generate() 上游已直接返回，不经过本方法。
        合成结果里若带了 needs_human，写回理解输出，由发送前的代码决定是否落告警。
        """
        from ai_platform.generate import composer as composer_mod
        from shared.solar.facts import solar_facts_for_composer
        try:
            payload = composer_mod.build_composer_payload(
                user_text=user_text,
                history=history,
                profile_card=composer_mod.build_profile_card(
                    client, health,
                    service_mode=getattr(client, "service_mode", None),
                    consented=getattr(client, "consented", None),
                    user_text=user_text,
                ),
                reference_draft=reference_draft or "",
                gate_verdict={
                    "action": gate_result.action.value,
                    "reasons": list(getattr(gate_result, "reasons", None) or [])[:5],
                },
                solar_facts=solar_facts_for_composer(user_text),
            )
            result = composer_mod.compose(composer_mod.truncate_payload(payload))
        except Exception:
            logger.exception("终审合成异常，fallback 原路径")
            return None
        text = composer_mod.reply_text(result)
        if not text:
            return None
        # 合成文本是模型新文本：再过一遍输出红线，命中则 fallback（不整段 hold，
        # 原 reference 是闸门放行过的）。红线命中时也不采纳这次的转交判断。
        hit = SafetyGate._check_output_redlines(text)
        if hit is not None:
            kind, _tmpl = hit
            logger.warning("终审合成触输出红线 kind=%s，fallback 原路径", kind)
            return None
        decided = getattr(result, "needs_human", None)
        if understanding_output is not None and decided is not None:
            understanding_output.needs_human = bool(decided)
            understanding_output.needs_human_reason = (
                getattr(result, "reason", "") or "")
        from shared.constants import redlines as _rl
        text = _rl.strip_unwarranted_supplement_disclaimer(text, user_text)
        text = composer_mod.strip_daily_life_plan_pivot(user_text, text)
        plan = (health or {}).get("plan") if isinstance(health, dict) else None
        plan_title = plan.get("title") if isinstance(plan, dict) else None
        text = composer_mod.strip_unasked_plan_name(user_text, text, plan_title)
        from shared.solar.facts import guard_solar_term_reply
        text = guard_solar_term_reply(user_text, text or "")
        return text or None

    @staticmethod
    def _rag_enrich(hits: list, base_reply: str) -> str:
        top = hits[0][0]
        snippet = (top.content or "").strip().replace("\n", " ")
        if len(snippet) > 120:
            snippet = snippet[:120] + "…"
        head = f"📚 参考知识库《{top.title}》：{snippet}\n\n"
        return head + base_reply

    @staticmethod
    def _rescan_rag_output(enriched: str, base_reply: str) -> str:
        """RAG 片段是模型外来源：最终文本再过一遍输出红线。

        2026-10-11 🔴-4：知识库由工作台写入，片段直达用户会架空闸门输出红线。
        命中 → 去掉片段只发原回复（原回复是闸门放行过的，不整段 hold），
        并记 warning 日志（含红线类型，不记片段原文）。
        """
        hit = SafetyGate._check_output_redlines(enriched)
        if hit is None:
            return enriched
        kind, _tmpl = hit
        logger.warning("RAG 片段触输出红线 kind=%s，已去掉片段只发原回复", kind)
        return base_reply
