"""回调加解密测试：构造合法密钥做加解密往返 + 签名验证"""
import base64
import os

import pytest

from gateway.webhook.crypto import WXBizMsgCrypt, WXBizMsgCryptError


def make_crypt():
    key = base64.b64encode(os.urandom(32)).decode()[:43]  # 43 字符模拟 EncodingAESKey
    return WXBizMsgCrypt(token="testtoken123", encoding_aes_key=key, receiveid="ww_test_corpid")


def test_encrypt_decrypt_roundtrip():
    crypt = make_crypt()
    plain = "<xml><MsgType><![CDATA[event]]></MsgType></xml>"
    encrypted = crypt.encrypt(plain)
    assert crypt.decrypt(encrypted) == plain


def test_signature_verify_ok():
    crypt = make_crypt()
    encrypted = crypt.encrypt("hello")
    sig = crypt._signature("1234567890", "nonce123", encrypted)
    crypt.verify_signature(sig, "1234567890", "nonce123", encrypted)  # 不抛异常即通过


def test_signature_tampered_rejected():
    crypt = make_crypt()
    encrypted = crypt.encrypt("hello")
    with pytest.raises(WXBizMsgCryptError):
        crypt.verify_signature("badsignature", "1234567890", "nonce123", encrypted)


def test_wrong_receiveid_rejected():
    crypt = make_crypt()
    other = WXBizMsgCrypt(crypt.token, base64.b64encode(crypt.key).decode()[:43], "ww_other_corp")
    encrypted = other.encrypt("hello")
    with pytest.raises(WXBizMsgCryptError):
        crypt.decrypt(encrypted)


def test_bad_aes_key_rejected():
    with pytest.raises(WXBizMsgCryptError):
        WXBizMsgCrypt("t", "too_short_key", "ww_x")


def test_verify_url_roundtrip():
    crypt = make_crypt()
    echostr = crypt.encrypt("echo_challenge_string")
    sig = crypt._signature("111", "nnn", echostr)
    assert crypt.verify_url(sig, "111", "nnn", echostr) == "echo_challenge_string"
