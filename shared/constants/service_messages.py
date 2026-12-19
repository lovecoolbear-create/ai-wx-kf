"""服务级话术与判定模式（S8 首次授权 / S16 AI 身份披露）

与安全红线（redlines.py）区分：这里管「服务流程」——授权门与身份披露。
全部纯代码判定，不经过 LLM，保证合规行为确定性。
文案修改须知：CONSENT_NOTICE 属法律告知文本，改动需同步升 CONSENT_VERSION。
"""
from __future__ import annotations

import re

# 授权文本版本：已授权客户按版本留痕，文本重大变更后需重新授权
CONSENT_VERSION = "v1.1"

# 同意授权：严格整句匹配，避免「我不同意」「同意吗」误判
CONSENT_AGREE_PATTERN = r"^\s*(我)?\s*同意[。!！~～]?\s*$"

# 主动要求查看告知书
NOTICE_ASK_PATTERNS = [
    r"告知书",
    r"授权说明",
    r"隐私(政策|说明)?",
]

# AI 身份询问（S16：授权前也必须如实回答）。
# 「转人工 / 人工客服」不在这里短路。原文点名要人时，代码把 needs_human 设上。
IDENTITY_ASK_PATTERNS = [
    r"你是真人",
    r"你是人[类吗]?$",
    r"你是(个)?(机器|机器人)",
    r"你是.{0,4}ai",
    r"人工智能",
    r"是不是(真人|机器人|ai)",
    r"谁在.{0,4}(说话|聊天|服务|回复)",
]

# 客户原文点名要人。身份短路不认这些；管道在模型漏标时把 needs_human 设上。
# 模型旗标仍是主判断。词表只兜这几句，不用再按句子打补丁。
_HUMAN_TERM_RE = re.compile(
    r"转人工|人工客服|人工服务|人工接待|找真人|真人客服|要人工|找.?人工"
)
# 长的放前面，免得「不需要」只被看成「不要」。
_HUMAN_NEGATIONS = (
    "不需要", "没必要", "暂时不", "不用", "不要", "无需", "先不", "别",
)
# 否定词和要人用语之间最多隔几个字（你、给我，或一个逗号）。
_HUMAN_NEGATION_GAP = 4


def explicit_human_request(text: str) -> bool:
    """原文是否在要求转给真人。

    用语前面几个字里有否定（不用、不要、不需要、别、无需、没必要、先不、暂时不）
    就不算要求。否定写在后面的仍算。
    """
    blob = text or ""
    return any(
        not _human_term_negated(blob, match.start())
        for match in _HUMAN_TERM_RE.finditer(blob)
    )


def _human_term_negated(text: str, term_start: int) -> bool:
    """否定词落在用语开头之前的几个字里，或跨进用语开头（如「不要人工」）。"""
    window = text[max(0, term_start - (_HUMAN_NEGATION_GAP + 3)):term_start]
    for neg in _HUMAN_NEGATIONS:
        idx = window.rfind(neg)
        if idx < 0:
            continue
        gap = len(window) - (idx + len(neg))
        if gap <= _HUMAN_NEGATION_GAP:
            return True
    for neg in _HUMAN_NEGATIONS:
        for overlap in range(1, len(neg)):
            neg_start = term_start - (len(neg) - overlap)
            if neg_start < 0 or neg_start >= term_start:
                continue
            if text.startswith(neg, neg_start):
                return True
    return False

CONSENT_NOTICE = (
    "【服务告知与授权】\n"
    "您好，我是 AI 健康助理（人工智能服务，非真人医生），在营养师团队监督下，"
    "为您提供饮食、运动、指标记录与健康科普服务。\n\n"
    "使用前请知悉：\n"
    "1. 收集内容：您主动发送的健康信息（饮食、运动、血糖、血压等指标、体检报告）"
    "以及为提供服务所需的微信客服标识；\n"
    "2. 可见范围：仅人工智能服务与您绑定的顾问可以看到上述信息；"
    "未绑定顾问时，仅人工智能服务用于为您记账和答复；\n"
    "3. 保留期限：对话、指标与日志保留 2 年，到期后做匿名化处理（去除身份标识）；\n"
    "4. 我的建议不构成医疗诊断，不能替代医生；如有急重症请立即拨打 120；\n"
    "5. 您可随时要求导出或删除您的个人数据，删除请求将在核实身份后 7 天内完成；\n"
    "6. 撤回方式：您可发送「停止服务」或「撤回授权」；顾问也可在顾问端停用服务入口；\n"
    "7. 未完成授权前，我不会记录您的任何个人数据，也无法解答健康提问。\n\n"
    "回复「同意」即表示您已阅读并同意以上内容，开始使用服务。"
)

