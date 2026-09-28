# persistence · 持久层

对应架构图：底部持久层

## 数据库表（PostgreSQL）

| 表名 | 用途 |
|---|---|
| `client_profile` | 客户基础档案、健康画像、慢病标签 |
| `health_record` | 每条打卡记录（饮食/指标/体检单） |
| `treatment_plan` | 干预方案与打卡追踪 |
| `product_catalog` | 补充剂产品库（配方案时勾选） |
| `monthly_report` | 月报草稿与最终版本 |
| `alert_log` | 危急告警记录 |
| `record_type_config` | 动态配置：RAG拒答阈值、危急值阈值、B方案开关 |

## 架构约定

- **Repository 模式**：业务层通过 `repositories/` 访问数据库，禁止跨层直接写 SQL
- **迁移**：所有表结构变更通过 `migrations/`（Alembic）管理，禁止手动改表
- **对象存储**：语音/图片原文件经 `object_store/` 适配器读写，不直接操作存储桶
