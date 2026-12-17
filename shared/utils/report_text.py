"""体成分 / 体检 / 检验报告：只整理数字，绝不当成一餐。

10-10 事故：三张体成分图 +「帮我梳理一下对比」被记成饮食并回复「已记下这餐」。
10-12 事故：用户说「整体分析这份体检报告」误走体成分对比，回「没有体重/BMI」。
10-16 事故：两张图 +「第一张是昨天，10月15。第二张是今天，10月16」把昨天标到了后一张。
"""
from __future__ import annotations

import re

# 单独的「体重」是日常打卡，不是报告。这些词出现才认作报告。
_STRONG = (
    "体脂率", "内脏脂肪", "体成分", "体检报告", "检验报告", "化验单", "化验报告",
    # 锚在「…报告」整词上。不收单独的「影像」，避免普通片子被当成化验单。
    "检验及放射报告", "检验及影像报告",
    "体测", "骨骼肌", "inbody", "InBody", "体格检查",
)
# 仅体成分语境（不含「体检报告」等化验单词）
_BODY_COMP_STRONG = (
    "体脂率", "内脏脂肪", "体成分", "体测", "骨骼肌", "inbody", "InBody",
)
_WEAK = ("BMI", "bmi", "基础代谢", "体水分", "体脂", "腰臀比")
_COMPARE_ASK = re.compile(r"(梳理|对比|比较|对照|帮我看)")
# 姓名槽：1–8 个汉字，可跟「的」。排除体成分/指示词，避免「分析下体成分报告」误判。
_LAB_NAME_BLOCK = (
    "体成分", "体重", "体脂", "体测", "内脏", "骨骼",
    "对比", "比较", "梳理", "对照",
    "体检", "检验", "化验", "报告", "这份", "这个", "本份",
    # 「分析下/一下」里的语气词，不能当成姓名
    "一下", "下",
)
_LAB_NAME = (
    "(?!" + "|".join(_LAB_NAME_BLOCK) + r")[\u4e00-\u9fff]{1,8}?"
)
# 体检上传过程中的裸问句。没有报告上下文时不能当成整体分析，
# 也不从这里抽姓名（「分析下」里的「下」不是人名）。
_BARE_LAB_OVERALL = re.compile(
    r"^(?:请|麻烦)?(?:帮我|帮忙)?\s*"
    r"(?:整体分析一下|整体分析下|整体分析|分析一下|分析下|帮我看看|给我看看)"
    r"(?:吧|呀|啊|呢|哈|哦|嘛)?"
    r"[。！!？?~～\s]*$"
)

# 化验/体检报告的整体解读请求（不应走体成分数字对比）。
# 分析/解读 与 报告 之间允许插入姓名（及可选「的」、这份/这个）。
_LAB_OVERALL_ASK = re.compile(
    r"(整体|全面|综合)?分析\s*(下|一下)?\s*"
    r"(?:(?:这份|这个|本份)\s*)?"
    r"(?:" + _LAB_NAME + r"的?\s*)?"
    r"(?:(?:这份|这个|本份)\s*)?"
    r"(体检|检验|化验)?报告"
    r"|(体检|检验|化验)报告.{0,8}(整体|全面|综合)?(分析|解读)"
    r"|解读\s*(下|一下)?\s*"
    r"(?:(?:这份|这个)\s*)?"
    r"(?:" + _LAB_NAME + r"的?\s*)?"
    r"(?:(?:这份|这个)\s*)?"
    r"(体检|检验|化验)?报告"
)
_LAB_OVERALL_SUBJECT = re.compile(
    r"(?:整体|全面|综合)?分析\s*(?:下|一下)?\s*"
    r"(?:(?:这份|这个|本份)\s*)?"
    r"(" + _LAB_NAME + r")"
    r"的?\s*"
    r"(?:(?:这份|这个|本份)\s*)?"
    r"(?:体检|检验|化验)?报告"
)

_BLOCK = re.compile(r"(?=\[(?:图片|报告|体检报告)\])")
_DATE = re.compile(
    r"(20\d{2}[-/.年]\d{1,2}[-/.月]\d{1,2}日?|\d{1,2}/\d{1,2}|三天前|今天|昨天)"
)
# 客户用「第N张/第N份」给报告贴日期。说明文字经常粘在最后一张图后面，
# 不能把这句话里第一次出现的「昨天」当成最后一张的日期。
_REL_DAY = r"大前天|前天|昨天|今天|三天前"
_EXPLICIT_DATE = (
    r"(?:20\d{2}\s*[-/年]\s*)?\d{1,2}\s*月\s*\d{1,2}\s*日?"
    r"|20\d{2}\s*[-/.]\s*\d{1,2}\s*[-/.]\s*\d{1,2}"
    r"|\d{1,2}/\d{1,2}"
)
_ORDINAL_LABEL = re.compile(
    rf"第\s*(?P<n>[一二三四五六七八九十]|\d{{1,2}})\s*[张份]"
    rf"(?:图片|报告|图)?"
    rf"(?:\s*(?:是|为|：|:))?"
    rf"(?:\s*(?P<rel>{_REL_DAY}))?"
    rf"(?:的)?"
    rf"(?:\s*[，,、])?"
    rf"(?:\s*(?P<date>{_EXPLICIT_DATE}))?"
)
_CAPTION_CUE = re.compile(
    r"(第\s*(?:[一二三四五六七八九十]|\d{1,2})\s*[张份]"
    r"|从上到下|帮我(?:梳理|对比|比较|看)"
    r"|对比一下|比较一下|梳理一下|对照一下)"
)
_CN_ORD = {
    "一": 1, "二": 2, "三": 3, "四": 4, "五": 5,
    "六": 6, "七": 7, "八": 8, "九": 9, "十": 10,
}
_NUM = r"(\d+(?:\.\d+)?)"
# 括号里的旧读数紧挨在当前值（及可选单位）后面。参考区间带横线，对不上。
_PREV_AFTER = re.compile(
    r"^\s*(?:kg|公斤|千克|%|％|kcal|千卡|大卡)?\s*"
    r"[（(]\s*(?:上次|之前|旧值|旧|原|原先)?\s*"
    + _NUM +
    r"\s*(?:kg|公斤|千克|%|％|kcal|千卡|大卡)?\s*[）)]"
)
_FIELDS = (
    ("体重", re.compile(r"体重\s*[:：]?\s*" + _NUM)),
    ("BMI", re.compile(r"(?:BMI|bmi)\s*[:：]?\s*" + _NUM)),
    ("体脂率", re.compile(r"体脂率?\s*[:：]?\s*" + _NUM)),
    ("内脏脂肪", re.compile(r"内脏脂肪(?:等级)?\s*[:：]?\s*" + _NUM)),
    # 「内脂」不是「内脏脂肪」的子串，两处都写到就都保留。
    ("内脂", re.compile(r"内脂\s*[:：]?\s*" + _NUM)),
    ("骨骼肌", re.compile(r"骨骼肌(?:量|率)?\s*[:：]?\s*" + _NUM)),
    ("基础代谢", re.compile(r"基础代谢(?:率)?\s*[:：]?\s*" + _NUM)),
    ("水分", re.compile(r"(?:体)?水分(?:率|量)?\s*[:：]?\s*" + _NUM)),
    ("皮下脂肪", re.compile(r"皮下脂肪(?:率|量)?\s*[:：]?\s*" + _NUM)),
)
_ORGANIZE_ASK = re.compile(r"(整理|对照|括号)")
_ORGANIZE_TOPIC = re.compile(r"(数据|体成分|体脂|体重|图片|报告|读数|体测)")