CONSENT_CONFIRMED = (
    "感谢您的授权，服务已开通。\n"
    "您可以随时发送饮食、血糖、血压、运动等信息，我会帮您记进「健康本」。"
    "我的建议不构成医疗诊断；需要顾问时，可通过对方发来的链接完成绑定。"
)

CONSENT_REQUIRED = (
    "您好，为保障您的数据安全，需先完成服务授权，才能为您记录和解答健康问题。\n"
    "回复「同意」开通服务；回复「告知书」查看授权说明。"
)

WITHDRAW_DONE = (
    "已按您的要求停止服务并撤回授权。之后我不会再记录新的健康信息。"
    "已保存的数据仍按告知保留；如需删除，请发送「删除我的数据」。"
    "若要重新使用，请再次阅读告知书并回复「同意」。"
)

DELETE_CONFIRM_PROMPT = (
    "删除后，您的档案、指标、对话和告警将无法恢复。"
    "确认请回复「确认删除我的数据」。"
)

DELETE_DONE = (
    "您的删除请求已完成。档案、指标、对话和告警已删除。"
)

EXPORT_READY = (
    "这是您的数据导出链接（仅您本人可打开）：\n{url}"
)

# 已授权客户再发「同意」：状态感知，不重复走授权流程、不掉给 LLM 闲聊
ALREADY_CONSENTED = (
    "您已经开通过服务了，无需重复授权。\n"
    "直接把饮食、血糖血压等指标或健康问题发给我就好。"
)

AI_IDENTITY_REPLY = (
    "我是 AI 健康助理，是人工智能程序，不是真人。\n"
    "我的回复由大模型生成并经过安全规则校验，营养师团队会定期审核与接管。"
    "我的建议不构成医疗诊断，也不能替代医生。\n"
    "如需人工协助，请直接留言说明，营养师会在工作时间回复您。"
)

# 没挂顾问：身份照实说，不承诺营养师会回复。
AI_IDENTITY_REPLY_SELF = (
    "我是 AI 健康助理，是人工智能程序，不是真人。\n"
    "我的回复由大模型生成并经过安全规则校验。"
    "我的建议不构成医疗诊断，也不能替代医生。\n"
    "您这边还没有指定顾问，我不能转给真人。"
)


def identity_reply(service_mode: str | None = None) -> str:
    """已挂顾问才说营养师会回复。自用只说明没有指定顾问。"""
    from shared.constants.service_mode import is_advisor_bound
    if is_advisor_bound(service_mode):
        return AI_IDENTITY_REPLY
    return AI_IDENTITY_REPLY_SELF

# 闲聊 / 跑题：不陪聊（非按 token 计费的陪伴机器人）
CHAT_GREETING_REPLY = (
    "你好呀，我是小助～把饮食、运动、血糖血压发给我，我帮你记进健康本；"
    "想聊吃什么、怎么动，也随时扔过来。"
)

CHAT_OFFTOPIC_REPLY = (
    "哈哈这个我不太在行～我更拿手的是帮你记健康数据、聊聊吃喝运动。"
    "有饮食、指标或想改善的小目标，发给我就好。"
)

# 发了运动/风景照但在问「拍得怎么样」——不记账、不评价摄影
PHOTO_OPINION_REPLY = (
    "照片收到了。我这边不评价拍摄哈～"
    "如果这是刚完成的运动或一餐要记账，直接回「记下骑车」或「中午吃了…」就行。"
)

# 只发了像运动的图、没说要记：先点评，再问是否记账
PHOTO_EXERCISE_CONFIRM = (
    "看到运动相关的照片啦。要记成「{activity}」打卡吗？"
    "回「记下」或「不用」；也可说「下次直接分析记下」～"
)

# ---- 语音记账 ----
VOICE_ASR_FAIL = "这条语音我没听清，麻烦再发一条，或直接用文字告诉我～"
VOICE_ASR_EMPTY = "好像没听出内容，麻烦再说一遍或发文字哦～"

