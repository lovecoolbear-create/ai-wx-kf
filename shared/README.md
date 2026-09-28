# shared · 共享基础模块

横切所有层的公共代码，**只被其他模块引用，自身不引用任何业务模块**。

| 目录 | 内容 |
|---|---|
| `schemas/` | Pydantic 数据模型（`UnderstandingOutput` 等），各层共享的输入输出定义 |
| `config/` | 环境变量读取（`.env`）、`record_type_config` 动态配置加载 |
| `utils/` | 工具函数：单位换算（`unit_converter.py`）、时间工具、加解密 |
| `constants/` | 常量：4 条硬红线关键词库（见 ADR-001）、危急阈值默认值（阈值实际值从 config 读取） |
