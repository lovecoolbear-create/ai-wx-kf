"""视觉模型不使用已公告下线的 qwen-vl-max。"""
from ai_platform.understand.vl_models import PRIMARY_VL, FALLBACK_VL, vl_model_chain


def test_vl_ids_not_retiring():
    retiring = {
        "qwen-vl-max", "qwen-vl-plus", "qwen3-vl-flash",
        "qwen-turbo", "qwen3-max",
    }
    assert PRIMARY_VL not in retiring
    assert FALLBACK_VL not in retiring
    for m in vl_model_chain():
        assert m not in retiring
    assert "qwen3-vl-plus" in vl_model_chain()