def _marked_lab_report(blob: str) -> bool:
    """无日期的 [体检报告] 与带日期的 [体检报告:YYYY-MM-DD] 都算报告前缀。"""
    text = blob or ""
    return "[体检报告]" in text or "[体检报告:" in text


# 「非/不是/并非…体检报告/化验单」是否定。子串「体检报告」不能把这句判成报告。
# 「非」必须贴着报告词，避免「非常好的体检报告」被当成否定。
_NEGATED_LAB_PHRASE = re.compile(
    r"(?:"
    r"(?:并非|不是).{0,8}?"
    r"|(?<![除])非"
    r")"
    r"(?:"
    r"(?:体检|化验)\s*报告"
    r"|检验(?:及(?:放射|影像))?\s*报告"
    r"|化验单"
    r")"
)


def _without_negated_lab(text: str) -> str:
    return _NEGATED_LAB_PHRASE.sub("", text or "")


def looks_like_health_report(text: str) -> bool:
    """体成分、体检、化验。日常「体重 70」或普通餐描不命中。

    否定说法（非体检报告、不是化验单）不算。
    """
    blob = _without_negated_lab(text or "")
    if not blob.strip():
        return False
    if blob.startswith("[报告]") or "[报告]" in blob or _marked_lab_report(blob):
        if any(word in blob for word in _STRONG) or sum(
                1 for word in _WEAK if word in blob) >= 1:
            return True
        if _COMPARE_ASK.search(blob) and ("体重" in blob or "BMI" in blob or "bmi" in blob):
            return True
    # 「检验及放射/影像报告」中间有字，连续子串「检验报告」对不上，靠整词规则补上。
    if _LAB_REPORT_WORD.search(blob) or "化验单" in blob:
        return True
    strong = [word for word in _STRONG if word in blob]
    if strong:
        return True
    weak_hits = [word for word in _WEAK if word in blob]
    if len(weak_hits) >= 2:
        return True
    if weak_hits and "体重" in blob and _COMPARE_ASK.search(blob):
        return True
    return False


def is_bare_lab_overall_ask(text: str) -> bool:
    """整句就是「分析下 / 分析一下 / 整体分析 / 帮我看看」。

    不抽姓名。带了报告行的合批里，只看客户原文那几行。
    「分析下体成分报告」这类不是裸问句。
    """
    lines = [ln.strip() for ln in (text or "").splitlines() if ln.strip()]
    user = [
        ln for ln in lines
        if not (ln.startswith("[体检报告") or ln.startswith("[图片]")
                or ln.startswith("[报告]"))
    ]
    if not user:
        return False
    return all(_BARE_LAB_OVERALL.match(ln) for ln in user)


# 比较只在动词或「做个比较」里算对照。
# 动词：比较一下 / 比较下 / 比较这两份 / 比较两份 / 比较报告。
# 句末：做个比较、帮我比较、做个比较吗。
# 程度副词不算：比较深、比较高、比较多、比较明显、比较好。
# 「比较下」不含比较下来、比较下降。对比、对照仍整词匹配。
_LAB_COMPARE_VERB = re.compile(
    r"(?:对比|对照|"
    r"比较(?:了|过)?(?:"
    r"一下"
    r"|下(?!降|来|滑|跌)"
    r"|[这那哪]\s*些"
    r"|[这那哪]\s*(?:[0-9]{1,2}|[一两二三四五六七八九十几])?\s*[份次个张期项]"
    r"|(?:[0-9]{1,2}|[一两二三四五六七八九十几])\s*[份次个张期项]"
    r"|(?:报告|化验单|化验|体检|检验)"
    r")"
    r"|比较(?:了|过)?(?:[吧呀啊呢哦嘛哈吗])?[。！!？?~～，,、\s]*$"
    r")"
)
# 「检验及放射报告 / 检验及影像报告」必须整词落到「报告」。
# 不匹配单独的「影像」或「影像报告」。
_LAB_REPORT_WORD = re.compile(
    r"(?:体检|化验)\s*报告|检验(?:及(?:放射|影像))?\s*报告"
)
# 「这2份/两份/几份报告」没有「体检/检验/化验」前缀，也算点名了报告。
# 「2月份报告」不是份数，排除「份」后面紧跟「月」。
_COUNTED_LAB_REPORT = re.compile(
    r"(?:这\s*)?(?:[0-9]{1,2}|[一两二三四五六七八九十几])\s*份"
    r"(?!\s*月)[^\n]{0,8}报告"
)
_BODY_COMP_TOPIC = re.compile(r"(体重|体脂|体成分|体测|BMI|bmi|内脏脂肪|骨骼肌)")
# 饮食/餐/运动：不能因为「有报告上下文」或挂起就把生活方式对比收进化验对照。
_LAB_COMPARE_LIFESTYLE = re.compile(
    r"(饮食|早餐|午餐|晚餐|加餐|三餐|这餐|吃饭|吃的|食谱|饭|"
    r"运动|锻炼|健身|跑步|步行|训练)"
)
_LAB_COMPARE_CANCEL = re.compile(
    r"(?:不用了|不要了|取消了|取消|算了|不用|不要|别记了|别记|不要记|"
    r"不记|先不记|先不写|先不了|先不|不是的|不是|不对|别)"
    r"(?:对比|比较|对照)?"
)


def _compare_user_blob(text: str) -> str:
    """对比意图只看客户原文。报告前缀里的摘要不拿来凑「对比」。"""
    lines = []
    for line in (text or "").splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.startswith(("[体检报告", "[图片]", "[报告]")):
            continue
        lines.append(stripped)
    return "\n".join(lines)


def is_lab_compare_cancel(text: str) -> bool:
    """整句就是取消对照：不用了 / 取消 / 算了 / 不要了，以及确认、身份挂起里的否认短句。

    只认整句，避免闲聊里带「不用」把挂起清掉。
    """
    raw = (text or "").strip()
    raw = re.sub(r"^[嗯啊哦]+\s*", "", raw)
    raw = re.sub(r"[。!！~～吧呀啊\s]+$", "", raw)
    if not raw or len(raw) > 12:
        return False
    return bool(_LAB_COMPARE_CANCEL.fullmatch(raw))


def looks_like_lab_sheet(text: str) -> bool:
    """化验/体检单用语，含「检验及放射/影像报告」。单独的「影像」不算。

    「非体检报告」「不是化验单」不算。
    """
    blob = _without_negated_lab(text or "")
    if "化验单" in blob:
        return True
    return bool(_LAB_REPORT_WORD.search(blob))


