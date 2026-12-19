"""持久层表模型（SQLAlchemy ORM）

对应 persistence/README.md 表清单，P2 阶段先落核心表：
client_profile / health_record / message_log / alert_log /
treatment_plan（营养素补充方案）/ monthly_report_draft 等。
record_type_config 后续阶段补。

JSON 列在 SQLite 与 PostgreSQL 均原生支持，切换零改动。
"""
from __future__ import annotations

from datetime import date, datetime, timezone
from typing import Optional

from sqlalchemy import JSON, Boolean, Date, DateTime, Float, ForeignKey, Integer, String, Text
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


class Base(DeclarativeBase):
    pass


class ClientProfile(Base):
    """客户档案：健康画像 + 在服药物 + 完备度（档案完备度门的数据源）"""

    __tablename__ = "client_profile"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    external_userid: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    open_kfid: Mapped[str] = mapped_column(String(64), index=True)
    nickname: Mapped[str | None] = mapped_column(String(64), nullable=True)
    age: Mapped[int | None] = mapped_column(Integer, nullable=True)
    gender: Mapped[str | None] = mapped_column(String(8), nullable=True)
    tags: Mapped[list] = mapped_column(JSON, default=list)          # 慢病标签 ["糖尿病","高血压"]
    tags_confirmed: Mapped[bool] = mapped_column(Boolean, default=False)  # 慢病情况已确认（含确认无慢病，S9）
    meds: Mapped[list] = mapped_column(JSON, default=list)          # 在服药物 ["二甲双胍"]
    meds_confirmed: Mapped[bool] = mapped_column(Boolean, default=False)  # 用药情况已确认（含确认无用药）
    profile_completeness: Mapped[float] = mapped_column(Float, default=0.0)
    consented_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)  # 授权时间（None=未授权，S8 授权门）
    consent_version: Mapped[str | None] = mapped_column(String(20), nullable=True)  # 授权文本版本留痕
    consent_channel: Mapped[str | None] = mapped_column(String(32), nullable=True)  # 授权渠道：kf_advisor_qr / kf_walk_in / kf
    consent_withdrawn_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)  # 最近一次撤回授权
    service_disabled_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)  # 顾问端停用入口
    anonymized_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)  # 保留期满匿名化
    # 小知识推送开关（字段名沿用 accept_outreach）：开=允许推小知识（当前不自动直发）；
    # 关=不推小知识。方案打卡催办与此开关无关。
    accept_outreach: Mapped[bool] = mapped_column(Boolean, default=True)
    # 顾问账号：可在微信客服发产品照 → 待确认入库产品库（普通客户不走此链路）
    is_advisor: Mapped[bool] = mapped_column(Boolean, default=False)
    # 自用 / 演示 / 测试。空 = 未标记。后续阶段可据此排除出「我的客户」和计数。
    # 识别规则见 shared/utils/workbench_foundation.classify_account_kind。不自动回填。
    account_kind: Mapped[str | None] = mapped_column(String(16), nullable=True)
    # 主路径影子档案：{"vitals":[], "meals":[], "exercise":[], "safety":[]}（safety 仅已确认项）
    shadow_data: Mapped[dict] = mapped_column(JSON, default=dict)
    # ADR-004 滚动摘要：{"version", "window_days", "updated_at", "text", "stats"}
    profile_summary: Mapped[dict] = mapped_column(JSON, default=dict)
    # ADR-005：self | advisor_bound
    service_mode: Mapped[str] = mapped_column(String(32), default="self")
    bound_advisor_userid: Mapped[str | None] = mapped_column(
        String(64), nullable=True, index=True)
    advisor_bound_at: Mapped[datetime | None] = mapped_column(
        DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow, onupdate=_utcnow)

    records: Mapped[list["HealthRecord"]] = relationship(back_populates="client")

    def recompute_completeness(self) -> float:
        """完备度 = 年龄/性别/慢病确认/用药确认 四项覆盖率（阈值 0.8 见 record_type_config）
        慢病与用药看「确认」而非「非空」——确认无慢病/无用药也算完备。"""
        filled = [
            self.age is not None,
            self.gender is not None,
            bool(self.tags_confirmed),
            bool(self.meds_confirmed),
        ]
        self.profile_completeness = sum(filled) / len(filled)
        return self.profile_completeness


