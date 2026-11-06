"""图片意图：区分「要记账」与「只发图/问拍得怎么样」。

VL 描述常含「骑车/跑步/餐食」字样，不能单凭描述就落库。
"""
from __future__ import annotations

import re

# 客户在问照片观感，不是在报打卡
_PHOTO_OPINION = re.compile(
    r"(拍的?怎么样|拍得?(怎么样|好不好|好看吗)|好看吗|漂亮吗|美不美|"
    r"咋样|怎么样啊|评价一下|看看这张|这张照片|照得)"
)

# 客户明确要求记运动/饮食
_EXPLICIT_LOG = re.compile(
    r"(记下|记一下|打卡|记录|帮我记|算运动|记成|记上)"
)

# 餐次说明：配图时视为明确记账（不必再问「要不要记」）。
# 2026-10-11 🔴-3：要求第一人称/明确打卡信号；裸餐次词
# （晚饭吃什么好）只是弱信号，不算打卡，避免把提问记成已吃。
_MEAL_CAPTION = re.compile(
    r"(今天的?(早|午|晚)(餐|饭)|我的?(早|午|晚)(餐|饭)|"
    r"这是.*(早|午|晚)(餐|饭)|早午晚饭)"
)

# 咨询问句：即使带餐次词也不是打卡（晚饭吃什么好/晚饭怎么吃）
_MEAL_QUESTION = re.compile(r"(吗|？|\?|怎么|什么好|推荐|建议|如何|哪种|哪家)")

_EXERCISE_IN_DESC = re.compile(
    r"(骑车|骑行|自行车|跑步|慢跑|游泳|徒步|爬山|瑜伽|打球|跳绳|运动|锻炼)"
)

_DIET_IN_DESC = re.compile(
    r"(吃|餐|饭|面|菜|肉|水果|沙拉|牛奶|面包|食物|食品)"
)

# 餐食细描述的结果。短描述分诊仍靠上面的字；走过餐食 VL 的图不再靠这些字认食物。
MEAL_VL_MARK = "[餐食图]"

_ACTIVITY_FROM_DESC: list[tuple[str, str]] = [
    (r"骑车|骑行|自行车|公路车", "骑车"),
    (r"跑步|慢跑|夜跑", "跑步"),
    (r"游泳", "游泳"),
    (r"走路|散步|步行", "走路"),
    (r"爬山|登山|徒步", "徒步"),
    (r"瑜伽", "瑜伽"),
    (r"打球|篮球|羽毛球", "球类"),
    (r"跳绳", "跳绳"),
    (r"运动|锻炼|健身", "运动"),
]


def guess_activity_from_texts(texts: list[str]) -> str:
    blob = "\n".join(image_lines(texts) + ([user_text_only(texts)]
                                           if user_text_only(texts) else []))
    for pat, name in _ACTIVITY_FROM_DESC:
        if re.search(pat, blob):
            return name
    return "运动"


def mark_meal_vl(desc: str | None) -> str | None:
    """餐食细描述打上标记。不是饭菜的否认句不标，后面不当饮食。"""
    if desc is None:
        return None
    text = desc.strip()
    if not text or text.startswith("不是饭菜") or text.startswith(MEAL_VL_MARK):
        return text or desc
    return MEAL_VL_MARK + text


def strip_meal_vl_mark(text: str) -> str:
    return (text or "").replace(MEAL_VL_MARK, "").strip()


def diet_hint_from_texts(texts: list[str]) -> str:
    for line in image_lines(texts):
        desc = strip_meal_vl_mark(line.replace("[图片]", ""))
        if desc:
            return desc[:40] + ("…" if len(desc) > 40 else "")
    return "饮食"


def image_descriptions(texts: list[str]) -> str:
    """完整识图文本（不截成记账短标签），供餐图/运动图点评。

    餐食细描述上的标记留在这里。点评才能把这串字当成菜名原样使用，
    而不是再靠饭/面/菜/肉认一次。给模型的载荷里再去掉标记。
    """
    parts: list[str] = []
    for line in image_lines(texts):
        desc = line.replace("[图片]", "", 1).strip()
        if desc:
            parts.append(desc)
    return "\n".join(parts)


