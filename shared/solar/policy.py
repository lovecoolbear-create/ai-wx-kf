"""节气贴士的话题桥、抑制、冷却和告警分级。

贴士正文只从静态表选取。这里不调用模型，也不改写表内句子。
个性化仅在客户自述里摘一句原话，再接上表内那一句，仍是一句。
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from ai_platform.safety_gate import templates as gate_templates
from ai_platform.safety_gate.gate import blocks_solar_tip
from shared.constants.redlines import (
    asks_about_drug, input_redline_kind, mentions_known_drug,
)
from shared.solar.calendar import term_on
from shared.solar.table import TipLine, TipTable, load_table, pick_line
from shared.utils.utterance_safety import CRITICAL_SYMPTOM, SYMPTOM_TOPIC

# 预期管理句。不写回复时限。「已通知顾问」仍要另过核实，不能用这句代替核实。
EXPECTATION = "这条我已经记下了，顾问看到后会主动联系您。"

_STANDARD_REPLIES = frozenset({
    gate_templates.CRITICAL_HYPOGLYCEMIA_A.strip(),
    gate_templates.CRITICAL_HYPOGLYCEMIA_B.strip(),
    gate_templates.CRITICAL_HYPERGLYCEMIA_A.strip(),
    gate_templates.CRITICAL_HYPERTENSION_A.strip(),
    gate_templates.CRITICAL_TEMPERATURE_A.strip(),
    gate_templates.REDLINE_EMERGENCY_REPLY.strip(),
})

# 话题桥：命中才许取对应主题。饮食只认冷暖，不把每一餐打卡都当成桥。
_THEME_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("sleep", re.compile(
        r"睡不着|失眠|熬夜|早醒|睡得晚|没睡好|睡不好|睡觉|入睡|睡眠|"
        r"犯困|好困|想睡|起不来|赖床|午觉|午睡|睡醒|多梦|睡得")),
    ("light", re.compile(
        r"阳光|日光|晒太阳|出太阳|光线|天黑|天亮|见光|晒着")),
    ("diet", re.compile(
        r"冷饮|冰的|冰水|喝冷|吃凉|凉菜|生冷|热汤|姜茶|温水|热水|"
        r"温热|贪凉|冰镇|凉白开|热乎|烫的|放凉")),
    ("activity", re.compile(
        r"运动|散步|走路|跑步|锻炼|出汗|久坐|拉伸|爬楼|骑车|步行|"
        r"游泳|瑜伽|健身|活动一下|走走")),
    ("mood", re.compile(
        r"心情|情绪|烦躁|心烦|焦虑|低落|开心|闷闷|压力大|轻松|"
        r"高兴|难过|生气|郁闷|心情好|心情差")),
)

# 单说睡眠不算症状。这些是「同时带上」才恢复原症状/用药处理的信号。
_STOMACH = re.compile(r"胃疼|胃痛")
_SEEK_CARE = re.compile(r"就医|看医生|去医院|医院|挂号|门诊|急诊|问医生|找医生")
_SLEEP_MED = re.compile(r"安眠|褪黑素|吃药|服药|用药|药片|药物")
_DISTRESS = re.compile(
    r"怎么办|咋办|如何是好|受不了|(?<!不)难受|痛苦|困扰|撑不住|扛不住|"
    r"帮帮我|救救|要不要紧|严不严重|严重吗|会不会有事")

_COMPLAINT = re.compile(r"投诉|订单|售后|退款|退货|退费|发票")
_METRIC_WORD = re.compile(r"指标|化验|检验单|体检报告|超标|偏高|偏低")
_QUESTION = re.compile(
    r"[？?]|吗|怎么样|严重不|正常不|高不高|低不低|是多少|有多少|多少[？?]")
# 与 life_context 的「情绪低落」标签同一组说法，并认「低落」本身（心情低落）。
_LOW_MOOD = re.compile(r"心情不好|心情差|郁闷|难过|情绪低落|提不起劲|低落")
_NOTIFIED = re.compile(
    r"已通知顾问|已通知您的顾问|已经通知顾问|已通知了顾问|"
    r"已帮您通知顾问|已转告顾问|已经转告顾问")
# 现成模板或回执已经告诉客户会有人跟，就不再叠一句。
_ALREADY_EXPECTS = re.compile(
    r"顾问看到后会|已转达您的顾问|营养师将立刻介入|已为您触发紧急工单|已通知顾问")
_CLAUSE = re.compile(r"[^。！？\n]*[。！？\n]?")


@dataclass
class CustomerTipState:
    enabled: bool = True
    cooldown_days: int = 3
    removal_count: int = 0
    last_appended_at: datetime | None = None
    last_template_id: str = ""
    closed_at: datetime | None = None
    close_note: str = ""


@dataclass
class TipPlan:
    alert_level: str
    trigger_reason: str
    term: str
    theme: str = ""
    template_id: str = ""
    sentence: str = ""
    append: bool = False
    suppress_reason: str = ""
    reply: str = ""
    cited: str = ""
    duplicate_alert: bool = False
    needs_red_alert: bool = False
    needs_yellow_task: bool = False


def _as_utc(moment: datetime) -> datetime:
    if moment.tzinfo is None:
        return moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc)


def match_theme(text: str) -> str:
    """客户这句话里最早命中的主题。没有命中就返回空串。"""
    blob = text or ""
    found: list[tuple[int, int, str]] = []
    for order, (theme, pattern) in enumerate(_THEME_PATTERNS):
        match = pattern.search(blob)
        if match:
            found.append((match.start(), order, theme))
    if not found:
        return ""
    found.sort()
    return found[0][2]


def _sleep_re() -> re.Pattern[str]:
    return dict(_THEME_PATTERNS)["sleep"]


def _other_symptom_word(text: str) -> bool:
    blob = text or ""
    return bool(
        SYMPTOM_TOPIC.search(blob)
        or "不舒服" in blob
        or _STOMACH.search(blob)
        or CRITICAL_SYMPTOM.search(blob))


def _medication_mention(text: str) -> bool:
    blob = text or ""
    if asks_about_drug(blob) or mentions_known_drug(blob):
        return True
    return bool(_SLEEP_MED.search(blob))


def sleep_talk_only(text: str) -> bool:
    """单说睡眠：有睡眠主题，且没有求医、用药、其他症状或明显困扰求助。"""
    blob = text or ""
    if not _sleep_re().search(blob):
        return False
    if _other_symptom_word(blob) or _SEEK_CARE.search(blob):
        return False
    if _medication_mention(blob) or _DISTRESS.search(blob):
        return False
    return True


def sleep_extra_concern(text: str) -> bool:
    """睡眠表述同时带求医、用药或明显困扰求助。其他症状走原来的词表。"""
    blob = text or ""
    if not _sleep_re().search(blob):
        return False
    return bool(
        _SEEK_CARE.search(blob) or _medication_mention(blob) or _DISTRESS.search(blob))


def _extracted_breaks_sleep_only(utterance: str, item) -> bool:
    """单说睡眠时，这条抽取还算不算症状。睡眠说法本身不算。"""
    piece = item.strip() if isinstance(item, str) else str(item).strip()
    if not piece:
        return False
    if (_other_symptom_word(piece) or _SEEK_CARE.search(piece)
            or _medication_mention(piece) or _DISTRESS.search(piece)):
        return True
    if _sleep_re().search(piece):
        return False
    if piece in (utterance or ""):
        return False
    return True


def counted_symptoms(user_text: str, extracted_symptoms: list | None) -> list:
    """单说睡眠时丢掉睡眠说法本身。其余句子原样返回抽取列表。"""
    items = list(extracted_symptoms or [])
    if not sleep_talk_only(user_text or ""):
        return items
    return [
        item for item in items
        if _extracted_breaks_sleep_only(user_text or "", item)
    ]


def bridge_theme(user_text: str, previous_customer_text: str = "") -> str:
    """当前句有主题就用当前句。否则只用紧邻的上一句客户原话。"""
    current = match_theme(user_text)
    if current:
        return current
    return match_theme(previous_customer_text or "")


def existing_alert_covers(alerts: list[str] | None) -> bool:
    """本轮已经落了危急、红线或转交告警时，不再另开一条。"""
    for flag in alerts or []:
        name = str(flag or "")
        if name == "ESCALATE_HANDOFF" or name == "DRUG_CONFLICT_TRANSFER":
            return True
        if name.startswith("CRITICAL_") or name.startswith("REDLINE_"):
            return True
    return False


def is_low_mood(text: str) -> bool:
    return bool(_LOW_MOOD.search(text or ""))


def low_mood_hits(current: str, priors: list[str] | None) -> int:
    """当前这句加上窗口内更早的原话。调用方负责按客户、按窗口筛 priors。"""
    hits = sum(1 for text in priors or [] if is_low_mood(text))
    if is_low_mood(current):
        hits += 1
    return hits


def grade_alert(*, user_text: str, gate_action: str | None,
                alerts: list[str] | None,
                extracted_symptoms: list | None,
                extracted_metrics: list | None,
                low_mood_count: int = 0,
                low_mood_min_count: int = 2) -> tuple[str, str]:
    """红 / 黄 / 绿。

    闸门动作叫 alert 不够，红只认危急旗标和急症词。普通升级不能被改成就医模板。
    持续情绪低落：同一客户在配置窗口内的低落表达达到次数下限才进黄，单次不进。
    指标：在问读数或是否正常 / 偏高偏低才进黄；纯报数不进黄。
    """
    text = user_text or ""
    flags = [str(flag or "") for flag in (alerts or [])]
    if any(flag.startswith("CRITICAL_") or flag == "REDLINE_EMERGENCY" for flag in flags):
        return "red", "急症告警"
    if CRITICAL_SYMPTOM.search(text) or input_redline_kind(text) == "emergency":
        return "red", "急症词"
    # 单说睡眠不进黄。抽出的若仍是睡眠说法，也不算症状。
    if sleep_talk_only(text):
        if counted_symptoms(text, extracted_symptoms):
            return "yellow", "症状或不舒服"
    elif extracted_symptoms or SYMPTOM_TOPIC.search(text) or "不舒服" in text:
        return "yellow", "症状或不舒服"
    if asks_about_drug(text) or input_redline_kind(text) == "drug":
        return "yellow", "用药问题"
    if any("REDLINE_DRUG" in flag or flag == "DRUG_CONFLICT_TRANSFER" for flag in flags):
        return "yellow", "用药问题"
    if sleep_extra_concern(text):
        return "yellow", "症状或不舒服"
    metrics = list(extracted_metrics or [])
    asks_indicator = bool(_METRIC_WORD.search(text) and _QUESTION.search(text))
    asks_number = bool(metrics and _QUESTION.search(text))
    if asks_indicator or asks_number:
        return "yellow", "指标询问"
    if low_mood_count >= max(1, low_mood_min_count):
        return "yellow", "持续情绪低落"
    return "green", ""


def in_cooldown(state: CustomerTipState, now: datetime, config_days: int) -> bool:
    if state.last_appended_at is None:
        return False
    days = state.cooldown_days if state.removal_count >= 1 else config_days
    if days < 1:
        days = config_days
    return _as_utc(now) < _as_utc(state.last_appended_at) + timedelta(days=days)


def suppression_reason(*, user_text: str, gate_action: str | None,
                       alerts: list[str] | None, level: str,
                       extracted_symptoms: list | None,
                       extracted_metrics: list | None,
                       prior_inbound_count: int,
                       state: CustomerTipState, now: datetime,
                       config_days: int, customer_initiated: bool,
                       theme: str) -> str:
    if not customer_initiated:
        return "not_customer_initiated"
    if level == "red":
        return "red_alert"
    if level == "yellow":
        return "yellow_alert"
    if blocks_solar_tip(gate_action, alerts):
        return "safety_gate"
    if "ESCALATE_HANDOFF" in (alerts or []):
        return "handoff"
    text = user_text or ""
    if sleep_talk_only(text):
        if counted_symptoms(text, extracted_symptoms):
            return "symptom"
    elif extracted_symptoms or SYMPTOM_TOPIC.search(text) or "不舒服" in text:
        return "symptom"
    elif sleep_extra_concern(text):
        return "symptom"
    if extracted_metrics or _METRIC_WORD.search(text):
        return "metric"
    if _COMPLAINT.search(text):
        return "complaint_order"
    if not state.enabled:
        return "closed"
    if prior_inbound_count <= 1:
        return "first_turn"
    if in_cooldown(state, now, config_days):
        return "cooldown"
    if not theme:
        return "no_bridge"
    return ""


def _current_blobs(current_text: str) -> set[str]:
    """本轮原话。整句和按行拆开的都算，用来避开「你之前说过」。"""
    current = (current_text or "").strip()
    if not current:
        return set()
    blobs = {current}
    for line in current.splitlines():
        line = line.strip()
        if line:
            blobs.add(line)
    return blobs


def cite_quote(theme: str, reports: list[str] | None, *,
               current_text: str = "") -> str:
    """只摘历史原话里命中主题的那一小段，不另写一句。

    本轮这句不拿来配「你之前说过」。没有更早的原话就不摘。
    """
    if not theme:
        return ""
    pattern = dict(_THEME_PATTERNS).get(theme)
    if pattern is None:
        return ""
    current = _current_blobs(current_text)
    for report in reports or []:
        blob = (report or "").strip()
        if not blob or blob in current:
            continue
        match = pattern.search(blob)
        if not match:
            continue
        quote = match.group(0)
        if 2 <= len(quote) <= 12 and not re.search(r"[。！？\n，,]", quote):
            return quote
    return ""


def one_sentence(table_text: str, quote: str) -> tuple[str, str]:
    """表内句子原样使用。有自述摘引时接在前面，整段仍只留一个句号。"""
    body = (table_text or "").strip()
    if not quote:
        return body, ""
    if body.count("。") != 1:
        return body, ""
    sentence = f"你之前说过「{quote}」，{body}"
    if sentence.count("。") != 1:
        return body, ""
    return sentence, quote


def _locked_reply(reply: str) -> bool:
    """代码已经定稿的模板不再追加预期管理句，避免改掉红线话术。"""
    text = (reply or "").strip()
    if not text:
        return False
    if text in _STANDARD_REPLIES:
        return True
    locked = (
        gate_templates.REDLINE_DRUG_REPLY.strip(),
        gate_templates.REDLINE_DRUG_REPLY_SELF.strip(),
        gate_templates.REDLINE_DIAGNOSIS_REPLY.strip(),
        gate_templates.NO_ASSIGNED_ADVISOR.strip(),
        gate_templates.DRUG_CONFLICT_TRANSFER_REPLY.strip(),
        gate_templates.DRUG_CONFLICT_SELF_REPLY.strip(),
        gate_templates.REDLINE_PRODUCT_RECOMMEND_REPLY.strip(),
    )
    if text in locked:
        return True
    return text.startswith("这个情况需要专人跟进") or text.startswith("收到您的问题，已转达")


def standard_if_red(reply: str, level: str, user_text: str) -> str:
    if level != "red":
        return reply or ""
    text = (reply or "").strip()
    if text in _STANDARD_REPLIES or _locked_reply(text):
        return text
    emergency_words = bool(
        CRITICAL_SYMPTOM.search(user_text or "")
        or input_redline_kind(user_text or "") == "emergency")
    if not emergency_words:
        return reply or ""
    return gate_templates.REDLINE_EMERGENCY_REPLY.strip()


def strip_unverified_notice(reply: str) -> str:
    """核实失败时删掉「已通知顾问」一类句子，不补一句新的转交。"""
    kept: list[str] = []
    for piece in _CLAUSE.findall(reply or ""):
        if not piece:
            continue
        if _NOTIFIED.search(piece):
            continue
        kept.append(piece)
    return "".join(kept).strip()


def finish_reply(reply: str, *, level: str, tip_sentence: str,
                 persisted: bool, advisor_bound: bool) -> str:
    from ai_platform.generate.composer import append_locked_tip

    text = reply or ""
    if _locked_reply(text):
        if tip_sentence:
            return append_locked_tip(text, tip_sentence)
        return text
    verified = bool(persisted and advisor_bound)
    if level in ("red", "yellow") and not verified:
        stripped = strip_unverified_notice(text)
        text = stripped or "我先把你这次说的记下来。"
    if (level in ("red", "yellow") and verified
            and EXPECTATION not in text
            and not _ALREADY_EXPECTS.search(text)):
        text = (text.rstrip() + "\n" + EXPECTATION).strip()
    if tip_sentence:
        text = append_locked_tip(text, tip_sentence)
    return text


def decide_tip(*, user_text: str, reply: str, now: datetime,
               previous_customer_text: str = "",
               gate_action: str | None = None,
               alerts: list[str] | None = None,
               extracted_symptoms: list | None = None,
               extracted_metrics: list | None = None,
               prior_inbound_count: int = 2,
               state: CustomerTipState | None = None,
               advisor_bound: bool = False,
               alerts_persisted: bool = False,
               customer_initiated: bool = True,
               self_reports: list[str] | None = None,
               table: TipTable | None = None,
               customer_key: str = "",
               prior_mood_texts: list[str] | None = None) -> TipPlan:
    book = table or load_table()
    state = state or CustomerTipState(cooldown_days=book.cooldown_days)
    moment = _as_utc(now)
    day = moment.astimezone(timezone(timedelta(hours=8))).date()
    term = term_on(day)
    level, trigger = grade_alert(
        user_text=user_text, gate_action=gate_action, alerts=alerts,
        extracted_symptoms=extracted_symptoms,
        extracted_metrics=extracted_metrics,
        low_mood_count=low_mood_hits(user_text, prior_mood_texts),
        low_mood_min_count=book.low_mood_min_count)
    theme = bridge_theme(user_text, previous_customer_text)
    reason = suppression_reason(
        user_text=user_text, gate_action=gate_action, alerts=alerts,
        level=level, extracted_symptoms=extracted_symptoms,
        extracted_metrics=extracted_metrics,
        prior_inbound_count=prior_inbound_count, state=state, now=moment,
        config_days=book.cooldown_days, customer_initiated=customer_initiated,
        theme=theme)
    covered = existing_alert_covers(alerts)
    sentence = ""
    template_id = ""
    cited = ""
    if not reason:
        picked: TipLine = pick_line(
            book, term, theme,
            f"{customer_key}|{day.isoformat()}|{term}|{theme}")
        sentence, cited = one_sentence(
            picked.text, cite_quote(theme, self_reports, current_text=user_text))
        template_id = picked.id
    base = standard_if_red(reply, level, user_text)
    final = finish_reply(
        base, level=level, tip_sentence=sentence,
        persisted=alerts_persisted, advisor_bound=advisor_bound)
    return TipPlan(
        alert_level=level,
        trigger_reason=trigger,
        term=term,
        theme=theme,
        template_id=template_id,
        sentence=sentence,
        append=not reason and bool(sentence),
        suppress_reason=reason,
        reply=final,
        cited=cited,
        duplicate_alert=covered,
        needs_red_alert=level == "red" and not covered,
        needs_yellow_task=level == "yellow" and not covered,
    )


def register_removal(state: CustomerTipState, now: datetime,
                     config_days: int) -> str:
    """首次移除：冷却期翻倍。累计 2 次：关闭并留痕。已关闭不再累加。"""
    if not state.enabled and state.removal_count >= 2:
        return "already_closed"
    base = config_days if state.removal_count <= 0 else state.cooldown_days
    state.removal_count += 1
    if state.removal_count == 1:
        state.cooldown_days = max(1, base) * 2
        return "doubled"
    state.enabled = False
    state.closed_at = _as_utc(now)
    state.close_note = "累计移除 2 次，节气贴士自动关闭"
    return "closed"