class HealthRecord(Base):
    """打卡记录：一次客户 input 意图的完整落库（原始文 + 结构化提取 + 归一化结果）"""

    __tablename__ = "health_record"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    client_id: Mapped[int] = mapped_column(ForeignKey("client_profile.id"), index=True)
    msgid: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)  # 企微消息ID去重
    raw_text: Mapped[str] = mapped_column(Text)
    metrics: Mapped[list] = mapped_column(JSON, default=list)   # 归一化后 [{type,value,unit,raw_value,raw_unit,context,measured_at}]
    diet: Mapped[list] = mapped_column(JSON, default=list)      # [{item,amount_text,meal}]
    exercise: Mapped[list] = mapped_column(JSON, default=list)  # [{activity,duration_text,distance_text,feeling,measured_at}]
    symptoms: Mapped[list] = mapped_column(JSON, default=list)
    # 方案依从：yes=按时吃了 / no=没吃或漏吃 / unknown=提到了但说不清；无则 null
    adherence: Mapped[str | None] = mapped_column(String(12), nullable=True, index=True)
    confidence: Mapped[float] = mapped_column(Float, default=0.0)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow, index=True)
    # S15 纠错留痕：被修改/撤销时存原始指标快照与编辑时间（不硬删，可审计）
    original_metrics: Mapped[list] = mapped_column(JSON, default=list)
    edited_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    # 体检报告 AI 解读文字（仅参考，不替代医生诊断）
    # 状态：pending=待顾问复核 | confirmed=顾问已确认落档 | rejected=顾问不采纳
    # 铁律：未 confirmed 的建议不算正式档案解读。
    ai_comment: Mapped[str | None] = mapped_column(Text, nullable=True)
    ai_comment_status: Mapped[str | None] = mapped_column(String(16), nullable=True)
    # 数据来源：auto=AI 自动提取落库 | manual=营养师工作台手动补录（N4）
    source: Mapped[str] = mapped_column(String(12), default="auto")

    client: Mapped[ClientProfile] = relationship(back_populates="records")


class TreatmentPlan(Base):
    """营养素补充方案：顾问为客户写下吃什么、何时吃、催办话术

    每人至多一份 active 方案（新方案覆盖旧 active → ended）。
    items: [{name, dose, timing, note, product_id?}]，可来自产品库勾选。
    starts_on / ends_on：方案监督窗口（北京日历日）。未到开始日或已过结束日不催「方案未吃」。
    缺省 starts_on=保存次日；ends_on 空=不限期（直到暂停）。
    """

    __tablename__ = "treatment_plan"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    client_id: Mapped[int] = mapped_column(ForeignKey("client_profile.id"), index=True)
    title: Mapped[str] = mapped_column(String(64), default="营养素补充方案")
    items: Mapped[list] = mapped_column(JSON, default=list)
    reminder_script: Mapped[str] = mapped_column(
        Text, default="今天补充剂按时吃了吗？吃完回我一声就好～")
    notes: Mapped[str] = mapped_column(Text, default="")  # 顾问内部备注，不对客户直出
    starts_on: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    ends_on: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    status: Mapped[str] = mapped_column(String(12), default="active", index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow, onupdate=_utcnow)


class PlanReminder(Base):
    """客户要求的每日方案打卡提醒。钟点是 Asia/Shanghai，到点由调度器发微信客服消息。

    每人同时只留一条 active。next_fire_at 是下一次应发的时刻（naive UTC）。
    last_sent_on / last_skip_on 是北京日历日，用来保证同一天不发两次。
    """

    __tablename__ = "plan_reminder"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    client_id: Mapped[int] = mapped_column(ForeignKey("client_profile.id"), index=True)
    external_userid: Mapped[str] = mapped_column(String(64), index=True)
    open_kfid: Mapped[str] = mapped_column(String(64), default="")
    plan_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    hour: Mapped[int] = mapped_column(Integer)  # 0–23，上海
    minute: Mapped[int] = mapped_column(Integer, default=0)
    status: Mapped[str] = mapped_column(String(12), default="active", index=True)
    next_fire_at: Mapped[datetime] = mapped_column(DateTime, index=True)
    last_sent_on: Mapped[str | None] = mapped_column(String(10), nullable=True)
    last_skip_on: Mapped[str | None] = mapped_column(String(10), nullable=True)
    last_skip_reason: Mapped[str] = mapped_column(String(40), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow, onupdate=_utcnow)


