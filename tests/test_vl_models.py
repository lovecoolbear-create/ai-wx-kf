"""视觉模型不使用已公告下线的 qwen-vl-max，默认识图用更强的多模态。"""
import os

from ai_platform.understand.vl_models import (
    DEFAULT_VL, FALLBACK_DEFAULT, FALLBACK_VL, PRIMARY_VL,
    vl_model_chain, with_vl_http_params,
)


def test_vl_ids_not_retiring():
    retiring = {
        "qwen-vl-max", "qwen-vl-plus", "qwen3-vl-flash",
        "qwen-turbo", "qwen3-max",
    }
    assert DEFAULT_VL not in retiring
    assert FALLBACK_DEFAULT not in retiring
    assert PRIMARY_VL not in retiring
    assert FALLBACK_VL not in retiring
    for m in vl_model_chain():
        assert m not in retiring


def test_default_vl_is_current_multimodal():
    assert DEFAULT_VL == "qwen3.8-max"
    assert FALLBACK_DEFAULT == "qwen3.7-plus"
    assert PRIMARY_VL == os.environ.get("DASHSCOPE_VL_MODEL", DEFAULT_VL).strip()
    assert "qwen3.8-max" in vl_model_chain() or os.environ.get("DASHSCOPE_VL_MODEL")


def test_vl_http_params_disable_thinking_at_top_level():
    body = with_vl_http_params({
        "model": "qwen3.8-max",
        "messages": [],
        "extra_body": {"enable_thinking": True},
    })
    assert body["enable_thinking"] is False
    assert "extra_body" not in body
    assert body["model"] == "qwen3.8-max"