# 短 VL 常写成「空腹血糖5.09，餐后血糖5.70」，没有「检验报告」四个字。
# 单独一次血糖仪读数不是化验单，仍可当本人打卡。
_LAB_CAPTION_DOC = re.compile(
    r"体检|化验|检验单|检验科|检验结果|报告单|"
    r"参考范围|参考值|参考区间|送检|标本"
)
_LAB_CAPTION_METER = re.compile(r"血糖仪|血糖计")
_LAB_CAPTION_DURATION = re.compile(
    r"\s*(?:个)?(?:小时|分钟|分|天|日|周|月|年)"
)
_LAB_CAPTION_ANALYTES = (
    ("glucose", re.compile(r"血糖|葡萄糖")),
    ("hba1c", re.compile(r"糖化")),
    ("tc", re.compile(r"胆固醇")),
    ("tg", re.compile(r"甘油三酯")),
    ("ldl", re.compile(r"低密度")),
    ("hdl", re.compile(r"高密度")),
    ("ua", re.compile(r"尿酸")),
    ("enzyme", re.compile(r"转氨酶|谷丙|谷草")),
    ("cr", re.compile(r"肌酐")),
    ("wbc", re.compile(r"白细胞")),
    ("hb", re.compile(r"血红蛋白")),
    ("plt", re.compile(r"血小板")),
    ("lipid", re.compile(r"血脂")),
)
_LAB_CAPTION_GLUCOSE = (
    re.compile(r"(?:血糖|葡萄糖)[^\d\n]{0,8}(\d+(?:\.\d+)?)"),
    re.compile(r"(?:空腹|餐后|餐前)[^\d\n]{0,8}(\d+(?:\.\d+)?)"),
    re.compile(
        r"(?:血糖|葡萄糖)[^\d\n]{0,6}\d+(?:\.\d+)?"
        r"\s*[/、,，和]\s*(\d+(?:\.\d+)?)"
    ),
)
_LAB_CAPTION_REF = re.compile(
    r"(?:血糖|葡萄糖|胆固醇|甘油三酯|尿酸|肌酐|糖化)"
    r"[^\n]{0,16}\d+(?:\.\d+)?\s*[-~～]\s*\d+(?:\.\d+)?"
)


def _caption_number_is_duration(blob: str, end: int) -> bool:
    return bool(_LAB_CAPTION_DURATION.match(blob[end:end + 6]))


def _caption_analyte_keys(blob: str) -> list[str]:
    return [key for key, pat in _LAB_CAPTION_ANALYTES if pat.search(blob)]


def _caption_glucose_values(blob: str) -> list[float]:
    found: list[float] = []
    for pat in _LAB_CAPTION_GLUCOSE:
        for match in pat.finditer(blob):
            if _caption_number_is_duration(blob, match.end(1)):
                continue
            value = round(float(match.group(1)), 3)
            if value not in found:
                found.append(value)
    return found


def looks_like_lab_report_caption(text: str) -> bool:
    """识图失败后的短描述像化验/体检单，不能当成客户自己的血糖打卡。

    「血糖仪 5.6」这种单次读数返回 False。两处血糖、血脂组合、或带体检/化验/
    参考范围的读数返回 True。体成分词本身不算化验单。
    """
    blob = text or ""
    if not blob.strip():
        return False
    if looks_like_lab_sheet(blob):
        return True
    analytes = _caption_analyte_keys(blob)
    glucoses = _caption_glucose_values(blob)
    doc = bool(_LAB_CAPTION_DOC.search(blob))
    ref = bool(_LAB_CAPTION_REF.search(blob))
    meter = bool(_LAB_CAPTION_METER.search(blob))
    panel = len(analytes) >= 2 or len(glucoses) >= 2 or ref
    if meter and not (doc or panel):
        return False
    if panel:
        return True
    if doc and (analytes or glucoses):
        return True
    return False


def lab_extraction_caption(extraction) -> str:
    """把没归类成化验单的提取结果摊成一行描述，供上面的硬闸判断。"""
    if extraction is None:
        return ""
    parts: list[str] = []

    def add_metric(metric) -> None:
        name = str(getattr(metric, "name", "") or "").strip()
        value = getattr(metric, "value", None)
        unit = str(getattr(metric, "unit", "") or "").strip()
        ref = str(getattr(metric, "ref_range", "") or "").strip()
        value_text = "" if value is None else str(value)
        bit = " ".join(x for x in (name, value_text, unit, ref) if x)
        if bit:
            parts.append(bit)

    summary = str(getattr(extraction, "summary", "") or "").strip()
    if summary:
        parts.append(summary)
    for finding in getattr(extraction, "findings", None) or []:
        text = str(finding or "").strip()
        if text:
            parts.append(text)
    for metric in getattr(extraction, "metrics", None) or []:
        add_metric(metric)
    for period in getattr(extraction, "periods", None) or []:
        period_summary = str(getattr(period, "summary", "") or "").strip()
        if period_summary:
            parts.append(period_summary)
        for metric in getattr(period, "metrics", None) or []:
            add_metric(metric)
    return "\n".join(parts)


def text_has_lab_report_context(text: str) -> bool:
    """[体检报告] 或像化验单的 [报告]。单独的 [图片] 不算报告上下文。"""
    for line in (text or "").splitlines():
        stripped = line.strip()
        if stripped.startswith("[体检报告"):
            return True
        if stripped.startswith("[报告]") and looks_like_lab_sheet(stripped):
            return True
    return False


def _explicit_lab_report(blob: str) -> bool:
    return bool(_LAB_REPORT_WORD.search(_without_negated_lab(blob or "")))


def _counted_lab_reports(blob: str) -> bool:
    return bool(_COUNTED_LAB_REPORT.search(blob or ""))


_CURVE_WORD = re.compile(r"(曲线|趋势|走势)")
# 这些词在，曲线/趋势也不能把句子从化验对照里摘走。
_LAB_STICKY_CONTEXT = re.compile(r"(体检|化验|检验|报告|化验单|两份单)")


def _curve_compare_not_lab(blob: str) -> bool:
    """对比句里有曲线/趋势/走势，且没有体检、化验、报告。

    「对比曲线」「10.11月的对比曲线」走体重趋势，不挂起等体检图。
    「对比这两份体检报告」「化验对比」没有曲线词，不受影响。
    带了报告/化验/体检/两份单的曲线仍是化验对照。
    """
    if not _CURVE_WORD.search(blob or ""):
        return False
    if _explicit_lab_report(blob) or _counted_lab_reports(blob):
        return False
    if _LAB_STICKY_CONTEXT.search(blob or ""):
        return False
    return True


def is_sticky_lab_compare_ask(text: str) -> bool:
    """无报告上下文时，这句话可以挂起等体检图。

    要有对比/对照，或动词用法的比较（比较一下、比较这两份、做个比较）。
    程度副词「比较深 / 比较高 / 比较好」不算。原文不超过 80 字。
    饮食、餐次、运动、体重、BMI 不算，避免把生活方式对比收成等化验图。
    没点体检/化验/报告的「对比曲线」也不挂起。
    点名了体检/检验/化验报告也可以挂起；这里不把句子当成已有报告上下文。
    """
    blob = _compare_user_blob(text)
    if not blob or len(blob) > 80 or not _LAB_COMPARE_VERB.search(blob):
        return False
    if _curve_compare_not_lab(blob):
        return False
    mentions_lab = _explicit_lab_report(blob)
    if _LAB_COMPARE_LIFESTYLE.search(blob) and not mentions_lab:
        return False
    if not mentions_lab and (
            _BODY_COMP_TOPIC.search(blob)
            or _has_body_comp_snapshot(text or "")
            or any(word in (text or "") for word in _BODY_COMP_STRONG)):
        return False
    return True


def lab_compare_intent_in_lines(lines) -> bool:
    """从新到旧看客户原文。碰到取消就不再算对比；闲聊不打断更早的对比句。"""
    for line in reversed(list(lines or [])):
        text = (line or "").strip()
        if not text:
            continue
        if is_lab_compare_cancel(text):
            return False
        if is_lab_report_compare_ask(text, report_context=True):
            return True
        if is_sticky_lab_compare_ask(text):
            return True
    return False


_TWO_LAB_DATES = re.compile(
    r"(两期|两个日期|2个日期|２个日期|两个体检日|"
    r"有\s*2\s*个日期|有\s*两\s*个日期)"
)


