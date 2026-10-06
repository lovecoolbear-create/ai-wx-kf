"""硬编码话术模板（命中红线即句式替换，LLM 无权生成这些内容）

低血糖 B 方案模板仅在 record_type_config.allow_hypoglycemia_first_aid_script=True
（医学/法务书面签批）后启用，默认走 A 方案。
"""

# 危急值 A 方案（守红线：不输出处置动作，引导求助 + 告警营养师）
CRITICAL_HYPOGLYCEMIA_A = (
    "你的血糖低于 3.9 mmol/L，这是低血糖，先停下来，马上联系身边的人或医护。"
    "我已经记下了，营养师会马上看。"
)
CRITICAL_HYPERGLYCEMIA_A = (
    "你的血糖明显高于安全范围，请尽快联系医护人员看一下。"
    "我已经记下了，营养师会马上看。"
)
CRITICAL_HYPERTENSION_A = (
    "你的血压明显高于安全范围，先停下来坐一会儿，尽快联系医护人员。"
    "我已经记下了，营养师会马上看。"
)
CRITICAL_TEMPERATURE_A = (
    "你的体温明显过高，请尽快就医看一下。我已经记下了，营养师会马上看。"
)

# 低血糖 B 方案（合规例外，签批后才允许启用；内容须引用国家慢病防治指南口径）
CRITICAL_HYPOGLYCEMIA_B = (
    "您的血糖低于 3.9 mmol/L，属于低血糖。请立即坐下休息，补充 15 克快速碳水"
    "（如半杯果汁或 3~4 块方糖），15 分钟后复测；若仍未回升或意识模糊，请立即拨打 120。"
    "我们已同步通知营养师介入。（本提示为科普自救信息，不替代医疗处置）"
)

# 4 条硬红线替换话术
REDLINE_DIAGNOSIS_REPLY = (
    "是否确诊要由医院检查、医生判断，我无法为您下结论。"
    "我可以把你的情况转达给营养师。"
)

# 家人的读数：不能说「你的」，也不能说已经记下。
CRITICAL_FAMILY_HYPOGLYCEMIA = (
    "家人的血糖低于 3.9 mmol/L，这是低血糖，请马上联系身边的人或医护。"
)
CRITICAL_FAMILY_HYPERGLYCEMIA = (
    "家人的血糖明显高于安全范围，请尽快联系医护人员看一下。"
)
CRITICAL_FAMILY_HYPERTENSION = (
    "家人的血压明显高于安全范围，请先让对方坐下，尽快联系医护人员。"
)
CRITICAL_FAMILY_TEMPERATURE = (
    "家人的体温明显过高，请尽快就医看一下。"
)
FAMILY_CRITICAL = {
    "CRITICAL_HYPOGLYCEMIA": CRITICAL_FAMILY_HYPOGLYCEMIA,
    "CRITICAL_HYPERGLYCEMIA": CRITICAL_FAMILY_HYPERGLYCEMIA,
    "CRITICAL_HYPERTENSION": CRITICAL_FAMILY_HYPERTENSION,
    "CRITICAL_TEMPERATURE": CRITICAL_FAMILY_TEMPERATURE,
}
DRUG_FOLLOWUP_SELF = "用药的事我会请人跟进。"
DRUG_FOLLOWUP_ADVISOR = "用药的事你的营养师会跟着看。"
REDLINE_DRUG_REPLY = (
    "用药的事要听主治医生的，我不能帮你改处方。"
    "你说的这些我记下了，会同步给营养师。"
)
REDLINE_EMERGENCY_REPLY = (
    "你说的这个情况比较紧急，请马上拨打 120，或去最近的医院急诊。"
    "我已经记下了，营养师会马上看。"
)
REDLINE_PROMISE_REPLY_PARTS = [
    "（注：健康改善效果因人而异，本平台提供营养与生活方式建议，不构成医疗诊断或处方意见。）"
]

# 用药冲突闸（在服药物客户的保健品提问 → 转人工）
DRUG_CONFLICT_TRANSFER_REPLY = (
    "你现在有在用药，补剂能不能加要营养师对着药来看，我不能直接说。"
    "已经转过去了，专属营养师会亲自回复。"
)

# 模型已标 escalate、但不是危急症状时的接手话术（必须告警，不能静默丢掉）
ESCALATE_HANDOFF_REPLY = (
    "这个情况需要顾问本人跟进。我已记下并通知对方，请稍候。"
)

REDLINE_PRODUCT_RECOMMEND_REPLY = (
    "我这边不能推荐具体品牌或某款保健品哈～"
    "你可以跟我说下现在更在意减脂、控糖还是补营养，我先帮你看看日常饮食和作息怎么配合。"
)

# 档案完备度门（画像不全 → 通用科普 + 引导补全）
# {url} 由发送层注入真实 H5 签名链接；未注入时勿提「对话中的链接」
import re

_PROFILE_INCOMPLETE_TIPS = (
    "为更贴合您的情况，建议补全健康档案（年龄/慢病史/用药）。回复「完善档案」可获取填写链接。",
    "为了给您更贴合个人情况的建议，推荐您补全健康档案（年龄/慢病史/用药情况等），"
    "点击本对话中的档案链接即可完成，只需 1 分钟。",
)


def profile_incomplete_reply(generic_advice: str, url: str = "") -> str:
    tip = (
        f"点这里补全健康档案（年龄/慢病史/用药等），约 1 分钟：{url}"
        if (url or "").strip()
        else "为更贴合您的情况，建议补全健康档案（年龄/慢病史/用药）。回复「完善档案」可获取填写链接。"
    )
    return f"{generic_advice}\n\n{tip}"


def strip_profile_incomplete_tip(text: str) -> str:
    """去掉闸门/旧版档案引导句，便于发送层重拼带真实链接的版本。"""
    out = text or ""
    for tip in _PROFILE_INCOMPLETE_TIPS:
        out = out.replace(tip, "")
    out = re.sub(r"\n*点这里补全健康档案[^\n]*", "", out)
    out = re.sub(r"\n*点这里填写[^\n]*", "", out)
    return out.strip()

# 澄清追问兜底（Schema 损坏/低置信）：问清需求，不装「没听清」
CLARIFICATION_FALLBACK = (
    "想跟您确认一下：您是要记饮食、运动或身体指标，"
    "还是有营养/生活方式方面的问题？直接回一句，我按您的意思处理～"
)

# 批次含图片时的澄清：承认收到图，再问意图
CLARIFICATION_WITH_IMAGE = (
    "照片收到了。想确认一下：是要记成饮食或运动打卡，还是有别的健康问题要问？"
    "回「记下饮食」「记下运动」，或直接说您的问题就行～"
)
