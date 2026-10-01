# gateway/media

Media 文件下载与预处理：

- **语音**：`get_media` 下载 amr/silk/… →（可选 ffmpeg 转 16k wav）→
  `qwen3-asr-flash` Base64 转写 → `type=voice_asr` 进防抖合批（与文字同管道）。
  **不依赖自建 OSS**；沿用 `DASHSCOPE_API_KEY`，可用 `DASHSCOPE_ASR_MODEL` 覆盖模型名。
- **图片/体检单**：下载后走 VL / OCR（逻辑在 `ai_platform/understand`），本目录不重复实现。

技术债（可选增强）：silk 无 ffmpeg 时会失败并回固定话术；生产高峰可改为 OSS URL + 异步转写。
