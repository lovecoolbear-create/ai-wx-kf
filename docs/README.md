# 文档地图

> 仓库里 Markdown 不少，**先看本页**。  
> 模块内 `*/README.md`、`prompt_*.md` 是代码旁注，不在此重复展开。

## 先读这几份（现行）

| 顺序 | 文档 | 用途 |
|---|---|---|
| 1 | [产品定位 v1.1](./prd/产品定位_私域动态健康助理_v1.1.md) | 自记 + 可选顾问 |
| 2 | [开发计划 v1.0](./prd/开发计划_v1.0.md) | Phase 0→1.5→2 排期 |
| 3 | [ADR-005 双端模式](./decisions/ADR-005-双端自用与顾问模式.md) | self / advisor_bound |
| 4 | [ADR-003 主通道](./decisions/ADR-003-主通道与副驾驶定位.md) | 顾问侧边栏；发送策略以 005 为准 |
| 5 | [ADR-004 控 Token](./decisions/ADR-004-长档案控Token.md) | 进模型只吃摘要+近窗 |

---

## 目录怎么分

```
docs/
├── README.md          ← 你在这里（总索引）
├── prd/               ← 现行产品与试点
├── decisions/         ← ADR 决策（含已降级）
├── ops/               ← 部署与隧道
├── api/               ← 接口契约
└── archive/path-kf/   ← 微信客服试验线旧文档（勿按此排期）
```

---

## `prd/` 现行产品

| 文件 | 状态 | 说明 |
|---|---|---|
| [产品定位_私域动态健康助理_v1.1.md](./prd/产品定位_私域动态健康助理_v1.1.md) | **现行** | 自记 + 可选顾问 |
| [产品定位_私域动态健康助理_v1.0.md](./prd/产品定位_私域动态健康助理_v1.0.md) | 被 v1.1 取代 | 仅查阅 |
| [开发计划_v1.0.md](./prd/开发计划_v1.0.md) | **现行** | 唯一排期主文档 |
| [试验线_缝与回归剧本_v0.1.md](./prd/试验线_缝与回归剧本_v0.1.md) | **现行** | 发版冒烟 A + 缝台账；防「一条条线上撞」 |
| [顾问迁客口径_v0.1.md](./prd/顾问迁客口径_v0.1.md) | **现行** | 新客只加企微；老客自愿迁移可复制话术 |
| [真人验收_侧边栏_v0.2.md](./prd/真人验收_侧边栏_v0.2.md) | **现行** | 主路径侧边栏及格线（P0–P8） |
| [顾问确认分级_v0.2.md](./prd/顾问确认分级_v0.2.md) | **现行** | 待确认 / 草稿默认不发送 |
| [ICP与种子顾问准入标准_v0.1.md](./prd/ICP与种子顾问准入标准_v0.1.md) | 有效 | 种子顾问怎么筛（通道口径已跟 ADR-003） |
| [顾问确认分级_v0.1.md](./prd/顾问确认分级_v0.1.md) | 归档参考 | Path-KF 原文；主路径以 v0.2 为准 |

---

## `decisions/` 架构决策

| 文件 | 状态 |
|---|---|
| [ADR-004](./decisions/ADR-004-长档案控Token.md) | **现行** |
| [ADR-003](./decisions/ADR-003-主通道与副驾驶定位.md) | **现行** |
| [ADR-001](./decisions/ADR-001-红线重构与营养域放开区.md) | 有效（安全闸门） |
| [ADR-002](./decisions/ADR-002-商业定位与落地策略.md) | **已降级**，不作排期依据 |
| [decisions/README.md](./decisions/README.md) | ADR 目录 |

---

## `ops/` 运维

| 文件 | 用途 |
|---|---|
| [阿里云ECS部署.md](./ops/阿里云ECS部署.md) | 大陆 ECS + Nginx + HTTPS |
| [Cloudflare固定回调.md](./ops/Cloudflare固定回调.md) | Named Tunnel 固定临时回调（备案/主体未齐时） |

---

## `api/` 接口

| 文件 | 用途 |
|---|---|
| [understand_contract.md](./api/understand_contract.md) | 理解层契约（与 Path-KF / 抽取复用相关） |

---

## `archive/path-kf/` 试验线归档（只查不跟）

微信客服自动回执 + 工作台催办/方案/产品库时期的文档，**已冻结扩功能**。

| 文件 | 原用途 |
|---|---|
| [第一阶段范围_v0.1.md](./archive/path-kf/第一阶段范围_v0.1.md) | 旧一期五件事 |
| [第二阶段范围_v0.1.md](./archive/path-kf/第二阶段范围_v0.1.md) | 旧二期催办闭环 |
| [真人验收方案_v0.1.md](./archive/path-kf/真人验收方案_v0.1.md) | 客服+工作台验收（待出侧边栏 v0.2） |
| [场景清单_v1.2.md](./archive/path-kf/场景清单_v1.2.md) | S/N 场景勾选表 |
| [产品库字段模版.md](./archive/path-kf/产品库字段模版.md) | 货盘字段（主路径不做货盘） |

说明见 [archive/path-kf/README.md](./archive/path-kf/README.md)。

---

## 仓库其他 Markdown（不必当产品文档读）

| 位置 | 性质 |
|---|---|
| 根目录 [README.md](../README.md) | 工程入口 |
| `gateway/` `ai_platform/` `workbench/` 等 `README.md` | 模块职责速览 |
| `ai_platform/understand/prompt_*.md` | **运行用 Prompt**，改前看引用代码 |
| `.workbuddy/memory/MEMORY.md` | 助手会话长期笔记，非对外文档 |

---

## 整理原则（以后也按这个）

1. **现行产品只留 `prd/` + ADR-003/004**，旧排期进 `archive/`。  
2. **运维进 `ops/`**，不跟产品混放。  
3. **不合并成一篇超长 MD**——用本索引导航；真要废的再删，先归档。  
4. 冲突时：产品定位 → 开发计划 → ADR-003 / ADR-004。
