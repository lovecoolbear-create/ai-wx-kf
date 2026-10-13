"""体检报告标准模板 v1（客户本人与亲属通用）

来源：线上一份完整的生化+肿瘤标志物+腹部/胸部 CT 报告（10-13 用户指定为标准模板），
并补上那份报告里没有、但体检常见的分区（血常规、肾功能、糖化、尿常规、甲功、
血压/体格、常见肿瘤标志物）。
本文件只含「结构与指标名」，不含任何人的数值、姓名或结论原文。
参考区间是展示兜底（成人常见印刷值，方法学不同会不一样）；每份报告仍以印出的区间为准。

用途：
- report_indicator.code 对齐到这里的 code；匹配不到的指标保留原名，code="other"。
- 分区 section 用于「历次报告」页分组展示与跨报告对比。

AI 边界：模板只做整理归类，不承载任何医学判断；异常标记一律取报告印出的
H/L/N 原样，不由系统推断。解读须顾问确认。

升级：新增指标/分区请新建 v2 文件并递增 TEMPLATE_VERSION，旧报告保留其 template_version。
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

TEMPLATE_VERSION = "lab_v1"
OTHER_CODE = "other"


@dataclass(frozen=True)
class Section:
    code: str
    name: str
    kind: str  # "indicators"=数值指标 | "findings"=文字所见 | "conclusion"=报告结论


@dataclass(frozen=True)
class Indicator:
    code: str
    name: str
    section: str
    unit: str = ""
    ref_range: str = ""          # 模板参考区间（展示兜底；以每份报告印出的为准）
    synonyms: tuple = field(default_factory=tuple)
    metric_type: str = "other"   # 与打卡 Metric.type 对齐（血糖/血脂等可进趋势）


SECTIONS: tuple[Section, ...] = (
    Section("basic", "基本信息", "indicators"),
    Section("blood_routine", "血常规", "indicators"),
    Section("urine_routine", "尿常规", "indicators"),
    Section("liver_function", "肝功能", "indicators"),
    Section("kidney_function", "肾功能", "indicators"),
    Section("glucose", "血糖", "indicators"),
    Section("lipid", "血脂", "indicators"),
    Section("thyroid", "甲状腺功能", "indicators"),
    Section("tumor_marker", "肿瘤标志物", "indicators"),
    Section("imaging_measure", "影像测量", "indicators"),
    Section("imaging", "影像所见", "findings"),
    Section("conclusion", "报告结论", "conclusion"),
)

INDICATORS: tuple[Indicator, ...] = (
    # 基本信息（血压拆成收缩/舒张，才能各存一个数；体重无统一印刷区间）
    Indicator("SBP", "收缩压", "basic", "mmHg", "90-139",
              ("收缩压", "SBP", "高压"), "blood_pressure_sys"),
    Indicator("DBP", "舒张压", "basic", "mmHg", "60-89",
              ("舒张压", "DBP", "低压"), "blood_pressure_dia"),
    Indicator("WEIGHT", "体重", "basic", "kg", "因身高而异",
              ("体重", "WT", "体重(kg)"), "weight"),
    Indicator("BMI", "体质指数", "basic", "kg/m2", "18.5-23.9",
              ("BMI", "体质指数", "身体质量指数")),
    Indicator("WAIST", "腰围", "basic", "cm", "男<90/女<85",
              ("腰围", "WC", "腰围(cm)")),
    # 血常规
    Indicator("WBC", "白细胞", "blood_routine", "10^9/L", "3.5-9.5",
              ("白细胞", "白细胞计数", "WBC", "白血球")),
    Indicator("RBC", "红细胞", "blood_routine", "10^12/L", "男4.3-5.8/女3.8-5.1",
              ("红细胞", "红细胞计数", "RBC")),
    Indicator("HGB", "血红蛋白", "blood_routine", "g/L", "男130-175/女115-150",
              ("血红蛋白", "血红蛋白浓度", "HGB", "Hb")),
    Indicator("HCT", "红细胞压积", "blood_routine", "%", "男40-50/女35-45",
              ("红细胞压积", "红细胞比容", "血细胞比容", "HCT")),
    Indicator("PLT", "血小板", "blood_routine", "10^9/L", "125-350",
              ("血小板", "血小板计数", "PLT")),
    Indicator("NEUT_PCT", "中性粒细胞百分比", "blood_routine", "%", "40-75",
              ("中性粒细胞百分比", "中性粒细胞比率", "中性粒细胞%", "NEUT%", "N%")),
    Indicator("LYMPH_PCT", "淋巴细胞百分比", "blood_routine", "%", "20-50",
              ("淋巴细胞百分比", "淋巴细胞比率", "淋巴细胞%", "LYMPH%", "L%")),
    # 尿常规（定性项；与血常规/血糖的同名缩写分开，避免「白细胞」「葡萄糖」被并错）
    Indicator("URO", "尿胆原", "urine_routine", "", "阴性或弱阳性",
              ("尿胆原", "URO", "UBG")),
    Indicator("PRO", "尿蛋白", "urine_routine", "", "阴性",
              ("尿蛋白", "尿蛋白质", "PRO", "U-PRO")),
    Indicator("U_GLU", "尿糖", "urine_routine", "", "阴性",
              ("尿糖", "尿葡萄糖", "U-GLU", "GLU(尿)")),
    Indicator("BLD", "尿隐血", "urine_routine", "", "阴性",
              ("尿隐血", "隐血", "潜血", "BLD", "OB")),
    Indicator("U_WBC", "尿白细胞", "urine_routine", "", "阴性",
              ("尿白细胞", "白细胞(尿)", "LEU", "U-WBC", "镜检白细胞")),
    # 肿瘤标志物
    Indicator("CA19_9", "糖类抗原CA19-9", "tumor_marker", "U/mL", "0-25",
              ("CA19-9", "CA199", "糖类抗原19-9", "糖链抗原19-9")),
    Indicator("AFP", "甲胎蛋白", "tumor_marker", "ng/mL", "0-7",
              ("AFP", "甲胎蛋白")),
    Indicator("CEA", "癌胚抗原", "tumor_marker", "ng/mL", "0-5",
              ("CEA", "癌胚抗原")),
    Indicator("CA125", "糖类抗原CA125", "tumor_marker", "U/mL", "0-35",
              ("CA125", "CA-125", "糖类抗原125", "糖链抗原125")),
    Indicator("PSA", "前列腺特异性抗原", "tumor_marker", "ng/mL", "0-4",
              ("PSA", "tPSA", "总PSA", "前列腺特异性抗原", "前列腺特异抗原")),
    # 肝功能
    Indicator("TBIL", "总胆红素", "liver_function", "umol/L", "0-26", ("TBIL", "TBil", "T-BIL")),
    Indicator("DBIL", "直接胆红素", "liver_function", "umol/L", "0-4", ("DBIL", "DBil", "结合胆红素")),
    Indicator("IBIL", "间接胆红素", "liver_function", "umol/L", "0-22", ("IBIL", "IBil", "非结合胆红素")),
    Indicator("TP", "总蛋白", "liver_function", "g/L", "65-85", ("TP", "血清总蛋白")),
    Indicator("ALB", "白蛋白", "liver_function", "g/L", "40-55", ("ALB", "血清白蛋白")),
    Indicator("GLB", "球蛋白", "liver_function", "g/L", "20-40", ("GLB", "GLO")),
    Indicator("AG_RATIO", "白球比", "liver_function", "", "1.2-2.4", ("A/G", "白球比例", "白蛋白/球蛋白")),
    Indicator("PA", "前白蛋白", "liver_function", "mg/L", "200-430", ("PA", "PAB", "前清蛋白")),
    Indicator("ALT", "丙氨酸氨基转移酶", "liver_function", "U/L", "9-50", ("ALT", "谷丙转氨酶", "GPT")),
    Indicator("AST", "天门冬氨酸氨基转移酶", "liver_function", "U/L", "15-40",
              ("AST", "谷草转氨酶", "天冬氨酸氨基转移酶", "GOT")),
    Indicator("AST_ALT", "AST/ALT", "liver_function", "", "", ("谷草/谷丙", "AST/ALT比值")),
    Indicator("GGT", "谷氨酰转肽酶", "liver_function", "U/L", "10-60",
              ("GGT", "γ-谷氨酰转肽酶", "γ-GT", "r-GT", "谷氨酰转移酶")),
    Indicator("ALP", "碱性磷酸酶", "liver_function", "U/L", "45-125", ("ALP", "AKP")),
    Indicator("LDH", "乳酸脱氢酶", "liver_function", "U/L", "120-250", ("LDH", "LD")),
    Indicator("TBA", "总胆汁酸", "liver_function", "umol/L", "0-15", ("TBA",)),
    Indicator("CHE", "胆碱酯酶", "liver_function", "U/L", "5000-12000", ("CHE", "ChE")),
    # 肾功能（BUN 与 UREA 是同一项的两种叫法）
    Indicator("BUN", "尿素", "kidney_function", "mmol/L", "2.9-8.2",
              ("尿素", "尿素氮", "血尿素氮", "BUN", "UREA")),
    Indicator("CREA", "肌酐", "kidney_function", "umol/L", "男57-97/女41-73",
              ("肌酐", "血肌酐", "CREA", "Cr", "肌酸酐")),
    Indicator("UA", "尿酸", "kidney_function", "umol/L", "男208-428/女155-357",
              ("尿酸", "血尿酸", "UA", "URIC"), "uric_acid"),
    Indicator("EGFR", "估算肾小球滤过率", "kidney_function", "mL/min/1.73m2", ">=90",
              ("eGFR", "EGFR", "肾小球滤过率", "估算肾小球滤过率")),
    # 血糖 / 糖化
    Indicator("GLU", "葡萄糖", "glucose", "mmol/L", "3.9-6.1",
              ("GLU", "血糖", "空腹血糖", "空腹葡萄糖", "FPG"), "blood_glucose"),
    Indicator("HBA1C", "糖化血红蛋白", "glucose", "%", "4.0-6.0",
              ("HbA1c", "HBA1C", "A1C", "糖化血红蛋白"), "hba1c"),
    # 血脂
    Indicator("TC", "总胆固醇", "lipid", "mmol/L", "3-5.18", ("TC", "CHOL", "胆固醇"), "blood_lipid_tc"),
    Indicator("TG", "甘油三酯", "lipid", "mmol/L", "0-1.7", ("TG", "三酰甘油"), "blood_lipid_tg"),
    Indicator("HDL_C", "高密度脂蛋白胆固醇", "lipid", "mmol/L", "1.04-1.55",
              ("HDL-C", "HDL", "高密度脂蛋白"), "blood_lipid_hdl"),
    Indicator("LDL_C", "低密度脂蛋白胆固醇", "lipid", "mmol/L", "0-3.4",
              ("LDL-C", "LDL", "低密度脂蛋白"), "blood_lipid_ldl"),
    # 甲状腺功能
    Indicator("TSH", "促甲状腺激素", "thyroid", "mIU/L", "0.27-4.2",
              ("TSH", "促甲状腺激素", "促甲状腺素")),
    Indicator("FT3", "游离三碘甲状腺原氨酸", "thyroid", "pmol/L", "3.1-6.8",
              ("FT3", "游离T3", "游离三碘甲状腺原氨酸", "游离三碘甲腺原氨酸")),
    Indicator("FT4", "游离甲状腺素", "thyroid", "pmol/L", "12-22",
              ("FT4", "游离T4", "游离甲状腺素", "游离四碘甲状腺原氨酸")),
    # 影像测量（数值来自影像报告，仅记录不解读）
    Indicator("LIVER_CYST_MAX", "肝内囊性低密度灶长径", "imaging_measure", "mm", "",
              ("肝囊肿长径", "肝内低密度灶长径")),
    Indicator("KIDNEY_CYST_MAX", "双肾囊性低密度灶较大者长径", "imaging_measure", "mm", "",
              ("肾囊肿长径", "双肾低密度灶长径")),
)

_BY_CODE = {i.code: i for i in INDICATORS}
_SECTION_BY_CODE = {s.code: s for s in SECTIONS}


def _norm(name: str) -> str:
    """去掉报告里的星号标注/括号注释/空白，统一大小写与连字符。"""
    s = (name or "").strip()
    s = s.replace("（", "(").replace("）", ")")
    s = re.sub(r"[（(]\s*[*＊※]?\s*[)）]", "", s)
    s = re.sub(r"[*＊※]", "", s)
    s = re.sub(r"\s+", "", s)
    s = s.replace("－", "-").replace("—", "-").replace("γ", "γ")
    s = s.replace("％", "%")
    return s.upper()


_ALIAS: dict[str, str] = {}
for _ind in INDICATORS:
    for _n in (_ind.name, _ind.code, *_ind.synonyms):
        _ALIAS.setdefault(_norm(_n), _ind.code)
# 按打卡 type 回退（血糖/血脂 type 已由提取器标好）
_BY_METRIC_TYPE = {i.metric_type: i.code for i in INDICATORS if i.metric_type != "other"}


def match_indicator(name: str, metric_type: str = "") -> str:
    """报告指标名 → 模板 code；匹配不到返回 OTHER_CODE（原名另存，不丢）。"""
    key = _norm(name)
    if key in _ALIAS:
        return _ALIAS[key]
    # 「XXX(干化学)」这类带括号后缀
    base = re.sub(r"[（(].*?[)）]$", "", key)
    if base and base in _ALIAS:
        return _ALIAS[base]
    # 只在报告没给名字时才按 type 回退（避免「餐后血糖」被并进空腹葡萄糖）
    if not key and metric_type in _BY_METRIC_TYPE:
        return _BY_METRIC_TYPE[metric_type]
    return OTHER_CODE


def get_indicator(code: str) -> Indicator | None:
    return _BY_CODE.get(code)


def section_of(code: str) -> str:
    ind = _BY_CODE.get(code)
    return ind.section if ind else OTHER_CODE


def section_name(code: str) -> str:
    s = _SECTION_BY_CODE.get(code)
    return s.name if s else "其他指标"


def normalize_flag(flag: str) -> str:
    """只认报告印出的标记：H/L/N/""，其余一律空（系统不自行判断异常）。"""
    f = (flag or "").strip().upper()
    if f in ("H", "↑", "高", "偏高"):
        return "H"
    if f in ("L", "↓", "低", "偏低"):
        return "L"
    if f in ("N", "正常"):
        return "N"
    return ""
