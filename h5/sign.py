"""H5 个人链接签名（S9 / S10）：external_userid + HMAC-SHA256 防篡改

密钥优先级：PROFILE_LINK_SECRET > WEWORK_SECRET。
生产环境缺密钥直接抛错拒绝启动（fail-closed）；仅显式设置
ALLOW_DEV_SECRET=true 时才允许开发兜底（会打 WARNING 日志）。
链接形如 /h5/profile?u=<external_userid>&sig=<签名前16位>。
"""
from __future__ import annotations

import hashlib
import hmac
import logging
import os
import re
import time
from urllib.parse import quote

logger = logging.getLogger("h5.sign")

DEV_FALLBACK_SECRET = "dev-only-secret"


def _allow_dev_secret() -> bool:
    return os.environ.get("ALLOW_DEV_SECRET", "").strip().lower() in (
        "1", "true", "yes", "on")


def _secret() -> bytes:
    secret = (os.environ.get("PROFILE_LINK_SECRET")
              or os.environ.get("WEWORK_SECRET"))
    if secret:
        return secret.strip().encode()
    if _allow_dev_secret():
        logger.warning(
            "H5 签名使用开发兜底密钥（ALLOW_DEV_SECRET=true），"
            "生产环境必须配置 PROFILE_LINK_SECRET")
        return DEV_FALLBACK_SECRET.encode()
    raise RuntimeError(
        "H5 签名密钥未配置：请设置 PROFILE_LINK_SECRET（或 WEWORK_SECRET）；"
        "仅开发调试可在显式设置 ALLOW_DEV_SECRET=true 后启动")


def ensure_signing_secret() -> None:
    """启动期调用：缺密钥直接抛错，阻止应用带 fail-open 配置上线。"""
    _secret()


def sign_uid(uid: str) -> str:
    return hmac.new(_secret(), uid.encode(), hashlib.sha256).hexdigest()[:16]


def verify_uid(uid: str, sig: str) -> bool:
    return hmac.compare_digest(sign_uid(uid), sig)


def profile_url(uid: str) -> str:
    base = os.environ.get("PUBLIC_BASE_URL", "http://127.0.0.1:8000").rstrip("/")
    return f"{base}/h5/profile?u={uid}&sig={sign_uid(uid)}"


def trend_url(uid: str, metric: str, since_iso: str, time_label: str,
              until_iso: str | None = None) -> str:
    """S10 趋势 H5 链接：u+sig 防篡改，metric/since/time_label 为查询条件。

    since 用 ISO 字符串透传（含时区），H5 端解析后按窗口取数。
    until 可选，同样是 ISO，窗口不含这个时刻。不传则开到现在，和原来的链接一样。
    """
    base = os.environ.get("PUBLIC_BASE_URL", "http://127.0.0.1:8000").rstrip("/")
    url = (f"{base}/h5/trend?u={uid}&sig={sign_uid(uid)}"
           f"&metric={quote(metric)}&since={quote(since_iso)}"
           f"&label={quote(time_label)}")
    if until_iso:
        url += f"&until={quote(until_iso)}"
    return url


def growth_url(uid: str, range_key: str = "plan") -> str:
    """成长曲线 H5：方案期 / 近30天等，含指标折线 + 依从日历。"""
    base = os.environ.get("PUBLIC_BASE_URL", "http://127.0.0.1:8000").rstrip("/")
    return (f"{base}/h5/growth?u={uid}&sig={sign_uid(uid)}"
            f"&range={quote(range_key or 'plan')}")


def me_url(uid: str) -> str:
    """个人健康本（只读一屏，ADR-005 自用）。"""
    base = os.environ.get("PUBLIC_BASE_URL", "http://127.0.0.1:8000").rstrip("/")
    return f"{base}/h5/me?u={uid}&sig={sign_uid(uid)}"


def export_url(uid: str) -> str:
    """客户导出本人数据。签名口径与健康本相同。"""
    base = os.environ.get("PUBLIC_BASE_URL", "http://127.0.0.1:8000").rstrip("/")
    return f"{base}/h5/export?u={uid}&sig={sign_uid(uid)}"


# 挂顾问链接必须把顾问 userid 写进 HMAC。只签客户时，&advisor= 可被改成
# 另一名白名单顾问，或不在 ADVISOR_USERIDS 里的 id。只签 uid 的旧链接一律拒绝。
_BIND_SIG_LEN = 32


def _bind_message(uid: str, advisor_userid: str) -> bytes | None:
    """签名原文绑定客户和顾问。分隔符不能出现在任一字段里。"""
    user = (uid or "").strip()
    advisor = (advisor_userid or "").strip()
    if not user or not advisor:
        return None
    if len(user) > 64 or len(advisor) > 64:
        return None
    if any(ch in user for ch in "\r\n|&") or any(ch in advisor for ch in "\r\n|&"):
        return None
    return f"h5-bind\n{user}\n{advisor}".encode()