class ProductCatalog(Base):
    """产品库：顾问预先录入的营养素/补充剂，配方案时勾选即可

    字段对齐商城商品页模版（品名/编号/规格/价格/保健功能等）；
    默认剂量与时段可在配方案时按客户改写；停用(status=off)后不再出现在勾选列表。
    """

    __tablename__ = "product_catalog"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(128), index=True)
    brand: Mapped[str] = mapped_column(String(64), default="")
    sku_code: Mapped[str] = mapped_column(String(32), default="", index=True)  # 编号如 130
    spec: Mapped[str] = mapped_column(String(64), default="")  # 规格 28片/瓶
    price: Mapped[str] = mapped_column(String(24), default="")  # 展示价，如 58.00
    category: Mapped[str] = mapped_column(String(32), default="")  # 保健食品
    health_function: Mapped[str] = mapped_column(String(120), default="")  # 补充维生素C
    default_dose: Mapped[str] = mapped_column(String(40), default="")
    default_timing: Mapped[str] = mapped_column(String(40), default="")
    note: Mapped[str] = mapped_column(String(200), default="")
    status: Mapped[str] = mapped_column(String(8), default="on", index=True)  # on/off
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow, onupdate=_utcnow)


class ProductDraft(Base):
    """产品库待确认草稿：微信识图/文字提取后暂存，顾问在工作台确认才进 product_catalog"""

    __tablename__ = "product_draft"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(128), default="")
    brand: Mapped[str] = mapped_column(String(64), default="")
    sku_code: Mapped[str] = mapped_column(String(32), default="")
    spec: Mapped[str] = mapped_column(String(64), default="")
    price: Mapped[str] = mapped_column(String(24), default="")
    category: Mapped[str] = mapped_column(String(32), default="")
    health_function: Mapped[str] = mapped_column(String(120), default="")
    default_dose: Mapped[str] = mapped_column(String(40), default="")
    default_timing: Mapped[str] = mapped_column(String(40), default="")
    note: Mapped[str] = mapped_column(String(200), default="")
    summary: Mapped[str] = mapped_column(String(200), default="")
    source_text: Mapped[str] = mapped_column(Text, default="")
    external_userid: Mapped[str] = mapped_column(String(64), default="", index=True)
    open_kfid: Mapped[str] = mapped_column(String(64), default="")
    status: Mapped[str] = mapped_column(String(12), default="pending", index=True)
    # pending / confirmed / discarded
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow, onupdate=_utcnow)


class MessageLog(Base):
    """消息审计日志：双向全量（Harness 复盘 / 合规留痕）"""

    __tablename__ = "message_log"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    open_kfid: Mapped[str] = mapped_column(String(64), index=True)
    external_userid: Mapped[str] = mapped_column(String(64), index=True)
    direction: Mapped[str] = mapped_column(String(4))           # in=客户来 out=系统回
    msgtype: Mapped[str] = mapped_column(String(16), default="text")
    content: Mapped[str] = mapped_column(Text)
    gate_action: Mapped[str | None] = mapped_column(String(20), nullable=True)
    confidence: Mapped[float | None] = mapped_column(Float, nullable=True)
    model: Mapped[str | None] = mapped_column(String(32), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow, index=True)


class MsgEffect(Base):
    """msgid 已经回复或已经告警。进程被 kill -9 之后补拉不再重发。

    打卡落库本来就按 msgid 去重。回复和告警以前只活在内存里，
    游标还没落盘时重放会再发一次。
    """

    __tablename__ = "msg_effect"

    msgid: Mapped[str] = mapped_column(String(64), primary_key=True)
    replied: Mapped[bool] = mapped_column(Boolean, default=False)
    alerted: Mapped[bool] = mapped_column(Boolean, default=False)


