"""回复里的完成声明必须对得上真正做成的动作。

移植自 PR#4 `ai_platform/converse/turn.py` 的 claims 核对。
对不上时先允许调用方重写一次，仍对不上就删掉那一句。
不要换成「哪一餐 / 哪个数」这类澄清问句。
"""
from __future__ import annotations

import re

_CLAIM = re.compile(
    r"(?<![没未不])(?<!没有)"
    r"(帮你记录好了|已帮你记下|记下来了|已记录|记下了|已记下|已经记下|"
    r"帮你记上|记上了|记好了|记进去了|"
    r"已删除|删除了|撤销了|撤掉了|帮你撤|已撤销|已经撤销|删掉了|已经删|"
    r"帮你改过来了|已更正|改好了|已经改好|改成了|已经改成|"
    r"更新了|已经更新|"
    r"加进去了|去掉了|补上了|加上了|写上了|"
    r"(?:记下|改好|删掉|加上|改成|补上|撤掉)了)"
)

CLAIM_TYPES = {
    "logged_meal", "updated_meal", "logged_metric", "revoked",
    "logged_exercise", "corrected_metric", "logged_adherence",
}

_LEXICON_GROUPS = (
    (re.compile(r"(已删除|删除了|撤销了|撤掉了|已撤销|删掉了|帮你撤)"), {"revoked"}),
    (re.compile(r"(帮你改过来了|已更正|改好了|改成了|已经改好|已经改成)"),
     {"corrected_metric", "updated_meal"}),
    (re.compile(r"(加进去了|加上了|补上了)"), {"updated_meal"}),
    (re.compile(r"去掉了"), {"updated_meal", "revoked"}),
    (re.compile(
        r"(帮你记录好了|已帮你记下|记下来了|已记录|记下了|已记下|记上了|记好了|记进去了)"),
     {"logged_metric", "logged_meal", "logged_exercise", "logged_adherence",
      "corrected_metric"}),
)

_SENTENCE_END = re.compile(r"(?<=[。！？!?])")
# 转交句按分句删：逗号、分号隔开的后半句不能把前面的正经话一起抹掉。
_CLAUSE_SPLIT = re.compile(r"([。！？!?，,；;\n])")
NEUTRAL_ACK = "收到～"

# 已经做成的转交。问句、否定、条件提议不算。
_HANDOFF = re.compile(
    r"(?:转交|转给(?:真人)?(?:顾问|营养师)|转达(?:顾问|营养师)|转接|转人工|"
    r"(?:通知|告知|同步给|反馈给)(?:对方|顾问|营养师)|"
    r"跟(?:顾问|营养师)说|"
    r"(?:顾问|营养师)(?:稍后)?(?:会|将)(?:尽快|马上|立刻|及时)?(?:联系|回复|关心|介入)|"
    r"(?:顾问|营养师)稍后(?:联系|回复|关心|介入)|"
    r"安排人工|人工(?:回复|跟进)|紧急工单|"
    r"专人(?:联系|回复|跟进))"
)
# 提交/报给、让顾问联系，必须带完成或承诺（已/已经/我这边帮你、我会让）。
# 「建议提交」「可以把报告提交」「记得报给」是建议，不是已经转交。
_HANDOFF_COMMITTED = re.compile(
    r"(?:已|已经|我(?:这边)?(?:已经)?(?:帮你|帮您)?)(?:提交|报)给(?:顾问|营养师)|"
    r"我会让(?:顾问|营养师).{0,12}(?:联系|回复)|"
    r"(?:顾问|营养师)(?![不没未])(?:[^不没未]{0,4})后?会(?:联系|回复|关心|介入)"
)
# 紧挨着转交词的否定或「可以转」这类提议，不是已经转交。
_HANDOFF_GUARD = re.compile(
    r"(?:不需要|不是|无需|不用|不要|如需|要不要|没有|别|没|未|不|可以)$"
)
# 提议和征询，不是已经转交。单独的「如果」不把整句豁免。
_HANDOFF_NOT_CLAIM = re.compile(r"需要的话|如需|要不要")
# 如果你需要…可以转：条件提议。同句里已经写了「已转交」的，仍算声称。
_CONDITIONAL_OFFER = re.compile(
    r"(?:如果|假如|要是|若是|若要).{0,16}(?:需要|想).{0,16}"
    r"(?:可以|可|帮你|帮您)?(?:转交|转给|转达|转接|转人工)"
)
# 「我可以帮你转人工」是提议，不是已经转交。逗号把「如果你需要」拆开时也认这个。
_OFFER_LEAD = re.compile(r"我可以(?:帮你|帮您)?$")
# 建议口吻。只挡住还没写完成/承诺的软说法。
_ADVICE_NOT_CLAIM = re.compile(
    r"建议|可以|记得|也许|把.{0,20}给.{0,12}看看"
)
# 已/已经/我会出现后，后面的「可以/也许」不再把完成句豁免掉。
_COMPLETION_MARKER = re.compile(r"已经|已|我会")
# 自用客户：顾问/营养师「会联系」即使带也许、建议，也不留下。
_SOFT_ADVISOR_CONTACT = re.compile(
    r"(?:顾问|营养师).{0,12}(?:会|将)"
    r"(?:尽快|马上|立刻|及时)?(?:联系|回复|关心|介入)"
)

