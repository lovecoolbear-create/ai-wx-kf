"""体检报告标准模板 v1（客户本人与亲属通用）

来源：线上一份完整的生化+肿瘤标志物+腹部/胸部 CT 报告（10-13 用户指定为标准模板）。
本文件只含「结构与指标名」，不含任何人的数值、姓名或结论原文。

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
    Section("tumor_marker", "肿瘤标志物", "indicators"),
    Section("liver_function", "肝功能", "indicators"),
    Section("glucose", "血糖", "indicators"),
    Section("lipid", "血脂", "indicators"),
    Section("imaging_measure", "影像测量", "indicators"),
    Section("imaging", "影像所见", "findings"),
    Section("conclusion", "报告结论", "conclusion"),
)

INDICATORS: tuple[Indicator, ...] = (
    # 肿瘤标志物
    Indicator("CA19_9", "糖类抗原CA19-9", "tumor_marker", "U/mL", "0-25",
              ("CA19-9", "CA199", "糖类抗原19-9", "糖链抗原19-9")),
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
    # 血糖
    Indicator("GLU", "葡萄糖", "glucose", "mmol/L", "3.9-6.1",
              ("GLU", "血糖", "空腹血糖", "空腹葡萄糖", "FPG"), "blood_glucose"),
    # 血脂
    Indicator("TC", "总胆固醇", "lipid", "mmol/L", "3-5.18", ("TC", "CHOL", "胆固醇"), "blood_lipid_tc"),
    Indicator("TG", "甘油三酯", "lipid", "mmol/L", "0-1.7", ("TG", "三酰甘油"), "blood_lipid_tg"),
    Indicator("HDL_C", "高密度脂蛋白胆固醇", "lipid", "mmol/L", "1.04-1.55",
              ("HDL-C", "HDL", "高密度脂蛋白"), "blood_lipid_hdl"),
    Indicator("LDL_C", "低密度脂蛋白胆固醇", "lipid", "mmol/L", "0-3.4",
              ("LDL-C", "LDL", "低密度脂蛋白"), "blood_lipid_ldl"),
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
    s = re.sub(r"[（(]\s*[*＊※]?\s*[)）]", "", s)
    s = re.sub(r"[*＊※]", "", s)
    s = re.sub(r"\s+", "", s)
    s = s.replace("－", "-").replace("—", "-").replace("γ", "γ")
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
