"""配置加载：环境变量 + record_type_config 动态配置

生产环境 record_type_config 存 PostgreSQL，本模块定义加载协议与默认值；
开发/测试用内存实现，上线时替换为 PG 实现（接口不变）。
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

_PROJECT_ROOT = Path(__file__).resolve().parents[2]

# ---------- 知识库分类体系（受控内容优先） ----------
# 受控核心 = 品牌合规话术 / 高频FAQ / 高风险立场；通识仅作兼容，不鼓励新增。
# 设计依据：通识营养/科普/补剂 LLM 自带且更新，不必进库；库只存必须可控的专有内容。
KB_CATEGORY_LABELS: dict[str, str] = {
    "brand_compliance": "品牌合规话术",
    "faq": "高频FAQ/服务流程",
    "high_risk_stance": "高风险立场(品牌特定)",
    "general": "通识(不鼓励新增)",
}
KB_CONTROLLED_CATEGORIES = {"brand_compliance", "faq", "high_risk_stance"}

# 品牌/合规用词。只给检索和测试辨认，不再据此转人工。
# 要不要顾问由理解层 needs_human 决定。不要放裸词「效果」：补剂「有什么效果」是通识科普。
# 不要放裸词「数据」：体成分/体检「今天的数据」是整理读数，不是合规。
# 隐私与数据安全用更具体的说法。「数据」和「泄露」隔开（如「数据会不会泄露」）
# 由 is_controlled_topic 另认，不靠裸词「数据」。
RAG_CONTROLLED_TOPIC_KEYWORDS_DEFAULT: list[str] = [
    "收费", "费用", "价格", "退款", "退费", "预约", "报名", "会员", "套餐",
    "隐私", "隐私数据", "数据安全", "数据泄露", "数据泄漏",
    "个人数据", "用户数据", "我的数据怎么用",
    "资质", "认证", "证书", "保证", "承诺",
]


def load_dotenv(path: Path | None = None) -> None:
    """把项目根目录 .env 读入环境变量（不覆盖已存在的系统环境变量）"""
    env_file = path or (_PROJECT_ROOT / ".env")
    if not env_file.exists():
        return
    for line in env_file.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        k, v = k.strip(), v.strip().strip('"').strip("'")
        if k and v and k not in os.environ:
            os.environ[k] = v


@dataclass(frozen=True)
class WeComKfConfig:
    """微信客服（qyapi kf 体系）接入配置，从 .env / 环境变量读取"""

    corpid: str
    corpsecret: str
    agentid: str           # 自建应用 AgentId（数字字符串）
    token: str             # 回调验签 Token
    encoding_aes_key: str  # 回调加解密 EncodingAESKey（43 字符）

    @classmethod
    def from_env(cls) -> "WeComKfConfig":
        load_dotenv()
        names = ("WEWORK_CORPID", "WEWORK_SECRET", "WEWORK_AGENTID",
                 "WEWORK_TOKEN", "WEWORK_ENCODING_AES_KEY")
        missing = [k for k in names if not os.environ.get(k)]
        if missing:
            raise RuntimeError(f"缺少环境变量: {', '.join(missing)}（请在项目根目录 .env 中配置）")
        return cls(
            corpid=os.environ["WEWORK_CORPID"],
            corpsecret=os.environ["WEWORK_SECRET"],
            agentid=os.environ["WEWORK_AGENTID"],
            token=os.environ["WEWORK_TOKEN"],
            encoding_aes_key=os.environ["WEWORK_ENCODING_AES_KEY"],
        )


@dataclass
class RecordTypeConfig:
    """record_type_config 动态配置（阈值类，全部可后台修改不写死代码）"""

    # 危急阈值（默认取自 shared.constants.redlines，配置覆盖）
    critical_thresholds: dict[str, float] = field(default_factory=dict)
    # RAG 拒答相似度阈值：不设默认，上线前用真实数据校准后写入配置
    rag_reject_threshold: float | None = None
    # 品牌/合规用词（覆盖默认）。不触发转人工。
    rag_controlled_topic_keywords: list[str] = field(
        default_factory=lambda: list(RAG_CONTROLLED_TOPIC_KEYWORDS_DEFAULT))
    # 档案完备度门阈值（ADR-001，默认 0.8）
    profile_completeness_threshold: float = 0.8
    # 置信度澄清阈值（默认 0.7，真实数据校准）
    confidence_clarify_threshold: float = 0.7
    # 置信度权重
    confidence_weights: dict[str, float] = field(
        default_factory=lambda: {"schema": 0.5, "normalization": 0.3, "plausibility": 0.2})
    # 低血糖 B 方案开关（ADR 前裁定：默认 False 守红线，医学/法务签批后开）
    allow_hypoglycemia_first_aid_script: bool = False
    # 开放指标注册表（契约 §3，新增指标只改配置）
    metric_registry: dict[str, dict[str, Any]] = field(default_factory=dict)


class ConfigStore(Protocol):
    """record_type_config 读取协议：PG / 内存 两种实现"""

    def get_config(self) -> RecordTypeConfig: ...


class InMemoryConfigStore:
    """开发/测试用内存配置"""

    def __init__(self, config: RecordTypeConfig | None = None):
        self._config = config or RecordTypeConfig()

    def get_config(self) -> RecordTypeConfig:
        return self._config

    def update(self, **kwargs) -> None:
        for k, v in kwargs.items():
            if not hasattr(self._config, k):
                raise KeyError(f"未知配置项: {k}")
            setattr(self._config, k, v)
