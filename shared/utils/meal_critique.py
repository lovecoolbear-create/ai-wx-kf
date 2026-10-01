"""健康相关图片点评：路由只分大类，具体内容交给模型 + 档案（不靠你逐图定规则）。

- scene=meal：211 饮食结构（规则兜底也只服务这一类）
- scene=exercise：健身/运动场景（强度、恢复、姿势可见信息）
- scene=other：轻量生活方式反馈
语气：实事求是，不硬夸；不诊断、不改药。
"""
from __future__ import annotations

import re
from typing import Any, Optional

# 客户要分析/点评（餐食或运动图都适用）
_ANALYSIS_ASK = re.compile(
    r"(211|二一一|分析|点评|评价|怎么样|改进|建议|怎么吃|吃得?如何|"
    r"营养|结构|合不合理|好不好|练得|动作|强度)"
)

# 「下次不用问，直接分析记下」——餐图/运动图共用
_AUTO_PREF = re.compile(
    r"(不用再?问|别再问|下次直接|以后直接|直接(帮我)?(分析|点评|记录|记下)|"
    r"看到.*(直接|就).*(分析|记)|默认.*(分析|记))"
)

Scene = str  # "meal" | "exercise" | "other"

_VEG = (
    "菜花", "花菜", "西兰花", "豆芽", "白菜", "青菜", "菠菜", "生菜", "芹菜",
    "黄瓜", "西红柿", "番茄", "茄子", "豆角", "豆腐", "菌", "菇", "笋",
    "萝卜", "南瓜", "西葫芦", "莴笋", "油麦菜", "空心菜", "海带", "木耳",
)
_PROTEIN = (
    "肉", "猪", "牛", "羊", "鸡", "鸭", "鱼", "虾", "蛋", "豆腐", "豆干",
    "猪耳", "排骨", "鸡翅", "牛肉", "羊肉",
)
_STARCH = (
    "米饭", "白饭", "米饭", "面", "馒头", "包子", "饼", "粉", "粥", "土豆",
    "红薯", "玉米", "年糕", "米粉", "面条",
)
_OILY = (
    "炸", "红烧", "糖醋", "肥肠", "五花", "猪耳", "油焖", "干锅", "回锅",
    "茄子",  # 吸油
)
_SOUP = ("汤", "羹", "粥")


def wants_meal_analysis(text: str) -> bool:
    """兼容旧名：客户是否在要点评/分析。"""
    return wants_photo_analysis(text)


def wants_photo_analysis(text: str) -> bool:
    t = (text or "").strip()
    return bool(t and _ANALYSIS_ASK.search(t))


def wants_diet_photo_auto(text: str) -> bool:
    """兼容旧名。"""
    return wants_photo_auto(text)


def wants_photo_auto(text: str) -> bool:
    t = (text or "").strip()
    return bool(t and _AUTO_PREF.search(t))


def diet_photo_auto_enabled(shadow_data: Optional[dict]) -> bool:
    """餐图/运动图：开启「自动分析记账」任一偏好即视为开启。"""
    return photo_auto_enabled(shadow_data)


def photo_auto_enabled(shadow_data: Optional[dict]) -> bool:
    prefs = (shadow_data or {}).get("prefs") or {}
    return bool(prefs.get("photo_auto_critique") or prefs.get("diet_photo_auto"))


def with_diet_photo_auto(shadow_data: Optional[dict], enabled: bool = True) -> dict:
    return with_photo_auto(shadow_data, enabled)


def with_photo_auto(shadow_data: Optional[dict], enabled: bool = True) -> dict:
    data = dict(shadow_data or {})
    prefs = dict(data.get("prefs") or {})
    prefs["photo_auto_critique"] = bool(enabled)
    prefs["diet_photo_auto"] = bool(enabled)  # 兼容旧字段
    data["prefs"] = prefs
    return data


