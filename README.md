# 私域 AI 动态健康助理

顾问用企微，客户继续用微信；系统从会话里长出健康档案，做**侧边栏副驾驶**（草稿默认不发送），不替人卖货、不自动接管私聊。

## 先读文档

完整地图：[docs/README.md](./docs/README.md)

1. [产品定位](./docs/prd/产品定位_私域动态健康助理_v1.0.md)  
2. [开发计划](./docs/prd/开发计划_v1.0.md)  
3. [ADR-003](./docs/decisions/ADR-003-主通道与副驾驶定位.md)

## 代码目录

| 目录 | 职责 |
|---|---|
| `gateway/` | 企微接入、防抖、Media |
| `ai_platform/` | 理解 → 安全闸门 → 生成 |
| `rag/` | 检索（按需） |
| `persistence/` | 存储 |
| `workbench/` | 顾问工作台（试验线）；主路径侧边栏将复用/改造 |
| `harness/` | 评测回归 |
| `shared/` | Schema、配置、常量 |
| `infra/` | 部署相关 |
| `sidebar/` | 企微聊天侧边栏副驾驶 H5 |
| `docs/` | 产品 / ADR / 运维 / 归档 |

## 铁律

- **数值与危急判定不交给模型** → `ai_platform/safety_gate/`
- **Schema 损坏强制追问** → `ai_platform/understand/`
- **境外模型零引入** → Qwen 系（VL：`qwen3-vl-plus` / `qwen3.7-plus`）
- **主路径不向客户私聊自动发健康建议/荐品** → 见 ADR-003