_METRIC_BODY = (
    (re.compile(
        r"体重.{0,8}(?:记下了|已记下|记上了|记好了|已经记下|帮你记下)|"
        r"(?:记下了|已记下|记上了|记好了).{0,8}体重"), "weight"),
    (re.compile(
        r"血糖.{0,8}(?:记下了|已记下|记上了|记好了|已经记下)|"
        r"(?:记下了|已记下|记上了).{0,8}血糖"), "blood_glucose"),
    (re.compile(
        r"血压.{0,8}(?:记下了|已记下|记上了|记好了|已经记下)|"
        r"(?:记下了|已记下|记上了).{0,8}血压"), "blood_pressure"),
)

# 声称核对失败时禁止换成的追问（会让客户以为在改记录）
_FORBIDDEN_FALLBACK = ("哪一餐", "哪个数")


def claims_success(reply: str) -> bool:
    """回复在说这件事已经做成了。动作被跳过时不能留这种句子。"""
    return bool(_CLAIM.search(reply or ""))


# 补档提醒会写入 alert_log，但没有人接手，不能当成转交已发生。
_NOT_A_HANDOFF_ALERT = {"PROFILE_INCOMPLETE"}

# 模型在结构化字段里要求顾问接手。同一轮已经有别的转交告警时不再另开一条。
MODEL_HANDOFF = "MODEL_HANDOFF"


def _has_emergency_alert(alerts) -> bool:
    """这一轮有急救或危急值告警时，转交句随红线原文留下。看旗标，不看句子是否逐字等于模板。"""
    for flag in alerts or []:
        name = flag or ""
        if name == "REDLINE_EMERGENCY" or name.startswith("CRITICAL_"):
            return True
    return False


def handoff_backed(alerts, *, hold_draft: bool = False,
                   advisor_bound: bool = False,
                   reply: str | None = None) -> bool:
    """转交句什么时候留得住。

    顾问暂缓且草稿已经存下，算交到人手里。
    这一轮有 REDLINE_EMERGENCY 或 CRITICAL_* 时，后面多出来的「紧急工单」也留下。
    其他告警只在客户已经挂了顾问时，才撑得住转交句。reply 不参与判断。
    """
    if hold_draft:
        return True
    if _has_emergency_alert(alerts):
        return True
    if not advisor_bound:
        return False
    return any(
        flag and flag not in _NOT_A_HANDOFF_ALERT for flag in (alerts or []))


def _clauses(text: str) -> list[tuple[str, str]]:
    bits = _CLAUSE_SPLIT.split(text or "")
    out: list[tuple[str, str]] = []
    i = 0
    while i < len(bits):
        body = bits[i]
        delim = bits[i + 1] if i + 1 < len(bits) else ""
        if body.strip() or delim:
            out.append((body, delim))
        i += 2
    return out


def _is_question(text: str, delim: str) -> bool:
    """问号算问句。呢 不算。吗 只在这句没有已/已经/了时算问句。"""
    if delim in ("？", "?"):
        return True
    body = text or ""
    if not re.search(r"吗\s*$", body):
        return False
    if _COMPLETION_MARKER.search(body) or "了" in body:
        return False
    return True


def _advice_blocks(text: str) -> bool:
    """建议口吻只挡住还没承诺的软说法。已/已经/我会在这句里时不再挡。"""
    if _COMPLETION_MARKER.search(text or ""):
        return False
    return _ADVICE_NOT_CLAIM.search(text or "") is not None


def _clause_claims_handoff(clause: str, delim: str = "") -> bool:
    text = (clause or "").strip()
    if not text or _is_question(text, delim):
        return False
    if _HANDOFF_NOT_CLAIM.search(text):
        return False
    offer = _CONDITIONAL_OFFER.search(text)
    match = _HANDOFF.search(text)
    committed = _HANDOFF_COMMITTED.search(text)
    advised = _advice_blocks(text)
    if offer and not (match or (committed and not advised)):
        return False
    while match and (
            _OFFER_LEAD.search(text[:match.start()])
            or _HANDOFF_GUARD.search(text[:match.start()])):
        match = _HANDOFF.search(text, match.end())
    if match:
        return True
    if not committed or advised:
        return False
    if _HANDOFF_GUARD.search(text[:committed.start()]):
        return False
    return True


def handoff_claimed(reply: str) -> bool:
    """回复在说已经转交、会有人接手。没有告警或顾问草稿时不能留。"""
    return any(
        _clause_claims_handoff(body, delim) for body, delim in _clauses(reply))