def profile_focus_lines(
    *,
    tags: list | None = None,
    meds: list | None = None,
    health: dict | None = None,
) -> list[str]:
    """从档案提炼点评侧重点（给 LLM / 规则兜底共用）。"""
    tags = [str(t) for t in (tags or []) if t]
    meds = [str(m) for m in (meds or []) if m]
    health = health or {}
    metrics = health.get("metrics") or {}
    lines: list[str] = []

    tag_blob = " ".join(tags)
    if any(k in tag_blob for k in ("糖尿", "血糖", "糖耐", "代谢")):
        lines.append("关注餐后血糖：主食分量、进餐顺序（汤→菜→肉→主食）、少油炸")
    if any(k in tag_blob for k in ("血压", "高血")):
        lines.append("关注血压：少盐少酱料、控制肥腻与加工肉")
    if any(k in tag_blob for k in ("血脂", "肥胖", "减重", "超重")):
        lines.append("关注体重/血脂：控制油脂与主食分量，多嚼慢咽蔬菜")
    if any(k in tag_blob for k in ("尿酸", "痛风")):
        lines.append("关注尿酸：内脏/浓汤适量，多喝白水，配足蔬菜")

    bg = metrics.get("blood_glucose") or {}
    if bg.get("latest") and not any("血糖" in x for x in lines):
        lines.append(
            f"近期有血糖记录（最近 {bg.get('latest')}{bg.get('unit') or 'mmol/L'}），"
            "点评偏向稳餐后血糖的吃法"
        )
    wt = metrics.get("weight") or {}
    if wt.get("latest") and not any("体重" in x for x in lines):
        lines.append(f"档案有体重记录（最近 {wt.get('latest')}kg），可点到主食/油脂分量")

    if meds:
        lines.append("有在服药物：只给饮食生活方式建议，不评价、不调整用药")

    if not lines:
        lines.append("通用 211：蔬菜约一半、优质蛋白约 1/4、主食约 1/4；不确定处写「从照片看」")
    return lines[:4]


def _hits(desc: str, words: tuple[str, ...]) -> list[str]:
    return [w for w in words if w in (desc or "")]


def rule_fallback_critique(
    meal_desc: str,
    *,
    focus: list[str] | None = None,
    logged: bool = True,
    scene: Scene = "meal",
) -> str:
    """无 LLM 时的薄兜底；meal 有 211 结构，exercise 只点活动与恢复，不编造动作评分。"""
    if scene == "exercise":
        return _rule_fallback_exercise(meal_desc, focus=focus, logged=logged)
    if scene == "other":
        head = "已收到这张图。" if logged else "从照片看，"
        return head + "和健康相关的信息有限；若要记账，直接说是饮食还是运动就行。"
    desc = (meal_desc or "").strip() or "这餐"
    veg = _hits(desc, _VEG)
    protein = _hits(desc, _PROTEIN)
    starch = _hits(desc, _STARCH)
    oily = _hits(desc, _OILY)
    soup = _hits(desc, _SOUP)

    parts: list[str] = []
    if logged:
        parts.append("已记下这餐。")

    # 分段排版：结构 / 建议 分行，避免一坨长文
    struct_lines: list[str] = []
    if veg:
        struct_lines.append(f"· 蔬菜：{'、'.join(veg[:3])}")
    else:
        struct_lines.append("· 蔬菜：偏少（211 最好约占一半）")
    if protein:
        struct_lines.append(f"· 蛋白：{'、'.join(protein[:2])}")
    else:
        struct_lines.append("· 蛋白：偏少")
    if starch or "饭" in desc:
        struct_lines.append("· 主食：米饭/淀粉类，注意分量")
    else:
        struct_lines.append("· 主食：图里不太明显")

    block_struct = "从照片看（211）\n" + "\n".join(struct_lines)
    parts.append(block_struct)

    tips: list[str] = []
    if oily:
        tip_o = "、".join(oily[:2])
        tips.append(f"{tip_o}偏油或偏肥，少夹几块，多夹清淡菜")
    if starch or "饭" in desc:
        tips.append("主食建议减量；先菜和蛋白再吃主食")
    if soup:
        tips.append("可先喝汤再吃菜→肉→少量主食")
    elif any("血糖" in f or "餐后" in f for f in (focus or [])):
        tips.append("进餐顺序：汤/蔬菜 → 蛋白 → 少量主食")
    if not veg:
        tips.append("下一餐把蔬菜加到约占一半")
    if not protein:
        tips.append("可加蛋/豆制品/瘦肉一小份补蛋白")
    if not tips:
        tips.append("按 211 核对：菜一半、蛋白和主食各约 1/4")

    block_tips = "建议\n" + "\n".join(f"· {t}" for t in tips[:3])
    parts.append(block_tips)
    text = "\n\n".join(parts)
    if len(text) > 420:
        text = text[:417] + "…"
    return text