def mentions_two_lab_dates(text: str) -> bool:
    """客户在说刚才那张图有两个体检日 / 两期，还没点「对比」也算。

    饮食、运动里的「两期」不算。认不出日期的句子不在这里编日期。
    """
    blob = _compare_user_blob(text)
    if not blob or len(blob) > 80 or not _TWO_LAB_DATES.search(blob):
        return False
    if _LAB_COMPARE_LIFESTYLE.search(blob) and not (
            _explicit_lab_report(blob) or "日期" in blob or "体检" in blob):
        return False
    return True


def is_lab_report_compare_ask(text: str, *, report_context: bool = False) -> bool:
    """体检/检验/化验语境里的对比、对照，或动词用法的比较。

    程度副词「比较深 / 比较高 / 比较好」不是对照。
    体成分读数或体重/体脂话题仍走数字对比，除非同时点明了体检/检验/化验报告。
    饮食、餐次、运动同样不收进化验对照，即使调用方传了 report_context。
    裸「帮我做下对比」只在已有体检报告上下文时成立，避免空口对比被截走。
    挂起等图不要靠把 report_context 改成 True 来复用本函数。
    """
    blob = _compare_user_blob(text)
    if not blob or not _LAB_COMPARE_VERB.search(blob):
        return False
    # 没点体检/化验/报告的曲线对比不是化验对照，即使调用方传了 report_context。
    if _curve_compare_not_lab(blob):
        return False
    # 点名了体检/检验/化验（含检验及放射/影像报告）才压过体成分、饮食。
    # 「这2份报告」没有这些前缀，但份数+报告也算化验对照；体成分话题仍不收。
    explicit = _explicit_lab_report(blob)
    counted = _counted_lab_reports(blob)
    if _LAB_COMPARE_LIFESTYLE.search(blob) and not explicit:
        return False
    bodyish = bool(
        _has_body_comp_snapshot(text or "")
        or any(word in (text or "") for word in _BODY_COMP_STRONG)
        or _BODY_COMP_TOPIC.search(blob)
    )
    if bodyish and not explicit:
        return False
    if explicit or counted:
        return True
    if report_context and len(blob) <= 80:
        return True
    return False


def is_lab_report_overall_ask(text: str, *, report_context: bool = False) -> bool:
    """用户要整体解读或对照化验/体检报告（不是体成分读数对比）。

    report_context：当前合批或刚保存的体检里已经有报告。
    这时裸「分析下 / 分析一下 / 整体分析 / 帮我看看」，
    以及裸「帮我做下对比 / 比较 / 对照」也走这里，且不发明姓名。
    没有报告上下文时，点明了体检/检验/化验报告的对比仍然算；
    裸问句保持原样，不当成整体分析。
    """
    t = (text or "").strip()
    if not t:
        return False
    if is_lab_report_compare_ask(t, report_context=report_context):
        return True
    if report_context and is_bare_lab_overall_ask(t):
        return True
    if not _LAB_OVERALL_ASK.search(t):
        return False
    # 「分析…报告」若实际是体成分读数/对比，且没点明体检/检验/化验报告，不拦截。
    if not _explicit_lab_report(t):
        if _has_body_comp_snapshot(t) or any(w in t for w in _BODY_COMP_STRONG):
            return False
    return True


def lab_report_overall_subject(text: str) -> str | None:
    """整体分析问句里点到的姓名；没有或不像姓名则 None。"""
    t = (text or "").strip()
    if not t:
        return None
    found = _LAB_OVERALL_SUBJECT.search(t)
    if not found:
        return None
    name = (found.group(1) or "").strip()
    if name.endswith("的"):
        name = name[:-1].strip()
    if (not name or name in _LAB_NAME_BLOCK
            or any(name.startswith(word) for word in _LAB_NAME_BLOCK)):
        return None
    return name


def _is_plain_weight_checkin(text: str) -> bool:
    """日常打卡「今天体重70」：只有一个体重读数、无报告前缀、无对比意图、无体成分词。

    10-13 回归：这类句子被体成分对比截走，体重没落库。
    """
    blob = text or ""
    if "[报告]" in blob or "[图片]" in blob or _marked_lab_report(blob):
        return False
    if _COMPARE_ASK.search(blob) or any(w in blob for w in _BODY_COMP_STRONG):
        return False
    if any(w in blob for w in _WEAK):
        return False
    snaps = [s for s in (_snapshot(c) for c in _chunks(blob)) if s]
    if len(snaps) > 1:
        return False
    fields = snaps[0]["fields"] if snaps else (_snapshot(blob) or {}).get("fields", {})
    return set(fields) <= {"体重"} and len(_FIELDS[0][1].findall(blob)) <= 1


def _has_body_comp_snapshot(text: str) -> bool:
    if _snapshot(text or ""):
        return True
    return any(_snapshot(chunk) for chunk in _chunks(text or ""))


def looks_like_body_comp_compare(text: str) -> bool:
    """仅体成分数字对比路径：文中已有体重/BMI/体脂读数，或体成分强词+对比意图。

    「整体分析这份体检报告」等化验单解读请求返回 False，避免空 BMI 回执。
    """
    blob = text or ""
    if not blob.strip():
        return False
    # 化验整体解读且没有体成分读数 → 不走此路径
    if is_lab_report_overall_ask(blob) and not _has_body_comp_snapshot(blob):
        if not any(w in blob for w in _BODY_COMP_STRONG):
            return False
    if _has_body_comp_snapshot(blob) and not _is_plain_weight_checkin(blob):
        return True
    if any(w in blob for w in _BODY_COMP_STRONG) and (
            _COMPARE_ASK.search(blob) or is_lab_report_overall_ask(blob)):
        return True
    # 带 [报告]/[图片] 前缀的体成分批次（10-10 回归）
    if ("[报告]" in blob or "[图片]" in blob) and (
            any(w in blob for w in _BODY_COMP_STRONG)
            or (sum(1 for w in _WEAK if w in blob) >= 1 and "体重" in blob)):
        return True
    return False


def _chunks(text: str) -> list[str]:
    parts = [p for p in _BLOCK.split(text or "") if p and p.strip()]
    return parts or ([text] if (text or "").strip() else [])


def _has_measurement(text: str) -> bool:
    return any(pattern.search(text or "") for _, pattern in _FIELDS)


def _line_is_user_caption(line: str) -> bool:
    """没有读数、又在给图编号或要求对比的行，是客户说明，不是报告正文。"""
    if _has_measurement(line):
        return False
    return bool(_CAPTION_CUE.search(line or ""))


def _text_for_embedded_date(chunk: str) -> str:
    """日期只从报告正文取。说明里的「昨天/10月15」留给序号标注，不粘到本张。"""
    raw = chunk or ""
    lines = raw.splitlines() or [raw]
    kept = []
    for line in lines:
        if _line_is_user_caption(line):
            continue
        kept.append(_ORDINAL_LABEL.sub(" ", line))
    return "\n".join(kept)


def _ordinal_index(token: str) -> int | None:
    token = (token or "").strip()
    if token.isdigit():
        n = int(token)
        return n if 1 <= n <= 10 else None
    return _CN_ORD.get(token)


def _format_assigned_label(rel: str | None, date: str | None) -> str:
    rel_s = (rel or "").strip()
    date_s = re.sub(r"\s+", "", (date or "").strip())
    if rel_s and date_s:
        return f"{rel_s}（{date_s}）"
    return date_s or rel_s