def without_unbacked_handoff(reply: str, *, drop_soft_contact: bool = False) -> str:
    """删掉声称已经转交的分句。逗号前的正经话留下；一句不剩就回「收到～」。

    drop_soft_contact：自用客户再去掉「顾问也许会联系你」这类说法。问句留下。
    """
    pieces = []
    for body, delim in _clauses(reply):
        if not body.strip() or _clause_claims_handoff(body, delim):
            continue
        if (drop_soft_contact and not _is_question(body, delim)
                and _SOFT_ADVISOR_CONTACT.search(body)):
            continue
        pieces.append(body.strip() + delim)
    body = re.sub(r"[，,；;\s]+$", "", "".join(pieces)).strip()
    if not body or handoff_claimed(body):
        return NEUTRAL_ACK
    return body


def without_false_claims(reply: str) -> str:
    """删掉声称已经做成的句子。剩下的话留下；一句不剩就回「收到～」。"""
    parts = [part.strip() for part in _SENTENCE_END.split(reply or "") if part.strip()]
    kept = [part for part in parts if not claims_success(part)]
    body = "".join(kept).strip()
    if not body or claims_success(body):
        body = NEUTRAL_ACK
    for banned in _FORBIDDEN_FALLBACK:
        if banned in body and banned not in (reply or ""):
            return NEUTRAL_ACK
    return body


def _metric_type_present(needed: str, metric_types: set[str]) -> bool:
    if needed in metric_types:
        return True
    if needed == "blood_pressure" and (
            "blood_pressure_sys" in metric_types
            or "blood_pressure_dia" in metric_types):
        return True
    return False


def unmet_claims(claims: list | None, reply: str, succeeded: set[str],
                 metric_types: set[str] | None = None) -> list[str]:
    """每种完成声明都要对上同类型的已执行动作。

    回复正文里的完成词，如果既不在 claims 里、也没有做成，同样拦住。
    点名体重、血糖、血压时，必须真有那一项的成功记录。
    """
    done = set(succeeded or ())
    metrics = set(metric_types or ())
    missing = []
    for pattern, needed in _METRIC_BODY:
        if pattern.search(reply or "") and not _metric_type_present(needed, metrics):
            missing.append(needed)
    if claims is None:
        for pattern, options in _LEXICON_GROUPS:
            if pattern.search(reply or "") and not (options & done):
                kind = next(iter(options))
                if kind not in missing:
                    missing.append(kind)
        return missing
    declared = [item for item in claims if item in CLAIM_TYPES]
    for item in declared:
        if item not in done and item not in missing:
            missing.append(item)
    declared_set = set(declared)
    for pattern, options in _LEXICON_GROUPS:
        if not pattern.search(reply or ""):
            continue
        if options & done or options & declared_set:
            continue
        kind = next(iter(options))
        if kind not in missing:
            missing.append(kind)
    if not declared and claims_success(reply) and not missing:
        missing.append("unspecified")
    return missing


def _rewrite_hits_output_redline(text: str) -> bool:
    """重写是新文本，要再过一遍输出红线。命中就丢掉这次重写。"""
    from ai_platform.safety_gate.gate import SafetyGate
    return SafetyGate._check_output_redlines(text or "") is not None


def resolve_false_claims(reply: str, succeeded: set[str],
                         metric_types: set[str] | None = None,
                         rewrite_once=None, *,
                         handoff_ok: bool = False) -> str:
    """对不上就重写一次；重写后仍对不上，或重写失败，就删掉那一句。

    完成句要对上已执行的动作。转交句只在 handoff_ok 时留下
    （已经写入告警，或顾问暂缓且草稿已存）。不会改成「哪一餐 / 哪个数」，
    也不会另编一句转交。
    """
    missing = unmet_claims(None, reply, succeeded, metric_types)
    handoff_bad = (not handoff_ok) and handoff_claimed(reply)
    if not missing and not handoff_bad:
        return reply or ""
    rewritten = None
    still_missing: list[str] = []
    if rewrite_once is not None:
        try:
            rewritten = rewrite_once(reply)
        except Exception:
            rewritten = None
    if rewritten and rewritten.strip() and rewritten.strip() != (reply or "").strip():
        if _rewrite_hits_output_redline(rewritten):
            rewritten = None
        else:
            still_missing = unmet_claims(None, rewritten, succeeded, metric_types)
            still_handoff = (not handoff_ok) and handoff_claimed(rewritten)
            if not still_missing and not still_handoff:
                for banned in _FORBIDDEN_FALLBACK:
                    if banned in rewritten and banned not in (reply or ""):
                        break
                else:
                    return rewritten.strip()
            reply = rewritten
    cleaned = without_false_claims(reply) if (missing or still_missing) else (reply or "")
    if not handoff_ok:
        cleaned = without_unbacked_handoff(cleaned)
    for banned in _FORBIDDEN_FALLBACK:
        if banned in cleaned and banned not in (reply or ""):
            return NEUTRAL_ACK
    return cleaned
