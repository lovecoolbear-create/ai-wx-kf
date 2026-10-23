"""会话存档 Finance SDK 配置。只读环境变量，不读 PEM 文件，不拉消息。

Jack 合规备忘（A-PR1）硬规则：
- 配置来自空占位 WEWORK_ARCHIVE_* / ARCHIVE_PULL_ENABLED，默认关闭。
- 私钥只允许文件路径。环境变量里出现 PEM 正文则丢弃，不保存、不写日志。
- seq 路径不得指向客服游标 .kf_cursor.json。
- 本模块不调用 GetChatData，不打开密钥文件。
"""
from __future__ import annotations

import os
from dataclasses import dataclass

from shared.config.settings import load_dotenv

_TRUE = frozenset({"1", "true", "yes", "on"})


class ArchiveConfigError(ValueError):
    """配置形状不合法（调用方在显式校验时抛出）。"""


def pull_enabled_from_env() -> bool:
    """缺省、空串、false 都是关闭。只有 1/true/yes/on 才算打开。"""
    raw = os.environ.get("ARCHIVE_PULL_ENABLED")
    if raw is None:
        return False
    return raw.strip().lower() in _TRUE


def _inline_pem(value: str) -> bool:
    text = value.upper()
    return "BEGIN " in text and "PRIVATE KEY" in text


def _is_kf_cursor(path: str) -> bool:
    name = path.replace("\\", "/").rstrip("/").split("/")[-1]
    return name in {".kf_cursor.json", "kf_cursor.json"}


@dataclass(frozen=True, repr=False)
class ArchiveFinanceConfig:
    """空配置也能构造。secret 只留在内存，repr 不包含原值。"""

    secret: str = ""
    rsa_private_key_path: str = ""
    seq_path: str = ""
    sdk_path: str = ""
    pull_enabled: bool = False
    rsa_rejected_reason: str = ""
    seq_rejected_reason: str = ""

    def __repr__(self) -> str:
        return (
            "ArchiveFinanceConfig("
            f"secret_configured={bool(self.secret)}, "
            f"rsa_path_configured={bool(self.rsa_private_key_path)}, "
            f"seq_path_configured={bool(self.seq_path)}, "
            f"sdk_path_configured={bool(self.sdk_path)}, "
            f"pull_enabled={self.pull_enabled}, "
            f"rsa_rejected_reason={self.rsa_rejected_reason!r}, "
            f"seq_rejected_reason={self.seq_rejected_reason!r})"
        )

    @classmethod
    def from_env(cls) -> "ArchiveFinanceConfig":
        """读取 .env.example 里的空占位。不打开 RSA 文件，不创建 seq 文件。"""
        load_dotenv()
        secret = os.environ.get("WEWORK_ARCHIVE_SECRET", "").strip()
        rsa_raw = os.environ.get("WEWORK_ARCHIVE_RSA_PRIVATE_KEY_PATH", "").strip()
        seq_raw = os.environ.get("WEWORK_ARCHIVE_SEQ_PATH", "").strip()
        sdk_path = os.environ.get("WEWORK_FINANCE_SDK_PATH", "").strip()

        rsa_path = rsa_raw
        rsa_rejected = ""
        if _inline_pem(rsa_raw) or _inline_pem(secret):
            # 正文进了环境变量：丢掉，避免被日志或后续调用带走。
            rsa_path = ""
            secret = "" if _inline_pem(secret) else secret
            rsa_rejected = "inline_pem"
        elif rsa_raw.lower().startswith("-----"):
            rsa_path = ""
            rsa_rejected = "inline_pem"

        seq_path = seq_raw
        seq_rejected = ""
        if seq_raw and _is_kf_cursor(seq_raw):
            seq_path = ""
            seq_rejected = "kf_cursor"

        if sdk_path and (_inline_pem(sdk_path) or sdk_path.lower().endswith((".pem", ".key"))):
            sdk_path = ""

        return cls(
            secret=secret,
            rsa_private_key_path=rsa_path,
            seq_path=seq_path,
            sdk_path=sdk_path,
            pull_enabled=pull_enabled_from_env(),
            rsa_rejected_reason=rsa_rejected,
            seq_rejected_reason=seq_rejected,
        )