def _ordinal_label_map(text: str) -> dict[int, str]:
    """第N张/第N份 → 客户写的昨天/今天和显式日期。同一序号取先写到的那次。"""
    found: dict[int, str] = {}
    for match in _ORDINAL_LABEL.finditer(text or ""):
        index = _ordinal_index(match.group("n"))
        if not index or index in found:
            continue
        label = _format_assigned_label(match.group("rel"), match.group("date"))
        if label:
            found[index] = label
    return found


def _previous_value(chunk: str, match: re.Match) -> str | None:
    """当前值后面括号里的旧读数。没有括号就不编一个。"""
    tail = (chunk or "")[match.end(): match.end() + 32]
    found = _PREV_AFTER.search(tail)
    if not found:
        return None
    return found.group(1)


def _snapshot(chunk: str) -> dict | None:
    fields = {}
    prev: dict[str, str] = {}
    for label, pattern in _FIELDS:
        match = pattern.search(chunk or "")
        if not match:
            continue
        fields[label] = match.group(1)
        old = _previous_value(chunk, match)
        if old:
            prev[label] = old
    if not fields:
        return None
    date = ""
    found = _DATE.search(_text_for_embedded_date(chunk))
    if found:
        date = found.group(1)
    return {"date": date, "fields": fields, "prev": prev}


def _show_value(value: str, prev: str | None) -> str:
    if prev:
        return f"{value}（{prev}）"
    return value


def compare_report_numbers(text: str) -> str:
    """按客户标注或报告内日期并列数字。不下诊断，不说已记下。

    有「第N张/第N份」时，用这句话里的昨天/今天/日期当标签，按出现顺序对上报告。
    没有这种标注时，仍用每份正文里的日期，否则「第N份」。
    """
    snaps = []
    for chunk in _chunks(text):
        snap = _snapshot(chunk)
        if snap:
            snaps.append(snap)
    if not snaps:
        snap = _snapshot(text or "")
        if snap:
            snaps.append(snap)
    labels = _ordinal_label_map(text or "")
    if not snaps:
        return "\n".join([
            "这几份读数我按出现顺序列在下面（只对照数字，不下结论）：",
            "· 图里没有对上体重、BMI、体脂、内脂、基础代谢、水分或皮下脂肪这些读数。",
        ])
    if len(snaps) == 1:
        lines = ["这份读数我列在下面（只对照数字，不下结论）："]
    else:
        lines = ["这几份读数我按出现顺序列在下面（只对照数字，不下结论）："]
    for index, snap in enumerate(snaps, 1):
        label = labels.get(index) or snap["date"] or f"第{index}份"
        prev = snap.get("prev") or {}
        bits = [
            f"{name} {_show_value(value, prev.get(name))}"
            for name, value in snap["fields"].items()
        ]
        lines.append(f"· {label}：{'，'.join(bits)}")
    if len(snaps) >= 2:
        first, last = snaps[0], snaps[-1]
        changes = []
        for name in first["fields"]:
            if name in last["fields"] and first["fields"][name] != last["fields"][name]:
                changes.append(f"{name} {first['fields'][name]} → {last['fields'][name]}")
        if changes:
            lines.append("前后变化：" + "；".join(changes) + "。")
    return "\n".join(lines)


def has_body_comp_reading(text: str) -> bool:
    """文里已经有体成分读数。没有读数时不要编。"""
    return _has_body_comp_snapshot(text or "")


def looks_like_body_comp_organize(text: str) -> bool:
    """整理/对照体成分读数，当前句未必自带数字。

    化验整体分析不走这里。有没有读数由调用方拿近文核对，这里不编数字。
    """
    t = (text or "").strip()
    if not t or is_lab_report_overall_ask(t):
        return False
    if not _ORGANIZE_ASK.search(t):
        return False
    return bool(_ORGANIZE_TOPIC.search(t))


def body_comp_report_line(extraction) -> str:
    """体成分/体检图收成一行 [报告]。带上日期和已识别读数，不补姓名。"""
    date = str(getattr(extraction, "exam_date", "") or "").strip()
    summary = str(getattr(extraction, "summary", "") or "").strip()
    bits = [date] if date else []
    bits.append(summary or "体成分/体检数字")
    for metric in getattr(extraction, "metrics", None) or []:
        if isinstance(metric, dict):
            label = metric.get("name") or metric.get("type") or ""
            value = metric.get("value", "")
            unit = metric.get("unit") or ""
        else:
            label = getattr(metric, "name", None) or getattr(metric, "type", None) or ""
            value = getattr(metric, "value", "")
            unit = getattr(metric, "unit", "") or ""
        label = str(label).strip()
        if not label:
            continue
        bits.append(f"{label} {value}{unit}")
    return "[报告] " + " ".join(bit for bit in bits if bit)



# 指标分组：企微可读分段，避免「需关注：A；B；C」堆成一坨。
_SECTION_RULES: list[tuple[str, tuple[str, ...]]] = (
    ("血糖血脂", (
        "blood_glucose", "blood_sugar", "glucose",
        "血糖", "空腹血糖", "餐后血糖", "糖化", "糖化血红蛋白",
        "总胆固醇", "胆固醇", "甘油三酯", "低密度", "高密度",
        "ldl", "hdl", "cholesterol", "triglyceride",
        "total_cholesterol", "ldl_c", "hdl_c",
    )),
    ("肝功 / 肿瘤标志", (
        "alt", "ast", "ggt", "alp", "谷丙", "谷草", "转氨酶",
        "胆红素", "bilirubin", "白蛋白", "albumin",
        "ca19", "ca12", "ca15", "afp", "cea", "psa",
        "甲胎", "癌胚", "肿瘤标志", "糖类抗原",
    )),
    ("肾功能 / 尿酸", (
        "肌酐", "尿素", "尿酸", "egfr", "creatinine", "urea", "uric",
        "血尿素氮", "bun",
    )),
    ("血常规", (
        "白细胞", "红细胞", "血红蛋白", "血小板", "中性粒", "淋巴",
        "wbc", "rbc", "hgb", "plt", "hemoglobin",
    )),
)


def _metric_blob(m: dict) -> str:
    name = str(m.get("name") or m.get("type") or "")
    typ = str(m.get("type") or "")
    return f"{name} {typ}".lower()


def _section_for_metric(m: dict) -> str:
    blob = _metric_blob(m)
    for title, keys in _SECTION_RULES:
        for key in keys:
            if key.lower() in blob:
                return title
    cat = str(m.get("category") or "").lower()
    if cat in ("immune",):
        return "肝功 / 肿瘤标志"
    if cat in ("blood_rt",):
        return "血常规"
    if cat in ("biochem",):
        return "其他生化"
    return "其他指标"


def _format_metric_line(m: dict) -> str:
    name = m.get("name") or m.get("type") or "项目"
    val = m.get("value")
    unit = m.get("unit") or ""
    flag = str(m.get("flag") or "").upper()
    ref = str(m.get("ref_range") or "").strip()
    unit_s = f" {unit}" if unit else ""
    bit = f"{name} {val}{unit_s}".strip()
    if flag == "H":
        bit += " ↑"
    elif flag == "L":
        bit += " ↓"
    if ref:
        bit += f"（参考 {ref}）"
    return f"· {bit}"