class ProfileDraft(Base):
    """S17 体检报告预填草稿：AI 提取结果暂存，客户 H5 逐项确认后才转档案

    铁律：档案写入永远要人确认。草稿≠档案，H5 保存后才落 client_profile，
    同时草稿中的指标数值作为一条 lab_report 打卡落 health_record。
    """
    __tablename__ = "profile_draft"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    external_userid: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    open_kfid: Mapped[str] = mapped_column(String(64), default="")
    payload: Mapped[dict] = mapped_column(JSON, default=dict)  # ReportExtraction.model_dump()
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)


class AlertLog(Base):
    """危急告警记录（CRITICAL_* / 转人工），工作台告警队列的数据源"""

    __tablename__ = "alert_log"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    external_userid: Mapped[str] = mapped_column(String(64), index=True)
    open_kfid: Mapped[str] = mapped_column(String(64))
    flag: Mapped[str] = mapped_column(String(40), index=True)   # CRITICAL_HYPOGLYCEMIA 等
    detail: Mapped[str] = mapped_column(Text, default="")       # 触发原因/数值
    raw_text: Mapped[str] = mapped_column(Text, default="")
    reply_text: Mapped[str] = mapped_column(Text, default="")  # AI 已回复全文
    status: Mapped[str] = mapped_column(String(12), default="open", index=True)  # open/acked/closed
    times: Mapped[int] = mapped_column(Integer, default=1)  # 同人同类 open 告警去重计数
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow, index=True)


class HandoffState(Base):
    """N3 会话接管态：营养师是否在工作台接管某客户的对话（人工态下 AI 不抢话）

    注意：这是「本地接管标记」，企微侧会话仍保持 state=1（API 接待），
    以便营养师经工作台 send_text 直接发消息给客户（state=3 下 API 发消息受限）。
    state: "ai"（默认，AI 自动接待）/ "human"（营养师接管，AI 静默）。
    """

    __tablename__ = "handoff_state"

    external_userid: Mapped[str] = mapped_column(String(64), primary_key=True)
    open_kfid: Mapped[str] = mapped_column(String(64), default="")
    state: Mapped[str] = mapped_column(String(8), default="ai", index=True)
    taken_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    released_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    taken_by: Mapped[str | None] = mapped_column(String(64), nullable=True)


class MonthlyReportDraft(Base):
    """N5 月报草稿（HITL 闸门）：营养师生成/确认/驳回前的中间态

    状态机：draft（待审）→ approved（确认，待每日一屏发送）→ sent
                                → rejected（驳回，留原因）
    content 存结构化月报（统计 + 摘要文本），确认时允许营养师编辑 summary 文本。
    """

    __tablename__ = "monthly_report_draft"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    client_id: Mapped[int] = mapped_column(ForeignKey("client_profile.id"), index=True)
    period: Mapped[str] = mapped_column(String(7), index=True)  # YYYY-MM
    status: Mapped[str] = mapped_column(String(12), default="draft", index=True)
    content: Mapped[dict] = mapped_column(JSON, default=dict)   # 结构化月报
    reviewer: Mapped[str | None] = mapped_column(String(64), nullable=True)
    reject_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    # 去重标记。非空表示已被同一客户同一周期的较新待审草稿替代。不删除本行。
    superseded_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    superseded_by_id: Mapped[int | None] = mapped_column(Integer, nullable=True)


class WeeklyReportDraft(Base):
    """周报短草稿（HITL）：只给本周有打卡的客户生成三五行，顾问确认后发出

    period: 该周周一日期 YYYY-MM-DD（北京时间）。
    """

    __tablename__ = "weekly_report_draft"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    client_id: Mapped[int] = mapped_column(ForeignKey("client_profile.id"), index=True)
    period: Mapped[str] = mapped_column(String(10), index=True)  # YYYY-MM-DD（周一）
    status: Mapped[str] = mapped_column(String(12), default="draft", index=True)
    summary: Mapped[str] = mapped_column(Text, default="")  # 可编辑短文
    content: Mapped[dict] = mapped_column(JSON, default=dict)  # 统计附属
    reviewer: Mapped[str | None] = mapped_column(String(64), nullable=True)
    reject_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    # 去重标记。非空表示已被同一客户同一周期的较新待审草稿替代。不删除本行。
    superseded_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    superseded_by_id: Mapped[int | None] = mapped_column(Integer, nullable=True)