def _rule_fallback_exercise(
    desc: str,
    *,
    focus: list[str] | None = None,
    logged: bool = True,
) -> str:
    d = (desc or "").strip() or "这次运动"
    short = d if len(d) <= 48 else d[:48] + "…"
    parts = []
    if logged:
        parts.append("已记下这次运动。")
    parts.append(f"从照片看\n· {short}")
    tips = ["动作不舒服就减一点重量或组数，别硬撑"]
    if any("血糖" in f or "餐后" in f for f in (focus or [])):
        tips.append("若刚练完，可留意后续血糖波动并记一笔")
    if any("血压" in f for f in (focus or [])):
        tips.append("憋气用力时放慢节奏，感觉头晕就停下休息")
    tips.append("练后补水、拉伸，比多拍一张更有用")
    parts.append("建议\n" + "\n".join(f"· {t}" for t in tips[:3]))
    text = "\n\n".join(parts)
    return text[:417] + "…" if len(text) > 420 else text


def build_critique_user_payload(
    meal_desc: str,
    *,
    tags: list | None = None,
    meds: list | None = None,
    health: dict | None = None,
    logged: bool = True,
    scene: Scene = "meal",
) -> dict[str, Any]:
    focus = profile_focus_lines(tags=tags, meds=meds, health=health)
    scene = scene if scene in ("meal", "exercise", "other") else "meal"
    frameworks = {
        "meal": "211（蔬菜约1/2，蛋白约1/4，主食约1/4）",
        "exercise": "可见活动类型/强度线索 + 恢复与安全（不编造未出现的组数重量）",
        "other": "仅基于可见信息的轻量健康相关反馈",
    }
    return {
        "scene": scene,
        "image_description": (meal_desc or "").strip()[:400],
        "meal_description": (meal_desc or "").strip()[:400],  # 兼容旧字段
        "profile_focus": focus,
        "tags": list(tags or []),
        "meds": list(meds or [])[:8],
        "recent_metrics_hint": _metric_hint(health),
        "already_logged": bool(logged),
        "framework": frameworks[scene],
    }


def _metric_hint(health: dict | None) -> str:
    health = health or {}
    m = health.get("metrics") or {}
    bits = []
    for key, label in (
        ("blood_glucose", "血糖"),
        ("blood_pressure", "血压"),
        ("weight", "体重"),
    ):
        st = m.get(key) or {}
        if st.get("latest"):
            unit = st.get("unit") or ""
            bits.append(f"{label}最近{st['latest']}{unit}")
    return "；".join(bits) if bits else "暂无近期指标"


PHOTO_CRITIQUE_SYSTEM = """你是私域健康助理的图片点评助手（营养/运动/生活方式建议，非医生）。

输入含 scene（meal|exercise|other）、image_description、档案重点。按 scene 点评。

语气：
- 实事求是，不硬夸「很棒/点赞」；问题用温和可执行说法，不指责、少用 emoji；
- 只依据照片描述里出现的信息，禁止编造菜名、重量、组数、时长。

【排版（必须遵守，微信气泡里要好扫读）】
- 用换行分段，不要把所有信息挤成一整段；
- 小节之间空一行；条目用「· 」开头，一行一条；
- meal 推荐结构：
  （可选一行）已记下这餐。
  从照片看（211）
  · 蔬菜：…
  · 蛋白：…
  · 主食：…
  （空行）
  建议
  · …
  · …
- exercise 推荐结构：
  （可选）已记下这次运动。
  从照片看
  · …
  （空行）
  建议
  · …
  · …
- 不要用 markdown 标题符号 #，不要表格。

内容要点：
- meal：按 211 对照；油大/主食多/肥腻多就直说；建议 1～3 条，结合 profile_focus；
- exercise：可见活动与强度线索；看不清姿势就说不评价动作对错；建议侧重恢复/安全；
- other：一两句 + 引导说明要记饮食还是运动。

共通：
- already_logged=true 时开头写「已记下…」；false 不假装已记账；
- 全文约 120～260 字（含换行）；禁止诊断、改药、承诺疗效；
- 只输出点评正文。"""

# 兼容旧 import 名
MEAL_CRITIQUE_SYSTEM = PHOTO_CRITIQUE_SYSTEM
