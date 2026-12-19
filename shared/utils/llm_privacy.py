"""发给通义千问前去掉姓名、证件号等身份标识，只留服务必要字段。"""
from __future__ import annotations

import json
import re
from typing import Any

_DROP_KEYS = {
    "nickname", "name", "patient_name", "profile_name", "report_name",
    "real_name", "client_name", "id_card", "id_number", "idcard",
    "identity_no", "phone", "mobile", "telephone", "external_userid",
    "open_kfid", "wecom_userid", "unionid", "openid",
}

# 18 位身份证，或 15 位旧号。避免误伤普通指标数字。
_ID_CARD = re.compile(r"(?<!\d)(\d{17}[\dXx]|\d{15})(?!\d)")
_PHONE = re.compile(r"(?<!\d)(1[3-9]\d{9})(?!\d)")


def _scrub_text(text: str) -> str:
    blob = _ID_CARD.sub("[证件号已省略]", text or "")
    return _PHONE.sub("[手机号已省略]", blob)


def sanitize_for_llm(value: Any) -> Any:
    """递归去掉身份字段，并擦掉文本里的证件号、手机号。"""
    if isinstance(value, dict):
        out = {}
        for key, item in value.items():
            if str(key).strip().lower() in _DROP_KEYS:
                continue
            if str(key).strip().lower() == "client_id":
                # 理解层曾把企微 external_userid 放进 client_id，不传给模型。
                continue
            out[key] = sanitize_for_llm(item)
        return out
    if isinstance(value, list):
        return [sanitize_for_llm(item) for item in value]
    if isinstance(value, str):
        return _scrub_text(value)
    return value


def dumps_for_llm(value: Any) -> str:
    return json.dumps(sanitize_for_llm(value), ensure_ascii=False)


def payload_has_identity(value: Any) -> bool:
    """测试用：payload 里是否还留着身份字段或证件号。"""
    blob = json.dumps(value, ensure_ascii=False) if not isinstance(value, str) else value
    lowered = blob.lower()
    for key in _DROP_KEYS:
        if f'"{key}"' in lowered:
            return True
    if _ID_CARD.search(blob) or _PHONE.search(blob):
        return True
    return False