class AdviceDraft(Base):
    """顾问话术草稿：健康问答等不对客户直发的内容，后台备查，需要时再调

    kind: qa | howami | howami_self | followup
    status: pending | later | used | discarded
    followup = 沟通策略草稿（可聊什么+怎么聊）；later=稍后处理
    铁律：不进「必须处理」待办；默认不发送；报告类由营养师决定是否发、何时发。
    """

    __tablename__ = "advice_draft"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    client_id: Mapped[int] = mapped_column(ForeignKey("client_profile.id"), index=True)
    external_userid: Mapped[str] = mapped_column(String(64), index=True)
    open_kfid: Mapped[str] = mapped_column(String(64), default="")
    kind: Mapped[str] = mapped_column(String(16), default="qa", index=True)
    user_text: Mapped[str] = mapped_column(Text, default="")
    draft_text: Mapped[str] = mapped_column(Text, default="")
    status: Mapped[str] = mapped_column(String(12), default="pending", index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)
    used_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    # 去重标记。非空表示已被同一客户同一触发问题的较新待审草稿替代。不删除本行。
    superseded_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    superseded_by_id: Mapped[int | None] = mapped_column(Integer, nullable=True)


class KnowledgeItem(Base):
    """N6 知识库条目：营养师录入的知识，自动 embedding 入库（本地确定性向量）

    语义检索（M1 RAG）复用 embedding 字段做相似度匹配；本场景只做 CRUD + 入库。
    tags 建议含方案产品名，供方案知识推送匹配。
    """

    __tablename__ = "knowledge_item"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    title: Mapped[str] = mapped_column(String(128))
    content: Mapped[Text] = mapped_column(Text)
    category: Mapped[str] = mapped_column(String(24), default="general", index=True)
    tags: Mapped[str] = mapped_column(String(128), default="")  # 逗号分隔标签
    embedding: Mapped[list | None] = mapped_column(JSON, nullable=True)  # 本地向量
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow, onupdate=_utcnow)


class KnowledgePushLog(Base):
    """方案知识推送去重：同一客户同一知识条目不重复发送"""

    __tablename__ = "knowledge_push_log"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    client_id: Mapped[int] = mapped_column(ForeignKey("client_profile.id"), index=True)
    knowledge_id: Mapped[int] = mapped_column(ForeignKey("knowledge_item.id"), index=True)
    product_name: Mapped[str] = mapped_column(String(64), default="")
    sent_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow, index=True)


class ProfilePending(Base):
    """主路径安全字段待确认：影子提取的用药/过敏/慢病等，顾问批准后才写入 shadow_data.safety"""

    __tablename__ = "profile_pending"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    external_userid: Mapped[str] = mapped_column(String(64), index=True)
    staff_userid: Mapped[str] = mapped_column(String(64), default="")
    field_category: Mapped[str] = mapped_column(String(24), default="safety", index=True)
    extracted_data: Mapped[dict] = mapped_column(JSON, default=dict)
    source_msg_id: Mapped[str] = mapped_column(String(64), default="")
    confidence: Mapped[float] = mapped_column(Float, default=0.0)
    status: Mapped[str] = mapped_column(String(12), default="pending", index=True)
    # pending / approved / rejected
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class ArchiveEventLog(Base):
    """会话存档回调事件日志（验签解密后原文；真拉消息 SDK 后续接）"""

    __tablename__ = "archive_event_log"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    plain_xml: Mapped[str] = mapped_column(Text, default="")
    note: Mapped[str] = mapped_column(String(120), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow, index=True)