def critique_image_text(texts: list[str]) -> str:
    """点评优先用完整描述；没有图时才退回 40 字记账标签。"""
    return image_descriptions(texts) or diet_hint_from_texts(texts)


# 客户原文里的餐次/吃饭，用来在识图前就走餐食细描述
_MEAL_CONTEXT = re.compile(
    r"(早餐|早饭|午餐|午饭|晚餐|晚饭|宵夜|夜宵|加餐|"
    r"这顿|这餐|吃饭|餐食|饭菜|点评这餐|分析这餐)"
)

# 客户原文里的运动，非餐图继续走短描述
_EXERCISE_CONTEXT = re.compile(
    r"(运动|锻炼|健身|跑步|慢跑|骑车|骑行|瑜伽|深蹲|哑铃|"
    r"举铁|打球|游泳|徒步|跳绳)"
)

# 短描述里的饭菜信号。单独的「餐食」两个字太容易被「不是餐食」误触发，
# 所以分诊提示词要求饭菜以「饭菜：」开头，这里同时认外观词。
_MEAL_DESC = re.compile(
    r"(饭菜|菜品|食物|食品|吃的|几盘|一盘|一碗|"
    r"菜|饭|面|肉|鱼|虾|蛋|汤|粥|主食|蔬菜|"
    r"酱|菇|椒|米饭|面条|包子|馒头|水果|沙拉|牛奶|面包)"
)

_NON_MEAL_DESC = re.compile(
    r"(体检|化验单|检验报告|血糖仪|血压计|体重秤|"
    r"健身房|骑行|跑步|瑜伽|哑铃|游泳|徒步)"
)


def meal_vl_preferred(context: str) -> bool | None:
    """识图前能否从客户原文判断。

    True：餐食细描述。False：短描述。None：先短描述，再看要不要升级。
    """
    t = (context or "").strip()
    if not t:
        return None
    meal = bool(_MEAL_CONTEXT.search(t))
    exercise = bool(_EXERCISE_CONTEXT.search(t))
    if meal:
        return True
    if exercise:
        return False
    return None


def description_looks_like_meal(desc: str) -> bool:
    """短描述是否像饭菜，从而值得再跑一遍餐食细描述。"""
    d = (desc or "").strip()
    if not d:
        return False
    from shared.utils.report_text import (
        looks_like_health_report, looks_like_lab_report_caption,
    )
    # 「餐后血糖」里的「餐」不是一餐。化验描述不升级成餐食细描述。
    if looks_like_health_report(d) or looks_like_lab_report_caption(d):
        return False
    if re.search(r"不是饭菜|非饭菜|不是餐", d):
        return False
    if "饭菜：" in d or d.startswith("饭菜"):
        return True
    if _NON_MEAL_DESC.search(d) and not re.search(r"(几盘|一盘|一碗|饭菜)", d):
        return False
    if desc_suggests_exercise([f"[图片] {d}"]) and not re.search(
            r"(盘|碗|菜|饭|汤)", d):
        return False
    return bool(_MEAL_DESC.search(d))


# 别人的餐：可以点评，不能写进当前客户的健康本。
# 长称呼放前面，避免「爸」先吃掉「爸爸」。
_THIRD_PARTY_RELATION = (
    "朋友|同事|家人|同学|室友|客户|客人|"
    "妈妈|爸爸|母亲|父亲|外婆|外公|婆婆|公公|爷爷|奶奶|岳父|岳母|"
    "老公|老婆|儿子|女儿|孩子|先生|太太|对象|爱人|"
    "妈|爸|爹|娘"
)
# 「朋友的店/餐厅」是场所，不是别人的餐。
_NOT_MEAL_POSSESSIVE = r"(?!店|餐厅|饭店|公司|单位)"
_THIRD_PARTY_MEAL = re.compile(
    rf"(?:我|我的)?(?:{_THIRD_PARTY_RELATION})(?:的|吃的){_NOT_MEAL_POSSESSIVE}"
    rf"|(?:别人|他人|人家)的"
    rf"|(?:他|她)的(?:这)?(?:餐|饭|早饭|午饭|晚饭|早餐|午餐|晚餐|宵夜|夜宵|吃的|菜)"
    # 「旁边那位的」是别人的餐；「这是红烧的」只是菜名，不挡记入
    rf"|旁边(?:那位|那个人|的人)的"
)


