# gateway · 接入层

对应架构图：【接入层】微信客服 API

## 职责边界

本层**只负责接收消息和发送消息**，不做任何业务判断。

| 子模块 | 文件位置 | 职责 |
|---|---|---|
| Webhook 接收 | `webhook/` | 微信回调签名校验、消息解密、事件路由 |
| 防抖合并器 | `debounce/` | 5s 单 Key TTL + 延迟任务，将用户连发消息聚合为单一上下文 |
| Media 处理 | `media/` | 语音（ASR 转写保留原文）、图片下载到对象存储 |
| 窗口管理 | `window/` | 48h 会话窗口状态读写，窗口外消息触发转人工标记 |

## 防抖方案（已定稿）

```
SET gateway:debounce:{open_kfid}:{external_userid} {payload} EX 5
```

- **禁止使用 Redlock**：防抖场景单 Key TTL 已足够，Redlock 过重
- 5s 内连发新消息 → 追加 payload 并重置 TTL
- TTL 到期后触发消费函数，将聚合批次交付 `ai_platform/`

## ⚠ 不应放在这里的代码

- 任何 LLM 调用 → 放 `ai_platform/`
- 任何业务逻辑判断 → 放 `ai_platform/` 或 `workbench/`
- 数据库直接读写 → 经由 `persistence/repositories/`