class ArchiveMessage(Base):
    """存档/演示摄入的会话消息（开发 ingest 与未来 SDK 拉取共用）"""

    __tablename__ = "archive_message"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    msg_id: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    external_userid: Mapped[str] = mapped_column(String(64), index=True)
    staff_userid: Mapped[str] = mapped_column(String(64), default="", index=True)
    msg_type: Mapped[str] = mapped_column(String(16), default="text")
    content: Mapped[str] = mapped_column(Text, default="")
    extracted: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow, index=True)


class QualityReview(Base):
    """N9 回复质量标记：营养师对 AI 回复点「答得不好」→ 进人审队列 → 回流黄金集

    status: draft（待复核，已回流黄金集）/ resolved（已处理）。
    关联 message_log 中那条 AI 出站回复；回流条目写 harness/golden_set。
    """

    __tablename__ = "quality_review"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    message_log_id: Mapped[int] = mapped_column(ForeignKey("message_log.id"), index=True)
    external_userid: Mapped[str] = mapped_column(String(64), index=True)
    reason: Mapped[str] = mapped_column(Text, default="")
    status: Mapped[str] = mapped_column(String(12), default="draft", index=True)
    reviewer: Mapped[str | None] = mapped_column(String(64), nullable=True)
    golden_exported: Mapped[bool] = mapped_column(Boolean, default=False)  # 是否已回流黄金集
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class AdvisorTask(Base):
    """营养师「今日任务」：AI 汇总，人只做确认催 / 稍后 / 略过

    kind:
      critical | need_human | plan_adherence | vital_gap |
      safety_pending | draft_review | reengage
    status: pending | later | done | skipped
    can_nudge=True 时「确认」会经微信客服发出 draft_text（仍受 48h 窗口约束）
    """

    __tablename__ = "advisor_task"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    task_date: Mapped[str] = mapped_column(String(10), index=True)  # YYYY-MM-DD 北京
    client_id: Mapped[int] = mapped_column(ForeignKey("client_profile.id"), index=True)
    external_userid: Mapped[str] = mapped_column(String(64), index=True)
    open_kfid: Mapped[str] = mapped_column(String(64), default="")
    kind: Mapped[str] = mapped_column(String(24), index=True)
    priority: Mapped[int] = mapped_column(Integer, default=50, index=True)
    title: Mapped[str] = mapped_column(String(120), default="")
    detail: Mapped[str] = mapped_column(Text, default="")
    draft_text: Mapped[str] = mapped_column(Text, default="")
    can_nudge: Mapped[bool] = mapped_column(Boolean, default=False)
    ref_type: Mapped[str] = mapped_column(String(24), default="")
    ref_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    status: Mapped[str] = mapped_column(String(12), default="pending", index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    # 延期留痕。空表示没有延期。红色告警不允许写入。
    defer_until: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    defer_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    defer_hours: Mapped[int | None] = mapped_column(Integer, nullable=True)


class PendingState(Base):
    """会话挂起态（重复打卡覆盖/新增、模糊意图确认、报告身份分流）。

    原先放在进程内存，重启或多 worker 会丢；落库后任一 worker 都能接上。
    每个 (namespace, open_kfid, external_userid) 只保留一条，过期即视为不存在。
    """

    __tablename__ = "pending_state"

    namespace: Mapped[str] = mapped_column(String(32), primary_key=True)
    open_kfid: Mapped[str] = mapped_column(String(64), primary_key=True)
    external_userid: Mapped[str] = mapped_column(String(64), primary_key=True)
    payload: Mapped[dict] = mapped_column(JSON, default=dict)
    expires_at: Mapped[datetime] = mapped_column(DateTime, index=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)


class RelativeProfile(Base):
    """亲属档（每位客户至多 2 位，slot=1/2）。亲属的历次报告挂在 health_report.relative_id。

    兼容：shadow_data.relatives 仍照写（旧读取路径不变），本表是结构化的主键来源。
    """

    __tablename__ = "relative_profile"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    client_id: Mapped[int] = mapped_column(ForeignKey("client_profile.id"), index=True)
    slot: Mapped[int] = mapped_column(Integer)
    relation: Mapped[str | None] = mapped_column(String(32), nullable=True)
    name: Mapped[str | None] = mapped_column(String(64), nullable=True)
    age: Mapped[int | None] = mapped_column(Integer, nullable=True)
    gender: Mapped[str | None] = mapped_column(String(8), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow, onupdate=_utcnow)


class HealthReport(Base):
    """一份体检报告（上传归人后追加一行；同一体检日期的续页改这一行，不覆盖其他日期）。

    subject_type: self | relative（relative 时 relative_id 指向 relative_profile）。
    本人报告 client_id 即就诊人；亲属报告 client_id 是建档客户，relative_id 是就诊人。
    AI 边界：summary/conclusions 只是报告原文整理；ai_comment 为参考建议，
    ai_comment_status pending→confirmed/rejected 由顾问复核；advisor_status 标记
    顾问是否已浏览确认本份报告入档。系统不写任何诊断结论。
    """

    __tablename__ = "health_report"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    client_id: Mapped[int] = mapped_column(ForeignKey("client_profile.id"), index=True)
    subject_type: Mapped[str] = mapped_column(String(16), default="self", index=True)
    relative_id: Mapped[int | None] = mapped_column(
        ForeignKey("relative_profile.id"), nullable=True, index=True)
    doc_kind: Mapped[str] = mapped_column(String(32), default="lab_report")
    template_version: Mapped[str] = mapped_column(String(16), default="lab_v1")
    exam_date: Mapped[str | None] = mapped_column(String(32), nullable=True, index=True)  # 报告原文日期
    uploaded_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow, index=True)
    summary: Mapped[str] = mapped_column(Text, default="")
    conclusions: Mapped[list] = mapped_column(JSON, default=list)  # 影像所见/报告结论原文
    source_record_id: Mapped[int | None] = mapped_column(
        ForeignKey("health_record.id"), nullable=True)  # 兼容：本人报告对应的打卡记录
    source_draft_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    ai_comment: Mapped[str | None] = mapped_column(Text, nullable=True)
    ai_comment_status: Mapped[str | None] = mapped_column(String(16), nullable=True)
    advisor_status: Mapped[str] = mapped_column(String(16), default="pending")  # pending|confirmed
    advisor_confirmed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)

    indicators: Mapped[list["ReportIndicator"]] = relationship(
        back_populates="report", cascade="all, delete-orphan",
        order_by="ReportIndicator.seq")


