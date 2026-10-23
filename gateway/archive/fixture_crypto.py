"""fixture 专用的假加密。不能解开企业微信真实会话。

信封必须带 magic=ai-wx-kf-archive-fixture-v1。出现 encrypt_chat_msg /
encrypt_random_key / publickey_ver 一律拒绝，避免把真会话当 fixture 落盘。
算法是测试用 XOR，不是 RSA，也不是 Finance SDK DecryptData。
"""
from __future__ import annotations

import base64
import json
from typing import Any

FIXTURE_MAGIC = "ai-wx-kf-archive-fixture-v1"
FIXTURE_ALG = "fixture-xor-v1"

_BANNED_KEYS = frozenset({
    "encrypt_chat_msg",
    "encrypt_random_key",
    "publickey_ver",
})


class FixtureRejected(ValueError):
    """不是 fixture，或形状像真会话。"""


def _contains_banned(obj: Any) -> bool:
    if isinstance(obj, dict):
        if any(key in _BANNED_KEYS for key in obj):
            return True
        return any(_contains_banned(value) for value in obj.values())
    if isinstance(obj, list):
        return any(_contains_banned(item) for item in obj)
    return False


def _xor(data: bytes, key: bytes) -> bytes:
    if not key:
        raise FixtureRejected("fixture key is empty")
    return bytes(byte ^ key[i % len(key)] for i, byte in enumerate(data))


def seal_fixture(plaintext: dict, *, key: bytes) -> bytes:
    """测试用。plaintext 必须自标 fixture=true 且 source=fixture。"""
    if not isinstance(plaintext, dict):
        raise FixtureRejected("fixture plaintext must be an object")
    if plaintext.get("fixture") is not True or plaintext.get("source") != "fixture":
        raise FixtureRejected("fixture plaintext must set fixture=true and source=fixture")
    if _contains_banned(plaintext):
        raise FixtureRejected("refusing production-shaped chat fields")
    raw = json.dumps(plaintext, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    body = base64.b64encode(_xor(raw, key)).decode("ascii")
    envelope = {"magic": FIXTURE_MAGIC, "alg": FIXTURE_ALG, "body": body}
    return json.dumps(envelope, ensure_ascii=False).encode("utf-8")


def decrypt_fixture(blob: bytes, *, key: bytes) -> dict:
    """只解开本仓库的 fixture 信封。不调用 Finance SDK。"""
    try:
        envelope = json.loads(blob.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise FixtureRejected("not a fixture envelope") from exc
    if not isinstance(envelope, dict):
        raise FixtureRejected("not a fixture envelope")
    if _contains_banned(envelope):
        raise FixtureRejected("refusing production-shaped chat payload")
    if envelope.get("magic") != FIXTURE_MAGIC or envelope.get("alg") != FIXTURE_ALG:
        raise FixtureRejected("not a fixture envelope")
    try:
        raw = _xor(base64.b64decode(envelope["body"]), key)
        plaintext = json.loads(raw.decode("utf-8"))
    except (KeyError, ValueError, json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise FixtureRejected("fixture body cannot be opened") from exc
    if not isinstance(plaintext, dict):
        raise FixtureRejected("fixture plaintext must be an object")
    if plaintext.get("fixture") is not True or plaintext.get("source") != "fixture":
        raise FixtureRejected("opened payload is not marked as a fixture")
    if _contains_banned(plaintext):
        raise FixtureRejected("refusing production-shaped chat fields")
    return plaintext
