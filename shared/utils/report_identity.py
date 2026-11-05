"""体检报告身份核对：本人 vs 亲属/他人，避免静默覆盖当前客户档案。"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Optional

MAX_RELATIVES = 2
# 年龄差达到该阈值且双方都有年龄 → 视为明显不符
AGE_MISMATCH_DELTA = 8

_RELATIVE = re.compile(
    r"(亲属|家人|记到亲属|亲属档|记亲属|放亲属|给亲属|"
    r"是(我)?(爸|妈|父亲|母亲|老公|老婆|丈夫|妻子|孩子|儿子|女儿))"
)
# 「朋友」与亲属共用名额。只认明确的归人口令，不把「朋友推荐」当成选档。
_FRIEND_SLOT = re.compile(r"(记到朋友|朋友档|给朋友|是我朋友|记朋友)")
_FRIEND_EXACT = {"朋友", "是朋友", "我朋友", "朋友的"}
_ANALYZE_ONLY = re.compile(
    r"(只解读|不建档|不用建|不要建|只看|看看就好|解读就好|"
    r"只分析|分析一下|不用档案|别建档|不写入)"
)
_NEW_CLIENT = re.compile(
    r"(新建(客户)?(档案)?|新客户|建新档|新建档|另建|单独建档)"
)


@dataclass
class IdentityMismatch:
    profile_age: Optional[int]
    profile_gender: Optional[str]
    report_age: Optional[int]
    report_gender: Optional[str]
    report_name: Optional[str] = None
    profile_name: Optional[str] = None
    reasons: list[str] | None = None

    def report_who(self) -> str:
        bits = []
        if self.report_name:
            bits.append(str(self.report_name))
        if self.report_age is not None:
            bits.append(f"{self.report_age}岁")
        if self.report_gender:
            bits.append(str(self.report_gender))
        return "、".join(bits) if bits else "报告上的就诊人"

    def profile_who(self) -> str:
        bits = []
        if self.profile_name:
            bits.append(str(self.profile_name))
        if self.profile_age is not None:
            bits.append(f"{self.profile_age}岁")
        if self.profile_gender:
            bits.append(str(self.profile_gender))
        return "、".join(bits) if bits else "当前档案"


def _norm_gender(g: Any) -> Optional[str]:
    s = (str(g) if g is not None else "").strip()
    if not s:
        return None
    if s in ("男", "M", "m", "male", "Male"):
        return "男"
    if s in ("女", "F", "f", "female", "Female"):
        return "女"
    return s[:8]


def _as_age(v: Any) -> Optional[int]:
    if v is None or v == "":
        return None
    try:
        n = int(v)
    except (TypeError, ValueError):
        return None
    if 1 <= n <= 120:
        return n
    return None


def identity_mismatch(profile, extraction) -> Optional[IdentityMismatch]:
    """报告身份与当前客户档案明显不符时返回详情，否则 None。

    规则（双方字段都有才比）：
    - 性别不同 → 不符
    - |年龄差| >= AGE_MISMATCH_DELTA → 不符
    档案缺年龄/性别，或报告两边身份字段都空 → 不拦。
    化验姓名、年龄、性别全空不在这里决定，由 resolve_report_subject 先问。
    """
    p_age = _as_age(getattr(profile, "age", None))
    p_gender = _norm_gender(getattr(profile, "gender", None))
    if isinstance(extraction, dict):
        r_age = _as_age(extraction.get("age"))
        r_gender = _norm_gender(extraction.get("gender"))
        r_name = (extraction.get("patient_name") or extraction.get("name") or "")
    else:
        r_age = _as_age(getattr(extraction, "age", None))
        r_gender = _norm_gender(getattr(extraction, "gender", None))
        r_name = (getattr(extraction, "patient_name", None)
                  or getattr(extraction, "name", None) or "")
    r_name = (str(r_name).strip() or None)

    if r_age is None and r_gender is None:
        return None
    if p_age is None and p_gender is None:
        return None

    reasons: list[str] = []
    if p_gender and r_gender and p_gender != r_gender:
        reasons.append(f"性别 {p_gender}≠{r_gender}")
    if p_age is not None and r_age is not None:
        if abs(p_age - r_age) >= AGE_MISMATCH_DELTA:
            reasons.append(f"年龄 {p_age} vs {r_age}")

    if not reasons:
        return None
    return IdentityMismatch(
        profile_age=p_age, profile_gender=p_gender,
        report_age=r_age, report_gender=r_gender,
        report_name=r_name, reasons=reasons,
    )


def report_identity_choice(text: str) -> Optional[str]:
    """relative | analyze_only | new_client | None"""
    t = (text or "").strip()
    if not t:
        return None
    # 互斥优先：只解读 / 新建 比「亲属」字面更具体时先判
    if _ANALYZE_ONLY.search(t):
        return "analyze_only"
    if _NEW_CLIENT.search(t):
        return "new_client"
    friend_bare = re.sub(r"[。！!？?~～\s]+$", "", t)
    if friend_bare in _FRIEND_EXACT or _FRIEND_SLOT.search(t):
        return "relative"
    if _RELATIVE.search(t):
        return "relative"
    # 简单数字选项
    if re.match(r"^\s*[1１]\s*$", t) or t in ("1)", "1."):
        return "relative"
    if re.match(r"^\s*[2２]\s*$", t) or t in ("2)", "2."):
        return "analyze_only"
    if re.match(r"^\s*[3３]\s*$", t) or t in ("3)", "3."):
        return "new_client"
    return None


def can_accept_relative(
    relatives: list, *, age=None, gender=None, name=None,
) -> bool:
    """是否还能写入亲属档：未满 2，或能按年龄/性别/姓名对齐到已有槽。"""
    rels = [r for r in (relatives or []) if isinstance(r, dict)]
    g = (gender or "").strip() or None
    n = (name or "").strip() or None
    for r in rels:
        same_g = (not g or not r.get("gender") or r.get("gender") == g)
        same_a = (age is None or r.get("age") is None or r.get("age") == age)
        same_n = (not n or not r.get("name") or r.get("name") == n)
        if same_g and same_a and same_n and (g or age is not None or n):
            return True
    return len(rels) < MAX_RELATIVES


@dataclass
class SubjectDecision:
    """上传归人结果。ask = 不落档、不猜，沿用身份询问。

    action: self | relative | new_relative | ask
    """

    action: str
    relative_id: Optional[int] = None
    slot: Optional[int] = None
    name: Optional[str] = None
    age: Optional[int] = None
    gender: Optional[str] = None
    ask_kind: str = ""  # name_mismatch | ambiguous | slots_full | empty_identity
    mismatch: Optional[IdentityMismatch] = None
    # 唯一亲属槽的半句确认。action 仍是 ask，确认前不落档。
    soft_relative_id: Optional[int] = None
    soft_relative_name: Optional[str] = None
    soft_relative_relation: Optional[str] = None


def _norm_name(value: Any) -> Optional[str]:
    s = re.sub(r"\s+", "", (str(value) if value is not None else "").strip())
    return s.casefold() or None


def _report_bits(extraction) -> tuple[Optional[str], Optional[int], Optional[str]]:
    if isinstance(extraction, dict):
        raw_name = extraction.get("patient_name") or extraction.get("name") or ""
        age = _as_age(extraction.get("age"))
        gender = _norm_gender(extraction.get("gender"))
    else:
        raw_name = (getattr(extraction, "patient_name", None)
                    or getattr(extraction, "name", None) or "")
        age = _as_age(getattr(extraction, "age", None))
        gender = _norm_gender(getattr(extraction, "gender", None))
    name = _norm_name(raw_name)
    display = (str(raw_name).strip() or None) if raw_name else None
    return display if name else None, age, gender


def _person_from(obj, *, kind: str) -> dict:
    if isinstance(obj, dict):
        raw_name = obj.get("name") or obj.get("nickname") or ""
        return {
            "kind": kind,
            "relative_id": obj.get("id") or obj.get("relative_id"),
            "slot": obj.get("slot"),
            "name": _norm_name(raw_name),
            "display_name": (str(raw_name).strip() or None) if raw_name else None,
            "age": _as_age(obj.get("age")),
            "gender": _norm_gender(obj.get("gender")),
        }
    raw_name = getattr(obj, "name", None) or getattr(obj, "nickname", None) or ""
    return {
        "kind": kind,
        "relative_id": getattr(obj, "id", None) if kind == "relative" else None,
        "slot": getattr(obj, "slot", None),
        "name": _norm_name(raw_name),
        "display_name": (str(raw_name).strip() or None) if raw_name else None,
        "age": _as_age(getattr(obj, "age", None)),
        "gender": _norm_gender(getattr(obj, "gender", None)),
    }


def _judge(person: dict, report_name, report_age, report_gender) -> tuple[list[str], list[str]]:
    hits: list[str] = []
    conflicts: list[str] = []
    if person["name"] and report_name:
        if person["name"] == report_name:
            hits.append("name")
        else:
            conflicts.append("name")
    if person["gender"] and report_gender:
        if person["gender"] == report_gender:
            hits.append("gender")
        else:
            conflicts.append("gender")
    if person["age"] is not None and report_age is not None:
        if abs(person["age"] - report_age) >= AGE_MISMATCH_DELTA:
            conflicts.append("age")
        else:
            hits.append("age")
    return hits, conflicts


def _person_unknown(person: dict) -> bool:
    return not person["name"] and person["age"] is None and not person["gender"]


def _relation_label(obj) -> Optional[str]:
    if isinstance(obj, dict):
        raw = obj.get("relation") or ""
    else:
        raw = getattr(obj, "relation", None) or ""
    text = str(raw).strip()
    return text or None


def format_soft_relative_label(name: Optional[str], relation: Optional[str] = None) -> str:
    """「张华斌（爸爸）」。没有称呼就只留姓名。"""
    who = (name or "").strip()
    rel = (relation or "").strip()
    if who and rel:
        return f"{who}（{rel}）"
    return who or rel


def soft_relative_candidate(relatives, report_name, report_gender) -> Optional[dict]:
    """OCR 姓名对不上时，唯一亲属槽能不能先问一句「是这位吗」。

    只在恰好 1 位亲属、双方都有性别且一致、OCR 名不是该亲属精确名时返回展示信息。
    不返回就保持原来的三选一。调用方不得据此直接 action=relative。
    """
    rels = list(relatives or [])
    if len(rels) != 1:
        return None
    person = _person_from(rels[0], kind="relative")
    gender = _norm_gender(report_gender)
    if not person["gender"] or not gender or person["gender"] != gender:
        return None
    if not person["display_name"]:
        return None
    wanted = _norm_name(report_name)
    if person["name"] and wanted and person["name"] == wanted:
        return None
    return _soft_relative_dict(rels, person)


def _soft_relative_dict(rels, person) -> dict:
    rid = person["relative_id"]
    try:
        rid = int(rid) if rid not in (None, "") else None
    except (TypeError, ValueError):
        rid = None
    return {
        "relative_id": rid,
        "name": person["display_name"],
        "relation": _relation_label(rels[0]),
        "slot": person["slot"],
    }


def open_pending_soft_relative(
    relatives, report_name, report_gender, *, allow_exact: bool = False,
) -> Optional[dict]:
    """挂起包重算软候选。不落档。

    与 soft_relative_candidate 相同。allow_exact 时，OCR 名已经精确等于
    唯一同性别亲属，也留下确认对象：已经挂起的包不能改成静默归档。
    """
    found = soft_relative_candidate(relatives, report_name, report_gender)
    if found is not None or not allow_exact:
        return found
    rels = list(relatives or [])
    if len(rels) != 1:
        return None
    person = _person_from(rels[0], kind="relative")
    gender = _norm_gender(report_gender)
    if not person["gender"] or not gender or person["gender"] != gender:
        return None
    if not person["display_name"]:
        return None
    wanted = _norm_name(report_name)
    if not (person["name"] and wanted and person["name"] == wanted):
        return None
    return _soft_relative_dict(rels, person)


_SOFT_YES = re.compile(
    r"^\s*(?:是的|是啊|就是这位|就是|确认|没错|对的|可以|"
    r"是|对|嗯|行|好的|好)[。!！~～吧呀啊]*\s*$"
)
_SOFT_NO = re.compile(
    r"^\s*(?:不是的|不是这位|不是他|不是她|不是|不对)[。!！~～吧呀啊]*\s*$"
)


def soft_relative_confirm_answer(text: str) -> Optional[str]:
    """已经问过「是张华斌吗」时：yes 归到该档，no 回到三选一。

    疑问句不算确认。亲属 / 只解读 / 新建仍由 report_identity_choice 先判。
    """
    from shared.utils.confirm_intent import looks_like_question

    raw = (text or "").strip()
    if not raw or looks_like_question(raw) or "是不是" in raw:
        return None
    if _SOFT_NO.match(raw):
        return "no"
    if _SOFT_YES.match(raw):
        return "yes"
    return None


def merge_relative_people(table_rows, shadow_rows) -> list:
    """表里的亲属优先；影子档里多出来的槽位补上（还没同步进 relative_profile 时）。"""
    people: list = []
    seen_slots = set()
    for row in table_rows or []:
        people.append(row)
        seen_slots.add(getattr(row, "slot", None))
    for row in shadow_rows or []:
        if not isinstance(row, dict):
            continue
        if row.get("slot") in seen_slots:
            continue
        people.append(row)
        seen_slots.add(row.get("slot"))
    return people


def _ask(profile_person, report_display, report_age, report_gender,
         reasons: list[str], ask_kind: str) -> SubjectDecision:
    mismatch = IdentityMismatch(
        profile_age=profile_person["age"],
        profile_gender=profile_person["gender"],
        report_age=report_age,
        report_gender=report_gender,
        report_name=report_display,
        profile_name=profile_person["display_name"],
        reasons=reasons,
    )
    return SubjectDecision(
        action="ask", ask_kind=ask_kind, mismatch=mismatch,
        name=report_display, age=report_age, gender=report_gender,
    )


# 近文里能直接当称呼的亲属。不含「家人」这种说不清是谁的词。长的放前面。
_CLEAR_RELATIVE_TERMS = (
    "姥爷", "姥姥", "爷爷", "奶奶", "外公", "外婆",
    "婆婆", "公公", "岳父", "岳母",
    "爸爸", "妈妈", "父亲", "母亲", "老爸", "老妈",
    "老公", "老婆", "丈夫", "妻子",
    "儿子", "女儿", "哥哥", "姐姐", "弟弟", "妹妹",
    "爸", "妈", "爹", "娘",
)
_CLEAR_RELATIVE_RE = re.compile(
    "|".join(sorted(_CLEAR_RELATIVE_TERMS, key=len, reverse=True))
)
# 这些不是报告上的姓名。空着不能当成本人。
_NOT_A_PATIENT_NAME = {
    "无", "未知", "未填", "没有", "不详", "空", "无名", "未识别", "未名",
    "本人", "自己", "我", "客户",
    "none", "null", "n/a", "na", "unknown",
}


def report_has_patient_name(extraction) -> bool:
    """图/OCR 上有没有可引用的姓名。空、占位、或「本人」都算没有。"""
    if extraction is None:
        return False
    if isinstance(extraction, dict):
        raw = extraction.get("patient_name") or ""
    else:
        raw = getattr(extraction, "patient_name", None) or ""
    name = re.sub(r"\s+", "", str(raw).strip())
    if not name or name.casefold() in _NOT_A_PATIENT_NAME:
        return False
    return True


# OCR 把亲属称呼粘在姓名后面（张雯爸爸）。不当成报告上的正式姓名念出来。
_KINSHIP_NICK_SUFFIX = re.compile(r"(?:父母|[爸妈亲])$")


def looks_like_kinship_nickname(name: Optional[str]) -> bool:
    """姓名本身是称呼，或尾巴是爸/妈/父母/亲。真名（张华斌）不是。"""
    text = re.sub(r"\s+", "", str(name or "").strip())
    if not text:
        return False
    if text in _CLEAR_RELATIVE_TERMS or text in {"父母", "亲人", "亲戚", "家人"}:
        return True
    return bool(_KINSHIP_NICK_SUFFIX.search(text))


def pending_identity_evidence(pending: dict | None) -> dict:
    """挂起包上的姓名/性别。用来判断「不是」之后有没有新的身份依据。"""
    pending = pending if isinstance(pending, dict) else {}
    mm = pending.get("mismatch") if isinstance(pending.get("mismatch"), dict) else {}
    payload = pending.get("payload") if isinstance(pending.get("payload"), dict) else {}
    report_name = mm.get("report_name")
    if report_name in (None, ""):
        report_name = payload.get("patient_name")
    report_gender = mm.get("report_gender") or payload.get("gender")
    return {
        "report_name": _norm_name(report_name) or "",
        "report_gender": _norm_gender(report_gender) or "",
    }


def same_identity_evidence(left: dict | None, right: dict | None) -> bool:
    if not isinstance(left, dict) or not isinstance(right, dict):
        return False
    return (
        (left.get("report_name") or "") == (right.get("report_name") or "")
        and (left.get("report_gender") or "") == (right.get("report_gender") or "")
    )


def same_soft_target(left: dict | None, right: dict | None) -> bool:
    """两位软候选是不是同一个人。有 id 就按 id，否则按姓名。"""
    if not isinstance(left, dict) or not isinstance(right, dict):
        return False
    lid, rid = left.get("relative_id"), right.get("relative_id")
    if lid not in (None, "") and rid not in (None, ""):
        try:
            return int(lid) == int(rid)
        except (TypeError, ValueError):
            return False
    lname = (left.get("name") or "").strip()
    rname = (right.get("name") or "").strip()
    return bool(lname) and lname == rname


def rejected_soft_blocks(pending: dict | None, candidate: dict | None) -> bool:
    """同一挂起、同一姓名/性别下，不再把用户否认过的亲属问回去。"""
    if not isinstance(pending, dict) or not isinstance(candidate, dict):
        return False
    rejected = pending.get("soft_rejected")
    if not isinstance(rejected, dict):
        return False
    if not same_soft_target(rejected, candidate):
        return False
    return same_identity_evidence(
        rejected.get("evidence"), pending_identity_evidence(pending))


def mismatch_from_pending(pending: dict | None) -> IdentityMismatch:
    """从挂起包还原核对对象。mismatch 缺姓名时用 payload 里的 OCR 名。"""
    pending = pending if isinstance(pending, dict) else {}
    mm = pending.get("mismatch") if isinstance(pending.get("mismatch"), dict) else {}
    payload = pending.get("payload") if isinstance(pending.get("payload"), dict) else {}
    report_name = mm.get("report_name")
    if report_name in (None, ""):
        report_name = payload.get("patient_name")
    report_gender = mm.get("report_gender") or payload.get("gender")
    report_age = mm.get("report_age")
    if report_age is None:
        report_age = payload.get("age")
    return IdentityMismatch(
        profile_age=mm.get("profile_age"),
        profile_gender=mm.get("profile_gender"),
        report_age=report_age,
        report_gender=report_gender,
        report_name=report_name,
        profile_name=mm.get("profile_name"),
        reasons=list(mm.get("reasons") or []),
    )


def _without_kinship_ocr_name(text: str, report_name: Optional[str]) -> str:
    """有软候选的问句里不出现称呼型 OCR 名。"""
    nick = str(report_name or "").strip()
    if nick and looks_like_kinship_nickname(nick) and nick in text:
        text = text.replace(nick, "")
    return text


def format_report_identity_prompt(
    mismatch: IdentityMismatch, *, candidate: str = "", two_dates: bool = False,
) -> str:
    """身份询问。有软候选时不把 VL 亲属昵称当报告姓名；没有时也不复读这种昵称。"""
    from shared.constants import service_messages as sm

    label = (candidate or "").strip()
    if two_dates and label:
        text = sm.LAB_IDENTITY_TWO_DATES_SOFT.format(candidate=label)
        return _without_kinship_ocr_name(text, mismatch.report_name)
    if two_dates:
        return sm.LAB_IDENTITY_TWO_DATES_ASK
    profile_who = mismatch.profile_who()
    if label:
        text = sm.REPORT_IDENTITY_SOFT_ASK.format(candidate=label)
        return _without_kinship_ocr_name(text, mismatch.report_name)
    if looks_like_kinship_nickname(mismatch.report_name):
        return sm.REPORT_IDENTITY_ASK_UNCLEAR.format(profile_who=profile_who)
    return sm.REPORT_IDENTITY_ASK.format(
        report_who=mismatch.report_who(),
        profile_who=profile_who,
    )


def clear_relative_address(texts) -> str | None:
    """近文里只出现一个明确亲属称呼时返回该称呼。多个或没有则 None，不猜。

    不读 [报告]/[图片] 行，避免从机器摘要里捡称呼。不发明姓名。
    """
    found: list[str] = []
    for text in texts or []:
        for line in (text or "").splitlines():
            line = line.strip()
            if not line or line.startswith(("[报告]", "[图片]", "[体检")):
                continue
            for match in _CLEAR_RELATIVE_RE.finditer(line):
                term = match.group(0)
                if term not in found:
                    found.append(term)
    if len(found) == 1:
        return found[0]
    return None


_BARE_YES = re.compile(
    r"^\s*(?:是的|是啊|是这位|就是这位|就是|确认|没错|对的|好的|可以|"
    r"是|对|嗯|行|好)[。!！~～吧呀啊]*\s*$"
)
_BARE_NO = re.compile(
    r"^\s*(?:不是的|不是|不对|不要|不用了|不用|算了|先不记|先不写|先不|"
    r"别记|不记)[。!！~～吧呀啊]*\s*$"
)
_SELF_ANSWER = re.compile(
    r"(我自己|我本人|是我的|是我(?![\u4e00-\u9fff])|"
    r"(?<![\u4e00-\u9fff])我的(?![\u4e00-\u9fff])|"
    r"^(?:是|对|嗯)?(?:我|自己|本人)(?:的)?[。!！~～吧呀啊]*$)"
)
_NOT_SELF = re.compile(r"不是我|不是本人|不是自己|不归我|不是这位")
_SPOKEN_NAME = re.compile(
    r"^(?:这是|是|记到|放到|给)?(?P<name>[\u4e00-\u9fff]{2,4}?)"
    r"(?:的)?(?:档案|报告)?[。!！~～吧呀啊]*$"
)
_FILLER_NAME = re.compile(r"^[嗯啊哦呀呢吧的了哈喔额呃]+$")
_NOT_A_SPOKEN_NAME = {
    "好的", "好好", "可以", "不行", "确认", "不是", "不对", "不知道",
    "这个", "那个", "什么", "谁的", "看看", "随便", "一下", "图片",
    "报告", "体成分", "体检", "没有", "无名", "本人", "自己", "我的",
    "是的", "对的", "不用", "不要", "算了", "先不", "亲戚", "家人",
    "亲属", "别人", "他人", "哪位", "今天", "昨天", "刚才", "现在",
    "小朋友", "小孩子", "家里人", "这位", "那位", "什么人", "体脂",
}


def _kinship_terms(text: str) -> list[str]:
    found: list[str] = []
    for match in _CLEAR_RELATIVE_RE.finditer(text or ""):
        term = match.group(0)
        if term not in found:
            found.append(term)
    return found


def _one_body_comp_clause(text: str, preselected: str) -> tuple[str, str | None] | None:
    """一句回答。("relative"|"named"|"self"|"reject", 称呼或姓名或 None)。说不清则 None。"""
    raw = (text or "").strip()
    if not raw:
        return None
    terms = _kinship_terms(raw)
    if len(terms) > 1:
        return None
    if len(terms) == 1:
        term = terms[0]
        if re.search(r"不是\s*" + re.escape(term), raw):
            return ("reject", None)
        return ("relative", term)
    if _NOT_SELF.search(raw):
        return ("reject", None)
    if _SELF_ANSWER.search(raw):
        return ("self", None)
    if _BARE_NO.match(raw):
        return ("reject", None)
    if _BARE_YES.match(raw):
        if preselected:
            return ("relative", preselected)
        return None
    named = _SPOKEN_NAME.match(raw)
    if named:
        name = named.group("name")
        if (name in _NOT_A_SPOKEN_NAME or name in _NOT_A_PATIENT_NAME
                or _FILLER_NAME.match(name)):
            return None
        if name in _CLEAR_RELATIVE_TERMS:
            return ("relative", name)
        return ("named", name)
    return None


def body_comp_owner_answer(
    text: str, preselected: str | None = None,
) -> tuple[str, str | None] | None:
    """无姓名体成分/体检图的下一句：确认预选称呼，或回答是谁。

    ("relative", 称呼) 客户说了亲属称呼，或在已问过某位时回复「是」。
    ("named", 姓名) 客户说出的姓名，不是系统编的。
    ("self", None) 客户说是本人。
    ("reject", None) 明确否认，且没有改口说是谁。
    None 没说清，调用方不写档案。

    多个称呼不猜。疑问句（是吗 / 是不是）不写成确认。
    """
    from shared.utils.confirm_intent import looks_like_question

    raw = (text or "").strip()
    if not raw or looks_like_question(raw) or "是不是" in raw:
        return None
    who = (preselected or "").strip()
    parts = [p.strip() for p in re.split(r"[，,。；;！!？?]+", raw) if p.strip()]
    if not parts:
        return None
    if len(parts) == 1:
        return _one_body_comp_clause(parts[0], who)
    return _one_body_comp_clause(parts[-1], who)


def resolve_report_subject(profile, relatives, extraction) -> SubjectDecision:
    """报告是谁的：对照本人（昵称/年龄/性别）和亲属档。

    唯一对上本人或某一亲属 → 归到该人。姓名唯一对上本人仍直接本人，不问。
    姓名、年龄、性别都说明是另一个人，且亲属档未满 → new_relative（调用方建档）。
    对上多人、姓名对不上但年龄性别又像本人、或信息不够 → ask，不猜。
    报告上没有姓名、年龄、性别 → ask（empty_identity）。确认前不记本人。
    「无 / 本人 / 未知」这类占位不算姓名。
    """
    display_name, report_age, report_gender = _report_bits(extraction)
    if not report_has_patient_name(extraction):
        display_name = None
    report_name = _norm_name(display_name)
    self_person = _person_from(profile, kind="self")
    rel_people = [_person_from(r, kind="relative") for r in (relatives or [])]
    if not report_name and report_age is None and not report_gender:
        return SubjectDecision(
            action="ask", ask_kind="empty_identity",
            name=None, age=None, gender=None)

    judged = []
    for person in [self_person, *rel_people]:
        hits, conflicts = _judge(person, report_name, report_age, report_gender)
        judged.append((person, hits, conflicts))

    def status(hits, conflicts) -> str:
        if conflicts:
            return "conflict"
        if hits:
            return "match"
        return "unknown"

    matches = [p for p, hits, conflicts in judged if status(hits, conflicts) == "match"]
    if len(matches) == 1:
        chosen = matches[0]
        if chosen["kind"] == "self":
            return SubjectDecision(
                action="self", name=display_name, age=report_age, gender=report_gender)
        return SubjectDecision(
            action="relative",
            relative_id=chosen["relative_id"],
            slot=chosen["slot"],
            name=chosen["display_name"] or display_name,
            age=chosen["age"] if chosen["age"] is not None else report_age,
            gender=chosen["gender"] or report_gender,
        )
    if len(matches) > 1:
        return _ask(
            self_person, display_name, report_age, report_gender,
            ["姓名/年龄/性别无法唯一对应到本人或某一亲属"], "ambiguous")

    name_locked = [
        p for p, hits, conflicts in judged if "name" in hits and conflicts
    ]
    if name_locked:
        return _ask(
            self_person, display_name, report_age, report_gender,
            ["姓名对得上，但年龄或性别和已有档案不一致"], "ambiguous")

    self_hits, self_conflicts = next(
        (hits, conflicts) for p, hits, conflicts in judged if p["kind"] == "self")
    relative_conflicts = any(
        conflicts for p, hits, conflicts in judged
        if p["kind"] == "relative" and conflicts
    )
    if _person_unknown(self_person) and not relative_conflicts:
        return SubjectDecision(
            action="self", name=display_name, age=report_age, gender=report_gender)
    if _person_unknown(self_person) and relative_conflicts:
        return _ask(
            self_person, display_name, report_age, report_gender,
            ["本人档案缺少姓名/年龄/性别，无法确认这份报告是谁的"], "ambiguous")

    if ("name" in self_conflicts and "age" not in self_conflicts
            and "gender" not in self_conflicts):
        left = self_person["display_name"] or "当前档案"
        right = display_name or "报告"
        decision = _ask(
            self_person, display_name, report_age, report_gender,
            [f"姓名 {left}≠{right}"], "name_mismatch")
        candidate = soft_relative_candidate(relatives, display_name, report_gender)
        if candidate:
            decision.soft_relative_id = candidate.get("relative_id")
            decision.soft_relative_name = candidate.get("name")
            decision.soft_relative_relation = candidate.get("relation")
        return decision

    clear_new = bool(
        self_person["name"] and report_name and self_person["name"] != report_name
        and ("age" in self_conflicts or "gender" in self_conflicts)
    )
    if clear_new:
        if len(rel_people) >= MAX_RELATIVES:
            return _ask(
                self_person, display_name, report_age, report_gender,
                ["亲属档已满 2 位"], "slots_full")
        return SubjectDecision(
            action="new_relative",
            name=display_name, age=report_age, gender=report_gender,
        )
    return _ask(
        self_person, display_name, report_age, report_gender,
        ["身份无法唯一确认"], "ambiguous")