class ReportIndicator(Base):
    """报告内一项指标。code 对齐 shared/constants/lab_report_template_v1；未知为 other（name 保留原名）。"""

    __tablename__ = "report_indicator"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    report_id: Mapped[int] = mapped_column(ForeignKey("health_report.id"), index=True)
    seq: Mapped[int] = mapped_column(Integer, default=0)
    code: Mapped[str] = mapped_column(String(32), default="other", index=True)
    name: Mapped[str] = mapped_column(String(64), default="")      # 模板标准名（other 时为原名）
    raw_name: Mapped[str] = mapped_column(String(64), default="")  # 报告印出的原名
    section: Mapped[str] = mapped_column(String(32), default="other")
    value: Mapped[float | None] = mapped_column(Float, nullable=True)
    unit: Mapped[str] = mapped_column(String(24), default="")
    ref_range: Mapped[str] = mapped_column(String(48), default="")  # 报告印出的原文
    abnormal_flag: Mapped[str] = mapped_column(String(4), default="")  # H/L/N/""（照抄报告）

    report: Mapped[HealthReport] = relationship(back_populates="indicators")


class SolarTipState(Base):
    """每个客户一条：冷却天数、移除次数、是否已关闭节气贴士。"""

    __tablename__ = "solar_tip_state"

    external_userid: Mapped[str] = mapped_column(String(64), primary_key=True)
    client_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    cooldown_days: Mapped[int] = mapped_column(Integer, default=3)
    removal_count: Mapped[int] = mapped_column(Integer, default=0)
    last_appended_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    last_template_id: Mapped[str] = mapped_column(String(64), default="")
    closed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    close_note: Mapped[str] = mapped_column(Text, default="")


