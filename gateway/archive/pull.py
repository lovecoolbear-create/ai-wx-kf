"""拉取门闩。A-PR1 在这里停住，不调用 GetChatData。

attempt_pull 接受 sdk 参数，是为了让测试把假 SDK 递进来并确认没被使用。
应用启动只打 describe_gate，不调用 attempt_pull。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from gateway.archive.finance_config import ArchiveFinanceConfig


@dataclass(frozen=True)
class PullAttempt:
    enabled: bool
    get_chat_data_called: bool
    status: str
    reason: str


def describe_gate(config: ArchiveFinanceConfig) -> str:
    """给启动日志用。不含 secret、私钥路径或 .so 路径。"""
    secret_state = "set" if config.secret else "empty"
    sdk_state = "set" if config.sdk_path else "empty"
    if not config.pull_enabled:
        return (
            "ARCHIVE_PULL_ENABLED=false; GetChatData not called; "
            f"archive_secret={secret_state}; sdk_path={sdk_state}; A-PR2 blocked"
        )
    return (
        "ARCHIVE_PULL_ENABLED=true; live GetChatData still blocked (A-PR2); "
        f"archive_secret={secret_state}; sdk_path={sdk_state}"
    )


def attempt_pull(config: ArchiveFinanceConfig, sdk: Any = None) -> PullAttempt:
    """开关关闭：直接跳过。开关打开：仍然不碰 sdk。"""
    del sdk
    if not config.pull_enabled:
        return PullAttempt(
            enabled=False,
            get_chat_data_called=False,
            status="skipped",
            reason="ARCHIVE_PULL_ENABLED=false",
        )
    return PullAttempt(
        enabled=True,
        get_chat_data_called=False,
        status="blocked",
        reason="A-PR2 blocked: live GetChatData is not wired",
    )
