# gateway/media

Media 文件下载与预处理：
- 语音：调用微信接口下载 amr/m4a → 转写 ASR 原文（保留识别错误，不做语法美化）
- 图片/体检单：下载至对象存储，获取 URL 供 qwen-vl-max 多模态调用