class SolarTipEvent(Base):
    """节气贴士与告警分级的全量留痕。拼过、没拼、副驾驶带上或不用都在这里。"""

    __tablename__ = "solar_tip_event"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    external_userid: Mapped[str] = mapped_column(String(64), index=True)
    client_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    open_kfid: Mapped[str] = mapped_column(String(64), default="")
    channel: Mapped[str] = mapped_column(String(16), default="kf", index=True)
    action: Mapped[str] = mapped_column(String(32), default="", index=True)
    solar_term: Mapped[str] = mapped_column(String(8), default="")
    theme: Mapped[str] = mapped_column(String(16), default="")
    template_id: Mapped[str] = mapped_column(String(64), default="")
    appended: Mapped[bool] = mapped_column(Boolean, default=False)
    suppress_reason: Mapped[str] = mapped_column(String(32), default="")
    alert_level: Mapped[str] = mapped_column(String(8), default="green", index=True)
    trigger_reason: Mapped[str] = mapped_column(String(40), default="")
    customer_text: Mapped[str] = mapped_column(Text, default="")
    reply_text: Mapped[str] = mapped_column(Text, default="")
    cited_fact: Mapped[str] = mapped_column(String(32), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow, index=True)


class OfftopicTurn(Base):
    """与健康无关的客服提问留痕。按客户和北京自然日计数，跨日另起。"""

    __tablename__ = "offtopic_turn"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    client_id: Mapped[int] = mapped_column(Integer, index=True)
    external_userid: Mapped[str] = mapped_column(String(64), index=True)
    open_kfid: Mapped[str] = mapped_column(String(64), default="")
    calendar_date: Mapped[str] = mapped_column(String(10), index=True)
    user_text: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow)


class ConsentRecord(Base):
    """授权留痕：每次同意或撤回各记一行。时间、文本版本、渠道。"""

    __tablename__ = "consent_record"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    external_userid: Mapped[str] = mapped_column(String(64), index=True)
    open_kfid: Mapped[str] = mapped_column(String(64), default="")
    action: Mapped[str] = mapped_column(String(16), default="grant", index=True)  # grant / withdraw
    version: Mapped[str] = mapped_column(String(20), default="")
    channel: Mapped[str] = mapped_column(String(32), default="kf")
    reason: Mapped[str] = mapped_column(String(40), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow, index=True)


class DataSubjectRequest(Base):
    """客户删除 / 导出请求。删除须在 due_at 前完成并回执。"""

    __tablename__ = "data_subject_request"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    external_userid: Mapped[str] = mapped_column(String(64), index=True)
    open_kfid: Mapped[str] = mapped_column(String(64), default="")
    kind: Mapped[str] = mapped_column(String(16), index=True)  # delete / export
    status: Mapped[str] = mapped_column(String(16), default="pending", index=True)
    identity_method: Mapped[str] = mapped_column(String(32), default="")
    requested_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow, index=True)
    due_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, index=True)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    receipt: Mapped[str] = mapped_column(Text, default="")
    subject_key: Mapped[str] = mapped_column(String(64), default="")  # 完成后改存匿名键


class AuditLog(Base):
    """操作审计：授权、撤回、导出、删除、停用、保留期任务、顾问移交。"""

    __tablename__ = "audit_log"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    actor: Mapped[str] = mapped_column(String(64), default="", index=True)
    action: Mapped[str] = mapped_column(String(40), index=True)
    target: Mapped[str] = mapped_column(String(64), default="", index=True)
    detail: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow, index=True)


class RetentionJobLog(Base):
    """保留期清理任务执行记录。"""

    __tablename__ = "retention_job_log"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    ran_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow, index=True)
    cutoff_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    anonymized_rows: Mapped[int] = mapped_column(Integer, default=0)
    anonymized_clients: Mapped[int] = mapped_column(Integer, default=0)
    detail: Mapped[str] = mapped_column(Text, default="")


class BackupDrillLog(Base):
    """加密备份与恢复演练记录。生产演练由部署环境执行后写入。"""

    __tablename__ = "backup_drill_log"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    ran_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow, index=True)
    kind: Mapped[str] = mapped_column(String(16), default="drill")  # backup / restore / drill
    ok: Mapped[bool] = mapped_column(Boolean, default=False)
    detail: Mapped[str] = mapped_column(Text, default="")
