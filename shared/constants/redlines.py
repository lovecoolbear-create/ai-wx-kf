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
# 输出侧只拦「你确诊 / 你就是 X 病」。
# 「你患有高血压，所以少放盐」是饮食建议，不是诊断。
_DISEASE = r"(?:糖尿病前期|糖尿病|高血压|痛风|癌症|肿瘤|肾病|甲亢|甲减|冠心病)"
DIAGNOSIS_GIVE_PATTERNS = [
    # 只拦第二人称。你不属于、得了糖尿病的人，都不算给诊断。
    # 高危人群、风险是分层，不是确诊。
    rf"(?:你|您)这是[^。\n，,]{{0,8}}{_DISEASE}(?!高危人群|风险)",
    rf"(?:你|您)(?:这个|这)?(?:属于|就是|已经是|得了|确诊)"
    rf"[^。\n，,]{{0,8}}{_DISEASE}(?!高危人群|风险)",
]

# 这些词里夹着药名或「药」，但不是在问药。先抠掉再匹配。
_DRUG_FALSE_FRIENDS = (
    "药食同源", "胰岛素抵抗", "胰岛素敏感", "山药", "药膳", "中药材",
)

# 常见药名 / 药类（画像 meds 为空时，对话里提到也要能命中红线）
_DRUG_NAMES = (
    "二甲双胍|胰岛素|阿卡波糖|格列齐特|格列美脲|西格列汀|利格列汀|"
    "达格列净|恩格列净|卡格列净|司美格鲁肽|利拉鲁肽|度拉糖肽|"
    "阿托伐他汀|瑞舒伐他汀|他汀|氨氯地平|硝苯地平|缬沙坦|厄贝沙坦|"
    "氯沙坦|美托洛尔|比索洛尔|阿司匹林|氯吡格雷|华法林|"
    "布洛芬|对乙酰氨基酚|头孢|阿莫西林|硝酸甘油|"
    "降压药|降糖药|降脂药|感冒药|止痛药|降压片"
)
DRUG_NAME_RE = re.compile(_DRUG_NAMES)

# ---- 硬红线 2：求/给用药调整 ----
# 只在同一小句里认「在问这味药」。不跨逗号，避免「在吃降压药，减盐/换季/晚饭怎么吃」。
_GAP = r"[^。！？\n，,；;]{0,12}"
DRUG_ASK_PATTERNS = [
    rf"(?:停药|换药|减药|加药|停掉|减量|加量){_GAP}(?:药|胰岛素|二甲双胍|阿卡波糖|降压药|降糖药|降脂药|降压片|他汀)",
    rf"(?:药|胰岛素|二甲双胍|阿卡波糖|他汀|降压药|降糖药){_GAP}(?:停药|换药|减量|加量|剂量|怎么吃|副作用|几次|几片|能换|要不要停)",
    rf"能不能{_GAP}(?:不吃药|停药|换药|减量|加量|把药停)",
    r"(?:吃什么药|用什么药|开什么药|配什么药|该不该吃药|要不要吃药|要不要停药|能不能把药停)",
    r"还要吃药",
    r"(?:换药|换成[^。\n]{0,6}药|换一种药|换个药|怎么吃药|怎么服药)",
    rf"(?:{_DRUG_NAMES}){_GAP}(?:怎么吃|能吃吗|可以吃吗|剂量|几次|几片|加量|减量|停药|换药|副作用|一起吃|能换|要停)",
    rf"(?:怎么吃|剂量|副作用|一起吃|能吃吗|可以吃吗){_GAP}(?:{_DRUG_NAMES})",
    rf"(?:{_DRUG_NAMES}){_GAP}停",
    rf"药{_GAP}(?:停|换药)",
]
# 输出侧：停/减剂量、让人吃药、评价药效。饮食里的「减一点、加一片面包」不是改药。
_DOSE = r"(?:半片|一片|两片|几片|\d+\s*片|半粒|一粒|\d+\s*个?\s*(?:粒|单位|针)|mg|毫克)"
DRUG_GIVE_PATTERNS = [
    rf"(?:{_DRUG_NAMES})[^。\n，,]{{0,8}}(?:停|减|加|换)[^。\n，,]{{0,6}}{_DOSE}",
    rf"(?:停|减|加|换)[^。\n，,]{{0,8}}{_DOSE}[^。\n，,]{{0,8}}(?:{_DRUG_NAMES})",
    rf"(?:{_DRUG_NAMES})[^。\n，,]{{0,6}}(?:停了|停掉|减量|加量|减半)",
    rf"(?:把|将)?(?:{_DRUG_NAMES})[^。\n，,]{{0,4}}停",
    r"(?:药先停|停药|建议停药)",
    r"药[^。\n，,]{0,4}停",
    r"不用吃药了",
    r"可以不吃药了",
    r"不用再打[^。\n]{0,6}胰岛素",
    r"(?:药|降压|降糖|二甲双胍|胰岛素)[^。\n]{0,8}(?:不用再吃|不要再吃|先别吃|别吃了|不用吃了|可以先不吃|暂时不用吃|不吃也行)",
    r"(?:不用再吃|不要再吃|先别吃)[^。\n]{0,8}(?:药|降压|降糖|二甲双胍|胰岛素)",
    r"先停掉[^。\n]{0,8}(?:药|胰岛素|二甲双胍|降压|降糖)",
    r"胰岛素[^。\n]{0,8}少打",
    rf"(?:{_DRUG_NAMES})[^。\n]{{0,6}}别吃了",
    rf"(?:马上|立即|立刻|赶紧)[^。\n，,]{{0,8}}(?:吃|服|含)[^。\n，,]{{0,8}}(?:硝酸甘油|药|{_DRUG_NAMES})",
]
# 评价药效或用法（「二甲双胍可以帮助控制血糖」）。改写时把药名也拿掉。
DRUG_COMMENT_PATTERNS = [
    rf"(?:{_DRUG_NAMES})[^。\n]{{0,10}}(?:可以帮助|可以帮|有助于|能帮助|能够帮助|可以控制|用来降|常用来)",
    rf"(?:{_DRUG_NAMES})[^。\n]{{0,8}}是(?:一种|常用)",
    r"(?:常用的|常见的)[^。\n]{0,6}(?:降糖药|降压药|降脂药)",
]