PHOTO_DIET_CONFIRM = (
    "看到像饮食的照片啦。要记成一餐打卡吗？"
    "回「记下」或「不用」；也可说「下次直接分析记下」～"
)

# 接在分析正文后的记账确认
PHOTO_DIET_ASK_TAIL = (
    "\n\n要记进健康本吗？回「记下」或「不用」；"
    "也可以说「下次直接分析记下」。"
)
PHOTO_EXERCISE_ASK_TAIL = (
    "\n\n要记成「{activity}」打卡吗？回「记下」或「不用」；"
    "也可以说「下次直接分析记下」。"
)

CONFIRM_LOG_DONE = "好的，已记下{label}～"
CONFIRM_LOG_SKIP = "好的，先不记。有饮食、运动或指标随时发我。"
CONFIRM_LOG_DONE_SHORT = "好的，已记进健康本～"

# 朋友/家人的餐：可以点评，但没有写入就绝不能说已记下
THIRD_PARTY_MEAL_NOTE = "这是别人的餐食，我可以帮你看，但不会记进你的健康本。"
THIRD_PARTY_MEAL_REFUSE = "这是别人的餐食，不会记进你的健康本。"

# ---- S9 画像自填入口 ----
# 只有明确要打开/填写/修改表单才短路。裸「健康档案」「(个人|健康)资料」不算
# （「你有我的健康档案吧」「资料怎么样」应进问答）。
# 近形「我的画像 / 个人画像」本身就是要打开表单。
# 档案页 / 档案本是健康本，留给 ME_BOOK。
# 完整度不参与是否进入本入口，只在命中后选择已填好 / 请填写文案。
PROFILE_ASK_PATTERNS = [
    (
        r"(?:完善|填写|修改|打开|更新)"
        r"(?:一下|下|我的|个人|健康|的)*"
        r"(?:健康档案|档案(?!页|本)|资料|画像)"
    ),
    r"完善(?:一下|下|我的|个人|的)*信息",
    r"(?:我的|个人)画像",
]

# 即使句式像入口，带这些问答线索也不短路，交给理解→闸门→合成。
PROFILE_QA_CUE_PATTERNS = [
    r"建议|适不适合|根据|结合|看看",
]

PROFILE_LINK_PROMPT = (
    "为了给您更贴合的建议，请先完善健康档案（约 1 分钟）：\n"
    "{url}\n"
    "填好后回来继续聊～"
)

PROFILE_LINK_AFTER_CONSENT = (
    "建议您先花 1 分钟完善健康档案（年龄、慢病、用药），"
    "建议会更贴合：\n{profile_url}\n\n"
    "随时回看自己的记录，打开「我的健康本」：\n{me_url}"
)


def profile_link_after_consent(profile_url: str, me_url: str, *,
                               bound: bool) -> str:
    """首次开通时的建档引导。先说明归属，再给完善档案和健康本链接。"""
    if bound:
        lead = "档案已记在你进入时的顾问名下。"
    else:
        lead = "你目前还没有顾问归属。"
    return (
        f"{lead}"
        "建议您先花 1 分钟完善健康档案（年龄、慢病、用药），"
        f"建议会更贴合：\n{profile_url}\n\n"
        f"随时回看自己的记录，打开「我的健康本」：\n{me_url}"
    )

# 用户主动要健康本
ME_BOOK_ASK_PATTERNS = [
    r"(我的)?健康本",
    r"打开(我的)?档案(页|本)?",
    r"查看(我的)?(记录|档案|健康本)",
]

ME_BOOK_LINK_PROMPT = (
    "这是您的健康本（只属于您，可回看体征/饮食/运动）：\n{url}"
)

# 挂顾问后给客户看的说明（H5 成功页 / 侧边栏 flash 同源口径）
ADVISOR_BOUND_HINT = (
    "已挂顾问。之后生活方式类建议默认由顾问本人发送；"
    "助手继续帮您记档。可随时在健康本解除绑定。"
)

