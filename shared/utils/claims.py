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
NEUTRAL_ACK = "收到～"

# 转人工/转顾问。前面有没/未/不/没有时不算声称（与完成声明同一套否定保护）。
_HANDOFF = re.compile(
    r"(?<![没未不])(?<!没有)"
    r"(?:转交|转给顾问|转达(?:顾问|营养师)|转接|转人工|"
    r"通知(?:对方|顾问|营养师)|"
    r"(?:顾问|营养师)(?:会|将|稍后)(?:联系|回复|关心|介入)|"
    r"人工回复|紧急工单)"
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


def handoff_backed(alerts, *, hold_draft: bool = False) -> bool:
    """转交句成立：有人手上的告警，或顾问暂缓且草稿已经存下。"""
    if hold_draft:
        return True
    return any(
        flag and flag not in _NOT_A_HANDOFF_ALERT for flag in (alerts or []))


def handoff_claimed(reply: str) -> bool:
    """回复在说已经转交、会有人接手。没有告警或顾问草稿时不能留。"""
    return bool(_HANDOFF.search(reply or ""))


def without_unbacked_handoff(reply: str) -> str:
    """删掉声称已经转交的句子。剩下的话留下；一句不剩就回「收到～」。"""
    parts = [part.strip() for part in _SENTENCE_END.split(reply or "") if part.strip()]
    kept = [part for part in parts if not handoff_claimed(part)]
    body = "".join(kept).strip()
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
    if rewrite_once is not None:
        try:
            rewritten = rewrite_once(reply)
        except Exception:
            rewritten = None
    if rewritten and rewritten.strip() and rewritten.strip() != (reply or "").strip():
        still_missing = unmet_claims(None, rewritten, succeeded, metric_types)
        still_handoff = (not handoff_ok) and handoff_claimed(rewritten)
        if not still_missing and not still_handoff:
            for banned in _FORBIDDEN_FALLBACK:
                if banned in rewritten and banned not in (reply or ""):
                    break
            else:
                return rewritten.strip()
        reply = rewritten
    cleaned = without_false_claims(reply) if missing else (reply or "")
    if not handoff_ok:
        cleaned = without_unbacked_handoff(cleaned)
    for banned in _FORBIDDEN_FALLBACK:
        if banned in cleaned and banned not in (reply or ""):
            return NEUTRAL_ACK
    return cleaned
