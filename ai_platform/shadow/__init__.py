"""ai_platform.shadow · 会话影子抽档（主路径，不自动回客户）"""
from .advice_strategy import generate_advice_strategy
from .extractor import extract_shadow_rules, filter_for_auto_write, parse_shadow_json
from .howami import generate_howami

__all__ = [
    "extract_shadow_rules",
    "filter_for_auto_write",
    "parse_shadow_json",
    "generate_howami",
    "generate_advice_strategy",
]