def _plain_why_lines(flagged: list[dict], findings: list[str]) -> list[str]:
    """异常怎么回事：通俗、非诊断、可复用模板。"""
    reasons: list[str] = []
    seen: set[str] = set()

    def add(key: str, line: str) -> None:
        if key in seen:
            return
        seen.add(key)
        reasons.append(line)

    for m in flagged:
        blob = _metric_blob(m)
        flag = str(m.get("flag") or "").upper()
        direction = "偏高" if flag == "H" else ("偏低" if flag == "L" else "异常")
        if any(k in blob for k in (
                "blood_glucose", "blood_sugar", "glucose", "血糖", "糖化")):
            add("glucose",
                f"· 血糖相关读数{direction}：常见与近期饮食、睡眠或糖代谢状态有关，"
                "是否达到糖尿病诊断标准须医生结合病史判断，这里不做定性。")
        elif any(k in blob for k in (
                "胆固醇", "甘油三酯", "低密度", "高密度", "ldl", "hdl",
                "cholesterol", "triglyceride")):
            add("lipid",
                f"· 血脂读数{direction}：多与饮食结构、代谢相关，生活方式调整常有帮助；"
                "要不要用药、目标值多少请问医生。")
        elif any(k in blob for k in (
                "alt", "ast", "ggt", "谷丙", "谷草", "转氨酶", "胆红素",
                "bilirubin")):
            add("liver",
                f"· 肝功相关读数{direction}：常反映肝细胞负荷偏大，诱因很多"
                "（脂肪肝、药物、感染等），需复查确认，不能单凭一次化验下结论。")
        elif any(k in blob for k in (
                "ca19", "ca12", "afp", "cea", "psa", "甲胎", "癌胚",
                "肿瘤标志", "糖类抗原")):
            add("tumor",
                f"· 肿瘤标志物{direction}：可受炎症、胆道等问题影响，"
                "单次升高不能定性，须专科结合影像与病史复核。")
        elif any(k in blob for k in ("肌酐", "尿素", "尿酸", "uric", "creatinine")):
            add("kidney",
                f"· 肾功/尿酸读数{direction}：与饮水、饮食、代谢等相关，"
                "是否需要干预请医生看趋势与伴随症状。")
        elif any(k in blob for k in (
                "白细胞", "红细胞", "血红蛋白", "血小板", "wbc", "rbc", "hgb")):
            add("cbc",
                f"· 血常规读数{direction}：原因较杂（感染、缺铁、慢性病等），"
                "须结合症状由医生解读。")

    finding_blob = " ".join(findings)
    if any(k in finding_blob for k in ("囊", "囊肿", "囊性")):
        add("cyst",
            "· 肝/肾囊性灶：体检常见囊性改变，多数需按大小与形态随访，"
            "具体间隔与是否处理须影像科/临床判断。")
    if any(k in finding_blob for k in ("支扩", "支气管扩张", "肺")):
        add("lung",
            "· 肺部影像改变：含义因部位与范围而异，是否需要进一步检查请呼吸/影像科判断。")

    if not reasons and flagged:
        reasons.append(
            "· 以上偏高/偏低项目提示需要关注，具体原因因人而异，"
            "请顾问或医生结合完整报告判断，这里不做疾病诊断。")
    return reasons


def _supplement_lines(payload: dict, flagged: list[dict],
                      findings: list[str], metric_count: int) -> list[str]:
    """需要补充什么：缺页、常见复查（问医生口径），非医嘱。"""
    lines: list[str] = []
    names = " ".join(
        str(m.get("name") or m.get("type") or "") for m in flagged).lower()
    all_names = " ".join(
        str(m.get("name") or m.get("type") or "")
        for m in (payload.get("metrics") or []) if isinstance(m, dict)
    ).lower()

    # 缺页提示：指标很少或明显只有局部面板
    if metric_count < 6:
        lines.append(
            "· 若还有血常规、尿常规、乙肝五项、甲功等未发页，补发后对照会更全。")
    else:
        missing_hints = []
        if "血糖" not in all_names and "glucose" not in all_names:
            missing_hints.append("血糖")
        if not any(k in all_names for k in ("血红蛋白", "白细胞", "wbc", "hgb")):
            missing_hints.append("血常规")
        if missing_hints:
            lines.append(
                "· 当前页未见 "
                + "、".join(missing_hints)
                + " 等，若报告里有可补发，便于整体对照。")

    if any(k in names for k in ("血糖", "glucose", "糖化")):
        lines.append(
            "· 可与医生确认：空腹血糖复测时机，是否需要查糖化血红蛋白。")
    if any(k in names for k in ("alt", "ast", "谷丙", "谷草", "胆红素", "转氨酶")):
        lines.append(
            "· 可与医生确认：肝功复查时间，以及近期用药/饮酒情况是否需要说明。")
    if any(k in names for k in ("ca19", "甲胎", "癌胚", "肿瘤")):
        lines.append(
            "· 肿瘤标志异常时，建议把完整肿瘤标志页与影像一并给专科看，勿自行解读。")
    if findings:
        lines.append(
            "· 影像结论建议对照原片/报告单，向医生确认随访间隔或是否需增强检查。")
    if not lines:
        lines.append(
            "· 若感觉报告页不齐，把缺页补发即可；正式下一步检查以医生意见为准。")
    return lines[:6]


def _drop_clinical_clauses(text: str) -> str:
    """摘要和影像结论里的诊断、用药、疗效保证整句拿掉，不改其余读数。"""
    from shared.constants.redlines import (
        gives_diagnosis, gives_drug_advice, promises_effect,
    )
    parts = re.split(r"([。！？\n])", text or "")
    kept: list[str] = []
    index = 0
    while index < len(parts):
        body = parts[index]
        delim = parts[index + 1] if index + 1 < len(parts) else ""
        blob = body + delim
        if body.strip() and (
                gives_diagnosis(blob) or gives_drug_advice(blob)
                or promises_effect(blob)):
            index += 2
            continue
        kept.append(body)
        if delim:
            kept.append(delim)
        index += 2
    return "".join(kept).strip()


def format_lab_report_brief(payload: dict | None, *,
                            user_ask: str = "") -> str:
    """用草稿/挂起包拼企微分段整体解读（模板路径，无 LLM）。

    分段：身份摘要 → 分类异常指标 → 影像 → 异常怎么回事 → 需要补充什么。
    不做诊断；正式结论须顾问复核。
    """
    payload = payload or {}
    lines: list[str] = []
    summary = _drop_clinical_clauses((payload.get("summary") or "").strip())
    who_bits = [x for x in [
        str(payload.get("patient_name") or "").strip(),
        (f'{payload.get("age")}岁' if payload.get("age") is not None else ""),
        str(payload.get("gender") or "").strip(),
    ] if x]
    exam_date = str(payload.get("exam_date") or "").strip()
    head = " · ".join(who_bits) if who_bits else ""
    if exam_date:
        head = f"{head} · {exam_date}" if head else exam_date
    if head:
        lines.append(f"报告：{head}")
    if summary:
        lines.append(f"摘要：{summary}")

    metrics = [m for m in (payload.get("metrics") or [])[:40]
               if isinstance(m, dict)]
    flagged = [m for m in metrics
               if str(m.get("flag") or "").upper() in ("H", "L")]
    # 按分组收集异常；无 flag 时不硬塞到「需关注」
    sections: dict[str, list[str]] = {}
    order: list[str] = []
    for m in flagged:
        title = _section_for_metric(m)
        if title not in sections:
            sections[title] = []
            order.append(title)
        sections[title].append(_format_metric_line(m))

    if order:
        preferred = [t for t, _ in _SECTION_RULES] + ["其他生化", "其他指标"]
        shown = [t for t in preferred if t in sections]
        for t in order:
            if t not in shown:
                shown.append(t)
        for title in shown:
            lines.append("")
            lines.append(f"【{title}】")
            lines.extend(sections[title][:8])
    elif metrics:
        lines.append("")
        lines.append(f"【指标】已核对 {len(metrics)} 项（未见明确偏高/偏低标记）。")

    findings = []
    for raw in (payload.get("findings") or []):
        cleaned = _drop_clinical_clauses(str(raw).strip())
        if cleaned:
            findings.append(cleaned)
    if findings:
        lines.append("")
        lines.append("【影像】")
        for f in findings[:8]:
            # 单条过长时截断，避免微信气泡墙
            clip = f if len(f) <= 120 else (f[:117] + "…")
            lines.append(f"· {clip}")

    why = _plain_why_lines(flagged, findings)
    if why:
        lines.append("")
        lines.append("【异常怎么回事】（通俗参考，不是诊断）")
        lines.extend(why)

    supp = _supplement_lines(payload, flagged, findings, len(metrics))
    if supp and (flagged or findings or "补充" in (user_ask or "")
                 or "缺" in (user_ask or "")):
        lines.append("")
        lines.append("【需要补充什么】")
        lines.extend(supp)

    # 不再整段粘贴 HealthCommenter 长文，避免与分段重复堆字；
    # 若有简短生活方式句且未覆盖，可留一行提示去 H5/顾问看完整评估。
    comments = (payload.get("comments") or "").strip()
    if comments and "【初步评估】" in comments:
        lines.append("")
        lines.append("（完整生活方式建议已写入草稿，顾问复核后可同步到档案。）")

    if not any([head, summary, metrics, findings, comments]):
        return ""

    lines.append("")
    lines.append("以上仅按已识别读数整理，不做疾病诊断；正式结论须顾问复核。")
    return "\n".join(lines).strip()


