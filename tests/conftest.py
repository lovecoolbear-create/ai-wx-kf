"""测试默认不启用营养师隔离（避免本机 .env 的 ADVISOR_USERIDS 干扰）。

须 setenv 为空串（不能 delenv）：load_dotenv 只跳过「已存在」的键，
删掉后 init_db 会再从 .env 读回来。
"""
from __future__ import annotations

import pytest


@pytest.fixture(autouse=True)
def _disable_advisor_isolation(monkeypatch):
    monkeypatch.setenv("ADVISOR_USERIDS", "")


@pytest.fixture(autouse=True)
def _no_compare_media_grace(monkeypatch):
    """生产里「对比」会短等随后的图。测试默认不等，单独用例再打开。"""
    monkeypatch.setattr("gateway.pipeline.LAB_COMPARE_MEDIA_GRACE_S", 0.0)


@pytest.fixture(autouse=True)
def _test_signing_secret(monkeypatch):
    # P0-2 后 H5 签名缺密钥直接抛错；测试统一用固定测试密钥
    # （test_personal_h5 等自带 setenv 的不受影响）
    import os
    if not os.environ.get("PROFILE_LINK_SECRET"):
        monkeypatch.setenv("PROFILE_LINK_SECRET", "test-only-secret")
