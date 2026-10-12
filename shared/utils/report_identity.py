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
    档案缺年龄/性别，或报告两边身份字段都空 → 不拦（走本人预填）。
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