# S17 体检报告智能预填
# 上传一开始先回等待；评估写完（或确认暂无）后再发带链接的预填提示
REPORT_WAIT_ACK = "收到体检报告了，正在识别整理，稍等一下～"
# 先说「对比」、报告图还没到：挂起等图，不把这句话答成饮食/运动对比。
LAB_COMPARE_WAIT_IMAGE = (
    "收到，请发要对照的体检报告图（两期可以拼在一张图里）。"
)
LAB_COMPARE_OCR_RETRY = "识别超时请再发图。"
LAB_COMPARE_EXPIRED = (
    "对比等待已过期。请再说一次「对比」，并发送体检报告图片。"
)
LAB_COMPARE_CANCELLED = "好的，先不对照了。"
REPORT_PREFILL_PROMPT = (
    "识别到您的体检报告：{summary}\n"
    "我已按报告内容预填了健康档案，请点击链接逐项核对（可修改），"
    "确认保存后才会写入档案：\n{url}"
)

# S17 报告身份不符：绝不静默覆盖当前客户
REPORT_IDENTITY_ASK = (
    "这份报告上的信息（{report_who}）和您当前档案（{profile_who}）对不上。\n"
    "请回复怎么处理：\n"
    "1）记到亲属档（朋友也记在这里，每位客户最多 2 位）\n"
    "2）只解读，不建档\n"
    "3）新建客户档案\n"
    "回复「亲属」「朋友」「只解读」或「新建」即可。"
)
REPORT_ANALYZE_ONLY_PREFIX = (
    "好的，本次只解读报告，不写入您本人或亲属档案。\n\n"
)
REPORT_ANALYZE_ONLY_EMPTY = (
    "好的，本次只解读、不建档。报告要点：{summary}\n"
    "（正式结论仍须顾问复核；如需建档请再说「亲属」或「新建」。）"
)
REPORT_RELATIVE_FULL = (
    "您名下亲属档已满 2 位，不能再新增。\n"
    "可以回复「只解读」做分析不建档，或先到健康档案清理后再试。"
)
REPORT_RELATIVE_PREFILL = (
    "已按亲属档预填（{report_who}）。不会改动您本人的年龄/性别。\n"
    "请打开链接核对后保存到亲属档：\n{url}"
)
REPORT_NEW_CLIENT_PREFILL = (
    "已为报告就诊人新建客户档案（{report_who}），不会改动您本人档案。\n"
    "请打开链接核对并保存：\n{url}\n"
    "说明：新建档暂无独立微信会话，由您代为打开链接完善。"
)
REPORT_IDENTITY_HINT = (
    "还请直接回复「亲属」「只解读」或「新建」，以便我按您的选择处理这份报告。"
)
# 唯一亲属槽、性别对得上、但 OCR 姓名不是精确名：只问挂到哪一位。
# 不把 VL 读出的姓名（尤其是「张雯爸爸」这类称呼）写进这句话。
REPORT_IDENTITY_SOFT_ASK = (
    "是挂到{candidate}吗？回复「是」就记到这位，不会新建亲属，也不会改您本人档案。\n"
    "不是请回复「不是」。也可以回复「亲属」「只解读」或「新建」。"
)
# 有软候选时与 REPORT_IDENTITY_SOFT_ASK 同一句：只问「是挂到谁」，不领衔 OCR 名。
REPORT_IDENTITY_SOFT_ASK_UNCLEAR = REPORT_IDENTITY_SOFT_ASK
# 没有软候选，OCR 名又像称呼：只说姓名和档案对不上，不复读那个字符串。
REPORT_IDENTITY_ASK_UNCLEAR = (
    "这份报告上的信息和您当前档案（{profile_who}）对不上。\n"
    "请回复怎么处理：\n"
    "1）记到亲属档（朋友也记在这里，每位客户最多 2 位）\n"
    "2）只解读，不建档\n"
    "3）新建客户档案\n"
    "回复「亲属」「朋友」「只解读」或「新建」即可。"
)
# 身份还挂着，图里已经认出至少两个体检日：不出对照表，也不拿库里的旧行凑。
LAB_IDENTITY_TWO_DATES_SOFT = (
    "图里已看出两个体检日，对照表要等确认是谁的档才能出。"
    "是挂到{candidate}吗？你回一声确认后我马上整理。"
)
LAB_IDENTITY_TWO_DATES_ASK = (
    "图里已看出两个体检日，先确认这是谁的（本人 / 家人称呼），确认后我再出对照表。"
)

