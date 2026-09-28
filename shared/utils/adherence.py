"""方案依从：从自然语言里兜底识别「吃了/没吃」（理解层优先，本模块作代码兜底）"""
from __future__ import annotations

import re
from typing import Optional

from shared.schemas.understanding import AdherenceStatus

# 没吃优先（避免「没吃」被「吃」误伤）
_NO = re.compile(
    r"(没(有)?吃|忘记吃|漏吃|未吃|今天没|还没吃|忘了吃|没按时)")
_YES = re.compile(
    r"(吃了|已(经)?吃|按时吃|补剂.*吃|今天吃过|吃完了)")


def infer_adherence(text: str) -> Optional[AdherenceStatus]:
    """从原文推断依从；无法判断返回 None（不等于 unknown）。"""
    if not text or not text.strip():
        return None
    t = text.strip()
    # 明显是日常饮食而非补剂时，不推断（留给 diet）
    if re.search(r"(燕麦|米饭|面条|外卖|水果|蔬菜|早餐|午餐|晚餐)", t) and \
            not re.search(r"(补|鱼油|维|胶囊|片剂|方案|营养素)", t):
        if not re.search(r"^(吃了|没吃|忘记吃)[了啦啊呀！!。.~]*$", t):
            return None
    if _NO.search(t):
        return AdherenceStatus.NO
    if _YES.search(t):
        return AdherenceStatus.YES
    return None
