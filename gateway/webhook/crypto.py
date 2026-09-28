"""企业微信回调加解密（微信客服 qyapi kf 体系，WXBizMsgCrypt 协议）

协议要点（企业微信官方回调加解密方案）：
- msg_signature = SHA1(sort(token, timestamp, nonce, encrypt_msg))
- 加密体 = AES-256-CBC(key=Base64Decode(EncodingAESKey + "="), iv=key[:16])
- 明文结构 = 16 字节随机串 + 4 字节网络序消息长度 + 消息 + receiveid

仅依赖 pycryptodome，不引入企业微信 SDK（官方 SDK 年久失修）。
"""
from __future__ import annotations

import base64
import hashlib
import struct

from Crypto.Cipher import AES


class WXBizMsgCryptError(Exception):
    pass


class WXBizMsgCrypt:
    def __init__(self, token: str, encoding_aes_key: str, receiveid: str):
        self.token = token
        self.receiveid = receiveid
        try:
            self.key = base64.b64decode(encoding_aes_key + "=")
        except Exception as e:
            raise WXBizMsgCryptError(f"EncodingAESKey 非法: {e}") from e
        if len(self.key) != 32:
            raise WXBizMsgCryptError("EncodingAESKey 解码后必须为 32 字节")

    # ---- 签名 ----

    def _signature(self, timestamp: str, nonce: str, encrypt_msg: str) -> str:
        parts = sorted([self.token, timestamp, nonce, encrypt_msg])
        return hashlib.sha1("".join(parts).encode("utf-8")).hexdigest()

    def verify_signature(self, msg_signature: str, timestamp: str, nonce: str, encrypt_msg: str) -> None:
        if self._signature(timestamp, nonce, encrypt_msg) != msg_signature:
            raise WXBizMsgCryptError("msg_signature 校验失败")

    # ---- 解密（回调消息）----

    def decrypt(self, encrypt_msg: str) -> str:
        try:
            cipher = AES.new(self.key, AES.MODE_CBC, self.key[:16])
            plain = cipher.decrypt(base64.b64decode(encrypt_msg))
        except Exception as e:
            raise WXBizMsgCryptError(f"AES 解密失败: {e}") from e
        # PKCS7 去填充
        pad = plain[-1]
        if pad < 1 or pad > 32:
            raise WXBizMsgCryptError("PKCS7 填充非法")
        plain = plain[:-pad]
        # 结构：16 随机 + 4 长度 + 消息 + receiveid
        msg_len = struct.unpack(">I", plain[16:20])[0]
        msg = plain[20:20 + msg_len]
        receiveid = plain[20 + msg_len:].decode("utf-8", errors="replace")
        if receiveid != self.receiveid:
            raise WXBizMsgCryptError(f"receiveid 不匹配: {receiveid!r}")
        return msg.decode("utf-8")

    # ---- 加密（被动回复，如需）----

    def encrypt(self, msg: str, nonce: str = "") -> str:
        import os
        raw = os.urandom(16) + struct.pack(">I", len(msg.encode())) + msg.encode() + self.receiveid.encode()
        # PKCS7 填充至 32 倍数
        pad = 32 - (len(raw) % 32)
        raw += bytes([pad]) * pad
        cipher = AES.new(self.key, AES.MODE_CBC, self.key[:16])
        return base64.b64encode(cipher.encrypt(raw)).decode()

    # ---- 回调 URL 验证（GET echostr）----

    def verify_url(self, msg_signature: str, timestamp: str, nonce: str, echostr: str) -> str:
        self.verify_signature(msg_signature, timestamp, nonce, echostr)
        return self.decrypt(echostr)