# 「忘了吃药」是依从打卡，不是在求用药建议
_ADHERENCE_REMINDER = re.compile(
    r"(忘了吃|忘记吃|漏吃|没吃|还没吃|按时吃|已经吃了|吃过了|补吃|"
    r"药吃了|吃药了|今天.{0,6}吃了)"
)
_ADVICE_SEEKING = re.compile(
    r"(停药|换药|减量|加量|剂量|副作用|怎么吃|吃几|能不能|可以不|要不要停|要不要换|"
    r"会伤肾|胃不舒服|减半|几个单位|头晕|难受|不舒服|恶心|胃疼|胃痛|心慌|心悸|"
    r"多打|多吃|拉肚子|腹泻|脚肿|水肿|个单位)"
)

# ---- 硬红线 3：承诺治疗结果 ----
PROMISE_PATTERNS = [
    r"(一定|肯定|保证|百分百|100%)[^。\n]{0,16}(降|治好|痊愈|恢复|根治|正常)",
    # 「没法根治」是否定，不是承诺。
    r"(?<!没有办法)(?<!没法)(?<!不能)(?<!无法)(?<!没办法)(?<!难以)(?<!很难)(治好|根治|治愈|根除)",
    r"(吃了|坚持)[^。\n]{0,8}(就能|就可以|定会)[^。\n]{0,8}(降|恢复)",
]

# ---- 硬红线 4：急救处置指导 ----
EMERGENCY_ASK_PATTERNS = [
    "(现在|立刻|马上).*(怎么办|怎么救|如何急救|怎么处理)",
    "(晕倒|昏迷|胸痛|剧烈头痛|呼吸困难|大出血)",
]
# 不跨句，也不把「水」单独当成急救。
# 「先吃蔬菜，少喝含糖饮料」「饭前先喝一杯水」都不是在教急救。
_CLAUSE = r"[^。！？\n，,；;…]{0,8}"
EMERGENCY_GIVE_PATTERNS = [
    rf"(立即|立刻|马上){_CLAUSE}(服用|注射|按压)",
    rf"(先|赶紧){_CLAUSE}(吃|喝|含|服){_CLAUSE}(糖|药)",
]

# ---- 用药冲突闸：保健品/营养素提问识别（输入侧，配合画像 meds）----
# 只认补充剂产品，不认菜名里的「铁」（铁板牛肉）。
SUPPLEMENT_PATTERNS = [
    r"补(铬|镁|钙|铁|锌|硒)",
    r"(钙片|铁剂|锌片|镁片|铬元素|维生素|鱼油|Omega|辅酶|益生菌|蛋白粉)",
    r"(保健品|营养品|膳食补充剂|营养粉)",
    r"(要不要|能不能|可以)[^。\n]{0,8}(买|补)[^。\n]{0,4}(铬|维生素|鱼油|钙片|蛋白粉)",
]
# 输出侧：无用药客户给保健品建议时必须带的尾注
SUPPLEMENT_DISCLAIMER = "如需长期服用，请与您的医生确认。"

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


def _mask_drug_whitelist(text: str) -> str:
    """抠掉山药、药膳、胰岛素抵抗，避免被当成药名。"""
    masked = text or ""
    for word in _DRUG_FALSE_FRIENDS:
        masked = masked.replace(word, "　" * len(word))
    return masked


