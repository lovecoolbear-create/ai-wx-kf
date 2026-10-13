"""健康相关图片点评：路由只分大类，内容交给模型（不靠你逐图定规则）。

- scene=meal：认得出的食物、大致热量、一两句总评，建议可选
- scene=exercise：健身/运动场景（强度、恢复、姿势可见信息）
- scene=other：轻量生活方式反馈
不诊断、不改药。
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
_FRUIT = ("水果", "苹果", "香蕉", "橙", "莓", "葡萄", "梨", "桃", "瓜")
_WHOLE = ("糙米", "燕麦", "藜麦", "玉米", "红薯", "紫薯", "全麦", "杂粮", "糙米饭")

# 哈佛健康餐盘口径的 211：用手掌/拳头估量，不按盘面百分比硬套
PLATE_211 = (
    "211餐盘（哈佛健康餐盘）：2拳蔬菜、1拳（约一掌）蛋白质、1拳全谷物；"
    "水果适量、不拿水果代替蔬菜；用好油（少油炸少肥腻）；多喝水。"
    "白米饭/精制面算主食但不是全谷物，要点出并建议减量或换成杂粮。"
)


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
    """运动图和规则兜底用的侧重点。餐图 LLM 不走这里，避免写成该批评什么。"""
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
        lines.append(f"档案有体重记录（最近 {wt.get('latest')}kg）")

    if meds:
        lines.append("有在服药物：只给饮食生活方式建议，不评价、不调整用药")

    if not lines:
        lines.append("先按盘里实际的菜点评；211餐盘只作附加对照。不确定处写「从照片看」")
    return lines[:4]


def _hits(desc: str, words: tuple[str, ...]) -> list[str]:
    return [w for w in words if w in (desc or "")]


def rule_fallback_critique(
    meal_desc: str,
    *,
    focus: list[str] | None = None,
    logged: bool = True,
    scene: Scene = "meal",
    followup: bool = False,
) -> str:
    """无 LLM 时的薄兜底；meal 按认菜+总评+大概热量，exercise 只点活动与恢复。"""
    if scene == "exercise":
        return _rule_fallback_exercise(meal_desc, focus=focus, logged=logged)
    if scene == "other":
        head = "已收到这张图。" if logged else "从照片看，"
        return head + "和健康相关的信息有限；若要记账，直接说是饮食还是运动就行。"
    desc = (meal_desc or "").strip() or "这餐"
    # 更正后重算只认客户改过的菜名，避免「糙米饭」又被关键字收成「米饭」
    named_meal = re.search(r"客户更正后的这餐[:：]\s*([^。\n]+)", desc)
    veg = _hits(desc, _VEG)
    protein = _hits(desc, _PROTEIN)
    starch = _hits(desc, _STARCH)
    oily = _hits(desc, _OILY)
    soup = _hits(desc, _SOUP)
    # 「米饭」嵌在「糙米饭」里不是白米饭，不另算一碗白饭的热量
    plain_rice = bool(re.search(r"(?<![糙杂全])米饭", desc) or "白饭" in desc or "白米饭" in desc)

    if named_meal:
        dish = named_meal.group(1).strip() or "这几盘菜"
    else:
        named = []
        for group in (veg[:3], protein[:2], starch[:1], soup[:1]):
            named.extend(group)
        # 去重保序；丢掉「肉/猪/汤」这种过宽的字
        seen = []
        for n in named:
            if n in ("肉", "猪", "汤", "菜") or n in seen:
                continue
            if n == "米饭" and not plain_rice:
                continue
            seen.append(n)
        dish = "、".join(seen) if seen else "这几盘菜"
    parts: list[str] = []
    if logged:
        parts.append("已记下这餐。")
    head = "刚才那顿我记得：" if followup else "这顿家常饭我看清楚了："
    parts.append(f"{head}{dish}。")

    oily_hit = bool(oily)
    collagen = any(k in desc for k in ("猪耳", "肥肠", "猪皮", "蹄"))
    quality = [p for p in protein if p not in ("猪耳", "肉")]
    if oily_hit and not quality:
        verdict = "家常水平可以，但不算清淡健康餐，也算不上高蛋白。"
    elif oily_hit:
        verdict = "菜有了，但油或肥肉偏多，不能直接算健康餐。"
    elif not protein:
        verdict = "蔬菜还行，蛋白质偏少。"
    else:
        verdict = "家常搭配清楚，按你的目标再收一收油和主食就更好。"
    parts.append(f"整体评价：{verdict}")

    kcal_lines = ["热量估算（大概值，按一个人吃各来一些，不是把整桌精确称过）："]
    if plain_rice:
        kcal_lines.append("· 米饭一小碗：约 150–200 大卡")
    if collagen:
        kcal_lines.append("· 猪耳/肥腻部位：约 150–250 大卡，主要是皮和油")
    elif protein:
        kcal_lines.append(f"· {'、'.join(protein[:2])}：约 120–200 大卡")
    if oily and not collagen:
        kcal_lines.append(f"· {'、'.join(oily[:2])}：吸油，约 150–250 大卡")
    if soup:
        kcal_lines.append("· 清汤一碗：约 30–50 大卡")
    if len(kcal_lines) == 1:
        kcal_lines.append("· 图里分量看不清，先不拆到每一盘")
    kcal_lines.append("· 整顿下来常常落在大约 500–800 大卡，只作量级，不是实验室数字")
    parts.append("\n".join(kcal_lines))

    if collagen and not any(x in desc for x in ("鸡胸", "鱼", "蛋", "瘦肉", "虾")):
        protein_line = (
            "蛋白质：看着有肉，但猪耳这类主要是胶原蛋白，氨基酸不全，"
            "不太能算健身说的优质蛋白。真正常吃的瘦肉、蛋、鱼这桌不多。"
        )
    elif protein:
        protein_line = f"蛋白质：看到{'、'.join(protein[:2])}。分量如果不大，这餐蛋白仍然偏少。"
    else:
        protein_line = "蛋白质：这餐几乎没看到瘦肉、蛋或鱼，偏少。"
    parts.append(protein_line)

    slots = []
    if oily_hit:
        slots.append(f"油偏多：{'、'.join(oily[:2])}容易把脂肪吃高")
    if any(k in desc for k in ("腊", "酱", "卤", "咸")) or "猪耳" in desc:
        slots.append("盐偏多：凉拌、卤味、腊肉的调料通常是钠")
    if veg:
        slots.append(f"优点也有：蔬菜看到{'、'.join(veg[:3])}" + ("，汤也清淡" if soup else ""))
    elif soup:
        slots.append("优点：有一碗清汤，负担比浓汤小")
    if not slots:
        slots.append("先按盘里实际的菜看，不硬夸")
    parts.append("几个实在的点：\n" + "\n".join(f"· {s}" for s in slots[:3]))

    swaps = []
    if "油豆腐" in desc or "炸" in desc:
        swaps.append("油豆腐或油炸换成普通豆腐、蛋或瘦肉")
    if collagen:
        swaps.append("猪耳少夹几块，换成瘦肉或鱼")
    if oily_hit:
        swaps.append("炒菜时油少放一勺")
    if plain_rice:
        swaps.append("米饭先盛小半碗，先吃菜")
    if not swaps:
        swaps.append("下一顿加一份蛋或瘦肉，油继续收着")
    parts.append("想改进的话，先动最明显的两三处：\n" + "\n".join(
        f"· {s}" for s in swaps[:3]))
    # 收尾不写死「减脂还是稳血糖」。有档案侧重点就不再问目标。
    text = "\n\n".join(parts)
    if len(text) > 900:
        text = text[:897] + "…"
    return text


def _plate_211_addon(desc: str) -> str:
    """211 餐盘是附加对照，不替换上面的按菜点评。"""
    veg = _hits(desc, _VEG)
    protein = _hits(desc, _PROTEIN)
    fruit = _hits(desc, _FRUIT)
    whole = _hits(desc, _WHOLE)
    refined = bool(_hits(desc, _STARCH) or "饭" in desc or "面" in desc) and not whole
    lines = ["对照211餐盘（附加）"]
    lines.append("· 蔬菜约2拳" + (f"：看到{'、'.join(veg[:2])}" if veg else "：这餐偏少"))
    lines.append("· 蛋白约1拳" + (f"：看到{'、'.join(protein[:2])}" if protein else "：这餐偏少"))
    if whole:
        lines.append(f"· 全谷物约1拳：{'、'.join(whole[:2])}")
    elif refined:
        lines.append("· 全谷物约1拳：白米饭是精制主食，不是全谷物")
    else:
        lines.append("· 全谷物约1拳：图里不明显")
    if fruit:
        lines.append(f"· 水果适量：{'、'.join(fruit[:2])}，不要拿来代替蔬菜")
    else:
        lines.append("· 水果：这餐没看到，适量即可")
    lines.append("· 用好油、多喝水")
    return "\n".join(lines)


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


def _meal_profile_facts(
    *,
    tags: list | None = None,
    meds: list | None = None,
    health: dict | None = None,
) -> list[str]:
    """餐图只附档案原样事实，不写该点评什么。"""
    health = health or {}
    facts: list[str] = []
    age = health.get("age")
    if age not in (None, ""):
        facts.append(f"年龄 {age}")
    tag_s = [str(t).strip() for t in (tags or []) if str(t).strip()]
    if tag_s:
        facts.append("标签 " + "、".join(tag_s))
    med_s = [str(m).strip() for m in (meds or []) if str(m).strip()]
    if med_s:
        facts.append("在用 " + "、".join(med_s[:8]))
    bg = (health.get("metrics") or {}).get("blood_glucose") or {}
    if bg.get("latest"):
        unit = bg.get("unit") or ""
        facts.append(f"近期血糖 {bg.get('latest')}{unit}")
    return facts


def build_critique_user_payload(
    meal_desc: str,
    *,
    tags: list | None = None,
    meds: list | None = None,
    health: dict | None = None,
    logged: bool = True,
    scene: Scene = "meal",
    followup: bool = False,
) -> dict[str, Any]:
    scene = scene if scene in ("meal", "exercise", "other") else "meal"
    if scene == "meal":
        focus = _meal_profile_facts(tags=tags, meds=meds, health=health)
    else:
        focus = profile_focus_lines(tags=tags, meds=meds, health=health)
    frameworks = {
        "meal": "按四段写：这顿我看清楚了、整体评价、热量估算、可选一句只针对这一餐的建议。",
        "exercise": "可见活动类型/强度线索 + 恢复与安全（不编造未出现的组数重量）",
        "other": "仅基于可见信息的轻量健康相关反馈",
    }
    # 餐图细描述大约 150～400 字；多图拼在一起后仍要留给点评，不能卡在 400
    desc = (meal_desc or "").strip()[:1200]
    return {
        "scene": scene,
        "image_description": desc,
        "meal_description": desc,  # 兼容旧字段
        "profile_focus": focus,
        "tags": list(tags or []),
        "meds": list(meds or [])[:8],
        "recent_metrics_hint": _metric_hint(health),
        "already_logged": bool(logged),
        "framework": frameworks[scene],
        "followup": bool(followup),  # 追问旧餐、无新图：开头用"刚才那顿我记得"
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


PHOTO_CRITIQUE_SYSTEM = """你是「小助」，私域健康助理的图片点评搭子（非医生，不诊断、不改药）。

只按 image_description 里有的内容写，不编没看到的菜、重量、组数或时长。热量用「约」和一个区间。

meal 按这四段写，顺序不变，段与段之间空一行：
（already_logged 为 true 时，第一行可写「已记下这餐。」）
这顿我看清楚了：这一餐认得出的食物
整体评价：一两句
热量估算：每样大约多少大卡，最后给这一餐的大约总区间
（可选）一句只针对这一餐的建议

followup 为 true 时，食物那一段用「刚才那顿我记得：」，不要写「这顿我看清楚了」。

exercise：
从照片看
· …
建议
· …

other：一两句。若要记账，问是饮食还是运动。

换行分段。不要用 #，不要表格。只输出正文。"""

# 兼容旧 import 名
MEAL_CRITIQUE_SYSTEM = PHOTO_CRITIQUE_SYSTEM
