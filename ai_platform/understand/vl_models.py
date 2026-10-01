"""视觉模型 ID：避开 2026-10-10 下线的 qwen-vl-max / qwen-vl-plus / qwen3-vl-flash。

官方依据：
- https://www.aliyun.com/notice/118177（qwen-vl-max 下线）
- https://www.aliyun.com/notice/118344（qwen3-vl-flash 下线）
- https://help.aliyun.com/zh/model-studio/vision-model/（现役 Qwen3-VL：qwen3-vl-plus）

可用 DASHSCOPE_VL_MODEL / DASHSCOPE_VL_FALLBACK 覆盖。
"""
from __future__ import annotations

import os

# 专用视觉主线；默认关闭思考，利于 OCR JSON / 短描述
PRIMARY_VL = os.environ.get("DASHSCOPE_VL_MODEL", "qwen3-vl-plus").strip()
# 多模态通用档，作识图失败降级
FALLBACK_VL = os.environ.get("DASHSCOPE_VL_FALLBACK", "qwen3.7-plus").strip()

# OpenAI 兼容接口：关掉思考链，避免拖垮超时、污染 JSON
VL_EXTRA_BODY = {"enable_thinking": False}


def vl_model_chain() -> list[str]:
    out: list[str] = []
    for m in (PRIMARY_VL, FALLBACK_VL):
        if m and m not in out:
            out.append(m)
    return out or ["qwen3-vl-plus"]
