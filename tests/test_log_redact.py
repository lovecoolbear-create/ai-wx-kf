"""日志脱敏：corpsecret / access_token / sig 不得出现在任何日志输出里。离线。"""
from __future__ import annotations

import io
import logging

import httpx
import pytest

from shared.utils import log_redact
from shared.utils.log_redact import install_log_redaction, redact

SECRET = "FpxkgqcEcryHLUL3lsbnTESTSECRETzz"
TOKEN = "gx5YsSGG9RWLw_5LTESTTOKENabc-123"


@pytest.fixture()
def capture():
    install_log_redaction()
    buf = io.StringIO()
    h = logging.StreamHandler(buf)
    h.setFormatter(logging.Formatter("%(name)s %(levelname)s %(message)s"))
    root = logging.getLogger()
    old_level = root.level
    root.addHandler(h)
    root.setLevel(logging.DEBUG)
    yield buf
    root.removeHandler(h)
    root.setLevel(old_level)


def test_redact_query_values_only():
    url = (f"https://qyapi.weixin.qq.com/cgi-bin/gettoken?corpid=ww078e&corpsecret={SECRET}")
    out = redact(url)
    assert SECRET not in out and "corpsecret=***" in out and "corpid=ww078e" in out
    assert redact(f"/cgi-bin/kf/sync_msg?access_token={TOKEN}") == "/cgi-bin/kf/sync_msg?access_token=***"
    assert "sig=***" in redact("/h5/me?u=wm2jKz&sig=10a5e2020aa8191a")
    # 回调签名参数与普通文本不误伤
    cb = "/wecom/kf/callback?msg_signature=d401&timestamp=17917&nonce=179"
    assert redact(cb) == cb
    oauth = "/auth/wecom/callback?code=one-time-code&state=abc"
    assert "one-time-code" not in redact(oauth) and "code=***" in redact(oauth)
    assert redact("客户消息: 我今天体重70公斤") == "客户消息: 我今天体重70公斤"


def test_httpx_loggers_quiet_and_url_objects_redacted(capture):
    assert logging.getLogger("httpx").getEffectiveLevel() >= logging.WARNING
    assert logging.getLogger("httpcore").getEffectiveLevel() >= logging.WARNING
    # 即便有人把 httpx 调回 INFO，URL 对象参数也会脱敏
    lg = logging.getLogger("httpx")
    lg.setLevel(logging.INFO)
    try:
        url = httpx.URL(f"https://qyapi.weixin.qq.com/cgi-bin/gettoken?corpid=ww&corpsecret={SECRET}")
        lg.info('HTTP Request: %s %s "%s %d %s"', "GET", url, "HTTP/1.1", 200, "OK")
        url2 = httpx.URL(f"https://qyapi.weixin.qq.com/cgi-bin/kf/send_msg?access_token={TOKEN}")
        lg.info("HTTP Request: %s %s", "POST", url2)
    finally:
        install_log_redaction()  # 复位为 WARNING
    out = capture.getvalue()
    assert SECRET not in out and TOKEN not in out
    assert "corpsecret=***" in out and "access_token=***" in out


def test_uvicorn_access_style_args_keep_tuple(capture):
    lg = logging.getLogger("uvicorn.access")
    lg.setLevel(logging.INFO)
    lg.info('%s - "%s %s HTTP/%s" %d', "1.2.3.4:0", "GET",
            "/h5/me?u=wm2jKzSw&sig=10a5e2020aa8191a", "1.1", 200)
    out = capture.getvalue()
    assert "10a5e2020aa8191a" not in out and "sig=***" in out and " 200" in out


def test_plain_message_with_secret_in_msg(capture):
    logging.getLogger("gateway").info(f"debug url /gettoken?corpsecret={SECRET}")
    assert SECRET not in capture.getvalue()


def test_install_idempotent():
    f1 = logging.getLogRecordFactory()
    install_log_redaction()
    assert logging.getLogRecordFactory() is f1
    assert log_redact._INSTALLED


def test_template_placeholder_not_eaten(capture):
    """「?t=%s」模板 + 参数：不得因脱敏把 %s 吃掉导致格式化崩溃；值仍脱敏。"""
    lg = logging.getLogger("gateway")
    lg.info("工作台地址: /workbench/alerts?t=%s", "k5Li…LhfO")
    lg.info("侧边栏: /sidebar?t=%s&u=%s", "realtokenvalue123", "<uid>")
    lg.info("链接 %s", "/h5/me?u=wm2j&sig=10a5e2020aa8191a")
    out = capture.getvalue()
    assert "TypeError" not in out
    assert "/workbench/alerts?t=***" in out
    assert "realtokenvalue123" not in out and "10a5e2020aa8191a" not in out
