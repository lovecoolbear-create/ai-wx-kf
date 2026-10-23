"""企业微信会话存档 Finance SDK 封装（A-PR1 骨架）。

.so 留在服务器，路径来自 WEWORK_FINANCE_SDK_PATH，本仓库不提交二进制。
加载时只解析符号，不调用。

C API（A-PR1 不调用 GetChatData / Init / DecryptData）：
    NewSdk, Init, GetChatData, DecryptData, DestroySdk

GetChatData 的原生调用不在本模块出现。开关关闭时 get_chat_data 在接触
已加载库之前就返回。开关即使被打开，A-PR1 仍拒绝真拉取（A-PR2 阻塞）。
"""
from __future__ import annotations

from typing import Any, Callable

from gateway.archive.finance_config import ArchiveFinanceConfig

# 加载时允许解析的符号。故意不含 GetChatData。
_LOAD_SYMBOLS = (
    "NewSdk",
    "Init",
    "DestroySdk",
    "NewSlice",
    "FreeSlice",
    "GetContentFromSlice",
    "DecryptData",
)


class FinanceSdkError(RuntimeError):
    """SDK 封装错误。"""


class FinanceSdkNotConfigured(FinanceSdkError):
    """没有 .so 路径，拒绝加载。"""


class ArchivePullDisabled(FinanceSdkError):
    """ARCHIVE_PULL_ENABLED 关闭。此时不得调用 GetChatData。"""


class LivePullBlocked(FinanceSdkError):
    """A-PR1 不执行真拉取。A-PR2 仍阻塞。"""


Loader = Callable[[str], Any]


def _default_loader(path: str) -> Any:
    import ctypes

    return ctypes.CDLL(path)


class FinanceSdk:
    """对 libWeWorkFinanceSdk 的薄封装。应用启动不会调用 load 或 get_chat_data。"""

    def __init__(
        self,
        config: ArchiveFinanceConfig,
        loader: Loader | None = None,
    ) -> None:
        self.config = config
        self._loader = loader or _default_loader
        self._lib: Any = None
        self.loaded_path: str = ""

    def load(self) -> "FinanceSdk":
        """按配置路径加载 .so。不调用 NewSdk / Init / GetChatData / DecryptData。"""
        path = (self.config.sdk_path or "").strip()
        if not path:
            raise FinanceSdkNotConfigured(
                "WEWORK_FINANCE_SDK_PATH is empty; do not vendor the .so in git"
            )
        lowered = path.lower()
        if lowered.endswith((".pem", ".key")) or "BEGIN " in path.upper():
            raise FinanceSdkError("refusing to load key material as the Finance SDK")
        lib = self._loader(path)
        missing = [name for name in _LOAD_SYMBOLS if not hasattr(lib, name)]
        if missing:
            raise FinanceSdkError(
                "Finance SDK is missing symbols: " + ", ".join(missing)
            )
        # 不解析、不调用 GetChatData。
        self._lib = lib
        self.loaded_path = path
        return self

    def init(self, corpid: str, secret: str) -> None:
        """生产 Init 不在 A-PR1 执行。参数不记录。"""
        del corpid, secret
        raise LivePullBlocked("A-PR1 does not call Finance SDK Init; A-PR2 is blocked")

    def get_chat_data(
        self,
        seq: int,
        limit: int = 100,
        *,
        proxy: str = "",
        passwd: str = "",
        timeout: int = 10,
    ) -> None:
        """GetChatData 入口。关闭时不接触 _lib。打开时仍拒绝真拉取。"""
        del seq, limit, proxy, passwd, timeout
        if not self.config.pull_enabled:
            raise ArchivePullDisabled(
                "ARCHIVE_PULL_ENABLED is false; GetChatData was not called"
            )
        raise LivePullBlocked(
            "A-PR2 blocked: A-PR1 does not call GetChatData"
        )

    def decrypt_data(self, encrypt_key: str, encrypt_msg: str) -> None:
        """原生 DecryptData 会解出真实会话正文。A-PR1 不调用。

        fixture 走 gateway.archive.fixture_crypto.decrypt_fixture。
        """
        del encrypt_key, encrypt_msg
        raise LivePullBlocked(
            "A-PR1 does not call Finance SDK DecryptData; fixtures use decrypt_fixture"
        )

    def destroy(self) -> None:
        """未 Init 就没有需要销毁的句柄。"""
        self._lib = None
        self.loaded_path = ""