def is_third_party_meal(text: str) -> bool:
    """朋友/同事/家人/他她的餐。命中则只点评，不记进当前档案。"""
    return bool(_THIRD_PARTY_MEAL.search(text or ""))


def user_text_only(texts: list[str]) -> str:
    """去掉 VL 图片描述行，只留客户原文。"""
    return "\n".join(
        t for t in (texts or [])
        if t and not t.startswith("[图片]")
    ).strip()


def image_lines(texts: list[str]) -> list[str]:
    return [t for t in (texts or []) if t and t.startswith("[图片]")]


def is_photo_opinion_ask(texts: list[str]) -> bool:
    u = user_text_only(texts)
    return bool(u and _PHOTO_OPINION.search(u))


def is_image_only_batch(texts: list[str]) -> bool:
    ts = [t for t in (texts or []) if (t or "").strip()]
    return bool(ts) and all(t.startswith("[图片]") for t in ts)


def wants_explicit_log(texts: list[str]) -> bool:
    u = user_text_only(texts)
    return bool(u and (_EXPLICIT_LOG.search(u) or _MEAL_CAPTION.search(u)))


def is_meal_log_caption(texts: list[str]) -> bool:
    """「我今天的早餐」+ 图 → 明确饮食打卡。"""
    return bool(_MEAL_CAPTION.search(user_text_only(texts) or ""))


def is_meal_question(texts: list[str]) -> bool:
    """配图配文是咨询问句（晚饭吃什么好）→ 不是打卡，不强制落库。

    2026-10-11 🔴-3：裸餐次词不再算打卡信号的基础上再加一层疑问句排除。
    """
    u = user_text_only(texts)
    return bool(u and _MEAL_QUESTION.search(u))


def meal_slot_from_texts(texts: list[str]) -> str | None:
    u = user_text_only(texts) or ""
    if re.search(r"早餐|早饭", u):
        return "breakfast"
    if re.search(r"午餐|午饭", u):
        return "lunch"
    if re.search(r"晚餐|晚饭", u):
        return "dinner"
    if re.search(r"宵夜|加餐|零食", u):
        return "snack"
    return None


def meal_label_cn(slot: str | None) -> str:
    return {
        "breakfast": "早餐", "lunch": "午餐",
        "dinner": "晚餐", "snack": "加餐",
    }.get(slot or "", "这餐")


def desc_suggests_exercise(texts: list[str]) -> bool:
    blob = "\n".join(image_lines(texts))
    return bool(_EXERCISE_IN_DESC.search(blob))


def image_went_through_meal_vl(texts: list[str]) -> bool:
    """这张图跑过餐食细描述，而且没有被说成不是饭菜。"""
    for line in image_lines(texts):
        if MEAL_VL_MARK not in line:
            continue
        body = line.split(MEAL_VL_MARK, 1)[-1].lstrip()
        if body.startswith("不是饭菜"):
            continue
        return True
    return False


def _meal_vl_denies_food(texts: list[str]) -> bool:
    """标了餐食细描述，但正文是「不是饭菜」。否认句里的饭/菜不当成饮食。"""
    saw = False
    for line in image_lines(texts):
        if MEAL_VL_MARK not in line:
            continue
        body = line.split(MEAL_VL_MARK, 1)[-1].lstrip()
        if not body.startswith("不是饭菜"):
            return False
        saw = True
    return saw


def desc_suggests_diet(texts: list[str]) -> bool:
    from shared.utils.report_text import (
        looks_like_health_report, looks_like_lab_report_caption,
    )
    blob = "\n".join(image_lines(texts))
    if looks_like_health_report(blob) or looks_like_lab_report_caption(blob):
        return False
    # 餐食 VL 已经认过这张图。菜名里没有饭/面/菜/肉也仍然是饮食。
    if image_went_through_meal_vl(texts):
        return True
    if _meal_vl_denies_food(texts):
        return False
    return bool(_DIET_IN_DESC.search(blob))
