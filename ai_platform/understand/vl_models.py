"""视觉模型 ID。

调用形态与 understander.describe_image 一致：HTTP POST
``https://dashscope.aliyuncs.com/compatible-mode/v1/chat/completions``，
消息里用 ``image_url``（data URL）。这是 OpenAI 兼容接口，不是
DashScope ``MultiModalConversation``。qwen3.8-max / qwen3.7-plus 官方
视觉文档用同一套 content 结构（image_url + text）。

官方依据：
- https://www.aliyun.com/notice/118177（qwen-vl-max 下线）
- https://www.aliyun.com/notice/118344（qwen3-vl-flash 下线）
- https://help.aliyun.com/zh/model-studio/qwen3-8-max（原生视觉，model=qwen3.8-max）
- https://help.aliyun.com/zh/model-studio/vision（图像理解，OpenAI 兼容示例）

Qwen3.5 及之后默认开思考。本仓库用 httpx 直传 JSON，必须把
``enable_thinking`` 放在请求体顶层。OpenAI SDK 的 ``extra_body`` 只在
SDK 内合并，原样塞进 JSON 不会关掉思考，餐图描述容易超过微信回执超时。

可用 DASHSCOPE_VL_MODEL / DASHSCOPE_VL_FALLBACK 覆盖。
"""
from __future__ import annotations

import os

# 无环境变量时的代码默认。qwen3.8-max：原生视觉旗舰，强于 qwen3-vl-plus。
DEFAULT_VL = "qwen3.8-max"
# 主模型失败时降级。qwen3.7-plus 同样吃图，走同一 compatible-mode。
FALLBACK_DEFAULT = "qwen3.7-plus"

PRIMARY_VL = os.environ.get("DASHSCOPE_VL_MODEL", DEFAULT_VL).strip()
FALLBACK_VL = os.environ.get("DASHSCOPE_VL_FALLBACK", FALLBACK_DEFAULT).strip()

# 关掉思考链，避免拖垮超时、把推理写进 OCR JSON / 餐图描述
VL_EXTRA_BODY = {"enable_thinking": False}


def with_vl_http_params(payload: dict) -> dict:
    """把视觉参数合并进 compatible-mode 的 HTTP JSON（顶层 enable_thinking）。"""
    out = dict(payload)
    out.pop("extra_body", None)
    out.update(VL_EXTRA_BODY)
    return out


def vl_model_chain() -> list[str]:
    out: list[str] = []
    for m in (PRIMARY_VL, FALLBACK_VL):
        if m and m not in out:
            out.append(m)
    return out or [FALLBACK_DEFAULT]
