"""H5 个人链接签名（S9 / S10）：external_userid + HMAC-SHA256 防篡改

密钥优先级：PROFILE_LINK_SECRET > WEWORK_SECRET > 开发兜底。
链接形如 /h5/profile?u=<external_userid>&sig=<签名前16位>。
"""
from __future__ import annotations

import hashlib
import hmac
import os
from urllib.parse import quote


def _secret() -> bytes:
    return (
        os.environ.get("PROFILE_LINK_SECRET")
        or os.environ.get("WEWORK_SECRET")
        or "dev-only-secret"
    ).encode()


def sign_uid(uid: str) -> str:
    return hmac.new(_secret(), uid.encode(), hashlib.sha256).hexdigest()[:16]


def verify_uid(uid: str, sig: str) -> bool:
    return hmac.compare_digest(sign_uid(uid), sig)


def profile_url(uid: str) -> str:
    base = os.environ.get("PUBLIC_BASE_URL", "http://127.0.0.1:8000").rstrip("/")
    return f"{base}/h5/profile?u={uid}&sig={sign_uid(uid)}"


def trend_url(uid: str, metric: str, since_iso: str, time_label: str) -> str:
    """S10 趋势 H5 链接：u+sig 防篡改，metric/since/time_label 为查询条件。

    since 用 ISO 字符串透传（含时区），H5 端解析后按窗口取数。
    """
    base = os.environ.get("PUBLIC_BASE_URL", "http://127.0.0.1:8000").rstrip("/")
    return (f"{base}/h5/trend?u={uid}&sig={sign_uid(uid)}"
            f"&metric={quote(metric)}&since={quote(since_iso)}"
            f"&label={quote(time_label)}")


def growth_url(uid: str, range_key: str = "plan") -> str:
    """成长曲线 H5：方案期 / 近30天等，含指标折线 + 依从日历。"""
    base = os.environ.get("PUBLIC_BASE_URL", "http://127.0.0.1:8000").rstrip("/")
    return (f"{base}/h5/growth?u={uid}&sig={sign_uid(uid)}"
            f"&range={quote(range_key or 'plan')}")


def me_url(uid: str) -> str:
    """个人健康本（只读一屏，ADR-005 自用）。"""
    base = os.environ.get("PUBLIC_BASE_URL", "http://127.0.0.1:8000").rstrip("/")
    return f"{base}/h5/me?u={uid}&sig={sign_uid(uid)}"


def bind_url(uid: str, advisor_userid: str) -> str:
    """挂顾问确认页：用户本人签名链接 + 顾问 ID。"""
    base = os.environ.get("PUBLIC_BASE_URL", "http://127.0.0.1:8000").rstrip("/")
    return (f"{base}/h5/bind?u={uid}&sig={sign_uid(uid)}"
            f"&advisor={quote(advisor_userid or '')}")
