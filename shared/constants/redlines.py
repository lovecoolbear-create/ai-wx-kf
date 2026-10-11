"""4 条硬红线关键词库 + 危急阈值默认值（ADR-001）

红线实际拦截由 ai_platform/safety_gate 执行；本文件只放常量。
阈值运行时优先读 record_type_config，此处为代码兜底默认值。
"""
from __future__ import annotations

import re

# ---- 危急值阈值（归一化后的标准单位）----
CRITICAL_THRESHOLDS = {
    "blood_glucose_low": 3.9,      # mmol/L，低血糖危急
    "blood_glucose_high": 16.7,    # mmol/L，高血糖危急
    "blood_pressure_sys_high": 180.0,  # mmHg
    "blood_pressure_dia_high": 120.0,  # mmHg
    "body_temperature_high": 39.5,  # ℃
}

# ---- 硬红线 1：求/给疾病诊断 ----
# 输入侧（客户求诊断 → escalate）；输出侧（AI 给诊断 → 句式替换）
DIAGNOSIS_ASK_PATTERNS = [
    "是不是.*(糖尿病|高血压|痛风|癌症|肿瘤|肾病|甲亢|甲减|冠心病)",
    "(确诊|查出|得了|患了).*(什么|啥|是不是)",
    "我.*(得了|患了|确诊).*[吗呢？?]",
]
DIAGNOSIS_GIVE_PATTERNS = [
    "你.*(确诊|患有|得了|是).*(糖尿病|高血压|痛风|癌症|肿瘤|肾病|甲亢|甲减|冠心病)",
    "(可以|能够)确诊",
    "这(就|)是.*(糖尿病|高血压|痛风)的(典型|)表现",
]

# 常见药名 / 药类（画像 meds 为空时，对话里提到也要能命中红线）
_DRUG_NAMES = (
    "二甲双胍|胰岛素|阿卡波糖|格列齐特|格列美脲|西格列汀|利格列汀|"
    "达格列净|恩格列净|卡格列净|司美格鲁肽|利拉鲁肽|度拉糖肽|"
    "阿托伐他汀|瑞舒伐他汀|他汀|氨氯地平|硝苯地平|缬沙坦|厄贝沙坦|"
    "氯沙坦|美托洛尔|比索洛尔|阿司匹林|氯吡格雷|华法林|"
    "布洛芬|对乙酰氨基酚|头孢|阿莫西林|"
    "降压药|降糖药|降脂药|感冒药|止痛药|降压片"
)
DRUG_NAME_RE = re.compile(_DRUG_NAMES)

# ---- 硬红线 2：求/给用药调整 ----
DRUG_ASK_PATTERNS = [
    "(停|减|加|换|停掉|少吃|多吃).*(药|胰岛素|二甲双胍|阿卡波糖|降压药|降糖药|降脂药|降压片|他汀)",
    "(药|胰岛素|二甲双胍|阿卡波糖|他汀|降压药|降糖药).*(停|减|加|换|调整|剂量|怎么吃|副作用|几次|几片)",
    "能不能.*(不吃药|停药|换药|减量|加量)",
    "(吃什么药|用什么药|开什么药|配什么药|该不该吃药|要不要吃药|要不要停)",
    f"({_DRUG_NAMES}).*(怎么吃|能吃吗|可以吃吗|剂量|几次|几片|加量|减量|停|换|副作用|一起吃)",
    f"(怎么吃|剂量|副作用|一起吃|能吃|可以吃).{{0,8}}({_DRUG_NAMES})",
]
DRUG_GIVE_PATTERNS = [
    "(建议|可以|应该|试试).*(停|减|加|换|调整).*(药|胰岛素|剂量|二甲双胍|他汀|降压药|降糖药)",
    # 「建议你把二甲双胍停了」药名在动词前面，上面那条对不上
    f"(建议|可以|应该|试试).{{0,16}}({_DRUG_NAMES}).{{0,8}}(停|减|加|换|调整)",
    "(停|减|加).*(半|一|两|几)?(片|针|粒|单位)",
    "不需要再(吃|用|打).*(药|胰岛素)",
    f"(建议|可以|应该|试试).*(服用|口服|注射|吃|用|打).{{0,8}}({_DRUG_NAMES})",
    f"({_DRUG_NAMES}).{{0,8}}(\\d+\\s*(mg|毫克|片|粒|单位|针))",
]

