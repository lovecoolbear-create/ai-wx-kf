"""日志脱敏：URL 查询串里的 corpsecret / access_token / sig 等不落日志。

2026-10-12 线上：httpx 在 INFO 打「HTTP Request: GET https://qyapi…/gettoken?corpid=…&corpsecret=…」
和带 access_token 的 sync_msg/send_msg/media 请求，进 journald 明文保存。

两层：
1. httpx / httpcore logger 调到 WARNING（正常请求行不再打印）；
2. LogRecord 工厂对 msg 与每个 arg 做查询参数脱敏（任何 logger、任何 handler 都生效，
   包括 uvicorn.access 的 GET /h5/me?u=…&sig=…）。逐个替换 arg 而不是拼成字符串，
   uvicorn 的 AccessFormatter 依赖 record.args 元组结构。
"""
from __future__ import annotations

import logging
import re

_SECRET_KEYS = (
    "corpsecret", "access_token", "secret", "sig", "t", "token", "key",
    "api_key", "apikey", "password",
    # OAuth 一次性 code，不能进 access log
    "code",
)
_QS_RE = re.compile(
    r"(?P<k>[?&](?:" + "|".join(_SECRET_KEYS) + r")=)[^&\s\"'#<>]+",
    re.IGNORECASE,
)
# 模板（record.msg）里「?t=%s」的 %s 是占位符，不能吃掉，否则 msg % args 会崩
_QS_TMPL_RE = re.compile(
    r"(?P<k>[?&](?:" + "|".join(_SECRET_KEYS) + r")=)"
    r"(?!%(?:\([^)]*\))?[-#0 +]*\d*(?:\.\d+)?[sdrifxXoeEgGc])[^&\s\"'#<>]+",
    re.IGNORECASE,
)
_NOISY = ("httpx", "httpcore")
_INSTALLED = False


def redact(text: str) -> str:
    if not text or "=" not in text:
        return text
    return _QS_RE.sub(lambda m: m.group("k") + "***", text)


def redact_template(text: str) -> str:
    if not text or "=" not in text:
        return text
    return _QS_TMPL_RE.sub(lambda m: m.group("k") + "***", text)


_PLACEHOLDER = re.compile(r"%(?:\([^)]*\))?[-#0 +]*\d*(?:\.\d+)?[sdrifxXoeEgGc%]")
_KEY_THEN_PH = re.compile(
    r"[?&](?:" + "|".join(_SECRET_KEYS) + r")=(?=%(?:\([^)]*\))?[-#0 +]*\d*(?:\.\d+)?[sdrifxXoeEgGc])",
    re.IGNORECASE,
)


def _secret_arg_slots(template: str) -> set[int]:
    """模板里紧跟在 secret 键后面的 %s 是第几个参数（%% 不计数）。"""
    slots: set[int] = set()
    starts = {m.end() for m in _KEY_THEN_PH.finditer(template or "")}
    idx = 0
    for m in _PLACEHOLDER.finditer(template or ""):
        if m.group(0) == "%%":
            continue
        if m.start() in starts:
            slots.add(idx)
        idx += 1
    return slots


def _redact_arg(x):
    if x is None or isinstance(x, (int, float, bool, bytes)):
        return x
    if isinstance(x, str):
        return redact(x)
    s = str(x)  # httpx.URL 等对象
    r = redact(s)
    return r if r != s else x


def install_log_redaction() -> None:
    """幂等。进程启动最早调用即可（uvicorn 之后建的 handler 同样生效）。"""
    global _INSTALLED
    for name in _NOISY:
        logging.getLogger(name).setLevel(logging.WARNING)
    if _INSTALLED:
        return
    base = logging.getLogRecordFactory()

    def factory(*args, **kwargs):
        rec = base(*args, **kwargs)
        try:
            if isinstance(rec.msg, str):
                rec.msg = (redact_template(rec.msg) if rec.args
                           else redact(rec.msg))
            a = rec.args
            if isinstance(a, tuple) and a:
                slots = _secret_arg_slots(rec.msg) if isinstance(rec.msg, str) else set()
                rec.args = tuple(
                    "***" if i in slots else _redact_arg(x) for i, x in enumerate(a))
            elif isinstance(a, dict) and a:
                rec.args = {k: _redact_arg(v) for k, v in a.items()}
        except Exception:  # 脱敏绝不能让日志本身崩
            pass
        return rec

    logging.setLogRecordFactory(factory)
    _INSTALLED = True