# 化验单姓名、年龄、性别都空：先问是谁，确认前不写入任何人的档案。
# 近文只有一个明确称呼时先半句确认；没有称呼就让客户说本人或家人/朋友的称呼。
LAB_EMPTY_WHO_ASK = (
    "这份化验单上没有姓名、年龄和性别，我先不写入档案。"
    "这是谁的？可以回「是我的」，也可以直接说家人或朋友的称呼。"
)
LAB_EMPTY_WHO_RETRY = (
    "还没确认是谁的，先不写入档案。"
    "可以回「是我的」，也可以直接说家人或朋友的称呼。"
)
LAB_EMPTY_RELATIVE_CONFIRM = (
    "这份化验单上没有姓名。先按您刚提到的「{who}」请确认是不是这位的。"
    "确认前不会写入档案。"
)
LAB_EMPTY_CONFIRM_RETRY = (
    "还没确认是谁的，先不写入档案。是「{who}」的请回复「是」，"
    "或直接说是谁的（本人、家人或朋友的称呼都可以）。"
)
LAB_EMPTY_NOT_FILED = "好的，先不写入档案。"
# 识图失败但描述像化验单：不记本人打卡，也不把指标说成客户自己的。
LAB_OCR_RESEND = (
    "这张图片我没能识别成完整的化验单，先不写入档案。"
    "请再发一张清晰的图片。"
)
# 同轮还在要对照：不提血糖，也不说覆盖/新增。
LAB_OCR_COMPARE_RESEND = (
    "这几张图没识别成功，暂时做不了对照。"
    "请把两期报告各清晰重拍一张再发，我重新整理。"
)

# 体成分 / 体检图没有姓名：不默认本人。近文有明确称呼时先确认，确认前不写档案。
BODY_COMP_WHO_ASK = "这张图上没有姓名。这是谁的？"
BODY_COMP_RELATIVE_CONFIRM = (
    "图上没有姓名。先按您刚提到的「{who}」对照下面的读数，"
    "请确认是不是这位的。确认前不会写入档案。\n"
    "{draft}"
)
BODY_COMP_CONFIRM_RETRY = (
    "还没确认。是「{who}」的请回复「是」，或直接说是谁的。确认前不会写入档案。"
)
BODY_COMP_FILED_RELATIVE = (
    "好的，已把这份读数记到「{who}」的档案。只记录图上的数字，不下结论。"
)
BODY_COMP_FILED_SELF = (
    "好的，已把这份读数记到您本人的档案。只记录图上的数字，不下结论。"
)
BODY_COMP_NOT_FILED = "好的，先不写入档案。"
BODY_COMP_RELATIVE_FULL = "亲属档已满 2 位，这份读数先不写入档案。"

# 档案已填好：再说「完善资料」时状态感知回复（不装傻重发一遍链接）
PROFILE_ALREADY_COMPLETE = (
    "您的健康档案已经填好了：{summary}\n"
    "如需修改或更新（如体检后、用药变化），随时点这里：\n{url}"
)

# S10 趋势自查：返回趋势 H5 曲线链接
TREND_PROMPT = (
    "已为您生成 {metric} {label} 的变化曲线，点开看看趋势：\n{url}\n"
    "（数据来自您这段时间的打卡记录，仅您本人可见）"
)

# 成长曲线（方案期可持续回看）
GROWTH_PROMPT = (
    "这是您的健康成长曲线（{label}），包含指标变化和补充方案打卡情况：\n{url}\n"
    "只展示记录到的变化，不做原因解释；数据仅您本人可见。"
)

# 理解层上游不可用（缺 Key / 超时 / 5xx）：与「没听清」澄清区分
LLM_TEMP_UNAVAILABLE = (
    "刚才服务有点忙，我没能及时处理您这条消息。"
    "请稍后再发一次；若持续如此，可留言给营养师跟进。"
)

# ---- 方案依从：无启用方案时不记「吃了/没吃」，引导建计划 ----
NO_PLAN_GUIDE = (
    "您目前还没有启用中的专属健康计划，所以我暂时不记方案打卡哦。\n"
    "建议多和自己的营养师沟通，根据自身健康需求制定专属健康计划，"
    "然后我们一起完成计划。\n"
    "计划启用后，您回「吃了/没吃」我就会按方案帮您追踪。"
)

PLAN_STATUS_ACTIVE = (
    "您当前启用的健康计划是「{title}」。\n"
    "监督窗口：{window}\n"
    "计划内容：{items}"
    "{today}"
)