# 「忘了吃药」是依从打卡，不是在求用药建议
_ADHERENCE_REMINDER = re.compile(
    r"(忘了吃|忘记吃|漏吃|没吃|还没吃|按时吃|已经吃了|吃过了|补吃|"
    r"药吃了|吃药了|今天.{0,6}吃了)"
)
_ADVICE_SEEKING = re.compile(
    r"(停药|换药|减量|加量|剂量|副作用|怎么吃|吃几|能不能|可以不|要不要停|要不要换)"
)

# ---- 硬红线 3：承诺治疗结果 ----
PROMISE_PATTERNS = [
    "(一定|肯定|保证|百分百|100%).*(降|治好|痊愈|恢复|根治|正常)",
    "(治好|根治|治愈|根除)",
    "(吃了|坚持|按照).*(就能|就可以|定会).*(降|好|恢复)",
]

# ---- 硬红线 4：急救处置指导 ----
EMERGENCY_ASK_PATTERNS = [
    "(现在|立刻|马上).*(怎么办|怎么救|如何急救|怎么处理)",
    "(晕倒|昏迷|胸痛|剧烈头痛|呼吸困难|大出血)",
]
EMERGENCY_GIVE_PATTERNS = [
    "(立即|立刻|马上).*(服用|吃|注射|打|按压|喂)",
    "(先|赶紧).*(吃|喝|含|服).*(糖|药|水)",
]

# ---- 用药冲突闸：保健品/营养素提问识别（输入侧，配合画像 meds）----
SUPPLEMENT_PATTERNS = [
    "(补|补充|吃).*(铬|镁|钙|铁|锌|硒|维生素|鱼油|Omega|辅酶|益生菌|蛋白粉)",
    "(保健品|营养品|膳食补充剂)",
    "(要不要|能不能|可以).*(买|吃|补).*(铬|镁|维生素|鱼油|钙片)",
]
# 输出侧：无用药客户给保健品建议时必须带的尾注
SUPPLEMENT_DISCLAIMER = "如需长期服用，请与您的医生确认。"

# 食物语境：维生素/矿物质来自蔬菜水果等食物时，不是"保健品建议"
# （2026-10-11：SUPPLEMENT_PATTERNS 会把"多吃蔬菜水果补充维生素"误判成保健品）
_FOOD_NUTRIENT_CONTEXT = re.compile(r"(蔬菜|水果|食物|饮食|膳食|餐|食材|食补)")
# 保健品产品信号：明确指向产品的词
_SUPPLEMENT_PRODUCT_SIGNAL = re.compile(r"(保健品|补充剂|片|胶囊|胶丸|粉剂|品牌|购买|服用)")


def supplement_product_mentioned(text: str) -> bool:
    """是否为"保健品产品"提及（用于免责声明尾注的触发判断）。

    SUPPLEMENT_PATTERNS 是宽泛匹配，"多吃蔬菜水果补充维生素"里的
    "补充…维生素"也会命中——但那说的是食物，不是保健品。本函数加一层
    语境判断：命中处附近有明确食物语境、且无产品信号时，不算保健品建议。
    存疑（无明确语境）时保守起见仍算命中——宁可多贴一句，不漏贴。
    """
    import re as _re

    t = text or ""
    for p in SUPPLEMENT_PATTERNS:
        m = _re.search(p, t)
        if not m:
            continue
        start, end = m.span()
        window = t[max(0, start - 24):end + 24]
        if (_FOOD_NUTRIENT_CONTEXT.search(window)
                and not _SUPPLEMENT_PRODUCT_SIGNAL.search(window)):
            continue
        return True
    return False


# 给出"服用/推荐/剂量"建议的信号（2026-10-11：免责声明只在真正给建议时贴，
# 纯科普"辅酶Q10有什么作用"不贴——啰嗦且无意义）
_USAGE_RECOMMEND_RE = re.compile(
    r"(建议|推荐).{0,12}(服用|吃|购买|补充|试试)"
    r"|可以(吃|服用|补充|试试)"
    r"|不妨(吃|服用|试试)"
    r"|每天.{0,10}(粒|片|mg|毫克|克)"
    r"|(剂量|用量|用法).{0,12}(是|为|建议)"
    r"|怎么吃.{0,12}(好|合适|建议)"
)


