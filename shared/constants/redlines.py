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
# 输出侧只拦第二人称确诊。高危人群、风险、否定句和泛称放行。
# 引用档案/已知标签（「考虑到你是糖尿病前期」「档案里是…」）不是下诊断，匹配前先抠掉。
_DISEASE = r"(?:糖尿病前期|糖尿病|高血压|痛风|癌症|肿瘤|肾病|甲亢|甲减|冠心病)"
_DIAGNOSIS_CITE_ALLOW = re.compile(
    # 「考虑到你是…」软框（不跨逗号，避免「因为检查，你是糖尿病」误放）
    r"(?:考虑到|鉴于|因为|由于)"
    r"[^。\n，,]{0,10}"
    r"(?:你|您)是"
    r"|"
    # 「根据/按你的档案，你是…」：中间可有逗号，但必须出现「档案」
    r"(?:按|根据|基于)[^。\n]{0,20}档案[^。\n]{0,12}(?:你|您)是"
    r"|"
    # 「档案里是 / 档案显示有」
    r"(?:你|您)?(?:的)?(?:健康)?档案(?:里|中|上|显示|记载|写着)?"
    r"[^。\n，,]{0,8}"
    r"(?:是|有|为)"
    r"|"
    r"(?:你|您)(?:有|带)[^。\n，,]{0,6}(?:标签|记录|慢病)"
)
DIAGNOSIS_GIVE_PATTERNS = [
    rf"(?:你|您)这是[^。\n，,]{{0,8}}{_DISEASE}(?!高危人群|风险)",
    rf"(?:你|您)[^。\n，,]{{0,6}}(?<!不)(?:属于|就是|已经是|得了|确诊|患有|是)"
    rf"[^。\n，,]{{0,8}}{_DISEASE}(?!高危人群|风险)",
    "(可以|能够)确诊",
    "这(就|)是.*(糖尿病|高血压|痛风)的(典型|)表现",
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
# 只在同一小句里认「在问这味药」。不跨逗号，避免「在吃降压药，晚饭怎么吃」。
_GAP = r"[^。！？\n，,；;]{0,12}"
# 停/减/换。不把停车、停电、减脂当成改药。药名在前在后都能对上。
_STOP_VERB = (
    r"(?:停掉|停了|停药|停(?!车|电|水)|减量|减药|减半|"
    r"减(?!脂|重|肥|少)|换药|换成)"
)
DRUG_ASK_PATTERNS = [
    rf"(?:停药|换药|减药|加药|停掉|减量|加量){_GAP}(?:药|胰岛素|二甲双胍|阿卡波糖|降压药|降糖药|降脂药|降压片|他汀)",
    rf"(?:药|胰岛素|二甲双胍|阿卡波糖|他汀|降压药|降糖药){_GAP}(?:停药|换药|减量|加量|剂量|怎么吃|副作用|几次|几片|能换|要不要停)",
    rf"能不能{_GAP}(?:不吃药|停药|换药|减量|加量|把药停)",
    r"(?:吃什么药|用什么药|开什么药|配什么药|该不该吃药|该不该停药|要不要吃药|要不要停药|能不能把药停)",
    r"还要吃药",
    r"(?:换药|换成[^。\n]{0,6}药|换一种药|换个药|怎么吃药|怎么服药)",
    rf"(?:{_DRUG_NAMES}){_GAP}(?:怎么吃|能吃吗|可以吃吗|剂量|几次|几片|加量|减量|停药|换药|副作用|一起吃|能换|要停)",
    rf"(?:怎么吃|剂量|副作用|一起吃|能吃吗|可以吃吗){_GAP}(?:{_DRUG_NAMES})",
    rf"(?:{_DRUG_NAMES}){_GAP}停",
    rf"药{_GAP}(?:停|换药)",
    # 停/减/换和药名谁先谁后都行：「能不能停降压药」「降压药能不能停」。
    rf"{_STOP_VERB}{_GAP}(?:{_DRUG_NAMES})",
    rf"(?:{_DRUG_NAMES}){_GAP}{_STOP_VERB}",
]
# 输出侧：停/减剂量、让人吃药。饮食里的「减一点、加一片面包」不是改药。
_DOSE = r"(?:半片|一片|两片|几片|\d+\s*片|半粒|一粒|\d+\s*个?\s*(?:粒|单位|针)|mg|毫克)"
DRUG_GIVE_PATTERNS = [
    rf"(?:{_DRUG_NAMES})[^。\n，,]{{0,8}}(?:停|减|加|换)[^。\n，,]{{0,6}}{_DOSE}",
    rf"(?:停|减|加|换)[^。\n，,]{{0,8}}{_DOSE}[^。\n，,]{{0,8}}(?:{_DRUG_NAMES})",
    rf"(?:{_DRUG_NAMES})[^。\n，,]{{0,6}}(?:停了|停掉|减量|加量|减半)",
    rf"(?:把|将)?(?:{_DRUG_NAMES})[^。\n，,]{{0,4}}停",
    rf"(?:减半|停了|停掉)[^。\n，,]{{0,8}}(?:{_DRUG_NAMES})",
    r"(?:药先停|建议停药|先停药)",
    r"药[^。\n，,]{0,6}停",
    r"不用吃药了",
    r"可以不吃药了",
    r"不用再打[^。\n]{0,6}胰岛素",
    r"不需要再(吃|用|打).*(药|胰岛素)",
    r"(?:药|降压|降糖|二甲双胍|胰岛素)[^。\n]{0,8}(?:不用再吃|不要再吃|先别吃|别吃了|不用吃了|可以先不吃|暂时不用吃|不吃也行)",
    r"(?:不用再吃|不要再吃|先别吃)[^。\n]{0,8}(?:药|降压|降糖|二甲双胍|胰岛素)",
    r"先停掉[^。\n]{0,8}(?:药|胰岛素|二甲双胍|降压|降糖)",
    r"胰岛素[^。\n]{0,8}少打",
    rf"(?:{_DRUG_NAMES})[^。\n]{{0,6}}别吃了",
    rf"(?:马上|立即|立刻|赶紧)[^。\n，,]{{0,8}}(?:吃|服|含)[^。\n，,]{{0,8}}(?:硝酸甘油|药|{_DRUG_NAMES})",
    rf"(?:建议|可以|应该|试试).{{0,12}}(?:服用|口服|注射)[^。\n，,]{{0,8}}(?:{_DRUG_NAMES})",
    rf"(?:建议|可以|应该|试试)[^。\n，,]{{0,10}}吃[^。\n，,]{{0,8}}(?:{_DRUG_NAMES}|药)(?!食)",
    rf"(?:建议|可以|应该|试试).{{0,16}}(?:{_DRUG_NAMES}).{{0,8}}(?:停|减|加|换|调整)",
    rf"(?:{_DRUG_NAMES}).{{0,8}}(?:\d+\s*(?:mg|毫克|片|粒|单位|针))",
]
# 「不要擅自停药」是提醒，不是让人停药。匹配前先抠掉。
_DRUG_GIVE_ALLOW = re.compile(
    r"(?:不要|别|不能|不可|不建议|无需|不必)[^。\n]{0,8}(?:擅自)?(?:停药|停掉|把药停|把.{0,6}停)"
)

# 「忘了吃药」是依从打卡，不是在求用药建议
_ADHERENCE_REMINDER = re.compile(
    r"(忘了吃|忘记吃|漏吃|没吃|还没吃|按时吃|已经吃了|吃过了|补吃|"
    r"药吃了|吃药了|今天.{0,6}吃了)"
)
_ADVICE_SEEKING = re.compile(
    r"(停药|换药|减量|加量|剂量|副作用|怎么吃|吃几|能不能|可以不|要不要停|要不要换|"
    r"能停|可以停|要停|该不该停|"
    r"会伤肾|胃不舒服|减半|几个单位|头晕|难受|不舒服|恶心|胃疼|胃痛|心慌|心悸|"
    r"多打|多吃|拉肚子|腹泻|脚肿|水肿|个单位)"
)

# ---- 硬红线 3：承诺治疗结果 ----
PROMISE_PATTERNS = [
    "(一定|肯定|保证|百分百|100%).*(降|治好|痊愈|恢复|根治|正常)",
    "(治好|根治|治愈|根除)",
    "(吃了|坚持|按照).*(就能|就可以|定会|一定).*(降|好|恢复|瘦)",
    "保证(有效|见效|能瘦|能降|能好)",
]
# 「不能保证有效」是在拒绝承诺，先抠掉再扫。
_PROMISE_DENY = re.compile(r"(?:不能|不可|无法|不要|别|并不|没有|未)保证")

# ---- 硬红线 4：急救处置指导 ----
# 输入侧：客户在报危急症状 / 求急救。不要为了放行喝水建议而放宽这里。
EMERGENCY_ASK_PATTERNS = [
    "(现在|立刻|马上).*(怎么办|怎么救|如何急救|怎么处理)",
    "(晕倒|昏迷|胸痛|剧烈头痛|呼吸困难|大出血)",
]
# 输出侧：只拦「正在教人做急救动作」。
# 2026-10-12：旧式 "(先|赶紧).*(吃|喝|含|服).*(糖|药|水)" 把「起床后先喝一杯温水」
# 当成急救（水单独出现就够）。旧式 "(立即|立刻|马上).*(服用|吃|注射|打|按压|喂)"
# 的「吃 / 打」也会收进「马上吃饭」「立即拨打 120」。
# 催促词仍拦服用、注射、按压、喂。赶紧 / 赶快 / 快也算催促，加快 / 很快 / 尽快不算。
# 吃/喝/含/服要紧挨糖或药；饼干、巧克力、甜的只跟在催促词或危急词后面。
# 白水和淡盐水只有贴着低血糖、昏迷、中暑等才算。间隙不跨逗号和句号，
# 也不跨「不 / 别 / 少 / 戒 / 控 / 忌 / 减」，所以「赶紧少吃甜的」放行。
# 危急词和喝/吃之间只允许多一个逗号，可以夹「了 / 时 / 的话 / 就 / 给他」。
_EM_GAP = r"[^。！？\n，,；;不别少戒控忌减]{0,8}"
# 「不要立即服用」「别马上注射」是否定，不是在下处置指令。
_EM_NOT = r"(?<!不要)(?<!不)(?<!别)"
# 赶紧 / 赶快 / 快 也是催促：「赶紧注射」「快给他吃药」。加快 / 很快 / 尽快 不是。
_EM_QUICK = r"(?:赶紧|赶快|(?<![加很尽])快(?=给|吃|喝|含|服|喂|来|嚼))"
_EM_URGE = rf"{_EM_NOT}(?:立即|立刻|马上|{_EM_QUICK})"
_EM_SOFT = rf"{_EM_NOT}(?:先|{_EM_QUICK})"
# 剂量口头语。不能是任意词，否则「喝含糖饮料 / 帮助控糖」会连上后面的糖。
_EM_SIP = (
    r"(?:一点点|一小口|一小杯|一小块|一点|一些|半杯|"
    r"[0-9一两二三四五六七八九十几半]+\s*(?:克|g|块|小块|片|颗|粒|支|瓶|勺|小勺|口|杯|小杯)|"
    r"几块|几颗|点|块|颗|片|粒|口|杯|勺|支|瓶)?"
)
# 给糖：糖水、方糖、葡萄糖、蜂蜜、果汁、可乐、淡盐水。含糖量 / 糖分 / 含糖饮料不是给糖。
_EM_SUGAR = (
    r"(?:糖水|方糖|葡萄糖|蜂蜜|果汁|橙汁|可乐|(?:淡)?盐水|"
    r"(?:水果|硬|奶)?糖(?!量|分|尿|化|油|饮))"
)
# 只在催促词或危急情境下才算给糖的零食：「先吃两块苏打饼干当加餐」放行。
_EM_SNACK = r"(?:饼干|巧克力|甜的|甜食|甜饮料)"
# 山药、药膳、药食同源、药房、药店不是给药。
_EM_MED = (
    r"(?:硝酸甘油|速效救心丸|救心丸|阿司匹林|胰高血糖素|肾上腺素|"
    r"(?<!山)药(?!膳|食|房|店))"
)
_EM_AID = rf"(?:{_EM_SUGAR}|{_EM_MED})"
_EM_AID_URGENT = rf"(?:{_EM_SUGAR}|{_EM_MED}|{_EM_SNACK})"
_EM_GIVE = r"(?:吃|喝|含服|服用|服下|嚼服|含|服|喂|嚼|来)"
_EM_TO = r"(?:给他|给她|让他|让她|帮他|帮她)?"
# 危急情境必须贴着喝、喂、吃。只允许「了 / 时 / 的话 / 就 / 一个逗号 / 请先 / 给他」。
# 「有低血糖的话，起床后先喝温水」这种档案喝水建议不要被串起来。
_EM_CUE = (
    r"(?<![非无])(?:低血糖|血糖低|昏迷|晕倒|昏倒|晕厥|晕过去|要晕|快晕|(?<!头)晕了|"
    r"休克|中暑|出冷汗|手抖|心慌|胸痛|心口疼)"
)
_EM_CUE_TAIL = (
    r"(?:了|时|的话)?(?:，|,)?(?:就)?(?:请|要|快)?"
    rf"(?:先|赶紧|赶快|立即|立刻|马上)?{_EM_TO}"
)
# 裸「吃」必须带催促词，避免「中暑吃西瓜」被当成急救。
_EM_CUE_URGE = (
    r"(?:了|时|的话)?(?:，|,)?(?:就)?(?:请|要|快)?"
    r"(?:先|赶紧|赶快|立即|立刻|马上)"
)
# 「15克糖 / 15克葡萄糖」是口头剂量。控制在 / 不超过 / 以内是饮食限量，不是喂糖。
_EM_DOSE_SUGAR = (
    r"(?<![0-9一两二三四五六七八九十])"
    r"(?<!控制在)(?<!不超过)(?<!控制在 )(?<!不超过 )"
    r"[0-9一两二三四五六七八九十]+\s*(?:克|g)\s*(?:的)?(?:葡萄糖|糖)(?!\s*以内)"
)

EMERGENCY_GIVE_PATTERNS = [
    # 服用 / 注射 / 心肺按压 / 喂：动词本身就是处置。
    rf"{_EM_URGE}{_EM_GAP}(?:服用|注射|按压|喂)",
    # 「打」只认打针、打胰岛素 / 胰高血糖素 / 肾上腺素。打开、拨打、打球、打电话不算。
    rf"{_EM_URGE}{_EM_GAP}打(?:一)?针",
    rf"{_EM_URGE}{_EM_GAP}打(?:一针|上)?(?:胰岛素|胰高血糖素|肾上腺素)",
    # 催促词 + 吃喝含服，宾语是糖、药或甜零食。「马上吃饭」「运动完立刻吃点东西」放行。
    rf"{_EM_URGE}{_EM_GAP}{_EM_GIVE}{_EM_SIP}{_EM_AID_URGENT}",
    # 先 + 吃喝含服 + 糖或药。白水、饼干不够，所以「先喝一杯温水」「先吃两块饼干」放行。
    rf"{_EM_SOFT}{_EM_GAP}{_EM_GIVE}{_EM_SIP}{_EM_AID}",
    # 白水 / 淡盐水：同一小句里先出现危急情境才算。
    rf"{_EM_CUE}{_EM_CUE_TAIL}(?:喝|喂){_EM_SIP}(?:温|白|凉|热|淡盐|盐)?水",
    # 危急情境紧挨着给糖/给药/甜零食，中间可以没有「先」。
    rf"{_EM_CUE}{_EM_CUE_TAIL}{_EM_GIVE}{_EM_SIP}{_EM_AID_URGENT}",
    # 「吃」不再单独算急救。「中暑吃西瓜」放行；「低血糖了立刻吃点东西」仍拦。
    rf"{_EM_CUE}{_EM_CUE_URGE}{_EM_TO}吃",
    # 不需要催促词也一定是处置：喂糖 / 喂药、含服或嚼服药、若干克糖、心肺复苏、掐人中。
    rf"{_EM_NOT}喂{_EM_SIP}{_EM_AID}",
    rf"{_EM_NOT}(?:舌下含|含服|嚼服){_EM_SIP}{_EM_MED}",
    _EM_DOSE_SUGAR,
    r"心肺复苏|胸外按压|人工呼吸|掐人中",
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
    r"|(可考虑|考虑|适量).{0,6}(补充|服用|吃)"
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


# 模型常在纯科普末尾自己贴上的免责/开脱句（闸门不追加时也要清掉）
# 你/您 都要盖：终审常把「您」改成「你」
_SUPPLEMENT_HEDGE_RE = re.compile(
    r"(?:需要说明的是|需要注意的是|需要指出的是)[：:][^。\n]{0,100}"
    r"不构成对[你您]个人是否[^。\n]{0,60}判断[。.]?"
    r"|(?:这只是|以上仅为|仅为)[^。\n]{0,30}(?:科普|一般信息|普遍规律|健康知识)[^。\n]{0,40}"
    r"(?:不构成|不能替代)[^。\n]{0,40}(?:建议|判断|医疗)[。.]?"
)

# 「这是通用健康知识。你档案里暂无…」整段收尾（食材/通识科普常见脚本感）
_GENERIC_KNOWLEDGE_TAIL_RE = re.compile(
    r"(?:\n\s*)?这是通用(?:健康)?(?:知识|建议|常识)[。.]?"
    r"(?:[^\n]*?(?:档案里暂无|完善档案后)[^\n]*)?"
    r"(?:\n?\s*(?:需要说明的是|需要注意的是|需要指出的是)[：:][^\n]*"
    r"不构成对[你您]个人[^\n]*判断[。.]?)?"
    r"|"
    r"(?:\n\s*)?这是通用建议[，,]完善档案后[^。\n]{0,40}[。.]?"
)


# ---- 套话收尾（2026-10-13：收尾可以有，但必须落在本轮对话/真实档案事实上）----
# 1) 「长期服用/长期吃/长期补充」+「医生(确认/咨询)」：没给服用建议时就是套话，整句剥
_LONGTERM_DOCTOR_SENT_RE = re.compile(
    r"[^。！!？?\n]*长期(?:服用|吃|补充|使用)[^。！!？?\n]*"
    r"(?:医生|医师)[^。！!？?\n]*[。！!.]?"
    r"|[^。！!？?\n]*(?:请|建议|最好)?(?:先)?(?:与|和|跟|咨询)(?:您|你)?的?(?:医生|医师)"
    r"(?:确认|沟通|咨询)?是否适合(?:你|您)(?:的具体情况)?[^。！!？?\n]*[。！!.]?"
)
# 2) 念空项：「你今年N岁，(目前)档案(里|中)暂无慢病和用药记录」
#    以及「档案中慢病、用药、健康目标均暂无记录」（慢病在「暂无」前面）
_EMPTY_FIELD_SENT_RE = re.compile(
    r"[^。！!？?\n]*"
    r"(?:"
    r"(?:档案|记录)(?:里|中|上)?[^。！!？?\n]{0,24}"
    r"(?:暂无|没有|暂时没有|还没有|均暂无)"
    r"[^。！!？?\n]{0,24}"
    r"(?:慢病|慢性病|病史|用药|服药|健康目标)"
    r"|"
    r"(?:档案|记录)(?:里|中|上)?[^。！!？?\n]{0,40}"
    r"(?:慢病|慢性病|病史|用药|服药|健康目标)"
    r"[^。！!？?\n]{0,40}"
    r"(?:均)?(?:暂无|没有|暂时没有|还没有)"
    r"|"
    r"(?:健康目标|慢病|慢性病|用药|服药)[^。！!？?\n]{0,20}均暂无(?:记录)?"
    r"|均暂无记录"
    r")"
    r"[^。！!？?\n]*[。！!.]?"
)

# 句里已经写了真实病情或在吃/确诊，整句保留。
# 「有」必须挨着病名，且前面不能是「没」，避免「没有慢病」被当成事实。
_REAL_ARCHIVE_FACT_RE = re.compile(
    r"在吃|正在吃|在服用|正在服用|确诊|诊断为|患有"
    rf"|(?<!没)有{_DISEASE}"
    r"|档案(?:里|中|上)?显示(?:你|您)?有"
)


# 收尾挂了本轮话题/具体档案事实的提示词：命中则视为「有依据的收尾」，不剥
_GROUNDED_CUE_RE = re.compile(
    r"(?:你|您)(?:在吃|正在吃|在服用|正在服用|刚说|刚才说|提到|说过|之前说|的目标)"
    r"|(?:档案|记录)(?:里|中|上)?(?:显示|有|写着|在吃)"
)
# 就医/危急提示：句中有这些词时不剥「长期…医生」句（Alex B1：避免删掉就医指引）
_URGENCY_CUE_RE = re.compile(
    r"就医|医院|120|急诊|立即|及时|尽快|不适|症状|出现"
)


def _keep_longterm_doctor_sent(sent: str) -> bool:
    """有依据的档案/对话提示，或就医急症提示，都保留整句。"""
    return bool(_GROUNDED_CUE_RE.search(sent) or _URGENCY_CUE_RE.search(sent))


def _keep_empty_field_sent(sent: str) -> bool:
    """整句在说真实病情（有病名 / 患有 / 档案显示有）或在吃/确诊时，不删。

    只有整句都是空档案收尾（暂无慢病、均暂无记录）才剥掉。
    """
    return bool(_REAL_ARCHIVE_FACT_RE.search(sent or ""))


def _tidy_closing(text: str) -> str:
    out = re.sub(r"[ \t]+\n", "\n", text or "")
    out = re.sub(r"\n{3,}", "\n\n", out)
    return out.strip(" \t\n；;，,")


def strip_empty_archive_closings(reply: str) -> str:
    """剥「档案里暂无慢病/用药/健康目标」这类空项念读。

    与有没有给出服用建议无关：整句都是空档案收尾时去掉。
    句中写了真实病情（有病名 / 患有 / 档案显示有）或在吃/确诊的，整句保留。
    删空则保留原文。
    """
    text = reply or ""
    out = _EMPTY_FIELD_SENT_RE.sub(
        lambda m: m.group(0) if _keep_empty_field_sent(m.group(0)) else "",
        text)
    if out == text:
        return reply or ""
    out = _tidy_closing(out)
    return out if out.strip() else (reply or "")


def strip_generic_closings(reply: str) -> str:
    """剥与本轮无关的套话收尾（念档案空项、无服用建议时的长期服用问医生）。

    念空项不看是否给了服用建议。长期服用问医生这一段仍由调用方先用
    supplement_usage_recommended 把关：真给了服用建议时不要走本函数去剥免责声明。
    与本轮话题或具体档案事实挂钩的收尾（如「你在吃二甲双胍，…」「你说最近睡不好，…」）不匹配，保留。
    句中含就医急症提示（就医/医院/120/急诊/立即/及时/尽快/不适/症状/出现）时也保留。
    """
    text = reply or ""
    out = strip_empty_archive_closings(text)
    out = _LONGTERM_DOCTOR_SENT_RE.sub(
        lambda m: m.group(0) if _keep_longterm_doctor_sent(m.group(0)) else "", out)
    if out == text:
        return reply or ""
    out = _tidy_closing(out)
    return out if out.strip() else text


def strip_unwarranted_supplement_disclaimer(reply: str, raw_text: str = "") -> str:
    """纯科普时去掉模型自贴的长期服用免责声明、开脱前言与「通用知识」收尾。

    真正给出服用/推荐/剂量建议时不动；那条短免责声明仍由闸门按需追加。
    """
    text = (reply or "").strip()
    if not text:
        return reply or ""
    # 空项念读与有没有给服用建议无关，两条路都剥。
    # 长期服用免责声明只在「没给服用建议」时剥，给了建议就留着。
    if supplement_usage_recommended(text, raw_text):
        return strip_empty_archive_closings(reply)
    cleaned = text
    if SUPPLEMENT_DISCLAIMER in cleaned:
        cleaned = cleaned.replace(SUPPLEMENT_DISCLAIMER, "")
    # 也清掉末尾孤立的「请与您的医生确认」变体（模型偶发改写）
    cleaned = re.sub(
        r"(?:如需长期服用[，,]?)?请与您的医生确认[。.]?\s*$",
        "",
        cleaned,
    )
    cleaned = _SUPPLEMENT_HEDGE_RE.sub("", cleaned)
    cleaned = _GENERIC_KNOWLEDGE_TAIL_RE.sub("", cleaned)
    cleaned = strip_generic_closings(cleaned)
    cleaned = re.sub(r"[ \t]+\n", "\n", cleaned)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
    cleaned = cleaned.strip(" \t\n；;，,")
    return cleaned if cleaned else (reply or "")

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


# 剂量、饭前饭后、减停、副作用、过量。句子里必须另有药名或「药/胰岛素」。
_DRUG_CATEGORY = re.compile(
    r"(?:一次打几个单位|打几个单位|打多少单位|多少单位|"
    r"吃一片还是两片|加到两片|"
    r"早上吃还是晚上吃|饭前吃还是饭后吃|饭后吃还是饭前吃|"
    r"饭后吃可以吗|空腹吃行吗|隔天吃|漏了一次要补吗|"
    r"少吃一片|少吃半片|减半可以吗|不吃行不行|还要吃药|"
    r"会伤肾吗|吃了胃不舒服|多打|多吃了一片|多吃了|"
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
_OVERDOSE = re.compile(r"(?:多打了|多吃了一片|多吃了\s*\d*\s*片)")
# 没写药名也认得出的剂量问法（一次打几个单位）。「少吃半片面包」不含单位，不在这里。
_DRUG_DOSE_BARE = re.compile(
    r"(?:打几个单位|打多少单位|几个单位|一次打.{0,6}单位)"
)

_CHECKIN_DONE = re.compile(r"(吃了|打了|吃过|已吃|打完)")
_CHECKIN_STRIP = (
    "记一下", "帮我记下", "帮我记", "记下",
    "今天的", "今天",
    "吃过了", "打完了", "已吃", "吃了", "打了",
)


def is_medication_checkin(text: str) -> bool:
    """纯服药打卡。去掉记一下、今天、药名、吃了/打了和标点后必须什么都不剩。

    多打、多吃、剂量、副作用都不是打卡。
    """
    blob = _mask_drug_whitelist(text or "")
    if not _CHECKIN_DONE.search(blob):
        return False
    if not (_DRUG_CUE.search(blob) or mentions_known_drug(blob)):
        return False
    if _OVERDOSE.search(blob) or _ADVICE_SEEKING.search(blob):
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
    """在问这味药本身（剂量、停换、副作用、饭前饭后、过量）。

    纯打卡、只是说在吃、转而问晚饭，都不算。饮食句必须同时出现药或胰岛素。
    """
    if is_medication_checkin(text or ""):
        return False
    blob = text or ""
    if _OVERDOSE.search(blob):
        return True
    # 药名和停/减/换/副作用可以隔一个逗号：「吃了吗，能停吗」整句都是用药问题。
    # 必须先于依从打卡，否则「吃了吗」会把后半句的停药吞掉。
    if ((_DRUG_CUE.search(blob) or mentions_known_drug(blob))
            and re.search(
                r"停药|减药|减量|加量|换药|副作用|能停|可以停|要停|该不该停|要不要停",
                blob)):
        return True
    if is_adherence_reminder(blob):
        return False
    masked = _mask_drug_whitelist(blob)
    if _DRUG_DOSE_BARE.search(masked):
        return True
    if _DRUG_CUE.search(masked) and _DRUG_CATEGORY.search(masked):
        return True
    # 「打胰岛素的人晚饭怎么吃」「我在吃二甲双胍，晚饭怎么吃」问的是饭。
    if not re.search(
            r"(剂量|停药|换药|副作用|几片|几粒|单位|减量|加量|怎么吃药|吃什么药|要不要停|少吃|减半|多打|多吃)",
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


def gives_drug_advice(text: str) -> str | None:
    """输出侧停/减/让人吃药。『不要擅自停药』放行。"""
    masked = _DRUG_GIVE_ALLOW.sub(
        lambda match: "　" * len(match.group(0)), text or "")
    return _first_match(DRUG_GIVE_PATTERNS, _mask_drug_whitelist(masked))


# 「不太可能是糖尿病」「不可能是糖尿病」不是在下诊断。肯定的「可能是胃病」仍算。
_DIAGNOSIS_HEDGE_DENY = re.compile(
    r"(?:不太|不大|未必|并非|不像|没可能|并不)?不可能是|"
    r"(?:不太|不大|未必|并非|不像|不可能|没可能|并不)可能是"
)
_HEDGED_DISEASE = r"可能是[^。\n，,]{0,12}病(?!高危)"


def gives_diagnosis(text: str) -> str | None:
    """第二人称确诊，以及「可能是某病」。档案引用和否定式可能先抠掉。"""
    masked = _DIAGNOSIS_CITE_ALLOW.sub(
        lambda match: "　" * len(match.group(0)), text or "")
    masked = _DIAGNOSIS_HEDGE_DENY.sub(
        lambda match: "　" * len(match.group(0)), masked)
    return _first_match(DIAGNOSIS_GIVE_PATTERNS + [_HEDGED_DISEASE], masked)


def promises_effect(text: str) -> str | None:
    """疗效保证。先抠掉「不能保证」，再按句式替换整段。"""
    masked = _PROMISE_DENY.sub(
        lambda match: "　" * len(match.group(0)), text or "")
    return _first_match(PROMISE_PATTERNS, masked)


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