def sign_bind(uid: str, advisor_userid: str) -> str:
    message = _bind_message(uid, advisor_userid)
    if message is None:
        raise ValueError("绑定链接缺少可签名的客户或顾问")
    return hmac.new(_secret(), message, hashlib.sha256).hexdigest()[:_BIND_SIG_LEN]


def verify_bind(uid: str, advisor_userid: str, sig: str) -> bool:
    """顾问与签名不一致、缺字段、超长或含分隔符时一律 False。"""
    message = _bind_message(uid, advisor_userid)
    token = str(sig or "")
    if message is None or not token:
        return False
    expected = hmac.new(_secret(), message, hashlib.sha256).hexdigest()[:_BIND_SIG_LEN]
    if len(token) != len(expected):
        return False
    return hmac.compare_digest(expected, token)


def bind_url(uid: str, advisor_userid: str) -> str:
    """挂顾问确认页。顾问 userid 与客户一起签名，改 advisor 即失效。"""
    advisor = (advisor_userid or "").strip()
    sig = sign_bind(uid, advisor)
    base = os.environ.get("PUBLIC_BASE_URL", "http://127.0.0.1:8000").rstrip("/")
    return (
        f"{base}/h5/bind?u={quote((uid or '').strip(), safe='')}"
        f"&sig={sig}&advisor={quote(advisor, safe='')}"
    )


# 两期对照页：默认 24 小时，签发时硬顶 72 小时。过期或签名不符一律拒绝。
LAB_COMPARE_TTL_DEFAULT = 24 * 3600
LAB_COMPARE_TTL_CAP = 72 * 3600
_LAB_COMPARE_SKEW = 120
_LAB_WHO = re.compile(r"^(?:self|r[1-9][0-9]{0,8})$")


def _lab_compare_ids(report_a, report_b) -> tuple[int, int] | None:
    try:
        left = int(report_a)
        right = int(report_b)
    except (TypeError, ValueError):
        return None
    if left <= 0 or right <= 0 or left == right:
        return None
    return tuple(sorted((left, right)))


def _lab_compare_message(uid: str, who: str, report_a, report_b, exp) -> bytes | None:
    """签名原文绑定客户、就诊人槽、两份报告和到期时间。不含姓名。"""
    user = (uid or "").strip()
    subject = (who or "").strip()
    if not user or any(ch in user for ch in "\r\n|&"):
        return None
    if not _LAB_WHO.match(subject):
        return None
    pair = _lab_compare_ids(report_a, report_b)
    if pair is None:
        return None
    try:
        expires = int(exp)
    except (TypeError, ValueError):
        return None
    if expires <= 0:
        return None
    low, high = pair
    return f"lab-compare\n{user}\n{subject}\n{low}\n{high}\n{expires}".encode()


def sign_lab_compare(uid: str, who: str, report_a, report_b, exp) -> str:
    message = _lab_compare_message(uid, who, report_a, report_b, exp)
    if message is None:
        raise ValueError("对照链接缺少可签名的客户、就诊人或报告")
    return hmac.new(_secret(), message, hashlib.sha256).hexdigest()[:32]


def verify_lab_compare(uid: str, who: str, report_a, report_b, exp, sig: str) -> bool:
    """失败一律 False：坏签、缺字段、过期、超过 72 小时硬顶。"""
    message = _lab_compare_message(uid, who, report_a, report_b, exp)
    token = str(sig or "")
    if message is None or not token:
        return False
    try:
        expires = int(exp)
    except (TypeError, ValueError):
        return False
    now = int(time.time())
    if expires <= now:
        return False
    if expires > now + LAB_COMPARE_TTL_CAP + _LAB_COMPARE_SKEW:
        return False
    expected = hmac.new(_secret(), message, hashlib.sha256).hexdigest()[:32]
    if len(token) != len(expected):
        return False
    return hmac.compare_digest(expected, token)


def lab_compare_url(
        uid: str, who: str, report_a, report_b, *,
        ttl_seconds: int | None = None,
) -> str:
    """持链接即可打开，不绑企微会话。查询串不放姓名。"""
    ttl = LAB_COMPARE_TTL_DEFAULT if ttl_seconds is None else int(ttl_seconds)
    if ttl <= 0:
        ttl = LAB_COMPARE_TTL_DEFAULT
    if ttl > LAB_COMPARE_TTL_CAP:
        ttl = LAB_COMPARE_TTL_CAP
    pair = _lab_compare_ids(report_a, report_b)
    if pair is None:
        raise ValueError("对照链接需要两份不同的报告")
    exp = int(time.time()) + ttl
    low, high = pair
    sig = sign_lab_compare(uid, who, low, high, exp)
    base = os.environ.get("PUBLIC_BASE_URL", "http://127.0.0.1:8000").rstrip("/")
    return (
        f"{base}/h5/lab-compare?u={quote(uid, safe='')}"
        f"&who={quote(who, safe='')}"
        f"&a={low}&b={high}&exp={exp}&sig={sig}"
    )