def _fmt_num(value) -> str:
    """读数按报告上的样子写。不补一位、也不另造。"""
    if value is None or value == "" or isinstance(value, bool):
        return ""
    if isinstance(value, (int, float)):
        number = float(value)
    else:
        text = str(value).strip()
        try:
            number = float(text)
        except ValueError:
            return text
    if number.is_integer():
        return str(int(number))
    return f"{number:.6f}".rstrip("0").rstrip(".")


def _compare_metric_name(metric: dict) -> str:
    return str(
        metric.get("name") or metric.get("raw_name") or metric.get("type") or ""
    ).strip()


def _compare_flag(metric: dict) -> str:
    return str(metric.get("flag") or metric.get("abnormal_flag") or "").upper()


def _compare_value_bit(metric: dict) -> str:
    value = _fmt_num(metric.get("value"))
    unit = str(metric.get("unit") or "").strip()
    flag = _compare_flag(metric)
    mark = " ↑" if flag == "H" else (" ↓" if flag == "L" else "")
    ref = str(metric.get("ref_range") or "").strip()
    bit = value
    if unit:
        bit = f"{bit} {unit}".strip()
    bit = f"{bit}{mark}".strip()
    if ref:
        bit += f"（参考 {ref}）"
    return bit


def collapse_lab_periods(periods: list[dict] | None) -> list[dict]:
    """同一体检日并成一期。先出现的同名指标留下，调用方应按新到旧传入。

    不编造日期。空日期合成一期「日期未识别」，不因此多算一个体检日。
    """
    buckets: dict[str, dict] = {}
    order: list[str] = []
    for period in periods or []:
        if not isinstance(period, dict):
            continue
        key = str(period.get("exam_date") or "").strip()
        if key not in buckets:
            buckets[key] = {
                "exam_date": key,
                "patient_name": str(period.get("patient_name") or "").strip(),
                "metrics": [],
                "report_id": period.get("report_id"),
                "subject_type": period.get("subject_type") or "",
                "relative_id": period.get("relative_id"),
            }
            order.append(key)
        bucket = buckets[key]
        if not bucket["patient_name"] and period.get("patient_name"):
            bucket["patient_name"] = str(period.get("patient_name") or "").strip()
        seen = {_compare_metric_name(item) for item in bucket["metrics"]}
        for metric in period.get("metrics") or []:
            if not isinstance(metric, dict):
                continue
            name = _compare_metric_name(metric)
            if not name or name in seen:
                continue
            seen.add(name)
            bucket["metrics"].append(metric)
    dated = sorted(key for key in order if key)
    undated = [key for key in order if not key]
    return [buckets[key] for key in dated + undated]


def format_lab_period_compare(periods: list[dict] | None) -> str:
    """同名指标跨体检日并列数值和参考标记。

    只有一个体检日时说明目前只识别到一份，并请再传另一时期。
    不写好转、恶化、确诊，也不给用药建议，不编第二份日期。
    """
    folded = [
        period for period in collapse_lab_periods(periods)
        if period.get("metrics") or period.get("exam_date")
    ]
    if not folded:
        return ""
    lines: list[str] = []
    if len(folded) == 1:
        period = folded[0]
        who = str(period.get("patient_name") or "").strip()
        date = str(period.get("exam_date") or "").strip()
        if who and date:
            label = f"{who}，{date}"
        else:
            label = who or date
        if label:
            lines.append(
                f"目前只识别到一份（{label}），请再传另一时期的体检报告。")
        else:
            lines.append("目前只识别到一份，请再传另一时期的体检报告。")
        named = [
            metric for metric in period.get("metrics") or []
            if _compare_metric_name(metric)
        ]
        if named:
            lines.append("")
            lines.append("这份已识别项目如下（只列数值和参考标记，不下结论）：")
            for metric in named[:40]:
                lines.append(f"· {_compare_metric_name(metric)} {_compare_value_bit(metric)}".strip())
    else:
        whos = {
            str(period.get("patient_name") or "").strip()
            for period in folded if period.get("patient_name")
        }
        who = next(iter(whos)) if len(whos) == 1 else ""
        head = "按同名项目对照如下（只列数值和参考标记，不下结论）："
        lines.append(f"{who}：" + head if who else head)
        names: list[str] = []
        indexed: list[tuple[dict, dict]] = []
        for period in folded:
            found: dict[str, dict] = {}
            for metric in period.get("metrics") or []:
                name = _compare_metric_name(metric)
                if not name:
                    continue
                if name not in names:
                    names.append(name)
                found.setdefault(name, metric)
            indexed.append((period, found))
        for name in names[:40]:
            lines.append("")
            lines.append(f"· {name}")
            for period, found in indexed:
                metric = found.get(name)
                if not metric:
                    continue
                label = str(period.get("exam_date") or "").strip() or "日期未识别"
                lines.append(f"  {label}：{_compare_value_bit(metric)}")
    lines.append("")
    lines.append("以上只对照已识别项目，不下结论。")
    return "\n".join(lines).strip()


def _folded_lab_periods(periods: list[dict] | None) -> list[dict]:
    return [
        period for period in collapse_lab_periods(periods)
        if period.get("metrics") or str(period.get("exam_date") or "").strip()
    ]


def lab_compare_subject_token(periods: list[dict] | None) -> str:
    """签名里的就诊人槽：self 或 r<id>。不放姓名。"""
    rows = list(periods or [])
    kinds = {(row.get("subject_type") or "") for row in rows}
    if kinds == {"self"}:
        return "self"
    if kinds != {"relative"}:
        return ""
    ids = {row.get("relative_id") for row in rows}
    if len(ids) != 1:
        return ""
    raw = next(iter(ids))
    if isinstance(raw, bool) or raw is None:
        return ""
    try:
        number = int(raw)
    except (TypeError, ValueError):
        return ""
    if number <= 0:
        return ""
    return f"r{number}"


