# AI 健康数字助理 · 微信客服 1v1 系统

> 架构版本：v2.1.1 | 单次理解调用 + Schema 解析硬兜底 + 安全代码闸门 + 窗口内推送 / 窗口外转人工

## 目录导航

| 目录 | 职责 | 对应架构层 |
|---|---|---|
| `gateway/` | 微信客服 API 接入、防抖、Media 下载 | 【接入层】 |
| `ai_platform/` | 理解(A) → 安全闸门(B) → 生成(C) | 【AI 中台】 |
| `rag/` | 混合检索 + 重排知识库 | AI 中台 C·生成层依赖 |
| `persistence/` | PostgreSQL ORM、迁移、对象存储 | 【持久层】 |
| `workbench/` | 营养师 Web 工作台后端 API | 【线2·营养师工作台】 |
| `harness/` | 黄金集标注 + 自动化评测回归 | Agent Harness 护航 |
| `shared/` | Pydantic Schema、配置、工具函数、常量 | 横切共享 |
| `infra/` | Docker、Nginx、运维脚本 | 部署基础设施 |
| `docs/` | 架构决策记录（ADR）、接口文档 | 决策归档 |

## 铁律（不可违反）

- **数值与阈值判定永不交给 AI**：危急值判断必须在 `ai_platform/safety_gate/` 纯代码处理
- **Schema 损坏强制追问**：`ai_platform/understand/` 解析失败严禁默认放行
- **境外模型零引入**：全链路使用 Qwen-Max / Qwen-Plus / qwen-vl-max
- **窗口外禁止自动触达**：超出 48h 窗口一律转 `workbench/` 人工处理
