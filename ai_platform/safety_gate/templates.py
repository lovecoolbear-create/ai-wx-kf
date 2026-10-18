"""硬编码话术模板（命中红线即句式替换，LLM 无权生成这些内容）

低血糖 B 方案模板仅在 record_type_config.allow_hypoglycemia_first_aid_script=True
（医学/法务书面签批）后启用，默认走 A 方案。
"""

# 危急值 A 方案（守红线：不输出处置动作，引导求助 + 告警营养师）
CRITICAL_HYPOGLYCEMIA_A = (
    "您的血糖数值低于 3.9 mmol/L，处于低血糖危险区间，请立即停止活动并就近联系医护人员"
    "或身旁家属协助；我们已为您触发紧急工单，营养师将立刻介入。"
)
CRITICAL_HYPERGLYCEMIA_A = (
    "您的血糖数值明显高于安全范围，请尽快联系医护人员评估；我们已为您触发紧急工单，"
    "营养师将立刻介入。"
)
CRITICAL_HYPERTENSION_A = (
    "您的血压数值明显高于安全范围，请立即停止活动、静坐休息并尽快联系医护人员；"
    "我们已为您触发紧急工单，营养师将立刻介入。"
)
CRITICAL_TEMPERATURE_A = (
    "您的体温明显过高，请尽快就医评估；我们已为您触发紧急工单，营养师将立刻介入。"
)

# 低血糖 B 方案（合规例外，签批后才允许启用；内容须引用国家慢病防治指南口径）
CRITICAL_HYPOGLYCEMIA_B = (
    "您的血糖低于 3.9 mmol/L，属于低血糖。请立即坐下休息，补充 15 克快速碳水"
    "（如半杯果汁或 3~4 块方糖），15 分钟后复测；若仍未回升或意识模糊，请立即拨打 120。"
    "我们已同步通知营养师介入。（本提示为科普自救信息，不替代医疗处置）"
)

# 4 条硬红线替换话术
REDLINE_DIAGNOSIS_REPLY = (
    "是否确诊需要医院的专业检查（如静脉血糖、糖化血红蛋白等）并由医生判断，"
    "我无法为您下结论。我可以先帮您记录相关指标，并为您转达营养师给予就医指导。"
)
REDLINE_DRUG_REPLY = (
    "用药方案请务必遵循主治医生指导，AI 及营养师不能为您调整处方。"
    "您描述的情况我已记录，会同步给营养师，由专业人员帮您梳理后与医生沟通。"
)
# 没挂顾问：不说会同步，也不说专业人员帮您梳理。
REDLINE_DRUG_REPLY_SELF = (
    "用药方案请务必遵循主治医生指导，AI 及营养师不能为您调整处方。"
    "您描述的情况我已记录。"
)
REDLINE_EMERGENCY_REPLY = (
    "您描述的情况比较紧急，请立即拨打 120 或前往最近的医院急诊。"
    "我已为您触发紧急工单，营养师将立刻介入。"
)
REDLINE_PROMISE_REPLY_PARTS = [
    "（注：健康改善效果因人而异，本平台提供营养与生活方式建议，不构成医疗诊断或处方意见。）"
]

# 用药冲突闸（在服药物客户的保健品提问 → 转人工）
DRUG_CONFLICT_TRANSFER_REPLY = (
    "您正在服用药物，营养素或保健品的补充方案需要营养师结合您的用药情况评估。"
    "已为您转交营养师，会尽快为您人工回复。"
)

# 模型已标 escalate、但不是危急症状时的接手话术（必须告警，不能静默丢掉）
# 只发给已经挂了顾问的客户。没挂顾问用 NO_ASSIGNED_ADVISOR。
# 对象和回复时效在调用时读取。没建单的路径不要用这句。


def escalate_handoff_reply() -> str:
    from shared.utils.handoff_copy import escalate_text
    return escalate_text()

# 没挂顾问：不建单、不说已经转给真人。请客户自己去联系，不许诺有人会接手。
NO_ASSIGNED_ADVISOR = "您这边还没有指定顾问，请联系营养师或顾问。"

# 用药冲突、且没有绑定顾问：留下评估原因，不说已转交，也不落告警。
DRUG_CONFLICT_SELF_REPLY = (
    "您正在服用药物，营养素或保健品的补充方案需要结合用药情况评估。"
    + NO_ASSIGNED_ADVISOR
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