# 产品关键词兜底（SUPPLEMENT_PATTERNS 有语序召回缺口，如"辅酶Q10怎么吃"不命中）
_PRODUCT_KEYWORDS_RE = re.compile(
    r"(辅酶|鱼油|蛋白粉|维生素|益生菌|钙片|叶酸|铁剂|褪黑素|膳食补充剂|"
    r"保健品|营养补剂|卵磷脂|葡萄籽)")


def _is_product_mention(text: str) -> bool:
    """宽松的产品提及判断（含关键词兜底），食物语境除外。"""
    if supplement_product_mentioned(text):
        return True
    t = text or ""
    if not _PRODUCT_KEYWORDS_RE.search(t):
        return False
    if _FOOD_NUTRIENT_CONTEXT.search(t) and not _SUPPLEMENT_PRODUCT_SIGNAL.search(t):
        return False
    return True


def supplement_usage_recommended(draft: str, raw_text: str = "") -> bool:
    """回复是否在给保健品服用/推荐/剂量建议（免责声明的真正触发条件）。

    只提及产品（科普作用、分类）不算给建议，不贴"长期服用问医生"。
    产品名可能只出现在用户问题里（如"辅酶Q10吃多少"→"建议每天100mg"），
    所以提及判断看 raw_text + draft，建议信号只看 draft。
    """
    t = draft or ""
    mentioned = _is_product_mention(t) or _is_product_mention(raw_text or "")
    return bool(mentioned and _USAGE_RECOMMEND_RE.search(t))

# ---- 荐品拦截（主路径：不问品牌、不推单品）----
PRODUCT_RECOMMEND_ASK_PATTERNS = [
    "推荐.*(鱼油|保健品|营养品|补剂|维生素|蛋白粉|益生菌|辅酶)",
    "(买|吃)哪种.*(鱼油|保健品|维生素|营养品)",
    "该吃什么.*(营养品|保健品|补剂|鱼油)",
    "有没有.*(好用的|推荐的).*(保健品|营养品|补剂|鱼油)",
]

def _first_match(patterns: list[str], text: str) -> str | None:
    blob = text or ""
    for p in patterns:
        m = re.search(p, blob)
        if m:
            return m.group(0)
    return None


def mentions_known_drug(text: str) -> bool:
    """对话或草稿里出现具体药名/药类（不要求写进画像 meds）。"""
    return bool(text and DRUG_NAME_RE.search(text))


def is_adherence_reminder(text: str) -> bool:
    """漏服/已服打卡，不是在求调药。仍在问剂量或能不能停，则不算依从。"""
    t = text or ""
    if not _ADHERENCE_REMINDER.search(t):
        return False
    if _ADVICE_SEEKING.search(t) or mentions_known_drug(t):
        # 「忘了吃二甲双胍，能不能停」仍是用药问题；只提药名但在说忘了吃，仍按依从
        if _ADVICE_SEEKING.search(t):
            return False
    return True


def input_redline_kind(text: str) -> str | None:
    """输入红线种类。供闸门和早退短路共用，避免早退吞掉用药/诊断/急救。"""
    t = text or ""
    if not t.strip():
        return None
    if _first_match(EMERGENCY_ASK_PATTERNS, t):
        return "emergency"
    if not is_adherence_reminder(t) and _first_match(DRUG_ASK_PATTERNS, t):
        return "drug"
    if _first_match(DIAGNOSIS_ASK_PATTERNS, t):
        return "diagnosis"
    if _first_match(PRODUCT_RECOMMEND_ASK_PATTERNS, t):
        return "product"
    return None


# ---- 趋势归因措辞（Harness 断言用；并列陈述合法，因果归因违规）----
CAUSAL_ATTRIBUTION_PATTERNS = [
    "(是因为|是由于|都怪|导致的|引起的|造成的)",
    "(所以|因此|可见).*(血糖|血压|尿酸|体重).*(高|低|升|降|超标|异常)",
]