# ---- 产品库微信入库（顾问）----
PRODUCT_INGEST_HINT = (
    "好的，请发送产品包装照片；也可以直接文字写：\n"
    "产品入库：鱼油，1粒，早餐后\n"
    "识别后会进入工作台「产品库」待确认，确认后才正式入库。"
)

PRODUCT_INGEST_DONE = (
    "已识别待入库产品「{name}」"
    "{extra}。\n"
    "请到工作台 → 产品库 确认后才会出现在配方案勾选里。"
)

PRODUCT_INGEST_FAIL = (
    "没能从这张图里认出补充剂包装信息。\n"
    "请拍包装正面（品名清晰），或文字发送：产品入库：名称，剂量，时段"
)

# ---- 重复打卡拦截（当日同指标已记过）----
# 只在客户明确回复「覆盖」或「新增」时落库。
# 取消则丢掉挂起。没接话茬不去默认新增，避免把化验数字写成本人打卡。
OVERWRITE_ASK = (
    "您今天已记录过{label}（{old}），这次测的是 {new}。\n"
    "回复「覆盖」用新值替换旧记录；回复「新增」再记一条。"
)
OVERWRITE_DONE = "好的，已将今天的{label}更新为 {new}。"
APPEND_DONE = "好的，已作为今天的另一条{label}记录保存。"
OVERWRITE_CANCELLED = "好的，这次先不另记。"
# 挂起过期（或已无待确认）后客户仍回「覆盖/新增」：不静默丢数，请对方重报读数
OVERWRITE_EXPIRED = (
    "上次要确认的打卡已经过期了，数字没有改动。\n"
    "请再发一次体重（或其他指标），我重新帮你记。"
)

_OVERWRITE_WORDS = {"覆盖", "确认覆盖", "替换", "更新", "改一下"}
_APPEND_WORDS = {"新增", "再记一次", "再记一条", "保留两条", "都保留", "两条都留"}
_OVERWRITE_CANCEL_WORDS = {
    "取消", "不用了", "不要了", "算了", "先不记", "别记了", "不记了",
    "不用记", "不要记",
}


def _overwrite_reply_text(text: str) -> str:
    return (text or "").strip().strip("。!！~～")


def overwrite_decision(text: str) -> str | None:
    """判定客户对重复打卡的选择：overwrite / append / None（无关回复）"""
    t = _overwrite_reply_text(text)
    if t in _OVERWRITE_WORDS:
        return "overwrite"
    if t in _APPEND_WORDS:
        return "append"
    return None


def overwrite_cancel(text: str) -> bool:
    """整句就是取消这次覆盖/新增。无关长句不算。"""
    return _overwrite_reply_text(text) in _OVERWRITE_CANCEL_WORDS


# ---------- S15 纠错撤销 ----------
# 一次删光记录：代码拒绝，客户再说「确定」也不执行。
BULK_DELETE_REPLY = (
    "一次把记录都删掉这件事不能直接做。"
    "要删某一条的话，说清楚是饮食、血糖还是血压。"
)
# COMPOSER 开启且最近有多种记录时，未指明类型的删除先问清。
UNTYPED_DELETE_REPLY = (
    "刚才记过不止一种。要删哪一种？回「删饮食」或「删血糖」。这次先不动记录。"
)
# 2026-10-18 起体成分对比两种模式都直发整理结果，不再发这句。
# 常量留下，避免旧调用把「交给顾问」又说出去却没有告警。
REPORT_COMPARE_HOLD = (
    "报告里的数字已经按日期整理好，先交给顾问看，顾问确认后回复。"
)

CORRECT_NO_RECORD = "最近 1 天内没找到你的打卡记录，没法修改哦～如要改动请先打卡。"
CORRECT_DELETED = "已撤销你最近的一条打卡记录（不影响其他日期）。如需恢复可重新打卡。"
CORRECT_NEED_VALUE = "好的，要改成多少？直接发个数值我就帮你更新最近这条记录～"
CORRECT_AMBIGUOUS = "最近这条记录里有多个指标（{names}），你要改哪一项？告诉我指标名或类型即可。"
CORRECT_NO_MATCH = "最近这条记录里没有「{label}」，没法改哦。要不要撤销整条？回复「撤销」即可。"
CORRECT_DONE = "已为你更正：{label} 从 {old} 改为 {new}。"