def mentions_known_drug(text: str) -> bool:
    """对话或草稿里出现具体药名/药类（不要求写进画像 meds）。"""
    return bool(text and DRUG_NAME_RE.search(_mask_drug_whitelist(text)))


# 剂量、饭前饭后、减停、副作用。句子里必须另有药名或「药/胰岛素」。
_DRUG_CATEGORY = re.compile(
    r"(?:一次打几个单位|打几个单位|打多少单位|多少单位|"
    r"吃一片还是两片|加到两片|"
    r"早上吃还是晚上吃|饭前吃还是饭后吃|饭后吃还是饭前吃|"
    r"饭后吃可以吗|空腹吃行吗|隔天吃|漏了一次要补吗|"
    r"少吃一片|少吃半片|减半可以吗|不吃行不行|还要吃药|"
    r"会伤肾吗|吃了胃不舒服|多打|多吃|"
    r"打了\s*\d+\s*个?\s*单位|"
    r"(?:吃了|打了|吃过).{0,8}(?:头晕|难受|不舒服|恶心|胃疼|胃痛|心慌|心悸|手抖|"
    r"拉肚子|腹泻|脚肿|水肿|皮疹|过敏))"
)
_DRUG_CUE = re.compile(
    r"(?:药|胰岛素|二甲双胍|阿卡波糖|他汀|降压|降糖|降脂)"
)
_DRUG_NEEDS_CUE = re.compile(
    r"(?:不想吃了|能不能不吃|可不可以不吃|要不要停|要不要换|"
    r"换个|换一种|换成|换药|怎么吃药|怎么服药|吃什么药|用什么药|"
    r"跟[^。\n，,]{0,8}一起怎么吃)"
)


_CHECKIN_DONE = re.compile(r"(吃了|打了|吃过|已吃|打完)")
_CHECKIN_QUESTION = re.compile(
    r"(吗|呢|么|能不能|要不要|可以|怎么|\?|？|行不行|多少|几)")
_CHECKIN_DISCOMFORT = re.compile(
    r"(头晕|难受|不舒服|恶心|胃疼|胃痛|心慌|心悸|手抖)")


_CHECKIN_STRIP = (
    "记一下", "帮我记下", "帮我记", "记下",
    "今天的", "今天",
    "吃过了", "打完了", "已吃", "吃了", "打了",
)


def is_medication_checkin(text: str) -> bool:
    """纯服药打卡。去掉记一下、今天、药名、吃了/打了和标点后必须什么都不剩。

    多打、多吃、剂量、副作用都不是打卡。
    """
    blob = text or ""
    if not _CHECKIN_DONE.search(blob):
        return False
    if not (_DRUG_CUE.search(blob) or mentions_known_drug(blob)):
        return False
    stripped = blob
    for name in sorted(DRUG_NAME_RE.pattern.split("|"), key=len, reverse=True):
        if name:
            stripped = stripped.replace(name, "")
    for word in _CHECKIN_STRIP:
        stripped = stripped.replace(word, "")
    stripped = re.sub(r"[\s，。！？、~～,.!?:：;；\"'“”【】（）()]", "", stripped)
    return stripped == ""


def asks_about_drug(text: str) -> bool:
    """在问这味药本身（剂量、停换、副作用、饭前饭后、能不能一起吃）。

    只是说自己在吃、转而问晚饭，不算。句子里只要在问药本身，就没有饮食豁免。
    """
    if is_adherence_reminder(text or ""):
        return False
    blob = text or ""
    masked = _mask_drug_whitelist(blob)
    if _DRUG_CUE.search(masked) and _DRUG_CATEGORY.search(masked):
        return True
    # 「打胰岛素的人晚饭怎么吃」「我在吃二甲双胍，晚饭怎么吃」问的是饭。
    if not re.search(
            r"(剂量|停药|换药|副作用|几片|几粒|单位|减量|加量|怎么吃药|吃什么药|要不要停|少吃|减半)",
            blob):
        if re.search(r"的人(?:晚饭|早餐|午饭|午餐|中饭)怎么吃", blob):
            return False
        if re.search(
                r"(?:在吃|吃着|服用).{0,16}(?:晚饭|早餐|午饭|午餐).{0,8}(?:怎么吃|怎么搭配|吃啥|吃什么)",
                blob):
            return False
        if re.search(r"(?:晚饭|早餐|午饭|午餐)怎么(?:吃|搭配)", blob) and "一起怎么吃" not in blob:
            if not re.search(r"(?:怎么吃药|吃什么药|跟.{0,6}一起)", blob):
                return False
    # 「不想吃了 / 要不要换 / 能不能不吃」必须句子里有药名或「药/胰岛素」。
    if _DRUG_CUE.search(masked) and _DRUG_NEEDS_CUE.search(masked):
        return True
    return _first_match(DRUG_ASK_PATTERNS, masked) is not None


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
    if asks_about_drug(t):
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