def lab_compare_who_label(periods: list[dict] | None) -> str:
    """聊天导语里的称呼：本人，或亲属档上的称呼。"""
    rows = list(periods or [])
    relatives = [row for row in rows if (row.get("subject_type") or "") == "relative"]
    selves = [row for row in rows if (row.get("subject_type") or "") == "self"]
    if relatives and not selves:
        names = {
            str(row.get("patient_name") or "").strip()
            for row in relatives
            if str(row.get("patient_name") or "").strip()
        }
        if len(names) == 1:
            return next(iter(names))
        return "亲属"
    return "本人"


def _period_has_link_metrics(period: dict) -> bool:
    """空日期期可以留在挂起包里，但不能签进对照链接。"""
    for metric in period.get("metrics") or []:
        if not isinstance(metric, dict):
            continue
        if not _compare_metric_name(metric):
            continue
        value = metric.get("value")
        if value is None or value == "":
            continue
        return True
    return False


def lab_compare_link_periods(periods: list[dict] | None) -> list[dict]:
    """能签进链接的两期：都有报告 id、同一就诊人、日期不同，且各有指标。取最近两期。"""
    dated = [
        period for period in _folded_lab_periods(periods)
        if period.get("report_id") and str(period.get("exam_date") or "").strip()
        and _period_has_link_metrics(period)
    ]
    if len(dated) < 2:
        return []
    chosen = dated[-2:]
    try:
        if int(chosen[0]["report_id"]) == int(chosen[1]["report_id"]):
            return []
    except (TypeError, ValueError):
        return []
    if not lab_compare_subject_token(chosen):
        return []
    return chosen


def _indexed_lab_metrics(folded: list[dict]) -> tuple[list[str], list[tuple[dict, dict]]]:
    names: list[str] = []
    indexed: list[tuple[dict, dict]] = []
    for period in folded:
        found: dict[str, dict] = {}
        for metric in period.get("metrics") or []:
            name = _compare_metric_name(metric)
            if not name:
                continue
            if name not in names:
                names.append(name)
            found.setdefault(name, metric)
        indexed.append((period, found))
    return names, indexed


def format_lab_period_compare_chat(
        periods: list[dict] | None, *, link: str, who_label: str = "",
        limit: int = 3,
) -> str:
    """两期及以上：聊天里最多列几项同名增减，完整表走链接。

    没有链接时退回完整文字对照，避免把表裁掉又无处可看。
    """
    folded = _folded_lab_periods(periods)
    url = (link or "").strip()
    if len(folded) < 2 or not url:
        return format_lab_period_compare(periods)
    names, indexed = _indexed_lab_metrics(folded)
    shared = [
        name for name in names
        if sum(1 for _period, found in indexed if name in found) >= 2
    ]
    picked: list[str] = []
    for name in shared + [name for name in names if name not in shared]:
        if name not in picked:
            picked.append(name)
        if len(picked) >= max(1, limit):
            break
    label = (who_label or "").strip() or lab_compare_who_label(folded)
    lines = [
        f"已按{label}档整理两期对照，打开可看表：",
        url,
        "",
        "按同名项目对照如下（只列数值和参考标记，不下结论）：",
    ]
    for name in picked:
        lines.append("")
        lines.append(f"· {name}")
        for period, found in indexed:
            metric = found.get(name)
            if not metric:
                continue
            date = str(period.get("exam_date") or "").strip() or "日期未识别"
            lines.append(f"  {date}：{_compare_value_bit(metric)}")
    lines.append("")
    lines.append("以上只对照已识别项目，不下结论。")
    return "\n".join(lines).strip()


def _exam_date_parts(exam: str) -> tuple[int, int, int] | None:
    match = re.search(
        r"(20\d{2})\s*[-/.年]\s*(\d{1,2})\s*[-/.月]\s*(\d{1,2})",
        exam or "",
    )
    if not match:
        return None
    return int(match.group(1)), int(match.group(2)), int(match.group(3))


def _column_labels(dates: list[str]) -> list[str]:
    parts = [_exam_date_parts(item) for item in dates]
    show_year = bool(parts) and all(parts) and len({item[0] for item in parts if item}) > 1
    labels: list[str] = []
    for raw, part in zip(dates, parts):
        if part is None:
            labels.append((raw or "").strip() or "日期未识别")
            continue
        year, month, day = part
        if show_year:
            labels.append(f"{year}-{month:02d}-{day:02d}")
        else:
            labels.append(f"{month:02d}-{day:02d}")
    return labels


def _metric_float(metric: dict | None) -> float | None:
    if not metric:
        return None
    value = metric.get("value")
    if value is None or isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _delta_bits(older: dict | None, newer: dict | None) -> tuple[str, str]:
    """后一期减前一期。箭头只表示数值增减，不表示好转或恶化。"""
    left = _metric_float(older)
    right = _metric_float(newer)
    if left is None or right is None:
        return "", ""
    diff = right - left
    if abs(diff) < 1e-9:
        return "0", ""
    text = _fmt_num(abs(diff))
    if diff > 0:
        return f"+{text}", "↑"
    return f"-{text}", "↓"


def _range_mark(metric: dict | None) -> str:
    """只照抄报告上的高低标记。空标记不推断。"""
    if not metric:
        return ""
    flag = _compare_flag(metric)
    if flag == "H":
        return "↑"
    if flag == "L":
        return "↓"
    if flag == "N":
        return "范围内"
    return ""


def build_lab_compare_grid(periods: list[dict] | None) -> dict | None:
    """两期同名指标表。没有两期返回 None。不下结论。"""
    folded = _folded_lab_periods(periods)
    if len(folded) < 2:
        return None
    pair = folded[-2:]
    dates = [str(period.get("exam_date") or "").strip() for period in pair]
    names, indexed = _indexed_lab_metrics(pair)
    rows = []
    for name in names:
        cells = []
        metrics = []
        for _period, found in indexed:
            metric = found.get(name)
            metrics.append(metric)
            cells.append({
                "value": _fmt_num(metric.get("value")) if metric else "",
                "unit": str((metric or {}).get("unit") or "").strip(),
                "ref": str((metric or {}).get("ref_range") or "").strip(),
                "mark": _range_mark(metric),
            })
        delta, delta_mark = _delta_bits(metrics[0], metrics[-1])
        rows.append({
            "name": name,
            "cells": cells,
            "delta": delta,
            "delta_mark": delta_mark,
        })
    return {"columns": _column_labels(dates), "rows": rows}


def summarize_lab_reports_for_card(reports, *, limit: int = 4) -> list[str]:
    """给终审的短卡片：谁、哪一天、已识别的若干读数。不写结论。"""
    lines: list[str] = []
    for report in reports or []:
        if (getattr(report, "doc_kind", "") or "") == "body_comp":
            continue
        who = "本人" if (getattr(report, "subject_type", "") or "") != "relative" else "亲属/朋友"
        date = str(getattr(report, "exam_date", "") or "").strip() or "日期未识别"
        bits = []
        for indicator in list(getattr(report, "indicators", None) or [])[:6]:
            name = (
                getattr(indicator, "raw_name", None)
                or getattr(indicator, "name", None) or ""
            ).strip()
            if not name:
                continue
            flag = {"H": "↑", "L": "↓"}.get(
                (getattr(indicator, "abnormal_flag", "") or "").upper(), "")
            value = _fmt_num(getattr(indicator, "value", None))
            bits.append(f"{name} {value}{flag}".strip())
        lines.append(f"{who} {date}：" + "；".join(bits))
        if len(lines) >= limit:
            break
    return lines
