"""工作台代码与中文展示标签。

界面文案只取标签。接口同时返回代码和标签。
未列入本表的代码，标签用「未归类…」，不把原代码当文案。
"""
from __future__ import annotations

# 告警状态。代码库里写入的只有这三项。
ALERT_STATUS_LABEL = {
    "open": "待处理",
    "acked": "已处理",
    "closed": "已关闭",
}

# 待处理只认 open。没有在代码里出现过的别名不在这里猜测归并。
ALERT_STATUS_PENDING = frozenset({"open"})

ALERT_FLAG_LABEL = {
    "CRITICAL_HYPOGLYCEMIA": "低血糖危急",
    "CRITICAL_HYPERGLYCEMIA": "高血糖危急",
    "CRITICAL_HYPERTENSION": "血压危急",
    "CRITICAL_TEMPERATURE": "高热危急",
    "REDLINE_EMERGENCY": "急救求助",
    "REDLINE_DRUG_ADVICE": "用药红线",
    "REDLINE_DIAGNOSIS": "诊断红线",
    "REDLINE_PRODUCT_RECOMMEND": "产品推荐红线",
    "REDLINE_PROMISE": "疗效承诺红线",
    "ESCALATE_HANDOFF": "转顾问",
    "MODEL_HANDOFF": "模型请求顾问接手",
    "CONTROLLED_TOPIC_HANDOFF": "口径待顾问确认",
    "DRUG_CONFLICT_TRANSFER": "用药冲突转人工",
    "PROFILE_INCOMPLETE": "档案不完备",
    "MISSING_CHECKIN": "当日未打卡",
    "PLAN_MISS": "方案未确认吃",
}

# 周报 / 月报草稿状态。superseded 是本阶段去重标记，不是删除。
REPORT_DRAFT_STATUS_LABEL = {
    "draft": "待审",
    "approved": "已确认",
    "rejected": "已驳回",
    "sent": "已发送",
    "superseded": "已被替代",
}

REPORT_DRAFT_PENDING = frozenset({"draft"})

ADVICE_KIND_LABEL = {
    "followup": "沟通策略",
    "qa": "问答备查",
    "howami": "最近怎么样",
    "howami_self": "个人摘要",
    "hold": "暂缓待顾问",
    "symptom": "症状待顾问",
    "report_compare": "报告对比",
    "plan_note": "方案备注",
    "plan_revisit": "方案回访",
    "alert_disposition": "告警处置",
    "task_defer": "延期留痕",
    "transfer_note": "转交留痕",
}

ADVICE_STATUS_LABEL = {
    "pending": "待阅",
    "later": "稍后",
    "used": "已用",
    "discarded": "已忽略",
    "superseded": "已被替代",
}

# 待查阅：待阅和稍后都还要人看。已用 / 已忽略 / 已被替代不算。
ADVICE_STATUS_PENDING = frozenset({"pending", "later"})

TASK_KIND_LABEL = {
    "critical": "危急/红线",
    "need_human": "需人工介入",
    "plan_adherence": "方案打卡",
    "vital_gap": "体征/打卡",
    "safety_pending": "安全待确认",
    "draft_review": "草稿待审",
    "reengage": "复联建议",
    "solar_yellow": "节气层跟进",
}

TASK_STATUS_LABEL = {
    "pending": "待决",
    "later": "稍后",
    "done": "已完成",
    "skipped": "已略过",
}

HANDOFF_STATE_LABEL = {
    "ai": "AI 接待",
    "human": "人工接管",
}

# 发送策略模式。hold 不得再直接当界面文案。
SEND_MODE_LABEL = {
    "send": "直接发送",
    "hold": "暂缓不直发",
    "silent": "不发送",
}

ACCOUNT_KIND_LABEL = {
    "self": "自用",
    "demo": "演示",
    "test": "测试",
}

CHANNEL_LABEL = {
    "wechat_kf": "微信客服",
    "wecom_contact": "企微客户联系",
    "undetermined": "待裁定",
}

METRIC_LABEL = {
    "blood_glucose": "血糖",
    "weight": "体重",
    "blood_pressure_sys": "收缩压",
    "blood_pressure_dia": "舒张压",
    "heart_rate": "心率",
    "body_temperature": "体温",
    "sleep_duration": "睡眠时长",
}

METRIC_UNIT = {
    "blood_glucose": "mmol/L",
    "weight": "kg",
    "blood_pressure_sys": "mmHg",
    "blood_pressure_dia": "mmHg",
    "heart_rate": "次/分",
    "body_temperature": "℃",
    "sleep_duration": "小时",
}

_UNMAPPED = "未归类状态"


def _label(table: dict[str, str], code: str | None, fallback: str) -> str:
    key = (code or "").strip()
    if not key:
        return fallback
    return table.get(key, fallback)


def alert_status_label(code: str | None) -> str:
    return _label(ALERT_STATUS_LABEL, code, _UNMAPPED)


def alert_flag_label(code: str | None) -> str:
    return _label(ALERT_FLAG_LABEL, code, "未归类告警")


def report_draft_status_label(code: str | None) -> str:
    return _label(REPORT_DRAFT_STATUS_LABEL, code, _UNMAPPED)


def advice_kind_label(code: str | None) -> str:
    return _label(ADVICE_KIND_LABEL, code, "未归类草稿")


def advice_status_label(code: str | None) -> str:
    return _label(ADVICE_STATUS_LABEL, code, _UNMAPPED)


def task_kind_label(code: str | None) -> str:
    return _label(TASK_KIND_LABEL, code, "未归类任务")


def task_status_label(code: str | None) -> str:
    return _label(TASK_STATUS_LABEL, code, _UNMAPPED)


def handoff_state_label(code: str | None) -> str:
    return _label(HANDOFF_STATE_LABEL, code, _UNMAPPED)


def send_mode_label(code: str | None) -> str:
    return _label(SEND_MODE_LABEL, code, _UNMAPPED)


def account_kind_label(code: str | None) -> str:
    if not (code or "").strip():
        return "未标记"
    return _label(ACCOUNT_KIND_LABEL, code, _UNMAPPED)


def channel_label(code: str | None) -> str:
    return _label(CHANNEL_LABEL, code, "待裁定")


def metric_label(code: str | None) -> str:
    return _label(METRIC_LABEL, code, "未归类指标")


def canonical_alert_status(code: str | None) -> str:
    """原样返回代码。只有表内三项有中文标签；其余保持原代码，不算待处理。"""
    return (code or "").strip()


def label_catalog() -> dict[str, dict[str, str]]:
    """映射表全文，供接口和实现报告使用。"""
    return {
        "alert_status": dict(ALERT_STATUS_LABEL),
        "alert_flag": dict(ALERT_FLAG_LABEL),
        "report_draft_status": dict(REPORT_DRAFT_STATUS_LABEL),
        "advice_kind": dict(ADVICE_KIND_LABEL),
        "advice_status": dict(ADVICE_STATUS_LABEL),
        "task_kind": dict(TASK_KIND_LABEL),
        "task_status": dict(TASK_STATUS_LABEL),
        "handoff_state": dict(HANDOFF_STATE_LABEL),
        "send_mode": dict(SEND_MODE_LABEL),
        "account_kind": dict(ACCOUNT_KIND_LABEL),
        "channel": dict(CHANNEL_LABEL),
        "metric": dict(METRIC_LABEL),
    }
