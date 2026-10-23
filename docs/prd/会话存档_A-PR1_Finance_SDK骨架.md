# 会话存档 A-PR1 · Finance SDK 骨架

> 状态：骨架已落地，**真拉取未开始**。A-PR2 仍阻塞。  
> 约束：Jack 合规备忘对 A-PR1 的硬规则（见下）。不购买席位，不打开线上拉取。

## 这一支做了什么

- `gateway/archive/finance_sdk.py`：Finance SDK 加载封装。`.so` 路径读 `WEWORK_FINANCE_SDK_PATH`，库放在服务器上，仓库不提交二进制。
- `gateway/archive/finance_config.py`：读取 `.env.example` 里的空占位 `WEWORK_ARCHIVE_SECRET`、`WEWORK_ARCHIVE_RSA_PRIVATE_KEY_PATH`、`WEWORK_ARCHIVE_SEQ_PATH`。不打开 PEM 文件。环境变量里若是 PEM 正文，直接丢弃。
- `ARCHIVE_PULL_ENABLED` 默认 `false`。关闭时 `get_chat_data` 在接触已加载库之前就停止，**不会调用 GetChatData**。
- 开关即便被设成 true，这一支仍然拒绝真拉取（`LivePullBlocked`）。应用启动不调用 `load` / `Init` / `GetChatData`。
- fixture 假加密只写入 `shadow/pending/archive/`。不写 `ArchiveMessage`，不写 `message_log` / `health_record` / `profile_pending`，不进客服 `send_msg`。

## Jack 备忘硬规则（本 PR 遵守）

允许：

- Finance SDK 依赖与封装（加载路径以后放服务器；不提交 `.so`，不提交密钥）
- 读取 `.env.example` 里已有的空占位 `WEWORK_ARCHIVE_*`
- fixture 解密 / 假加密载荷，只写到不能触发客服自动回复的 `shadow/pending/archive`
- 功能开关默认关闭（`ARCHIVE_PULL_ENABLED=false`）；关闭时绝不调用 GetChatData
- 只用 fixture 的单元测试
- 文档标明 A-PR2 仍阻塞

禁止：

- 生产环境调用 GetChatData
- 把真实企微消息正文写入 `ArchiveMessage` 或客服在用的生产表
- 双写进客服回复路径
- 任何 secret / PEM 进 git
- 购买席位或打开线上拉取

## A-PR2 仍阻塞

下面任何一项没完成，都不要做 A-PR2（定时/回调拉取 → 解密真实会话 → 写入 `ShadowRepository.ingest_message` 或 `archive_message`）：

- 企业认证、会话存档开通
- 顾问席位（本阶段不要购买）
- 员工告知同意、外部联系人同意
- 管理端可信 IP
- RSA 私钥只放服务器文件（权限 600），路径写入 `WEWORK_ARCHIVE_RSA_PRIVATE_KEY_PATH`，PEM 不进 git、不进 PR、不进聊天
- Jack 对「真会话进生产库」的勾选

现网存档回调仍只验签、解密事件、记 `ArchiveEventLog`。演示数据仍只走 `POST /wecom/archive/dev/ingest`。那条演示路径不是本 PR 的 Finance SDK 拉取。

## 怎么确认开关关闭时是安全的

1. `.env.example` 里是 `ARCHIVE_PULL_ENABLED=false`，三个 `WEWORK_ARCHIVE_*` 和 `WEWORK_FINANCE_SDK_PATH` 都是空值。文件里没有 PEM。
2. 跑 fixture 单测：

```bash
python3 -m pytest tests/test_archive_finance_sdk.py -q
```

3. 未设置开关或值为 `false` 时，`ArchiveFinanceConfig.from_env().pull_enabled` 为 false。`attempt_pull` 的状态是 `skipped`，`get_chat_data_called` 为 false。
4. 启动日志应包含 `ARCHIVE_PULL_ENABLED=false; GetChatData not called`，且不含 secret。进程不会因为这个骨架去加载 `.so`。
5. 源码里没有 `.GetChatData(`。`gateway/webhook/main.py` 不调用 `attempt_pull` 或 `get_chat_data`。存档回调路由也不调用它们。
6. fixture 文件只出现在 `shadow/pending/archive/`。同一操作之后 `archive_message` 与 `message_log` 行数不变。

不要把 `ARCHIVE_PULL_ENABLED` 改成 true 来“试一下线上”。改成 true 也不会在这一支打到企微，但那不是开闸。
