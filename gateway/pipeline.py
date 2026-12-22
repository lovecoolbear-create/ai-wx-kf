"""消息处理管道：回调事件 → sync_msg 拉取 → 5s 防抖合批 → 理解层 → 安全闸门 → 回复发送

正式链路：Debouncer（同客户 5s 窗口合批）→ Understander（单次 LLM）
→ SafetyGate.run()（纯代码 8 步闸）→ send_msg。
LLM 不可用 / Schema 损坏 → 闸门兜底强制澄清，严禁默认放行。
图片消息：get_media 下载 → 视觉模型描述（饭菜走餐食细描述）→ 以「[图片] 描述」进批次；
语音：get_media → qwen3-asr-flash 转写 → 以 type=voice_asr 进批次（同文字管道）。
游标按 open_kfid 持久化到项目根 .kf_cursor.json，防重启重复消费。
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import time
import xml.etree.ElementTree as ET
from collections import OrderedDict
from pathlib import Path
from typing import Optional

from ai_platform.generate.generator import ReplyGenerator
from ai_platform.safety_gate.gate import ClientContext, SafetyGate
from ai_platform.safety_gate import templates as gate_templates
from ai_platform.understand.understander import Understander
from h5.sign import growth_url, lab_compare_url, me_url, profile_url, trend_url
from persistence.db import get_session, init_db
from persistence.repositories import (
    AlertRepository, ClientRepository, DraftRepository,
    KnowledgeRepository, MessageLogRepository, RecordRepository,
)
from shared.config.settings import InMemoryConfigStore
from shared.constants import service_messages as sm
from shared.schemas.understanding import AdherenceStatus, Intent, QaSubtype
from shared.utils.adherence import (
    ADH_MENU_NO, ADH_MENU_YES, ADH_RECEIPT_ALREADY,
    PENDING_NAMESPACE, PENDING_TTL_SECONDS,
    adherence_for_plan_context, adherence_receipt, adherence_record_at,
    adherence_span_receipt, adherence_subject_name,
    dated_checkin_plan, food_diet_item, plan_checkin_reply_only,
    infer_skipped_meal, is_adherence_topic_change, is_meal_history,
    is_meal_skip_report, pending_checkin, reply_covers_day_facts,
    statement_checkin, window_day_checkins,
)
from shared.utils.clarify_followup import (
    customer_sees_meal_critique, dialog_excerpt,
    extracted_symptom_or_critical, followup_kind,
    followup_fallback_text, followup_meal_hint, is_clarify_prompt,
    NO_MEAL_CRITIQUE_REPLY,
    is_fact_correction,
    is_meal_annotation, is_meal_portion_note,
    last_assistant_text, last_logged_kind, latest_meal_desc,
    meal_already_acked, meal_slot_correction, recent_portion_note,
    single_meal_eval_for_customer,
)
from shared.utils.confirm_intent import (
    confirm_decision, explicit_confirm_combo, looks_like_question,
)
from shared.utils.exercise import infer_exercise, is_exercise_history_question
from shared.utils.meal_critique import (
    photo_auto_enabled, profile_focus_lines, rule_fallback_critique,
    wants_photo_analysis, wants_photo_auto,
)
from shared.utils.claims import (
    handoff_backed, handoff_claimed, resolve_false_claims,
)
from persistence.pending_store import PendingStore
from shared.utils.report_text import (
    body_comp_report_line, collapse_lab_periods, compare_report_numbers,
    format_lab_period_compare, format_lab_period_compare_chat,
    format_lab_report_brief, has_body_comp_reading,
    is_bare_lab_overall_ask, is_lab_compare_cancel, is_lab_report_compare_ask,
    is_lab_report_overall_ask, is_sticky_lab_compare_ask,
    lab_compare_intent_in_lines, lab_compare_link_periods, mentions_two_lab_dates,
    lab_compare_subject_token, lab_compare_who_label,
    lab_extraction_caption, lab_report_overall_subject,
    looks_like_body_comp_compare,
    looks_like_body_comp_organize, looks_like_health_report,
    looks_like_lab_report_caption, looks_like_lab_sheet,
    summarize_lab_reports_for_card,
    text_has_lab_report_context,
)
from shared.utils.utterance_safety import (
    assess_critical, family_reading_ack, subject_is_self,
    vague_exact_ask,
)
from shared.utils.photo_intent import (
    critique_image_text, desc_suggests_diet, desc_suggests_exercise,
    description_looks_like_meal, diet_hint_from_texts,
    guess_activity_from_texts, image_lines, is_image_only_batch,
    is_meal_log_caption, is_meal_question, is_photo_opinion_ask,
    is_third_party_meal, mark_meal_vl, meal_label_cn,
    meal_slot_from_texts, meal_vl_preferred, user_text_only, wants_explicit_log,
)

from .debounce.debouncer import (
    BufferedMessage, Debouncer, InMemoryBackend, MessageBatch,
)
from .media.asr import VoiceAsr
from .webhook.kf_client import KfClient, WeComKfApiError

logger = logging.getLogger("pipeline")

# 连发体检图合并窗口：窗口内后续 lab_report 并入同一挂起包/草稿；
# 只发一次「稍等」，窗口安静且评估落定后再发一次档案链接。
# 同一报告身份（metrics_fp + exam_date + history_report_id）已发过链接后，
# 即使再开一个合并窗口，也不清已发标记、不重复稍等、不重发链接。
LAB_REPORT_COALESCE_SEC = 120
# 同一客户短时重复上传同一张图（media_id / 内容 sha1）跳过 OCR
LAB_REPORT_IMAGE_DEDUP_SEC = 20 * 60
# 同一次体检上传（身份已经预填过）里，后续页不再每页重发「已按亲属档预填」。
# 比 120s 合并窗口长，盖住十几分钟的连发；间隔超过这个才当成另一份检查。
LAB_REPORT_UPLOAD_SESSION_SEC = 20 * 60
# 同一 metrics_fp 评估失败后的短冷却，避免连发打爆单进程
LAB_REPORT_ASSESS_FAIL_COOLDOWN_SEC = 90
# sync_msg 45009 后本进程停手，避免回调重试把频率限制打得更死。
SYNC_MSG_BACKOFF_SEC = 60
# 对照句碰上还在识的体检图，或文字刚到、图可能随后到：短等。不改识图超时本身。
LAB_IDENTITY_OCR_WAIT_S = 8.0
LAB_COMPARE_MEDIA_GRACE_S = 8.0
_SEEN_MSGID_CAP = 4096
# systemd 默认 TimeoutStopSec / TimeoutStartSec。启动补拉和关停冲刷
# 必须在这之前结束，否则 SIGKILL 会砍掉还在飞的模型调用。
# 探活宽限与之相同：补拉期间 /health 返回 503，满这一窗才算没起来。
SYSTEMD_STOP_TIMEOUT_SEC = 90
STARTUP_GRACE_SEC = SYSTEMD_STOP_TIMEOUT_SEC

_PROJECT_ROOT = Path(__file__).resolve().parents[1]
CURSOR_FILE = _PROJECT_ROOT / ".kf_cursor.json"

ORIGIN_EXTERNAL = 3  # 微信客户发的消息

# 未确认归属的化验描述里，不把指标说成客户自己的。
_SELF_LAB_ATTR = re.compile(
    r"(你的|您的)[^\n。]{0,12}(血糖|血压|血脂|胆固醇|尿酸|糖化|空腹|餐后)"
)


def _unconfirmed_lab_describe(texts) -> bool:
    """整批只有图片/报告描述，且现有启发式认作化验或体检。

    客户另打的字（例如自己的血糖）不在这里拦。不新造视觉规则。
    """
    image_lines: list[str] = []
    other: list[str] = []
    for raw in texts or []:
        for line in (raw or "").splitlines():
            stripped = line.strip()
            if not stripped:
                continue
            if stripped.startswith(("[报告]", "[图片]", "[体检")):
                image_lines.append(stripped)
            else:
                other.append(stripped)
    if other or not image_lines:
        return False
    blob = "\n".join(image_lines)
    return looks_like_health_report(blob) or looks_like_lab_report_caption(blob)


def _customer_utterance(texts) -> str:
    """去掉图片/报告描述，只留客户自己打的字。"""
    lines: list[str] = []
    for raw in texts or []:
        for line in (raw or "").splitlines():
            stripped = line.strip()
            if not stripped or stripped.startswith(
                    ("[图片]", "[报告]", "[体检", "[餐食图]")):
                continue
            lines.append(stripped)
    return "\n".join(lines)


def _batch_has_lab_report_caption(texts) -> bool:
    """这批里有未结构化的化验/体检描述。成功入库的 [体检报告] 行不算。"""
    for raw in texts or []:
        for line in (raw or "").splitlines():
            stripped = line.strip()
            if not stripped or stripped.startswith("[体检报告"):
                continue
            if not stripped.startswith(("[图片]", "[报告]")):
                continue
            if looks_like_lab_report_caption(stripped):
                return True
    return False


def _metrics_stated_by_customer(text: str):
    """客户原文里的读数。图上的数字不从这里进来。"""
    from shared.schemas.understanding import Metric, MetricContext
    from shared.utils.utterance_metrics import extract_explicit_metrics

    stated = []
    for item in extract_explicit_metrics(text or ""):
        ctx = None
        if item.context in ("fasting", "postprandial", "random"):
            ctx = MetricContext(item.context)
        stated.append(Metric(
            type=item.type, value=item.value, unit=item.unit or "", context=ctx,
        ))
    return stated

# 指标中文名（与 selfquery 对齐）
_METRIC_LABEL_CN = {
    "blood_glucose": "血糖", "blood_pressure": "血压",
    "blood_pressure_sys": "收缩压", "blood_pressure_dia": "舒张压",
    "weight": "体重",
    "heart_rate": "心率", "sleep_duration": "睡眠时长", "body_temperature": "体温",
}

# 一天多次测量正常的指标：仅同测量语境（空腹/餐后/随机）才算重复打卡
_CONTEXT_SENSITIVE = {"blood_glucose", "blood_pressure", "heart_rate"}


def _fmt_num(v) -> str:
    f = float(v)
    return str(int(f)) if f == int(f) else str(f)


def _diet_from_texts(texts, hint, meal=None):
    """有餐食细描述时，健康本菜名用 VL 原文（含「像」），否则用短标签。"""
    from shared.schemas.understanding import DietItem
    from shared.utils.meal_critique import diet_item_for_record
    label, foods = diet_item_for_record(texts, hint)
    return DietItem(item=label, meal=meal, foods=foods)


def _profile_summary(p) -> str:
    parts = []
    if p.age:
        parts.append(f"{p.age} 岁")
    if p.gender:
        parts.append(str(p.gender))
    tags = "、".join(p.tags) if p.tags else "无"
    meds = "、".join(p.meds) if p.meds else "无"
    base = "，".join(parts) if parts else "基本信息"
    return f"{base}，慢病：{tags}，用药：{meds}"


def _find_today_duplicate(records, client_id: int, new_metrics):
    """当日同指标已存在 → (旧记录, 旧指标 dict, 新指标) 或 None。

    list_since 是从旧到新；要从最新一条往回对，撤销过的记录不算。
    """
    from datetime import datetime, timedelta, timezone
    from shared.utils.health_context import is_revoked_record
    if not new_metrics:
        return None
    cn = timezone(timedelta(hours=8))
    day_start = datetime.now(cn).replace(hour=0, minute=0, second=0, microsecond=0)
    todays = records.list_since(client_id, day_start.astimezone(timezone.utc))
    for nm in new_metrics:
        ntype = getattr(nm, "type", None) or nm.get("type")
        nctx = getattr(nm, "context", None)
        nctx = getattr(nctx, "value", nctx)  # Enum → str
        for rec in reversed(list(todays)):
            if is_revoked_record(rec):
                continue
            for m in (rec.metrics or []):
                if m.get("type") != ntype:
                    continue
                if ntype in _CONTEXT_SENSITIVE and (m.get("context") or None) != (nctx or None):
                    continue
                return rec, m, nm
    return None


def _pick_metric_targets(metrics, hint: str | None):
    """纠错要对上的指标。血压必须落到 sys/dia，不能去找不存在的 blood_pressure 类型。"""
    metrics = list(metrics or [])
    if hint == "blood_pressure":
        sys_m = dia_m = legacy = None
        for m in metrics:
            t = m.get("type")
            if t in ("blood_pressure_sys", "systolic"):
                sys_m = m
            elif t in ("blood_pressure_dia", "diastolic"):
                dia_m = m
            elif t == "blood_pressure" and legacy is None:
                legacy = m
        return (sys_m or legacy), dia_m
    if hint:
        for m in metrics:
            if m.get("type") == hint:
                return m, None
        return None, None
    return None, None


class CursorStore:
    """sync_msg 游标文件持久化（生产应换 Redis/PG）"""

    def __init__(self, path: Path = CURSOR_FILE):
        self.path = path

    def get(self, open_kfid: str) -> str:
        try:
            return json.loads(self.path.read_text(encoding="utf-8")).get(open_kfid, "")
        except (FileNotFoundError, json.JSONDecodeError):
            return ""

    def set(self, open_kfid: str, cursor: str) -> None:
        data = {}
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (FileNotFoundError, json.JSONDecodeError):
            pass
        data[open_kfid] = cursor
        self.path.write_text(json.dumps(data), encoding="utf-8")

    def open_kfids(self) -> list[str]:
        """已有游标的客服号。启动补拉只用这些，不扫全量会话。"""
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (FileNotFoundError, json.JSONDecodeError):
            return []
        if not isinstance(data, dict):
            return []
        return [k for k in data if isinstance(k, str) and k]


def install_unflushed_lifecycle(app, pipeline) -> None:
    """启动时按已落盘游标补拉并立刻冲刷；关停时冲刷未完成批次。

    包在每日清理 lifespan 外面：补拉发生在内层启动之后，冲刷发生在内层关闭之前。
    失败只记日志，不让启动或测试因为补拉打到企微而退出。
    """
    import contextlib

    inner = app.router.lifespan_context

    @contextlib.asynccontextmanager
    async def lifespan(a):
        async with inner(a) as state:
            # 先对外探活。补拉期间 /health 是 503，宽限与 systemd 停机超时相同。
            pipeline.startup_complete = False

            async def _replay():
                try:
                    await pipeline.replay_unflushed()
                except Exception:
                    logger.exception("启动补拉未冲刷消息失败")
                finally:
                    pipeline.startup_complete = True

            pipeline._startup_task = asyncio.create_task(_replay())
            try:
                yield state
            finally:
                try:
                    await pipeline.flush_pending()
                except Exception:
                    logger.exception("关停冲刷未完成批次失败")

    app.router.lifespan_context = lifespan


class KfPipeline:
    def __init__(self, kf: KfClient, cursor_store: Optional[CursorStore] = None,
                 understander: Optional[Understander] = None,
                 gate: Optional[SafetyGate] = None,
                 report_extractor=None,
                 voice_asr: Optional[VoiceAsr] = None):
        self.kf = kf
        self.cursors = cursor_store or CursorStore()
        self.understander = understander or Understander()
        self.gate = gate or SafetyGate(InMemoryConfigStore().get_config())
        self.generator = ReplyGenerator()
        self.voice_asr = voice_asr or VoiceAsr(
            api_key=getattr(self.understander, "api_key", None) or None)
        if report_extractor is None:
            from ai_platform.understand.report_ocr import ReportExtractor
            report_extractor = ReportExtractor()
        self.report_extractor = report_extractor
        from ai_platform.understand.product_ocr import ProductExtractor
        self.product_extractor = ProductExtractor()
        self.debouncer = Debouncer(InMemoryBackend(), on_flush=self._on_flush)
        # P0-4（2026-10-11）：游标只在防抖冲刷完成后才写盘。
        # _unflushed[open_kfid] = 已进防抖缓冲、尚未冲刷的消息数；
        # _pending_cursor[open_kfid] = 等待"无未冲刷消息"时再写盘的游标。
        # 重启会重放未冲刷消息（打卡落库有 msgid 去重），好过静默丢消息。
        self._unflushed: dict[str, int] = {}
        self._pending_cursor: dict[str, str] = {}
        # 本进程已处理过的 msgid。防抖窗口里回调会再打 sync_msg；
        # 内存游标负责不回读旧页，这里兜住重叠页。重启清空，未落盘的消息仍会重放。
        self._seen_msgids: OrderedDict[str, None] = OrderedDict()
        # 本条处理对应的 msgid。回复和告警按它落库，重启补拉不再重发。
        self._effect_msgids: list[str] = []
        self._reply_owned: set[str] = set()
        self._alert_owned: set[str] = set()
        # 最近一条已经定稿的客户回复落点。测试和本进程复盘用，不进工作台。
        self.last_landing: dict | None = None
        # 启动补拉 / 关停冲刷的截止时刻（monotonic）。None 表示不限。
        self._deadline_mono: float | None = None
        self._deadline_owner: str | None = None
        self._cursor_hold: set[str] = set()
        self.startup_complete = True
        self._startup_task: asyncio.Task | None = None
        self._background_tasks: set[asyncio.Task] = set()
        self._pull_locks: dict[str, asyncio.Lock] = {}
        self._sync_blocked_until: float = 0.0
        self._sync_retry: asyncio.Task | None = None
        self._sync_retry_kfids: set[str] = set()
        # 挂起态落库（pending_state 表，带 TTL）：重启 / 多 worker 不丢。
        # 接口仍是 dict 风格：{(open_kfid, external_userid): pending dict}
        # 重复打卡待确认（覆盖/新增）
        self._pending_overwrite = PendingStore("overwrite", ttl_seconds=24 * 3600)
        # 模糊意图待确认（纯图疑似运动/饮食）
        self._pending_confirm = PendingStore("confirm", ttl_seconds=24 * 3600)
        # 体检报告身份不符待选择：{payload, mismatch, ...}
        # TTL 7 天（比打卡确认长）：客户可能隔几天才回「亲属档/只解读」。
        # 短句（≤20 字）未选时会回写挂起并续期（见下方 report_identity 处理）。
        self._pending_report_identity = PendingStore(
            "report_identity", ttl_seconds=7 * 24 * 3600)
        # 无姓名体成分/体检：先问或先确认，客户点头或说是谁之后才写档案。
        self._pending_body_comp = PendingStore(
            "body_comp", ttl_seconds=24 * 3600)
        # 方案打卡窗：顾问确认催办成功后 24h。菜单点选或短确认才写依从。
        self._pending_plan_adherence = PendingStore(
            PENDING_NAMESPACE, ttl_seconds=PENDING_TTL_SECONDS)
        # 裸「对比」先挂起等体检图。10 分钟；过期要发一句，不能静默丢掉。
        self._pending_lab_compare = PendingStore("lab_compare", ttl_seconds=600)
        self._lab_compare_timers: dict[tuple[str, str], asyncio.Task] = {}
        # 刚发出的体征曲线窗口。短句「熊文的 / 我的」接着画同一条，不改去问化验身份。
        self._recent_metric_curve: dict[tuple[str, str], dict] = {}
        # 连发窗口内「稍等」去重：{(open_kfid, uid): last_wait_ts}
        self._recent_lab_report_wait: dict[tuple[str, str], float] = {}
        # 连发窗口内最近一页到达时间（用于安静后再发链接）
        self._lab_report_last_page: dict[tuple[str, str], float] = {}
        # 已发过档案链接的报告身份：
        # {(open_kfid, uid): (metrics_fp, exam_date, history_report_id)}
        # 身份未变不因新窗口重发；变了才允许再发一次。
        # 同一次上传会话（见 LAB_REPORT_UPLOAD_SESSION_SEC）里，指纹变了也不再重发预填。
        self._lab_report_link_sent: dict[tuple[str, str], tuple[str, str, str]] = {}
        # 最近一次体检整体分析发出时间，避免连发 OCR 与「分析下」各回一次
        self._lab_overall_sent_at: dict[tuple[str, str], float] = {}
        # 链接发送 settle 代数，后到页会作废前一次 settle
        self._lab_report_settle_gen: dict[tuple[str, str], int] = {}
        # 图片去重缓存：key -> (expire_ts, extraction.model_dump())
        self._lab_image_cache: dict[str, tuple[float, dict]] = {}
        # 本轮体检图 OCR 还在飞。身份对照短等它，避免先用陈旧挂起包开口。
        self._lab_ocr_inflight: dict[tuple[str, str], asyncio.Event] = {}
        self._lab_ocr_gen: dict[tuple[str, str], int] = {}
        # 这一轮图已经按化验单处理过。文字「对比」不要再拿库里的旧单充数。
        self._lab_image_resolved_at: dict[tuple[str, str], float] = {}
        # 防抖冲刷正在组织身份回复。并入挂起时只改包，不另发一句。
        self._hold_reply_inflight: set[tuple[str, str]] = set()
        # 评估单飞 / 失败冷却 / 已尝试空结果：key=(external_userid, metrics_fp)
        self._assess_inflight: dict[tuple[str, str], asyncio.Task] = {}
        self._assess_failed_at: dict[tuple[str, str], float] = {}
        self._assess_done_empty: set[tuple[str, str]] = set()
        # 兼容旧测试名（若仍有引用）：等同 wait 时间戳
        self._recent_lab_report_ack: dict[tuple[str, str], float] = {}
        # 产品入库口令后等待照片：{(open_kfid, uid): expire_ts}
        self._product_ingest_wait: dict[tuple[str, str], float] = {}
        init_db()  # 开发期自动建表

    # ---------- 事件入口 ----------

    async def handle_event(self, plain: str) -> None:
        """处理解密后的回调明文（XML）"""
        try:
            root = ET.fromstring(plain)
        except ET.ParseError:
            logger.warning("事件 XML 解析失败: %s", plain[:200])
            return
        event = (root.findtext("Event") or "").strip()
        open_kfid = (root.findtext("OpenKfId") or "").strip()
        logger.info("事件: %s open_kfid=%s", event, open_kfid)
        if event == "kf_msg_or_event" and open_kfid:
            await self._pull_and_process(open_kfid)

    # ---------- 拉取与分发 ----------

    async def _pull_and_process(self, open_kfid: str) -> None:
        lock = self._pull_locks.setdefault(open_kfid, asyncio.Lock())
        async with lock:
            await self._pull_and_process_locked(open_kfid)

    async def _pull_and_process_locked(self, open_kfid: str) -> None:
        # 频率限制未过就不要再打 sync_msg。回调仍应 200，由本进程稍后补拉。
        if time.time() < self._sync_blocked_until:
            logger.info("sync_msg 冷却中，跳过本轮拉取 open_kfid=%s", open_kfid)
            self._schedule_sync_retry(open_kfid)
            return
        # 防抖未冲刷时游标还在内存。读盘会把同一页再拉一遍。
        if open_kfid in self._pending_cursor:
            cursor = self._pending_cursor[open_kfid]
        else:
            cursor = self.cursors.get(open_kfid)
            # 先把客服号记在本轮开始的游标上，不推进。进程在防抖里重启时
            # 才知道要补拉；真正的下一页游标仍等冲刷完成再写盘。
            if open_kfid not in self.cursors.open_kfids():
                self.cursors.set(open_kfid, cursor)
        while True:
            try:
                resp = self.kf.sync_msg(cursor=cursor, open_kfid=open_kfid)
            except WeComKfApiError as e:
                if e.errcode == 45009:
                    logger.warning(
                        "sync_msg 频率限制 45009，停止本轮拉取 open_kfid=%s",
                        open_kfid)
                    self._sync_blocked_until = time.time() + SYNC_MSG_BACKOFF_SEC
                    self._schedule_sync_retry(open_kfid)
                    return
                raise
            cursor = resp.get("next_cursor", cursor)
            aborted = False
            for msg in resp.get("msg_list", []):
                if self._past_deadline():
                    # 这一页没处理完就不能推进游标，否则剩下的消息被跳过。
                    # 已处理的靠 msgid 去重，下次启动再拉同一页。
                    aborted = True
                    logger.warning(
                        "补拉/关停已到 %ss 预算，停下 open_kfid=%s",
                        SYSTEMD_STOP_TIMEOUT_SEC, open_kfid)
                    break
                await self._process_msg(open_kfid, msg)
            if aborted:
                self._cursor_hold.add(open_kfid)
                break
            self._cursor_hold.discard(open_kfid)
            # P0-4：先暂存游标；真正写盘推迟到该客服号无未冲刷消息时
            # （_on_flush 完成后经 _maybe_persist_cursor 写盘）
            self._pending_cursor[open_kfid] = cursor
            self._maybe_persist_cursor(open_kfid)
            if not resp.get("has_more"):
                break

    def _schedule_sync_retry(self, open_kfid: str) -> None:
        """45009 后只排一次补拉。冷却期内的回调不再打接口。"""
        self._sync_retry_kfids.add(open_kfid)
        task = self._sync_retry
        current = asyncio.current_task()
        if task is not None and not task.done() and task is not current:
            return
        self._sync_retry = asyncio.create_task(self._retry_sync_later())

    async def _retry_sync_later(self) -> None:
        delay = max(0.0, self._sync_blocked_until - time.time())
        try:
            await asyncio.sleep(delay)
        except asyncio.CancelledError:
            return
        self._sync_blocked_until = 0.0
        kfids = list(self._sync_retry_kfids)
        self._sync_retry_kfids.clear()
        for open_kfid in kfids:
            try:
                await self._pull_and_process(open_kfid)
            except Exception:
                logger.exception("sync_msg 退避后补拉失败 open_kfid=%s", open_kfid)

    def _claim_msgid(self, msgid: str) -> bool:
        """本进程第一次见到返回 True。空 msgid 无法去重，照常处理。"""
        if not msgid:
            return True
        seen = getattr(self, "_seen_msgids", None)
        if seen is None:
            seen = OrderedDict()
            self._seen_msgids = seen
        if msgid in seen:
            return False
        seen[msgid] = None
        while len(seen) > _SEEN_MSGID_CAP:
            seen.popitem(last=False)
        return True

    def _release_msgid(self, msgid: str) -> None:
        seen = getattr(self, "_seen_msgids", None)
        if msgid and seen is not None:
            seen.pop(msgid, None)

    def _past_deadline(self) -> bool:
        deadline = self._deadline_mono
        return deadline is not None and time.monotonic() >= deadline

    def _arm_deadline(self) -> None:
        """从现在起给启动补拉或关停冲刷一整段 systemd 停机预算。"""
        self._deadline_mono = time.monotonic() + SYSTEMD_STOP_TIMEOUT_SEC

    async def _wait_tasks(self, tasks: list[asyncio.Task]) -> None:
        pending = [t for t in tasks if t is not None and not t.done()]
        if not pending:
            return
        timeout = None
        if self._deadline_mono is not None:
            timeout = max(0.0, self._deadline_mono - time.monotonic())
        if timeout == 0:
            return
        await asyncio.wait(pending, timeout=timeout)

    async def replay_unflushed(self) -> None:
        """启动时按已落盘游标补拉，并立刻冲刷。不等下一次客户回调。

        已经在飞的模型调用会等完。整段工作停在 systemd 停机超时之内。
        """
        own_deadline = self._deadline_mono is None
        if own_deadline:
            self._deadline_owner = "startup"
            self._arm_deadline()
        try:
            for open_kfid in self.cursors.open_kfids():
                if self._past_deadline():
                    logger.warning("启动补拉预算用尽，余下客服号下次再拉")
                    break
                try:
                    await self._pull_and_process(open_kfid)
                except Exception:
                    logger.exception("启动补拉失败 open_kfid=%s", open_kfid)
            await self.debouncer.flush_all(deadline=self._deadline_mono)
            await self._wait_tasks(list(self._background_tasks) + list(
                self._assess_inflight.values()))
        finally:
            if own_deadline and self._deadline_owner == "startup":
                self._deadline_mono = None
                self._deadline_owner = None

    async def flush_pending(self) -> None:
        """关停时立刻冲刷防抖缓冲。不等 5 秒，也不等下一次回调。

        先等已经在飞的补拉和模型调用，再冲刷还没开始的窗口。
        全部限制在 systemd 的停机超时里。
        """
        self._deadline_owner = "shutdown"
        self._arm_deadline()
        try:
            startup = self._startup_task
            if startup is not None and not startup.done():
                await self._wait_tasks([startup])
            task = self._sync_retry
            self._sync_retry = None
            if task is not None and not task.done():
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
            await self._wait_tasks(list(self._background_tasks) + list(
                self._assess_inflight.values()))
            await self.debouncer.flush_all(deadline=self._deadline_mono)
        finally:
            self._deadline_mono = None
            self._deadline_owner = None

    def _track_background(self, task):
        """记下后台任务，关停时等到预算用尽。测试里 create_task 可能被换成协程。"""
        if isinstance(task, asyncio.Task):
            tasks = getattr(self, "_background_tasks", None)
            if tasks is None:
                tasks = set()
                self._background_tasks = tasks
            tasks.add(task)
            task.add_done_callback(tasks.discard)
        return task

    def _maybe_persist_cursor(self, open_kfid: str) -> None:
        """P0-4：无未冲刷消息时才把暂存游标写盘；否则等 _on_flush 完成后写盘。"""
        if open_kfid in getattr(self, "_cursor_hold", ()):
            return
        if self._unflushed.get(open_kfid, 0) > 0:
            return
        cursor = self._pending_cursor.pop(open_kfid, None)
        if cursor is not None:
            self.cursors.set(open_kfid, cursor)

    def _track_buffered(self, open_kfid: str) -> None:
        """P0-4：消息成功进入防抖缓冲后计数（冲刷完成时扣减）。"""
        self._unflushed[open_kfid] = self._unflushed.get(open_kfid, 0) + 1

    async def _process_msg(self, open_kfid: str, msg: dict) -> None:
        msgid = str(msg.get("msgid") or "")
        if not self._claim_msgid(msgid):
            logger.info("跳过已处理消息 msgid=%s", msgid[:16])
            return
        try:
            await self._process_claimed_msg(open_kfid, msg)
        except Exception:
            self._release_msgid(msgid)
            raise

    async def _process_claimed_msg(self, open_kfid: str, msg: dict) -> None:
        msgid = str(msg.get("msgid") or "")
        prev = getattr(self, "_effect_msgids", [])
        self._effect_msgids = [msgid] if msgid else []
        try:
            await self._dispatch_claimed(open_kfid, msg)
        finally:
            self._effect_msgids = prev

    async def _dispatch_claimed(self, open_kfid: str, msg: dict) -> None:
        msgtype = msg.get("msgtype")
        origin = msg.get("origin")
        external_userid = msg.get("external_userid", "")
        msgid = msg.get("msgid", "")
        # 进线事件 origin 是系统（4），不能等下面的「只收客户消息」再处理。
        # 专属码绑定要在过期跳过之前完成，否则迟到的进入事件会把扫码客户建成散户。
        if msgtype == "event":
            self._handle_kf_event(open_kfid, msg)
            return
        if origin != ORIGIN_EXTERNAL:
            logger.info("跳过非客户消息: msgtype=%s origin=%s", msgtype, origin)
            return
        # 游标被旧文件覆盖时会整批重放历史；超过 15 分钟的消息只推进游标、不回复
        send_time = msg.get("send_time") or 0
        try:
            send_time = int(send_time)
        except (TypeError, ValueError):
            send_time = 0
        if send_time and (time.time() - send_time) > 15 * 60:
            logger.info(
                "跳过过期消息: age=%ds msgid=%s",
                int(time.time() - send_time), (msgid or "")[:12])
            return
        # 同步微信昵称（工作台展示用；失败不影响收消息）
        if external_userid:
            _s = get_session()
            try:
                from shared.utils.wecom_nickname import ensure_nickname
                ensure_nickname(self.kf, _s, external_userid, open_kfid)
            finally:
                _s.close()
        if msgtype == "text":
            body = msg.get("text") or {}
            text = (body.get("content") or "").strip()
            menu_id = str(body.get("menu_id") or "").strip()
            logger.info("客户消息: %s", text[:100])
            if self._pre_dispatch(open_kfid, external_userid, text, msgid):
                return  # 身份披露 / 授权门已处理，不进正常链路
            self._log_incoming(open_kfid, external_userid, text)
            if menu_id in (ADH_MENU_YES, ADH_MENU_NO):
                self._handle_adherence_menu(
                    open_kfid, external_userid, menu_id, text, msgid)
                return
            await self.debouncer.push(open_kfid, external_userid, BufferedMessage(
                type="text", content=text, timestamp=time.time(), msg_id=msgid))
            self._track_buffered(open_kfid)  # P0-4：游标等冲刷完成再推进
            return
        if msgtype == "image":
            media_id = msg.get("image", {}).get("media_id", "")
            image_bytes = None
            if media_id:
                try:
                    image_bytes = await asyncio.to_thread(self.kf.get_media, media_id)
                except Exception as e:
                    logger.warning("图片下载失败: %s", e)
            if image_bytes is None:
                self._send(open_kfid, external_userid,
                           "这张图片我没能看清楚，可以换一张或直接用文字告诉我哦～")
                return
            # 授权门：未授权不识别、不存储（与文本同口径）
            session = get_session()
            try:
                consented = ClientRepository(session).get_or_create(
                    external_userid, open_kfid).consented_at is not None
            finally:
                session.close()
            if not consented:
                self._send(open_kfid, external_userid,
                           self._unconsented_prompt(open_kfid, external_userid))
                return
            # 产品入库：顾问账号 / 刚说了入库口令 → 识图进待确认（先于体检报告）
            if self._want_product_ingest(open_kfid, external_userid):
                handled = self._handle_product_image(
                    open_kfid, external_userid, image_bytes)
                if handled:
                    return
            # S17：先试体检报告结构化提取（线程池，避免阻塞事件循环导致 H5 超时）
            # 缓存键是客户原图（media_id / sha1）。缩边只在 ReportExtractor 里做，
            # 这里必须继续传入原始 image_bytes，不能改成送去 VL 的缩图。
            extraction = self._lab_image_cache_get(external_userid, media_id, image_bytes)
            if extraction is None:
                # 事件在提取返回时就置位。后面的归并是同步的，要等本函数
                # 回到事件循环，冲刷里的短等才会继续，所以能看见刚写好的挂起包。
                self._arm_lab_ocr(open_kfid, external_userid)
                try:
                    extraction = await asyncio.to_thread(
                        self.report_extractor.extract, image_bytes)
                except Exception as e:
                    logger.warning("体检报告提取异常: %s", e)
                    extraction = None
                finally:
                    self._release_lab_ocr(open_kfid, external_userid)
                if extraction is not None and getattr(
                        extraction, "doc_kind", "") == "lab_report":
                    self._lab_image_cache_put(
                        external_userid, media_id, image_bytes, extraction)
            if extraction is not None and extraction.doc_kind in (
                    "lab_report", "body_comp", "physical_exam"):
                if extraction.doc_kind != "lab_report":
                    content = body_comp_report_line(extraction)
                    # 无姓名的体成分/体检图不走化验归人，先问是谁。
                    # 化验单姓名、年龄、性别都空时由 resolve_report_subject
                    # 走 empty_identity，确认前不落本人档。
                    # 近文只有一个明确称呼时先确认，确认前不写档案，也不编姓名。
                    from shared.utils.report_identity import report_has_patient_name
                    if not report_has_patient_name(extraction):
                        reply = self._unnamed_body_comp_reply(
                            open_kfid, external_userid, content, extraction)
                        self._log_incoming(
                            open_kfid, external_userid, content, "image")
                        self._send(open_kfid, external_userid, reply)
                        return
                    self._pending_body_comp.pop((open_kfid, external_userid), None)
                    self._log_incoming(
                        open_kfid, external_userid, content, "image")
                    await self.debouncer.push(open_kfid, external_userid, BufferedMessage(
                        type="image", content=content,
                        timestamp=time.time(), msg_id=msgid))
                    self._track_buffered(open_kfid)
                    return
            if extraction is not None and extraction.doc_kind == "lab_report":
                self._lab_image_resolved_at[(open_kfid, external_userid)] = time.time()
                from ai_platform.understand.report_ocr import (
                    ReportExtraction, flatten_report_periods, is_normal_exam_date,
                    merge_period_payloads, merge_report_payload, metrics_fingerprint,
                )
                from persistence.report_repository import ReportRepository
                from shared.utils.report_identity import (
                    format_report_identity_prompt, format_soft_relative_label,
                    merge_relative_people, resolve_report_subject,
                )
                key = (open_kfid, external_userid)
                prefill_who = None
                compare_now = None
                session = get_session()
                try:
                    profile = ClientRepository(session).get_or_create(
                        external_userid, open_kfid)
                    repo = DraftRepository(session)
                    existing = repo.get_draft(external_userid)
                    # 同图多个体检日拆成多份；同日多单仍是一份。periods 不进草稿、不进库。
                    slice_payloads = [
                        self._lab_slice_payload(item)
                        for item in flatten_report_periods(extraction)
                    ]
                    if len(slice_payloads) >= 2:
                        logger.info(
                            "同图体检按日期拆成 %d 期 -> %s dates=%s",
                            len(slice_payloads), external_userid[:8],
                            [item.get("exam_date") for item in slice_payloads])

                    # 已有身份询问挂起：后续连发图按体检日并入挂起包，不落本人草稿、
                    # 不重复发询问（含无年龄性别的影像页）
                    pending = self._pending_report_identity.get(key)
                    if pending is not None:
                        prev_list = pending.get("period_payloads")
                        if not prev_list and isinstance(pending.get("payload"), dict):
                            prev_list = [pending.get("payload")]
                        prev_list = [
                            item for item in (prev_list or [])
                            if isinstance(item, dict)
                        ]
                        if prev_list and any(
                                item.get("metrics") or item.get("findings")
                                for item in prev_list):
                            merged_periods = merge_period_payloads(
                                prev_list, slice_payloads)
                        else:
                            merged_periods = self._unassessed_lab_slices(
                                slice_payloads)
                        payload = (
                            merged_periods[0] if len(merged_periods) == 1
                            else dict(merged_periods[-1])
                        )
                        pending["period_payloads"] = merged_periods
                        pending["payload"] = payload
                        refreshed = self._refresh_merged_identity_ask(
                            session, profile, open_kfid, external_userid,
                            pending, payload)
                        self._pending_report_identity[key] = pending
                        self._log_incoming(
                            open_kfid, external_userid,
                            f"[体检报告-身份不符合并] {extraction.summary}", "image")
                        metrics_n = sum(
                            len(item.get("metrics") or []) for item in merged_periods)
                        if refreshed:
                            self._send(open_kfid, external_userid, refreshed)
                            logger.info(
                                "身份挂起按新识别刷新询问 -> %s metrics=%d periods=%d",
                                external_userid[:8], metrics_n, len(merged_periods))
                        else:
                            logger.info(
                                "连发报告已并入身份挂起包（不重复询问） -> %s metrics=%d periods=%d",
                                external_userid[:8], metrics_n, len(merged_periods))
                        return

                    # 先归人：本人 / 已有亲属 / 新建亲属 / 问一句。不静默猜。
                    rrepo = ReportRepository(session)
                    rel_people = merge_relative_people(
                        rrepo.list_relatives(profile.id),
                        ClientRepository(session).list_relatives(external_userid),
                    )
                    decision = resolve_report_subject(profile, rel_people, extraction)
                    if decision.action == "ask" and decision.ask_kind == "empty_identity":
                        reply = self._ask_empty_lab_identity(
                            session, open_kfid, external_userid, slice_payloads)
                        self._log_incoming(
                            open_kfid, external_userid,
                            f"[体检报告-空身份] {extraction.summary}", "image")
                        self._send(open_kfid, external_userid, reply)
                        logger.info("化验空身份先问是谁 -> %s", external_userid[:8])
                        return
                    if decision.action == "ask":
                        mismatch = decision.mismatch
                        prepared = self._unassessed_lab_slices(slice_payloads)
                        payload = prepared[-1]
                        soft = None
                        if (decision.soft_relative_name or "").strip():
                            soft = {
                                "relative_id": decision.soft_relative_id,
                                "name": decision.soft_relative_name,
                                "relation": decision.soft_relative_relation or "",
                            }
                        held = {
                            "payload": payload,
                            "period_payloads": prepared,
                            "mismatch": {
                                "profile_age": mismatch.profile_age,
                                "profile_gender": mismatch.profile_gender,
                                "profile_name": mismatch.profile_name,
                                "report_age": mismatch.report_age,
                                "report_gender": mismatch.report_gender,
                                "report_name": mismatch.report_name,
                                "reasons": mismatch.reasons or [],
                            },
                            "ask_kind": decision.ask_kind,
                            "open_kfid": open_kfid,
                            "asked_at": time.time(),
                        }
                        if soft:
                            held["soft_relative"] = soft
                        self._note_identity_ask(
                            held,
                            two_dates=len(self._pending_normal_dates(held)) >= 2)
                        self._pending_report_identity[key] = held
                        self._recent_lab_report_ack.pop(key, None)
                        self._recent_lab_report_wait.pop(key, None)
                        self._lab_report_link_sent.pop(key, None)
                        label = ""
                        if soft:
                            label = format_soft_relative_label(
                                soft["name"], soft.get("relation"))
                        reply = format_report_identity_prompt(
                            mismatch, candidate=label,
                            two_dates=len(self._pending_normal_dates(held)) >= 2)
                        self._log_incoming(
                            open_kfid, external_userid,
                            f"[体检报告-身份不符] {extraction.summary}", "image")
                        self._send(open_kfid, external_userid, reply)
                        logger.info(
                            "报告身份无法唯一确认已挂起 -> %s kind=%s reasons=%s",
                            external_userid[:8], decision.ask_kind, mismatch.reasons)
                        return

                    client_id = profile.id
                    subject_type = "self"
                    relative_id = None
                    card = slice_payloads[-1]
                    if decision.action in ("relative", "new_relative"):
                        subject_type = "relative"
                        relative_id = decision.relative_id
                        if relative_id is None:
                            entry = ClientRepository(session).upsert_relative_archive(
                                external_userid,
                                age=card.get("age"),
                                gender=card.get("gender"),
                                name=card.get("patient_name"),
                                exam_date=card.get("exam_date"),
                                summary=card.get("summary") or "",
                                findings=card.get("findings") or [],
                                metrics=card.get("metrics") or [],
                            )
                            if entry is None:
                                # 名额在归人之后被占满：改走询问，不猜到本人
                                from shared.utils.report_identity import IdentityMismatch
                                prepared = self._unassessed_lab_slices(slice_payloads)
                                payload = prepared[-1]
                                mismatch = IdentityMismatch(
                                    profile_age=getattr(profile, "age", None),
                                    profile_gender=getattr(profile, "gender", None),
                                    report_age=payload.get("age"),
                                    report_gender=payload.get("gender"),
                                    report_name=payload.get("patient_name"),
                                    profile_name=getattr(profile, "nickname", None),
                                    reasons=["亲属档已满 2 位"],
                                )
                                held_full = {
                                    "payload": payload,
                                    "period_payloads": prepared,
                                    "mismatch": {
                                        "profile_age": mismatch.profile_age,
                                        "profile_gender": mismatch.profile_gender,
                                        "profile_name": mismatch.profile_name,
                                        "report_age": mismatch.report_age,
                                        "report_gender": mismatch.report_gender,
                                        "report_name": mismatch.report_name,
                                        "reasons": mismatch.reasons,
                                    },
                                    "open_kfid": open_kfid,
                                    "asked_at": time.time(),
                                }
                                self._note_identity_ask(held_full, two_dates=False)
                                self._pending_report_identity[key] = held_full
                                reply = format_report_identity_prompt(mismatch)
                                self._send(open_kfid, external_userid, reply)
                                return
                            relative_id = rrepo.sync_relative(client_id, entry).id
                        who_bits = [x for x in [
                            str(card.get("patient_name") or "").strip(),
                            (f'{card.get("age")}岁'
                             if card.get("age") is not None else ""),
                            str(card.get("gender") or "").strip(),
                        ] if x]
                        prefill_who = "、".join(who_bits) or "报告就诊人"

                    prior = dict(existing.payload or {}) if existing is not None else {}
                    filed_payloads = []
                    # 旁边已有带指标/结论的期次时，空日期期只留在拆分结果里供文案，
                    # 不另写一行。全部都没有指标时，仍按日期各留一行，不编数值。
                    substantive = [
                        item for item in slice_payloads
                        if item.get("metrics") or item.get("findings")
                    ]
                    to_file = substantive or [
                        item for item in slice_payloads
                        if is_normal_exam_date(item.get("exam_date"))
                    ] or slice_payloads
                    for raw in to_file:
                        payload = dict(raw)
                        payload.pop("periods", None)
                        old_date = str(prior.get("exam_date") or "").strip()
                        new_date = str(payload.get("exam_date") or "").strip()
                        same_subject = (
                            (prior.get("subject_type") or "self") == subject_type
                            and (prior.get("subject_relative_id") or None) == relative_id
                        )
                        separate_exam = bool(
                            prior.get("metrics") and same_subject
                            and old_date and new_date and old_date != new_date
                        )
                        if prior.get("metrics") and same_subject and not separate_exam:
                            # 同一人、同一天（或还没有日期）：续页合并，不新开一行
                            payload = merge_report_payload(prior, payload)
                        else:
                            payload["comments"] = ""
                            payload["metrics_fp"] = metrics_fingerprint(
                                payload.get("metrics") or [])
                        payload.pop("periods", None)
                        payload["subject_type"] = subject_type
                        payload["subject_relative_id"] = relative_id
                        if subject_type == "relative":
                            payload["archive_target"] = "relative"
                            payload["archive_owner"] = external_userid
                        same_exam = bool(
                            prior.get("metrics") and same_subject and not separate_exam)
                        filed = rrepo.append_for_subject(
                            client_id,
                            subject_type=subject_type,
                            relative_id=relative_id,
                            doc_kind=payload.get("doc_kind") or "lab_report",
                            exam_date=payload.get("exam_date"),
                            summary=payload.get("summary") or "",
                            conclusions=payload.get("findings") or [],
                            metrics=payload.get("metrics") or [],
                            ai_comment=(payload.get("comments") or None),
                            history_report_id=prior.get("history_report_id"),
                            same_exam=same_exam,
                        )
                        payload["history_report_id"] = filed.id
                        prior = payload
                        filed_payloads.append(payload)
                    payload = filed_payloads[-1]
                    if subject_type == "relative" and relative_id not in (None, ""):
                        payload = self._bind_confirmed_relative_draft(
                            payload,
                            external_userid=external_userid,
                            relative_id=relative_id,
                            archive_name=self._archive_relative_name(
                                session, client_id, relative_id),
                        )
                    self._pending_report_identity.pop(key, None)
                    repo.save_draft(external_userid, open_kfid, payload)
                    expected_fp = payload.get("metrics_fp") or ""
                    # 评估基于最近一期（或同日合并后）的指标，不把两个日期揉成一份
                    comment_ext = ReportExtraction.model_validate(
                        {k: v for k, v in payload.items()
                         if k in ReportExtraction.model_fields})
                    dates = {
                        str(item.get("exam_date") or "").strip()
                        for item in filed_payloads
                        if str(item.get("exam_date") or "").strip()
                        and (item.get("metrics") or [])
                    }
                    if len(dates) >= 2:
                        compare_now = self._same_turn_lab_compare(
                            session, profile, open_kfid, external_userid, payload)
                    compare_now = self._apply_pending_lab_compare_after_lab_image(
                        session, profile, open_kfid, external_userid, payload,
                        compare_now)
                    if compare_now:
                        payload = self._remember_issued_compare(
                            session, external_userid, open_kfid, payload, compare_now)
                finally:
                    session.close()
                self._log_incoming(open_kfid, external_userid,
                                   f"[体检报告] {extraction.summary}", "image")
                if compare_now:
                    self._send(open_kfid, external_userid, compare_now)
                now = time.time()
                last_page = self._lab_report_last_page.get(key)
                continuing_upload = (
                    last_page is not None
                    and (now - last_page) <= LAB_REPORT_UPLOAD_SESSION_SEC
                )
                self._lab_report_last_page[key] = now
                last_wait = self._recent_lab_report_wait.get(key)
                # 窗口以「上一页到达」为准；COALESCE=0 时仍把极短间隔连发视为同批（测试友好）
                window = float(LAB_REPORT_COALESCE_SEC)
                gap_limit = window if window > 0 else 1.0
                in_window = (
                    last_wait is not None
                    and last_page is not None
                    and (now - last_page) < gap_limit
                )
                link_id = self._report_link_identity(payload)
                sent_id = self._lab_report_link_sent.get(key)
                same_link = bool(sent_id) and sent_id == link_id
                # 同一次上传里身份已经预填过：后面的 OCR 页只并草稿，不再每页重发链接。
                # 体检日变了才当成另一份检查。客户若在要整体分析，改发一次整体解读。
                if (continuing_upload and sent_id and not same_link
                        and not self._exam_date_changed(sent_id, payload)):
                    logger.info(
                        "同一上传会话已预填，跳过重复亲属/档案链接 -> %s",
                        external_userid[:8])
                    self._maybe_send_upload_overall(open_kfid, external_userid)
                    return
                if not in_window:
                    # 新窗口：先回「稍等」，链接等评估落定后再发。
                    # 报告身份未变（指标指纹 / 体检日 / 历次报告 id）时保留已发标记，
                    # 避免 ≥120s 停顿后再发一条相同档案链接。
                    self._recent_lab_report_wait[key] = now
                    self._recent_lab_report_ack[key] = now  # 兼容旧字段
                    if same_link:
                        logger.info(
                            "同一报告已发过档案链接，新窗口不重复稍等 -> %s id=%s",
                            external_userid[:8], link_id)
                    else:
                        if sent_id:
                            self._lab_report_link_sent.pop(key, None)
                        self._send(open_kfid, external_userid, sm.REPORT_WAIT_ACK)
                        logger.info(
                            "体检报告已收，等待评估后再发链接 -> %s metrics=%d fp=%s",
                            external_userid[:8],
                            len(payload.get("metrics") or []),
                            expected_fp)
                else:
                    logger.info(
                        "连发报告已合并草稿，跳过重复等待提示 -> %s metrics=%d fp=%s",
                        external_userid[:8],
                        len(payload.get("metrics") or []),
                        expected_fp)
                if same_link:
                    logger.info(
                        "同一报告指纹已发过链接，跳过重复评估与发送 -> %s id=%s",
                        external_userid[:8], link_id)
                    return
                # 评估 + 窗口安静后发链接（单飞；指纹未变且已有评估则跳过重跑）
                self._track_background(asyncio.create_task(
                    self._assess_and_settle_report_link(
                        open_kfid, external_userid, comment_ext,
                        expected_fp=expected_fp,
                        prefill_who=prefill_who,
                        summary=payload.get("summary") or extraction.summary
                        or "已识别主要指标")))
                return
            # 顾问账号：若图是产品包装（即使没说口令）也进待确认
            session = get_session()
            try:
                profile = ClientRepository(session).get_or_create(
                    external_userid, open_kfid)
                is_adv = bool(getattr(profile, "is_advisor", False))
            finally:
                session.close()
            if is_adv:
                handled = self._handle_product_image(
                    open_kfid, external_userid, image_bytes,
                    only_if_product=True)
                if handled:
                    return
            # 对比还挂着：识别失败不能掉进图片描述，否则冲刷后会回「已记录」。
            if self._hold_lab_compare_on_ocr_fail(open_kfid, external_userid):
                return
            # OCR 没给出化验/体成分种类，但摘要里已经是化验面板：不要再送去打卡。
            if extraction is not None and getattr(extraction, "doc_kind", "") not in (
                    "lab_report", "body_comp", "physical_exam"):
                partial = lab_extraction_caption(extraction)
                if self._refuse_unconfirmed_lab_desc(
                        open_kfid, external_userid, partial):
                    return
            # S6：普通图片走描述 → 防抖 → 理解层
            # 饭菜用餐食细描述；体检/运动/杂图保持短描述
            desc = None
            try:
                desc = self._describe_customer_image(
                    open_kfid, external_userid, image_bytes)
            except Exception as e:
                logger.warning("图片识别失败: %s", e)
            if desc:
                logger.info("图片描述 len=%d: %s", len(desc), desc[:120])
                # 识图失败后的描述若像化验单或化验面板：标成 [报告]，不进防抖，不当本人打卡。
                # 缓冲里已经有对照句（先文后图同批）时改口重拍，并挂起等下一张清晰图。
                if self._refuse_unconfirmed_lab_desc(
                        open_kfid, external_userid, desc):
                    return
                prefix = "[报告]" if looks_like_health_report(desc) else "[图片]"
                content = f"{prefix} {desc}"
                self._log_incoming(open_kfid, external_userid, content, "image")
                await self.debouncer.push(open_kfid, external_userid, BufferedMessage(
                    type="image", content=content,
                    timestamp=time.time(), msg_id=msgid))
                self._track_buffered(open_kfid)
            else:
                self._send(open_kfid, external_userid,
                           "这张图片我没能看清楚，可以换一张或直接用文字告诉我哦～")
            return
        if msgtype == "voice":
            media_id = msg.get("voice", {}).get("media_id", "")
            audio_bytes = None
            if media_id:
                try:
                    audio_bytes = self.kf.get_media(media_id)
                except Exception as e:
                    logger.warning("语音下载失败: %s", e)
            if not audio_bytes:
                self._send(open_kfid, external_userid, sm.VOICE_ASR_FAIL)
                return
            # 授权门：未授权不转写、不存储（与图片/文本同口径）。
            # 2026-10-11 🔴-5：转写必须在门后，音频不得先上传第三方 ASR。
            session = get_session()
            try:
                consented = ClientRepository(session).get_or_create(
                    external_userid, open_kfid).consented_at is not None
            finally:
                session.close()
            if not consented:
                self._send(open_kfid, external_userid,
                           self._unconsented_prompt(open_kfid, external_userid))
                return
            text = None
            try:
                text = self.voice_asr.transcribe(audio_bytes)
            except Exception as e:
                logger.warning("语音转写异常: %s", e)
            if not text:
                self._send(open_kfid, external_userid, sm.VOICE_ASR_FAIL)
                return
            text = text.strip()
            if not text:
                self._send(open_kfid, external_userid, sm.VOICE_ASR_EMPTY)
                return
            logger.info("语音转写: %s", text[:100])
            # 与文字同口径：身份/授权门 → 防抖合批
            if self._pre_dispatch(open_kfid, external_userid, text, msgid):
                return
            self._log_incoming(open_kfid, external_userid, text, "voice_asr")
            await self.debouncer.push(open_kfid, external_userid, BufferedMessage(
                type="voice_asr", content=text,
                timestamp=time.time(), msg_id=msgid))
            self._track_buffered(open_kfid)  # P0-4：游标等冲刷完成再推进
            return
        self._send(open_kfid, external_userid,
                   "这种消息类型我暂时还处理不了，用文字告诉我吧～")

    def _mirror_life_tags(self, external_userid: str, text: str) -> None:
        """口语里的情绪/场景 → shadow emotion/lifestyle（去重由仓储处理）。"""
        from shared.schemas.shadow_extract import (
            EmotionTag, LifestyleTag, ShadowExtraction,
        )
        from shared.utils.life_context import infer_life_tags
        from persistence.repositories import ShadowRepository

        tags = infer_life_tags(text or "")
        if not tags:
            return
        ext = ShadowExtraction(
            emotion=[
                EmotionTag(label=t.label, confidence=t.confidence)
                for t in tags if t.kind == "emotion"
            ],
            lifestyle=[
                LifestyleTag(label=t.label, confidence=t.confidence)
                for t in tags if t.kind == "lifestyle"
            ],
        )
        if ext.is_empty():
            return
        session = get_session()
        try:
            ShadowRepository(session).apply_extraction(
                external_userid,
                staff_userid="",
                source_msg_id=f"kf-life-{abs(hash(text)) % (10**10)}",
                extraction=ext.model_dump(),
            )
        finally:
            session.close()

    def _nearby_photo_context(self, open_kfid: str, external_userid: str) -> str:
        """识图前能看到的客户原文：防抖窗口里还没合批的话，加上近半小时入站。"""
        bits: list[str] = []
        key = Debouncer.make_key(open_kfid, external_userid)
        backend = getattr(self.debouncer, "backend", None)
        bufs = getattr(backend, "_buffers", None)
        if isinstance(bufs, dict):
            for msg in bufs.get(key) or []:
                content = (getattr(msg, "content", "") or "").strip()
                if content and not content.startswith("[图片]"):
                    bits.append(content)
        session = get_session()
        try:
            rows = MessageLogRepository(session).recent_dialog(
                external_userid, minutes=30, limit=8)
        except Exception as e:
            logger.warning("读取识图上下文失败: %s", e)
            rows = []
        finally:
            session.close()
        for row in rows:
            if getattr(row, "direction", "") != "in":
                continue
            content = (getattr(row, "content", "") or "").strip()
            if (not content or content.startswith("[图片]")
                    or content.startswith("[体检") or content.startswith("[产品")):
                continue
            bits.append(content)
        # 去重保序，只要最近几句
        seen: list[str] = []
        for b in bits:
            if b not in seen:
                seen.append(b)
        return "\n".join(seen[-8:])

    def _describe_customer_image(
        self, open_kfid: str, external_userid: str, image_bytes: bytes,
    ) -> Optional[str]:
        """饭菜走 describe_image(meal_mode=True)；其它图保持短 VL 提示。

        纯图没有餐次说明时，先短描述分诊：像饭菜再升级细描述。
        非饭菜不会跑第二遍。
        """
        context = self._nearby_photo_context(open_kfid, external_userid)
        mode = meal_vl_preferred(context)
        if mode is True:
            logger.info("餐图上下文，走细描述")
            return mark_meal_vl(
                self.understander.describe_image(image_bytes, meal_mode=True))
        if mode is False:
            logger.info("非餐图上下文，走短描述")
            return self.understander.describe_image(image_bytes, meal_mode=False)
        desc = self.understander.describe_image(image_bytes, meal_mode=False)
        if desc and description_looks_like_meal(desc):
            logger.info("短描述像餐食，升级细描述")
            rich = (self.understander.describe_image(
                image_bytes, meal_mode=True) or "").strip()
            # 细描述若否认是饭菜，保留短描述，避免按餐食提示词编菜
            if rich and not rich.startswith("不是饭菜"):
                return mark_meal_vl(rich)
        return desc

    def _want_product_ingest(self, open_kfid: str, external_userid: str) -> bool:
        key = (open_kfid, external_userid)
        exp = self._product_ingest_wait.get(key)
        if exp and exp > time.time():
            return True
        if exp:
            self._product_ingest_wait.pop(key, None)
        return False

    def _handle_product_image(self, open_kfid: str, external_userid: str,
                             image_bytes: bytes,
                             only_if_product: bool = False) -> bool:
        """识图入库待确认。返回 True=已处理完（含失败回执）。"""
        from persistence.repositories import ProductDraftRepository
        try:
            extraction = self.product_extractor.extract(image_bytes)
        except Exception as e:
            logger.warning("产品识图异常: %s", e)
            extraction = None
        if extraction is None:
            if only_if_product:
                return False
            self._log_incoming(open_kfid, external_userid, "[产品图] 识别失败", "image")
            self._send(open_kfid, external_userid, sm.PRODUCT_INGEST_FAIL)
            self._product_ingest_wait.pop((open_kfid, external_userid), None)
            return True
        if extraction.doc_kind != "product" or not (extraction.name or "").strip():
            if only_if_product:
                return False
            self._log_incoming(open_kfid, external_userid,
                               f"[产品图] 非产品 {extraction.summary}", "image")
            self._send(open_kfid, external_userid, sm.PRODUCT_INGEST_FAIL)
            self._product_ingest_wait.pop((open_kfid, external_userid), None)
            return True
        session = get_session()
        try:
            ProductDraftRepository(session).add(
                name=extraction.name,
                brand=extraction.brand,
                sku_code=extraction.sku_code,
                spec=extraction.spec,
                price=extraction.price,
                category=extraction.category,
                health_function=extraction.health_function,
                default_dose=extraction.default_dose,
                default_timing=extraction.default_timing,
                note=extraction.note,
                summary=extraction.summary,
                source_text=extraction.summary or extraction.name,
                external_userid=external_userid,
                open_kfid=open_kfid)
        finally:
            session.close()
        bits = []
        if extraction.sku_code:
            bits.append(f"编号 {extraction.sku_code}")
        if extraction.spec:
            bits.append(f"规格 {extraction.spec}")
        if extraction.price:
            bits.append(f"¥{extraction.price}")
        if extraction.health_function:
            bits.append(extraction.health_function)
        if extraction.default_dose:
            bits.append(f"剂量 {extraction.default_dose}")
        extra = ("，" + "，".join(bits)) if bits else ""
        reply = sm.PRODUCT_INGEST_DONE.format(name=extraction.name, extra=extra)
        self._log_incoming(open_kfid, external_userid,
                           f"[产品入库] {extraction.name}", "image")
        self._send(open_kfid, external_userid, reply)
        self._product_ingest_wait.pop((open_kfid, external_userid), None)
        logger.info("产品待确认草稿 -> %s name=%s sku=%s",
                    external_userid[:8], extraction.name, extraction.sku_code)
        return True

    @staticmethod
    def _log_incoming(open_kfid: str, external_userid: str, content: str,
                      msgtype: str = "text") -> None:
        session = get_session()
        try:
            MessageLogRepository(session).log(
                open_kfid, external_userid, "in", content, msgtype=msgtype)
        finally:
            session.close()

    def _handle_adherence_menu(self, open_kfid: str, external_userid: str,
                               menu_id: str, text: str, msgid: str) -> None:
        """菜单点选：代码写依从，不走理解层，也不走宽关键词。"""
        from persistence.repositories import PlanRepository
        from shared.schemas.understanding import ExtractedData
        yes = menu_id == ADH_MENU_YES
        key = (open_kfid, external_userid)
        session = get_session()
        try:
            records = RecordRepository(session)
            msglog = MessageLogRepository(session)
            profile = ClientRepository(session).get_or_create(
                external_userid, open_kfid)
            plan = PlanRepository(session).get_active(profile.id)
            if plan is None:
                reply = sm.NO_PLAN_GUIDE
                msglog.log(open_kfid, external_userid, "out", reply,
                           gate_action="no_plan_adh")
                self._pending_plan_adherence.pop(key, None)
                self._send(open_kfid, external_userid, reply)
                logger.info("菜单打卡无方案 -> %s", external_userid[:8])
                return
            if ((msgid and records.already_saved(msgid))
                    or records.today_adherence(profile.id) is not None):
                reply = ADH_RECEIPT_ALREADY
                msglog.log(open_kfid, external_userid, "out", reply,
                           gate_action="adh_menu_dup")
                self._pending_plan_adherence.pop(key, None)
                self._send(open_kfid, external_userid, reply)
                logger.info("菜单打卡当日已记下 -> %s", external_userid[:8])
                return
            status = AdherenceStatus.YES if yes else AdherenceStatus.NO
            records.save_input(
                client_id=profile.id,
                raw_text=text or ("已吃" if yes else "未吃"),
                extracted=ExtractedData(adherence=status),
                normalized_metrics=[],
                confidence=1.0,
                msgid=msgid or None,
            )
            # 回执只在落库成功之后发。名字取打卡窗载荷，缺条目名再用当前方案。
            reply = adherence_receipt(
                yes, adherence_subject_name(
                    self._pending_plan_adherence.get(key), plan))
            msglog.log(open_kfid, external_userid, "out", reply,
                       gate_action="adh_menu")
            self._pending_plan_adherence.pop(key, None)
            self._send(open_kfid, external_userid, reply)
            logger.info("菜单打卡 %s -> %s", status.value, external_userid[:8])
        finally:
            session.close()

    # ---------- 原文硬闸：危急 / 家人读数 / 报告对比 / 虚假声称 ----------

    def _recent_record_kinds(self, records, client_id: int) -> set[str]:
        from datetime import datetime, timedelta, timezone
        from shared.utils.health_context import is_revoked_record
        since = datetime.now(timezone.utc) - timedelta(days=1)
        kinds: set[str] = set()
        for rec in records.list_since(client_id, since):
            if is_revoked_record(rec):
                continue
            if rec.diet:
                kinds.add("diet")
            if rec.metrics:
                kinds.add("metric")
            if getattr(rec, "exercise", None):
                kinds.add("exercise")
        return kinds

    def _apply_code_hard_gate(
        self, session, profile, open_kfid: str, external_userid: str,
        text: str, msgid: str = "",
    ) -> str | None:
        """危急、大约数追问、家人读数。命中则本条不再进模型。返回要发给客户的话。"""
        blob = (text or "").strip()
        if not blob:
            return None
        allow_b = bool(getattr(
            self.gate.config, "allow_hypoglycemia_first_aid_script", False))
        hit = assess_critical(blob, self.gate.thresholds, allow_hypo_b=allow_b)
        reply = None
        alerts: list[str] = []
        reasons = ["code_hard_gate"]
        if hit is not None:
            reply = hit.reply
            alerts = list(hit.flags)
            reasons.append(hit.kind)
            if hit.write and hit.metrics:
                from shared.schemas.understanding import ExtractedData, Metric
                metrics = []
                for item in hit.metrics:
                    ctx = item.context if item.context in (
                        "fasting", "postprandial", "random") else None
                    metrics.append(Metric(
                        type=item.type, value=float(item.raw_value),
                        unit=item.raw_unit or item.unit, context=ctx))
                records = RecordRepository(session)
                if not (msgid and records.already_saved(msgid)):
                    records.save_input(
                        client_id=profile.id, raw_text=blob,
                        extracted=ExtractedData(metrics=metrics),
                        normalized_metrics=list(hit.metrics),
                        confidence=1.0, msgid=msgid or "")
                    reasons.append("critical_saved")
        elif vague_exact_ask(blob):
            reply = vague_exact_ask(blob)
            reasons.append("vague_reading")
        elif family_reading_ack(blob):
            reply = family_reading_ack(blob)
            reasons.append("family_reading")
        if not reply:
            return None
        msglog = MessageLogRepository(session)
        msglog.log(open_kfid, external_userid, "in", blob)
        has_advisor = bool(
            (getattr(profile, "bound_advisor_userid", None) or "").strip())
        advisor_userid = (
            getattr(profile, "bound_advisor_userid", None) or "").strip()
        alerts_persisted = False
        if alerts:
            self._raise_alerts(
                AlertRepository(session), open_kfid, external_userid,
                alerts, reasons, blob)
            alerts_persisted = True
        reply = self._apply_solar_reply(
            session, profile,
            user_text=blob,
            reply=reply or "",
            gate_action="alert" if alerts else "code_hard_gate",
            alerts=alerts,
            extracted_symptoms=[],
            extracted_metrics=[],
            advisor_userid=advisor_userid,
            open_kfid=open_kfid,
            external_userid=external_userid,
            alerts_persisted=alerts_persisted,
        )
        reply = self._finalize_outbound(
            msglog,
            open_kfid=open_kfid,
            external_userid=external_userid,
            reply=reply,
            gate_action="code_hard_gate",
            msgid=msgid,
            alerts=alerts,
            needs_human=None,
            claims_stripped=False,
            decision_mode="send",
            has_advisor=has_advisor,
        )
        logger.info("原文硬闸 -> %s reasons=%s", external_userid[:8], reasons)
        return reply

    def _raise_model_handoff(
        self, alerts, gate_result, output, profile,
        open_kfid: str, external_userid: str, text: str,
    ) -> None:
        """模型 needs_human 且已挂顾问：在现有升级路径上落一条 ESCALATE_HANDOFF。

        没挂顾问不落告警。危急、用药冲突、代码升级已经有告警时不再另开一条。
        顾问暂缓草稿可以同时存在，告警仍只这一条。
        """
        if output is None or not getattr(output, "needs_human", False):
            return
        from shared.utils.claims import handoff_backed

        userid = (getattr(profile, "bound_advisor_userid", None) or "").strip()
        if not userid:
            return
        action = getattr(getattr(gate_result, "action", None), "value", "")
        # 危急告警和用药冲突由代码定调，模型旗标不能再加一条，也不能关掉它们。
        if action in ("alert", "transfer_human"):
            return
        if handoff_backed(
                getattr(gate_result, "alerts", None), advisor_bound=True):
            return
        reason = (getattr(output, "needs_human_reason", "") or "").strip()[:200]
        if not reason:
            reason = "needs_human"
        flag = "ESCALATE_HANDOFF"
        self._raise_alerts(
            alerts, open_kfid, external_userid, [flag], [reason], text or "")
        flags = gate_result.alerts
        if flags is None:
            gate_result.alerts = [flag]
        elif flag not in flags:
            flags.append(flag)

    def _raise_symptom_handoff(
        self, alerts, gate_result, output, profile,
        open_kfid: str, external_userid: str, text: str,
    ) -> None:
        """症状词或模型抽出的症状：有顾问账号才落一条转交。没人接就不建空单。"""
        from shared.utils.clarify_followup import (
            symptom_for_advisor_hold, symptom_hold_detail,
        )
        from shared.utils.claims import handoff_backed

        action = getattr(getattr(gate_result, "action", None), "value", "")
        if action != "allow":
            return
        userid = (getattr(profile, "bound_advisor_userid", None) or "").strip()
        if not userid:
            return
        flags = list(getattr(gate_result, "alerts", None) or [])
        if "ESCALATE_HANDOFF" in flags:
            return
        if handoff_backed(flags, advisor_bound=True):
            return
        if not symptom_for_advisor_hold(text or "", output):
            return
        flag = "ESCALATE_HANDOFF"
        self._raise_alerts(
            alerts, open_kfid, external_userid, [flag],
            [symptom_hold_detail(text or "", output)], text or "")
        if gate_result.alerts is None:
            gate_result.alerts = [flag]
        elif flag not in gate_result.alerts:
            gate_result.alerts.append(flag)

    def _raise_symptom_cause_handoff(
        self, alerts, gate_result, profile,
        open_kfid: str, external_userid: str, text: str,
    ) -> None:
        """症状成因：有顾问才落一条转交。没人接不建单。本轮已有转交不再另开。"""
        from shared.utils.claims import handoff_backed
        from shared.utils.reply_boundary import is_symptom_cause_question

        action = getattr(getattr(gate_result, "action", None), "value", "")
        if action != "allow":
            return
        if not is_symptom_cause_question(text or ""):
            return
        userid = (getattr(profile, "bound_advisor_userid", None) or "").strip()
        if not userid:
            return
        flags = list(getattr(gate_result, "alerts", None) or [])
        if "ESCALATE_HANDOFF" in flags:
            return
        if handoff_backed(flags, advisor_bound=True):
            return
        flag = "ESCALATE_HANDOFF"
        self._raise_alerts(
            alerts, open_kfid, external_userid, [flag],
            ["symptom_cause"], text or "")
        if gate_result.alerts is None:
            gate_result.alerts = [flag]
        elif flag not in gate_result.alerts:
            gate_result.alerts.append(flag)

    @staticmethod
    def _mark_explicit_human(output, text: str) -> None:
        """原文点名要人时，把 needs_human 设上。模型漏标也建单。

        已有原因就留着。没有就写一句给告警用的短原因，不写给客户的罐头。
        """
        if output is None or not sm.explicit_human_request(text):
            return
        output.needs_human = True
        if not (getattr(output, "needs_human_reason", "") or "").strip():
            output.needs_human_reason = "客户明确要求人工"

    @staticmethod
    def _mark_plan_change(output, text: str) -> None:
        """改方案不是通识问答。已挂顾问时模型漏标也建单。

        未绑定客户不在这里决定话术：发送前整段换成「请联系营养师或顾问」，
        不把模型写的方案调整发出去，也不建空单。
        """
        from shared.utils.plan_status import is_plan_change_request
        if output is None or not is_plan_change_request(text or ""):
            return
        output.needs_human = True
        if not (getattr(output, "needs_human_reason", "") or "").strip():
            output.needs_human_reason = "客户要求调整方案"

    def _rewrite_false_claim_once(self, reply: str, user_text: str) -> str | None:
        """COMPOSER 开着时请终审改一次。关着或失败就交给剥离。"""
        from ai_platform.generate.composer import (
            build_composer_payload, compose, composer_enabled,
        )
        if not composer_enabled():
            return None
        payload = build_composer_payload(
            user_text, [], {}, reply or "",
            {"action": "allow",
            "instruction": "删掉已记下、已改、已删这类完成句；没有真实转交时，"
                           "也删掉转人工、转营养师、会有人回复这类句子。"
                           "其余的话留下。不要问哪一餐或哪个数。不要新写转交。"},
        )
        from ai_platform.generate.composer import reply_text
        return reply_text(compose(payload))

    def _recent_inbound_texts(self, session, external_userid: str, *,
                              minutes: int = 30) -> list[str]:
        """近几分钟客户原话（不含助手回复）。失败当没有。"""
        try:
            rows = MessageLogRepository(session).recent_dialog(
                external_userid, minutes=minutes, limit=30)
        except Exception:
            return []
        lines = []
        for row in rows:
            if getattr(row, "direction", "") != "in":
                continue
            content = (getattr(row, "content", "") or "").strip()
            if content:
                lines.append(content)
        return lines

    def _unnamed_body_comp_reply(
        self, open_kfid: str, external_userid: str, content: str, extraction,
    ) -> str:
        """无姓名的体成分/体检图：问是谁，或按近文称呼请确认。这一步不写档案。"""
        from shared.utils.report_identity import clear_relative_address
        session = get_session()
        try:
            lines = self._recent_inbound_texts(session, external_userid)
        finally:
            session.close()
        chat = [
            line for line in lines
            if not line.startswith(("[报告]", "[图片]", "[体检"))
        ]
        term = clear_relative_address(chat)
        if not term:
            self._remember_unnamed_body_comp(
                open_kfid, external_userid, extraction, mode="ask", who="")
            return sm.BODY_COMP_WHO_ASK
        parts: list[str] = []
        seen: set[str] = set()
        for line in lines:
            if line in seen or not has_body_comp_reading(line):
                continue
            seen.add(line)
            parts.append(line)
        if content and content not in seen:
            parts.append(content)
        draft = compare_report_numbers("\n".join(parts))
        self._remember_unnamed_body_comp(
            open_kfid, external_userid, extraction, mode="confirm", who=term)
        return sm.BODY_COMP_RELATIVE_CONFIRM.format(who=term, draft=draft)

    def _remember_unnamed_body_comp(
        self, open_kfid: str, external_userid: str, extraction, *,
        mode: str, who: str,
    ) -> None:
        """挂起这份图的读数。姓名不编；结论和聊天里的诊断句不放进挂起包。"""
        metrics: list[dict] = []
        for metric in getattr(extraction, "metrics", None) or []:
            if hasattr(metric, "model_dump"):
                raw = metric.model_dump()
            elif isinstance(metric, dict):
                raw = dict(metric)
            else:
                continue
            name = str(raw.get("name") or "").strip()
            if not name or raw.get("value") is None:
                continue
            metrics.append({
                "name": name,
                "type": raw.get("type") or "other",
                "value": raw.get("value"),
                "unit": raw.get("unit") or "",
                "ref_range": raw.get("ref_range") or "",
                "flag": raw.get("flag") or "",
            })
        self._pending_body_comp[(open_kfid, external_userid)] = {
            "doc_kind": getattr(extraction, "doc_kind", None) or "body_comp",
            "mode": mode,
            "who": who or "",
            "exam_date": getattr(extraction, "exam_date", None) or "",
            "age": getattr(extraction, "age", None),
            "gender": getattr(extraction, "gender", None) or "",
            "metrics": metrics,
        }

    def _apply_body_comp_confirm(
        self, session, profile, open_kfid: str, external_userid: str, text: str,
    ) -> tuple[str, str] | None:
        """客户确认或回答是谁之后才归档。没说清、否认、名额满都不写。"""
        from shared.utils.report_identity import body_comp_owner_answer
        from shared.utils.report_text import (
            is_lab_report_overall_ask, looks_like_body_comp_compare,
            looks_like_body_comp_organize,
        )

        key = (open_kfid, external_userid)
        pending = self._pending_body_comp.get(key)
        if not pending:
            return None
        answer = body_comp_owner_answer(text, pending.get("who") or "")
        if answer is None:
            stripped = (text or "").strip()
            if (len(stripped) <= 20
                    and not looks_like_body_comp_compare(stripped)
                    and not looks_like_body_comp_organize(stripped)
                    and not is_lab_report_overall_ask(stripped)):
                self._pending_body_comp[key] = pending
                who = (pending.get("who") or "").strip()
                if pending.get("mode") == "confirm" and who:
                    return (sm.BODY_COMP_CONFIRM_RETRY.format(who=who),
                            "body_comp_ask")
                return sm.BODY_COMP_WHO_ASK, "body_comp_ask"
            return None
        kind, who = answer
        if kind == "reject":
            self._pending_body_comp.pop(key, None)
            return sm.BODY_COMP_NOT_FILED, "body_comp_reject"
        if kind == "named":
            nick = re.sub(r"\s+", "", (getattr(profile, "nickname", None) or ""))
            if nick and who == nick and nick.casefold() not in {"本人", "自己", "客户"}:
                kind, who = "self", None
        held = self._pending_body_comp.pop(key, None) or pending
        reply = self._file_body_comp_archive(
            session, profile, external_userid, held, kind, who)
        if reply == sm.BODY_COMP_RELATIVE_FULL:
            self._pending_body_comp[key] = held
            return reply, "body_comp_full"
        return reply, "body_comp_archive"

    def _file_body_comp_archive(
        self, session, profile, external_userid: str, pending: dict,
        kind: str, who: str | None,
    ) -> str:
        """把挂起的图上读数写入本人或亲属档。不改本人年龄性别，不写诊断。"""
        from persistence.report_repository import ReportRepository

        doc_kind = pending.get("doc_kind") or "body_comp"
        if doc_kind not in ("body_comp", "physical_exam"):
            doc_kind = "body_comp"
        summary = "体检读数" if doc_kind == "physical_exam" else "体成分读数"
        exam_date = (pending.get("exam_date") or "").strip() or None
        metrics = list(pending.get("metrics") or [])
        client_id = profile.id
        if kind == "self":
            ReportRepository(session).add_report(
                client_id, subject_type="self", relative_id=None,
                doc_kind=doc_kind, exam_date=exam_date, summary=summary,
                conclusions=[], metrics=metrics, ai_comment=None,
            )
            return sm.BODY_COMP_FILED_SELF

        age = pending.get("age")
        try:
            age = int(age) if age is not None and age != "" else None
        except (TypeError, ValueError):
            age = None
        if age is not None and not 1 <= age <= 120:
            age = None
        gender = (pending.get("gender") or "").strip() or None
        relation = who if kind == "relative" else None
        name = who if kind == "named" else None
        if not relation and not name:
            return sm.BODY_COMP_NOT_FILED
        entry = ClientRepository(session).upsert_relative_archive(
            external_userid,
            relation=relation, name=name, age=age, gender=gender,
            exam_date=exam_date, summary=summary,
            findings=[], metrics=metrics, comments="",
        )
        if entry is None:
            return sm.BODY_COMP_RELATIVE_FULL
        repo = ReportRepository(session)
        rel = repo.sync_relative(client_id, entry)
        repo.add_report(
            client_id, subject_type="relative", relative_id=rel.id,
            doc_kind=doc_kind, exam_date=exam_date, summary=summary,
            conclusions=[], metrics=metrics, ai_comment=None,
        )
        label = relation or name or ""
        return sm.BODY_COMP_FILED_RELATIVE.format(who=label)

    def _ask_empty_lab_identity(
        self, session, open_kfid: str, external_userid: str,
        slice_payloads: list[dict],
    ) -> str:
        """化验单没有姓名、年龄、性别：问是谁，或按近文称呼请确认。这一步不落档。

        挂在 report_identity，reason=empty_identity。不占用 body_comp，也不清 lab_compare。
        """
        from shared.utils.report_identity import clear_relative_address

        lines = self._recent_inbound_texts(session, external_userid)
        chat = [
            line for line in lines
            if not line.startswith(("[报告]", "[图片]", "[体检"))
        ]
        term = clear_relative_address(chat) or ""
        prepared = self._unassessed_lab_slices(slice_payloads)
        payload = prepared[-1] if prepared else {}
        key = (open_kfid, external_userid)
        self._pending_report_identity[key] = {
            "reason": "empty_identity",
            "mode": "confirm" if term else "ask",
            "who": term,
            "payload": payload,
            "period_payloads": prepared,
            "mismatch": {
                "profile_age": None,
                "profile_gender": None,
                "profile_name": None,
                "report_age": None,
                "report_gender": None,
                "report_name": None,
                "reasons": ["化验单没有姓名、年龄和性别"],
            },
            "open_kfid": open_kfid,
            "asked_at": time.time(),
        }
        self._recent_lab_report_ack.pop(key, None)
        self._recent_lab_report_wait.pop(key, None)
        self._lab_report_link_sent.pop(key, None)
        if term:
            return sm.LAB_EMPTY_RELATIVE_CONFIRM.format(who=term)
        return sm.LAB_EMPTY_WHO_ASK

    def _apply_empty_lab_identity(
        self, session, profile, open_kfid: str, external_userid: str,
        text: str, pending: dict,
    ) -> tuple[str, str] | None:
        """空身份的下一句。说清是谁才 append_for_subject。对比表等落档之后。"""
        from shared.utils.report_identity import body_comp_owner_answer

        key = (open_kfid, external_userid)
        stripped = (text or "").strip()
        # 「对比」只有两个字，不能先被当成一个姓名。对照要等确认是谁。
        if (is_lab_report_compare_ask(stripped, report_context=True)
                or mentions_two_lab_dates(stripped)):
            self._pending_report_identity[key] = pending
            who = (pending.get("who") or "").strip()
            if len(self._pending_normal_dates(pending)) >= 2:
                return sm.LAB_IDENTITY_TWO_DATES_ASK, "lab_empty_ask"
            if pending.get("mode") == "confirm" and who:
                return (sm.LAB_EMPTY_CONFIRM_RETRY.format(who=who),
                        "lab_empty_ask")
            return sm.LAB_EMPTY_WHO_RETRY, "lab_empty_ask"
        answer = body_comp_owner_answer(text, pending.get("who") or "")
        if answer is None:
            stripped = (text or "").strip()
            hold = (
                len(stripped) <= 20
                or is_lab_report_compare_ask(stripped, report_context=True)
                or is_lab_report_overall_ask(stripped, report_context=True)
            )
            if not hold:
                return None
            self._pending_report_identity[key] = pending
            who = (pending.get("who") or "").strip()
            if pending.get("mode") == "confirm" and who:
                return (sm.LAB_EMPTY_CONFIRM_RETRY.format(who=who),
                        "lab_empty_ask")
            return sm.LAB_EMPTY_WHO_RETRY, "lab_empty_ask"
        kind, who = answer
        if kind == "reject":
            self._pending_report_identity.pop(key, None)
            return sm.LAB_EMPTY_NOT_FILED, "lab_empty_reject"
        if kind == "named":
            nick = re.sub(
                r"\s+", "", (getattr(profile, "nickname", None) or ""))
            if nick and who == nick and nick.casefold() not in {"本人", "自己", "客户"}:
                kind, who = "self", None
        if kind == "self":
            reply = self._file_confirmed_lab(
                session, profile, open_kfid, external_userid, pending,
                subject_type="self", relative_id=None, prefill_who=None)
            return reply, "lab_empty_self"
        relation = who if kind == "relative" else None
        name = who if kind == "named" else None
        if not relation and not name:
            self._pending_report_identity[key] = pending
            return sm.LAB_EMPTY_WHO_RETRY, "lab_empty_ask"
        payload = dict(pending.get("payload") or {})
        age = payload.get("age")
        gender = payload.get("gender") or None
        # 化验上没有年龄性别时，对齐到已有槽不能把原档年龄性别抹掉。
        for row in ClientRepository(session).list_relatives(external_userid):
            if not isinstance(row, dict):
                continue
            same = (
                (relation and (row.get("relation") or "").strip() == relation)
                or (not relation and name and (row.get("name") or "").strip() == name)
            )
            if not same:
                continue
            if age is None:
                age = row.get("age")
            if not gender:
                gender = row.get("gender") or None
            break
        entry = ClientRepository(session).upsert_relative_archive(
            external_userid,
            relation=relation, name=name,
            age=age,
            gender=gender,
            exam_date=payload.get("exam_date"),
            summary=payload.get("summary") or "",
            findings=payload.get("findings") or [],
            metrics=payload.get("metrics") or [],
        )
        if entry is None:
            self._pending_report_identity[key] = self._slots_full_lab_pending(
                profile, pending)
            from shared.utils.report_identity import IdentityMismatch
            mismatch = IdentityMismatch(
                profile_age=getattr(profile, "age", None),
                profile_gender=getattr(profile, "gender", None),
                report_age=payload.get("age"),
                report_gender=payload.get("gender"),
                report_name=payload.get("patient_name"),
                profile_name=getattr(profile, "nickname", None),
                reasons=["亲属档已满 2 位"],
            )
            from shared.utils.report_identity import format_report_identity_prompt
            return format_report_identity_prompt(mismatch), "lab_empty_slots_full"
        from persistence.report_repository import ReportRepository
        rel = ReportRepository(session).sync_relative(profile.id, entry)
        label = relation or name or ""
        reply = self._file_confirmed_lab(
            session, profile, open_kfid, external_userid, pending,
            subject_type="relative", relative_id=rel.id, prefill_who=label)
        return reply, "lab_empty_relative"

    @staticmethod
    def _slots_full_lab_pending(profile, pending: dict) -> dict:
        """名额满：改回原来的三选一挂起，不落到本人。化验包留下。"""
        payload = dict(pending.get("payload") or {})
        switched = dict(pending)
        switched.pop("reason", None)
        switched["mode"] = ""
        switched["who"] = ""
        switched["mismatch"] = {
            "profile_age": getattr(profile, "age", None),
            "profile_gender": getattr(profile, "gender", None),
            "profile_name": getattr(profile, "nickname", None),
            "report_age": payload.get("age"),
            "report_gender": payload.get("gender"),
            "report_name": payload.get("patient_name"),
            "reasons": ["亲属档已满 2 位"],
        }
        return switched

    def _file_confirmed_lab(
        self, session, profile, open_kfid: str, external_userid: str,
        pending: dict, *, subject_type: str, relative_id, prefill_who,
    ) -> str:
        """确认之后才 append_for_subject。有 lab_compare 挂起时，落档后再出对照。"""
        from ai_platform.understand.report_ocr import (
            ReportExtraction, metrics_fingerprint,
        )
        from persistence.report_repository import ReportRepository

        payload = dict(pending.get("payload") or {})
        periods = self._pending_period_payloads(pending, payload)
        repo = ReportRepository(session)
        filed_payloads = []
        for item in periods:
            item = dict(item)
            item.pop("periods", None)
            filed = repo.append_for_subject(
                profile.id,
                subject_type=subject_type,
                relative_id=relative_id,
                doc_kind=item.get("doc_kind") or "lab_report",
                exam_date=item.get("exam_date"),
                summary=item.get("summary") or "",
                conclusions=item.get("findings") or [],
                metrics=item.get("metrics") or [],
                ai_comment=(item.get("comments") or None),
            )
            item["subject_type"] = subject_type
            item["subject_relative_id"] = relative_id
            item["history_report_id"] = filed.id
            item["comments"] = item.get("comments") or ""
            item["metrics_fp"] = item.get("metrics_fp") or metrics_fingerprint(
                item.get("metrics") or [])
            if subject_type == "relative":
                item["archive_target"] = "relative"
                item["archive_owner"] = external_userid
            filed_payloads.append(item)
        payload = filed_payloads[-1] if filed_payloads else payload
        if subject_type == "relative" and relative_id not in (None, ""):
            payload = self._bind_confirmed_relative_draft(
                payload,
                external_userid=external_userid,
                relative_id=relative_id,
                archive_name=self._archive_relative_name(
                    session, profile.id, relative_id),
            )
        DraftRepository(session).save_draft(external_userid, open_kfid, payload)
        key = (open_kfid, external_userid)
        self._pending_report_identity.pop(key, None)
        compare_now = self._consume_lab_compare(
            session, profile, open_kfid, external_userid, payload)
        if compare_now is None:
            dates = {
                str(item.get("exam_date") or "").strip()
                for item in filed_payloads
                if str(item.get("exam_date") or "").strip()
                and (item.get("metrics") or [])
            }
            if len(dates) >= 2:
                compare_now = self._same_turn_lab_compare(
                    session, profile, open_kfid, external_userid, payload)
        if compare_now:
            payload = self._remember_issued_compare(
                session, external_userid, open_kfid, payload, compare_now)
            self._send(open_kfid, external_userid, compare_now)
        try:
            comment_ext = ReportExtraction.model_validate(
                {k: v for k, v in payload.items()
                 if k in ReportExtraction.model_fields})
        except Exception:
            comment_ext = None
        self._lab_report_last_page[key] = time.time()
        self._lab_report_link_sent.pop(key, None)
        if comment_ext is not None:
            self._track_background(asyncio.create_task(
                self._assess_and_settle_report_link(
                    open_kfid, external_userid, comment_ext,
                    expected_fp=payload.get("metrics_fp") or "",
                    prefill_who=prefill_who,
                    summary=payload.get("summary") or "已识别主要指标",
                    coalesce_sec=0)))
        return sm.REPORT_WAIT_ACK

    def _lab_compare_store(self):
        """读 lab_compare 命名空间。本改动不负责创建粘性对比挂起。"""
        store = getattr(self, "_pending_lab_compare", None)
        if store is not None:
            return store
        return PendingStore("lab_compare", ttl_seconds=7 * 24 * 3600)

    def _consume_lab_compare(
        self, session, profile, open_kfid: str, external_userid: str,
        payload: dict,
    ) -> str | None:
        """身份已确认并落档之后才消费对比挂起。没有挂起则不动。"""
        key = (open_kfid, external_userid)
        store = self._lab_compare_store()
        try:
            held = store.get(key)
        except Exception:
            logger.warning("读取 lab_compare 挂起失败", exc_info=True)
            return None
        if not held:
            return None
        ask = "对比"
        if isinstance(held, dict):
            ask = str(held.get("text") or held.get("ask") or "对比").strip() or "对比"
        reply = self._lab_compare_reply(
            session, profile, open_kfid, external_userid, ask, payload)
        try:
            store.pop(key, None)
        except Exception:
            logger.warning("清除 lab_compare 挂起失败", exc_info=True)
        return reply

    def _body_comp_organize_corpus(self, session, external_userid: str,
                                   text: str) -> str:
        """整理请求拼上近文里已有的体成分读数。当前句原文附在最后，不另造数字。"""
        current = (text or "").strip()
        parts: list[str] = []
        seen: set[str] = set()
        for line in self._recent_inbound_texts(session, external_userid):
            if not line or line == current or line in seen:
                continue
            if not has_body_comp_reading(line):
                continue
            seen.add(line)
            parts.append(line)
        if current:
            parts.append(current)
        return "\n".join(parts)

    def _report_compare_reply(
        self, session, profile, open_kfid: str, external_userid: str, text: str,
    ) -> str:
        """体成分读数对比：两种模式都直发整理结果。草稿只备份，不暂缓、不建告警。"""
        from persistence.repositories import AdviceDraftRepository
        body = compare_report_numbers(text)
        if profile is not None:
            AdviceDraftRepository(session).save(
                client_id=profile.id, external_userid=external_userid,
                open_kfid=open_kfid, kind="report_compare",
                user_text=text, draft_text=body, dedupe=True)
        reply = body
        MessageLogRepository(session).log(
            open_kfid, external_userid, "out", reply, gate_action="report_compare")
        logger.info("报告对比直发 -> %s", external_userid[:8])
        return reply

    def _hold_advisor_model_failure(
        self, session, profile, open_kfid: str, external_userid: str, text: str,
    ) -> str | None:
        """有顾问账号且是症状话题时，模型失败也存草稿，不回「请稍后再发」。"""
        from persistence.repositories import AdviceDraftRepository
        from shared.utils.clarify_followup import symptom_for_advisor_hold
        userid = (getattr(profile, "bound_advisor_userid", None) or "").strip()
        if not userid or not symptom_for_advisor_hold(text or "", None):
            return None
        self._raise_alerts(
            AlertRepository(session), open_kfid, external_userid,
            ["ESCALATE_HANDOFF"], ["model_unavailable_symptom"], text or "")
        AdviceDraftRepository(session).save(
            client_id=profile.id, external_userid=external_userid,
            open_kfid=open_kfid, kind="symptom",
            user_text=text or "",
            draft_text="（模型暂不可用，请顾问直接看客户原话）\n" + (text or ""),
            dedupe=True)
        from shared.utils.handoff_copy import receipt_for
        receipt = receipt_for(
            advisor_userid=userid, alert_created=True, include_window=False)
        if not receipt:
            return None
        MessageLogRepository(session).log(
            open_kfid, external_userid, "out", receipt,
            gate_action="advisor_hold")
        return receipt

    def _record_lookup_reply(
        self, session, profile, open_kfid: str, external_userid: str, text: str,
    ) -> str | None:
        """餐食/补剂用药打卡/运动/饮水有没有记下。事实用代码查库。

        同一句里有症状：先答记录，再按有没有顾问走原来的升级（建单或说明没人可转）。
        """
        from shared.utils.handoff_copy import receipt_for
        from shared.utils.record_lookup import (
            lookup_has_symptom, parse_record_lookup, render_record_answer,
        )
        from shared.utils.utterance_safety import subject_is_self
        # 主语不是本人时不查当前客户的健康本。交给后面的模型，再按亲属档回答。
        if not subject_is_self(text or ""):
            return None
        spec = parse_record_lookup(text or "")
        if spec is None or profile is None:
            return None
        rows = RecordRepository(session).list_since(profile.id, spec.since)
        fact = render_record_answer(spec, rows, ask_text=text or "")
        if not lookup_has_symptom(text or ""):
            return fact
        userid = (getattr(profile, "bound_advisor_userid", None) or "").strip()
        if not userid:
            return fact + "\n" + gate_templates.NO_ASSIGNED_ADVISOR
        self._raise_alerts(
            AlertRepository(session), open_kfid, external_userid,
            ["ESCALATE_HANDOFF"], ["record_lookup_with_symptom"], text or "")
        receipt = receipt_for(
            advisor_userid=userid, alert_created=True, include_window=False)
        if not receipt:
            return fact + "\n" + gate_templates.NO_ASSIGNED_ADVISOR
        return fact + "\n" + receipt

    def _apply_plan_reminder(self, session, profile, open_kfid: str,
                             external_userid: str, text: str):
        """客户要每天几点收打卡提醒：落库并确认。红线句不要进这里。

        返回 (回复, gate_action)，不是这类话则 None。
        """
        from ai_platform.scheduler.engine import next_plan_reminder_fire
        from persistence.repositories import PlanReminderRepository, PlanRepository
        from shared.utils.reminder_pref import (
            clock_label, parse_reminder_cancel, parse_reminder_preference,
            render_cancel_ack, render_set_ack,
        )
        repo = PlanReminderRepository(session)
        if parse_reminder_cancel(text):
            row = repo.cancel(profile.id)
            label = clock_label(row.hour, row.minute) if row is not None else ""
            return render_cancel_ack(
                had_schedule=row is not None, label=label), "plan_reminder_off"
        pref = parse_reminder_preference(text)
        if pref is None:
            return None
        plan = PlanRepository(session).get_active(profile.id)
        _row, changed = repo.upsert_active(
            client_id=profile.id,
            external_userid=external_userid,
            open_kfid=open_kfid,
            hour=pref.hour,
            minute=pref.minute,
            next_fire_at=next_plan_reminder_fire(pref.hour, pref.minute),
            plan_id=getattr(plan, "id", None) if plan is not None else None,
        )
        script = (getattr(plan, "reminder_script", None) or "") if plan else ""
        title = (getattr(plan, "title", None) or "") if plan else ""
        from datetime import datetime, timedelta, timezone as _tz
        today = datetime.now(_tz(timedelta(hours=8))).date().isoformat()
        reply = render_set_ack(
            pref, script=script, plan_title=title, changed=changed,
            already_sent_today=_row.last_sent_on == today)
        return reply, "plan_reminder_set"

    def _drop_lab_compare_hold(self, open_kfid: str, external_userid: str) -> None:
        """曲线已经接住时，清掉等体检图的挂起，避免过一会儿再问化验。"""
        key = (open_kfid, external_userid)
        store = getattr(self, "_pending_lab_compare", None)
        if store is not None:
            store.pop(key, None)
        timers = getattr(self, "_lab_compare_timers", None)
        if isinstance(timers, dict):
            old = timers.pop(key, None)
            if old is not None and not getattr(old, "done", lambda: True)():
                old.cancel()

    def _remember_metric_curve(self, key, spec) -> None:
        until = getattr(spec, "until", None)
        self._recent_metric_curve[key] = {
            "at": time.time(),
            "metric": spec.metric,
            "metric_label": spec.metric_label,
            "since": spec.since.isoformat(),
            "until": until.isoformat() if until is not None else "",
            "time_label": spec.time_label,
        }

    def _followup_curve_spec(self, key, text: str):
        """「熊文的」接上一句曲线。超过 10 分钟或不是称呼短句则不管。"""
        from datetime import datetime

        from shared.utils.selfquery import QuerySpec, is_bare_curve_followup
        if not is_bare_curve_followup(text or ""):
            return None
        row = self._recent_metric_curve.get(key)
        if not row:
            return None
        if time.time() - float(row.get("at") or 0) > 600:
            self._recent_metric_curve.pop(key, None)
            return None
        try:
            since = datetime.fromisoformat(row["since"])
            until_raw = row.get("until") or ""
            until = datetime.fromisoformat(until_raw) if until_raw else None
        except (TypeError, ValueError):
            return None
        return QuerySpec(
            metric=row.get("metric") or "weight",
            metric_label=row.get("metric_label") or "体重",
            since=since,
            time_label=row.get("time_label") or "近90天",
            until=until,
        )

    def _curve_name_is_relative(self, session, profile, name: str) -> bool:
        """点名对上亲属档才算亲属。对上客户昵称，或谁也对不上，仍是当前客户。"""
        who = (name or "").strip()
        if not who or profile is None:
            return False
        nick = (getattr(profile, "nickname", None) or "").strip()
        if nick and who == nick:
            return False
        from persistence.report_repository import ReportRepository
        for rel in ReportRepository(session).list_relatives(profile.id):
            if (getattr(rel, "name", None) or "").strip() == who:
                return True
        try:
            shadow = ClientRepository(session).list_relatives(
                getattr(profile, "external_userid", "") or "")
        except Exception:
            shadow = []
        for rel in shadow or []:
            if isinstance(rel, dict) and (rel.get("name") or "").strip() == who:
                return True
        return False

    def _metric_curve_reply(
            self, session, profile, open_kfid: str, external_userid: str,
            text: str,
    ) -> tuple[str, str] | None:
        """体重/血糖等曲线：有打卡就发签名趋势链接，没有就老实说。

        不进模型，不按化验身份挂起，也不新开报告档。
        返回 (回复, gate_action)；不是曲线则 None。
        """
        from types import SimpleNamespace

        from shared.utils.selfquery import (
            curve_subject_name, extract_points, is_trend_request, parse_query,
            render_answer, render_relative_curve_refusal,
        )
        key = (open_kfid, external_userid)
        spec = parse_query(text or "")
        if not (spec is not None and is_trend_request(text or "")):
            spec = self._followup_curve_spec(key, text or "")
        if spec is None:
            return None
        name = curve_subject_name(text or "")
        self._remember_metric_curve(key, spec)
        self._drop_lab_compare_hold(open_kfid, external_userid)
        if name and self._curve_name_is_relative(session, profile, name):
            return (
                render_relative_curve_refusal(name, spec.metric_label),
                "trend_subject",
            )
        records = RecordRepository(session).list_since(profile.id, spec.since)
        points = extract_points(
            SimpleNamespace(metric=spec.metric, until=spec.until), records)
        if not points:
            return render_answer(spec, records), "self_query"
        url = trend_url(
            external_userid, spec.metric, spec.since.isoformat(),
            spec.time_label,
            spec.until.isoformat() if spec.until is not None else None,
        )
        reply = sm.TREND_PROMPT.format(
            metric=spec.metric_label, label=spec.time_label, url=url)
        return reply, "trend"

    def _handle_kf_event(self, open_kfid: str, msg: dict) -> None:
        """进入会话：专属码建档并绑定，没有场景值则建散户。已绑定不改。"""
        event = msg.get("event") or {}
        kind = (event.get("event_type") or "").strip()
        if kind != "enter_session":
            logger.info("客户事件: %s", kind or "unknown")
            return
        uid = (msg.get("external_userid")
               or event.get("external_userid") or "").strip()
        kf_id = (open_kfid or msg.get("open_kfid")
                 or event.get("open_kfid") or "").strip()
        if not uid:
            return
        scene = (event.get("scene") or "").strip()
        from shared.utils.customer_entry import admit_entry, entry_welcome
        session = get_session()
        try:
            result = admit_entry(ClientRepository(session), uid, kf_id, scene)
            client = result["client"]
            shadow = dict(getattr(client, "shadow_data", None) or {})
            entry = dict(shadow.get("entry") or {})
            already = bool(entry.get("welcomed_at"))
            if not already:
                from datetime import datetime, timezone
                from sqlalchemy.orm.attributes import flag_modified
                entry["welcomed_at"] = datetime.now(timezone.utc).replace(
                    tzinfo=None).isoformat(timespec="seconds")
                entry["via"] = result["via"]
                entry["scene"] = scene[:32]
                shadow["entry"] = entry
                client.shadow_data = shadow
                flag_modified(client, "shadow_data")
                session.commit()
        finally:
            session.close()
        if already:
            return
        self._send_entry_welcome(kf_id, uid, result, event, msg)

    def _send_entry_welcome(self, open_kfid: str, external_userid: str,
                            result: dict, event: dict, msg: dict) -> None:
        """欢迎语只用进线 code。没有 code 或已超过 20 秒就不发，建档结果保留。"""
        from shared.utils.customer_entry import entry_welcome
        code = (event.get("welcome_code") or "").strip()
        if not code:
            return
        send_time = msg.get("send_time") or 0
        try:
            send_time = int(send_time)
        except (TypeError, ValueError):
            send_time = 0
        if send_time and (time.time() - send_time) > 20:
            return
        text = entry_welcome(result.get("via") or "", result.get("outcome") or "")
        sender = getattr(self.kf, "send_msg_on_event", None)
        if sender is None:
            return
        try:
            sender(code, text)
        except Exception:
            logger.warning("进线欢迎发送失败 uid=%s", external_userid[:8])

    def _unconsented_prompt(self, open_kfid: str, external_userid: str) -> str:
        session = get_session()
        try:
            profile = ClientRepository(session).get_or_create(
                external_userid, open_kfid)
            from persistence.compliance import mark_notice_shown, notice_shown
            if not notice_shown(profile):
                mark_notice_shown(session, profile)
                return sm.CONSENT_NOTICE
            return sm.CONSENT_REQUIRED
        finally:
            session.close()

    def _handle_privacy_intent(self, session, profile, open_kfid: str,
                               external_userid: str, text: str) -> bool:
        """撤回 / 导出 / 删除。身份以当前客服会话的 external_userid 为准。"""
        from persistence.compliance import (
            delete_confirm_pending, execute_delete, export_client_data,
            request_delete, set_delete_confirm_pending, withdraw_consent,
        )
        from shared.utils.privacy_intent import (
            is_delete_confirm, is_delete_request, is_export_request,
            is_withdraw_request,
        )
        if is_withdraw_request(text):
            if profile.consented_at is None:
                self._send(open_kfid, external_userid, sm.CONSENT_REQUIRED)
                return True
            withdraw_consent(
                session, external_userid, open_kfid,
                channel=getattr(profile, "consent_channel", None) or "kf",
                reason="customer_stop", actor=external_userid)
            self._send(open_kfid, external_userid, sm.WITHDRAW_DONE)
            return True
        if is_export_request(text):
            export_client_data(session, external_userid)
            from h5.sign import export_url
            self._send(open_kfid, external_userid,
                       sm.EXPORT_READY.format(url=export_url(external_userid)))
            return True
        if is_delete_request(text):
            set_delete_confirm_pending(session, profile, True)
            self._send(open_kfid, external_userid, sm.DELETE_CONFIRM_PROMPT)
            return True
        if is_delete_confirm(text):
            if not delete_confirm_pending(profile):
                self._send(open_kfid, external_userid, sm.DELETE_CONFIRM_PROMPT)
                set_delete_confirm_pending(session, profile, True)
                return True
            req = request_delete(
                session, external_userid, open_kfid,
                identity_method="kf_session")
            result = execute_delete(session, req.id)
            receipt = result.get("receipt") or sm.DELETE_DONE
            self._send(open_kfid, external_userid, receipt)
            return True
        return False

    # ---------- 前置分发：S16 身份披露 + S8 授权门（纯代码，不过 LLM） ----------

    def _pre_dispatch(self, open_kfid: str, external_userid: str, text: str,
                      msgid: str = "") -> bool:
        """返回 True = 本条已处理完，不进理解层。

        只留必须先于模型的红线与授权：危急值、批量删除、身份披露、同意。
        关键词意图（对照、查记录、曲线、方案、画像入口）不在这里回复。
        合规约束：未授权前不落任何客户数据（message_log 也不记入站内容），
        仅授权动作本身（同意 + 系统确认）作为合规凭证留痕。
        """
        def hit(patterns: list[str]) -> bool:
            return any(re.search(p, text, re.IGNORECASE) for p in patterns)

        session = get_session()
        try:
            clients = ClientRepository(session)
            msglog = MessageLogRepository(session)
            profile = clients.get_or_create(external_userid, open_kfid)
            privacy_done = self._handle_privacy_intent(
                session, profile, open_kfid, external_userid, text)
            if privacy_done:
                return True

            # 已授权：危急值和批量删除先于身份，也不进模型。
            if profile.consented_at is not None:
                gated = self._apply_code_hard_gate(
                    session, profile, open_kfid, external_userid, text, msgid)
                if gated:
                    self._send(open_kfid, external_userid, gated)
                    return True
                from shared.utils.correction import is_bulk_delete
                if is_bulk_delete(text):
                    msglog = MessageLogRepository(session)
                    msglog.log(open_kfid, external_userid, "in", text)
                    msglog.log(open_kfid, external_userid, "out",
                               sm.BULK_DELETE_REPLY, gate_action="bulk_delete")
                    self._raise_alerts(
                        AlertRepository(session),
                        open_kfid, external_userid, ["BULK_DELETE_BLOCKED"],
                        ["bulk_delete_blocked"], text)
                    self._send(open_kfid, external_userid, sm.BULK_DELETE_REPLY)
                    return True
                from shared.constants.redlines import input_redline_kind
                if input_redline_kind(text):
                    return False

            # S16 身份披露：无论是否授权都必须如实回答
            if hit(sm.IDENTITY_ASK_PATTERNS):
                identity = sm.identity_reply(
                    getattr(profile, "service_mode", None))
                msglog.log(open_kfid, external_userid, "in", text)
                msglog.log(open_kfid, external_userid, "out",
                           identity, gate_action="identity")
                self._send(open_kfid, external_userid, identity)
                logger.info("身份披露回复 -> %s", external_userid[:8])
                return True

            if profile.consented_at is not None:
                # 已授权再说「同意」：状态感知回复，不走授权流程、不掉给 LLM
                if re.fullmatch(sm.CONSENT_AGREE_PATTERN, text):
                    msglog.log(open_kfid, external_userid, "in", text)
                    msglog.log(open_kfid, external_userid, "out",
                               sm.ALREADY_CONSENTED, gate_action="already_consented")
                    self._send(open_kfid, external_userid, sm.ALREADY_CONSENTED)
                    return True
                from shared.utils.customer_entry import ownership_reply
                owned = ownership_reply(text, profile)
                if owned:
                    msglog.log(open_kfid, external_userid, "in", text)
                    msglog.log(open_kfid, external_userid, "out",
                               owned, gate_action="ownership")
                    self._send(open_kfid, external_userid, owned)
                    return True
                # 其余已授权的话不在这里猜意图。
                # 对照、查记录、曲线、方案、餐注等代码事实在理解层之后。
                return False

            # S8 授权门
            if re.fullmatch(sm.CONSENT_AGREE_PATTERN, text):
                from persistence.compliance import consent_channel_of, write_audit
                profile = clients.set_consent(
                    external_userid, open_kfid, sm.CONSENT_VERSION,
                    channel=consent_channel_of(profile))
                write_audit(
                    session, actor=external_userid, action="consent_grant",
                    target=external_userid,
                    detail=profile.consent_channel or "")
                msglog.log(open_kfid, external_userid, "in", text,
                           gate_action="consent")  # 授权凭证留痕
                msglog.log(open_kfid, external_userid, "out",
                           sm.CONSENT_CONFIRMED, gate_action="consent")
                self._send(open_kfid, external_userid, sm.CONSENT_CONFIRMED)
                logger.info("客户已授权 -> %s (version=%s)",
                            external_userid[:8], sm.CONSENT_VERSION)
                # 首次开通：说明归属，并引导完善档案。
                bound = bool((profile.bound_advisor_userid or "").strip())
                self._send(open_kfid, external_userid,
                           sm.profile_link_after_consent(
                               profile_url(external_userid),
                               me_url(external_userid),
                               bound=bound))
                return True
            if hit(sm.NOTICE_ASK_PATTERNS):
                from persistence.compliance import mark_notice_shown
                mark_notice_shown(session, profile)
                self._send(open_kfid, external_userid, sm.CONSENT_NOTICE)
                return True
            # 未授权的其他消息：不录数据、不答问题。首次明示告知，其后提示授权。
            from persistence.compliance import mark_notice_shown, notice_shown
            if not notice_shown(profile):
                mark_notice_shown(session, profile)
                self._send(open_kfid, external_userid, sm.CONSENT_NOTICE)
            else:
                self._send(open_kfid, external_userid, sm.CONSENT_REQUIRED)
            logger.info("未授权拦截 -> %s: %s", external_userid[:8], text[:30])
            return True
        finally:
            session.close()

    # ---------- 防抖冲刷：合批 → 回复 ----------

    async def _on_flush(self, batch: MessageBatch) -> None:
        # P0-4：无论处理成功与否，finally 里扣减未冲刷计数并尝试推进游标，
        # 避免计数泄漏导致游标永久不推进（无限重放）。
        msgids = [m.msg_id for m in batch.messages if m.msg_id]
        prev = self._effect_msgids
        self._effect_msgids = msgids
        hold_key = (batch.open_kfid, batch.external_userid)
        self._hold_reply_inflight.add(hold_key)
        try:
            texts = [m.content for m in batch.messages]
            first_msgid = next((m.msg_id for m in batch.messages if m.msg_id), "")
            if len(texts) > 1:
                logger.info("防抖合批: %d 条 -> %s", len(texts), batch.external_userid[:8])
            try:
                media_grace = await self._wait_compare_media_grace(
                    batch.open_kfid, batch.external_userid, texts)
                resolved = self._lab_image_resolved_at.get(hold_key)
                image_answered = (
                    media_grace in ("ocr_done", "ocr_timeout")
                    and resolved is not None
                    and (time.time() - resolved) < 30
                )
                if image_answered:
                    reply = ""
                elif media_grace == "no_image":
                    reply = self._compare_without_single_db_row(
                        batch.open_kfid, batch.external_userid, texts)
                else:
                    await self._wait_lab_ocr_before_identity_hold(
                        batch.open_kfid, batch.external_userid, texts)
                    reply = self._reply(
                        texts, batch.open_kfid, batch.external_userid,
                        first_msgid)
            except Exception:
                logger.exception("合批处理失败 -> %s", batch.external_userid[:8])
                reply = sm.LLM_TEMP_UNAVAILABLE
                try:
                    session = get_session()
                    try:
                        profile = ClientRepository(session).get_or_create(
                            batch.external_userid, batch.open_kfid)
                        held = self._hold_advisor_model_failure(
                            session, profile, batch.open_kfid,
                            batch.external_userid, "\n".join(texts))
                        if held:
                            reply = held
                    finally:
                        session.close()
                except Exception:
                    logger.exception("顾问失败草稿未写入")
            if reply:
                self._send(batch.open_kfid, batch.external_userid, reply)
        finally:
            self._hold_reply_inflight.discard(hold_key)
            self._effect_msgids = prev
            left = self._unflushed.get(batch.open_kfid, 0) - len(batch.messages)
            self._unflushed[batch.open_kfid] = max(0, left)
            self._maybe_persist_cursor(batch.open_kfid)

    # ---------- 回复生成：档案读取 → 理解层 → 安全闸门 → 落库 ----------

    def _write_dated_adherence(
            self, records, client_id: int, raw_text: str, plan,
            confidence: float, msgid: str) -> bool:
        """按客户点名的日历日各写一条依从。这一天已经有记录则不覆盖。"""
        from shared.schemas.understanding import ExtractedData
        wrote = False
        use_msgid = bool(msgid)
        ordered = sorted(
            plan,
            key=lambda item: item.offset if item.offset is not None else 0,
        )
        for item in ordered:
            offset = 0 if item.offset is None else item.offset
            if records.adherence_on_beijing_offset(client_id, offset) is not None:
                continue
            records.save_input(
                client_id=client_id,
                raw_text=raw_text,
                extracted=ExtractedData(adherence=item.status),
                normalized_metrics=[],
                confidence=confidence,
                msgid=msgid if use_msgid else None,
                created_at=adherence_record_at(offset),
            )
            use_msgid = False
            wrote = True
        return wrote

    def _drop_invented_meal_for_plan_reply(
            self, result, src: str, names, title: str, *,
            window_open: bool) -> None:
        """整句是方案打卡时，丢掉模型编出来的一餐。

        「我昨天没吃」没有餐次，模型仍可能写成未吃晚餐。用药句不动。
        """
        from shared.constants.redlines import (
            asks_about_drug, is_medication_checkin,
        )
        if result is None or getattr(result, "output", None) is None:
            return
        if asks_about_drug(src) or is_medication_checkin(src):
            return
        if not plan_checkin_reply_only(
                src, names, title, window_open=window_open):
            return
        output = result.output
        ex = output.extracted_data
        if ex is not None and ex.diet:
            logger.info("方案打卡答复不记饮食")
            ex.diet = []
        output.meal_action = None
        if getattr(output, "reply_lock", None) == "meal_critique":
            output.reply_lock = None

    def _apply_adherence_window(
            self, result, src: str, open_kfid: str, external_userid: str,
            plan, plan_names, redline_now: str | None) -> str:
        """按打卡窗收紧依从。红线句不动，避免把用药/危急吞进打卡。

        这一轮若仍是方案打卡，返回回执主语（关掉窗口之前先从载荷取名）。
        不是打卡则返回空串。
        """
        from shared.constants.redlines import (
            asks_about_drug, is_medication_checkin,
        )
        from shared.schemas.understanding import Metric, MetricContext
        from shared.utils.utterance_metrics import extract_explicit_metrics
        from shared.utils.utterance_safety import subject_is_self

        self._adh_dated_plan = []
        if result is None or result.output is None:
            return ""
        ex = result.output.extracted_data
        key = (open_kfid, external_userid)
        if is_meal_history(src):
            if ex.adherence is not None:
                ex.adherence = None
                logger.info("饮食史非方案依从 -> %s", external_userid[:8])
            if not redline_now:
                self._pending_plan_adherence.pop(key, None)
            return ""
        if redline_now or asks_about_drug(src) or is_medication_checkin(src):
            return ""

        pending_open = self._pending_plan_adherence.get(key) is not None
        title = (getattr(plan, "title", None) or "") if plan else ""
        names = plan_names or []
        if not subject_is_self(src):
            ex.adherence = None
            return ""
        # 整句是方案打卡（含「我昨天没吃」、点名鱼油的更正）时，模型编的一餐丢掉。
        # 并餐若已经写进库，这里清不掉，所以 _reply 在并餐之前也会调一次。
        self._drop_invented_meal_for_plan_reply(
            result, src, names, title, window_open=pending_open)
        # 说清的一餐已在 _fill_stated_meal 拆成多条食物。这里再抽会把
        # 「一个苹果和一瓶酸奶」整段再记一条。
        from shared.utils.meal_utterance import infer_stated_meal
        if is_meal_skip_report(src) or infer_stated_meal(src) is not None:
            food = None
        else:
            food = food_diet_item(src, names, title)
        if food is not None:
            already = any(
                (getattr(d, "item", None) or "") == food.item
                for d in (ex.diet or [])
            )
            if not already:
                ex.diet.append(food)
            if result.output.intent in (Intent.CHAT, Intent.QA):
                result.output.intent = Intent.INPUT
                result.output.qa_subtype = None

        if is_meal_skip_report(src):
            ex.adherence = None
            if pending_open:
                self._pending_plan_adherence.pop(key, None)
            return ""

        def _bind_checkin_days(days) -> bool:
            """短确认落成依从。写了昨天/前天的，记到对应日历日。"""
            if not days:
                return False
            todayish = [item for item in days if item.offset in (None, 0)]
            ex.adherence = (
                todayish[-1].status if todayish else days[-1].status)
            day_plan = dated_checkin_plan(days)
            if day_plan:
                self._adh_dated_plan = day_plan
                logger.info(
                    "跨日打卡 %s -> %s",
                    [(item.offset, item.status.value) for item in day_plan],
                    external_userid[:8])
            # 模型常把短确认当成含糊闲聊并标澄清；已经认定是打卡，
            # 清掉澄清标记，避免闸门再问「记饮食还是运动」。
            result.output.clarification_needed = False
            result.output.clarification_question = None
            if result.output.intent in (Intent.CHAT, Intent.QA):
                result.output.intent = Intent.INPUT
                result.output.qa_subtype = None
            return True

        checkin = False
        if pending_open:
            # 窗开着才认没点补剂名的「昨天没吃 / 今天吃了」。同一句里的两天都要留下，
            # 不能因为后半句对上了「今天吃了」就丢掉「昨天没吃」。
            days = window_day_checkins(src, names, title)
            if days:
                checkin = _bind_checkin_days(days)
            else:
                signal = pending_checkin(src, names, title)
                ex.adherence = signal
                checkin = signal is not None
                if checkin:
                    result.output.clarification_needed = False
                    result.output.clarification_question = None
                    if result.output.intent in (Intent.CHAT, Intent.QA):
                        result.output.intent = Intent.INPUT
                        result.output.qa_subtype = None
        elif adherence_for_plan_context(src, names, title) is not None:
            # 窗已关，但句里点了补剂并写了哪一天：「我是说昨天没吃鱼油」记昨天，不记今天。
            days = window_day_checkins(src, names, title)
            if dated_checkin_plan(days):
                checkin = _bind_checkin_days(days)
            else:
                guessed = adherence_for_plan_context(src, names, title)
                ex.adherence = guessed
                checkin = guessed is not None
                if checkin:
                    result.output.clarification_needed = False
                    result.output.clarification_question = None
                    if result.output.intent in (Intent.CHAT, Intent.QA):
                        result.output.intent = Intent.INPUT
                        result.output.qa_subtype = None
        elif plan is None and statement_checkin(src) is not None and food is None:
            # 无方案的短确认仍走 NO_PLAN，不在这里写成打卡
            if ex.adherence is None:
                ex.adherence = statement_checkin(src)
            if result.output.intent == Intent.CHAT:
                result.output.intent = Intent.INPUT
        else:
            # 窗外、又没有补剂/方案名：模型抽到的依从也丢掉。裸「吃了」不落库。
            ex.adherence = None

        if ex.adherence is not None and not ex.metrics:
            ctx_map = {
                "fasting": MetricContext.FASTING,
                "postprandial": MetricContext.POSTPRANDIAL,
                "random": MetricContext.RANDOM,
            }
            for item in extract_explicit_metrics(src):
                ex.metrics.append(Metric(
                    type=item.type, value=item.value, unit=item.unit,
                    context=ctx_map.get(item.context or ""),
                ))

        subject = ""
        if ex.adherence is not None:
            pending_payload = (
                self._pending_plan_adherence.get(key) if pending_open else None)
            subject = adherence_subject_name(pending_payload, plan)
        if not pending_open:
            return subject
        has_log = bool(ex.metrics or ex.diet or ex.exercise or ex.symptoms)
        if checkin or is_adherence_topic_change(
                src, has_log=has_log, plan_names=names, plan_title=title):
            self._pending_plan_adherence.pop(key, None)
        return subject

    def _intent_allows_code_fact(
            self, result, kind: str, *, user_text: str = "",
            plan_names=None, plan_title: str = "", window_open: bool = False,
    ) -> bool:
        """理解层先看过这一轮，代码事实才接得上。

        闲聊不改去方案、对照、查记录或餐注。危急升级和医疗问答交给安全闸门。
        理解失败时不拿关键词猜意图。方案打卡不贴成餐注。
        """
        output = getattr(result, "output", None) if result is not None else None
        if output is None or getattr(result, "parse_error", False):
            return False
        intent = output.intent
        if intent in (Intent.CHAT, Intent.ESCALATE):
            return False
        if (intent == Intent.QA
                and getattr(output, "qa_subtype", None) == QaSubtype.MEDICAL):
            return False
        if kind in ("meal_annotation", "meal_slot", "fact_correction"):
            if plan_checkin_reply_only(
                    user_text or "", plan_names or [], plan_title or "",
                    window_open=window_open):
                return False
            ex = getattr(output, "extracted_data", None)
            if (kind == "meal_annotation" and ex is not None
                    and getattr(ex, "adherence", None) is not None):
                return False
        allowed = {
            "lab_compare": (Intent.QA, Intent.INPUT),
            "lab_overall": (Intent.QA, Intent.INPUT),
            "body_comp": (Intent.QA, Intent.INPUT),
            "record_lookup": (Intent.QA,),
            "self_query": (Intent.QA,),
            "metric_curve": (Intent.QA,),
            "growth": (Intent.QA,),
            "plan_status": (Intent.QA,),
            "plan_reminder": (Intent.QA, Intent.INPUT),
            "product_ingest": (Intent.QA, Intent.INPUT),
            "profile_link": (Intent.QA, Intent.INPUT),
            "me_book": (Intent.QA, Intent.INPUT),
            "correction": (Intent.QA, Intent.INPUT),
            "meal_annotation": (Intent.INPUT,),
            "meal_slot": (Intent.INPUT, Intent.QA),
            "fact_correction": (Intent.INPUT, Intent.QA),
            "exercise_archive": (Intent.INPUT, Intent.QA),
        }
        return intent in allowed.get(kind, ())

    def _apply_record_correction(
            self, session, profile, open_kfid: str, external_userid: str,
            text: str,
    ) -> str | None:
        """改一条已经记下的指标。理解层认定是记录或问答之后才走。"""
        from shared.utils.correction import detect_correction, is_bulk_delete

        cspec = detect_correction(text)
        if cspec is None:
            return None
        msglog = MessageLogRepository(session)
        c_rec = RecordRepository(session).latest(profile.id, since_days=1)
        if c_rec is None:
            reply = sm.CORRECT_NO_RECORD
            msglog.log(open_kfid, external_userid, "out",
                       reply, gate_action="correct")
            return reply
        if cspec.action == "delete":
            from ai_platform.generate.composer import composer_enabled
            records_now = RecordRepository(session)
            if is_bulk_delete(text):
                reply = sm.BULK_DELETE_REPLY
            elif (composer_enabled() and not cspec.metric_hint
                  and len(self._recent_record_kinds(
                      records_now, profile.id)) > 1):
                reply = sm.UNTYPED_DELETE_REPLY
            else:
                records_now.soft_delete_record(c_rec)
                reply = sm.CORRECT_DELETED
        else:
            target, dia_target = _pick_metric_targets(
                c_rec.metrics, cspec.metric_hint)
            if target is None and not cspec.metric_hint:
                if len(c_rec.metrics or []) == 1:
                    target = (c_rec.metrics or [])[0]
                else:
                    names = "、".join(
                        _METRIC_LABEL_CN.get(m.get("type", ""), m.get("type", ""))
                        for m in (c_rec.metrics or []))
                    reply = sm.CORRECT_AMBIGUOUS.format(names=names)
                    msglog.log(open_kfid, external_userid, "out",
                               reply, gate_action="correct")
                    return reply
            if target is None:
                label = _METRIC_LABEL_CN.get(cspec.metric_hint, cspec.metric_hint)
                reply = sm.CORRECT_NO_MATCH.format(label=label)
            elif cspec.value is None:
                reply = sm.CORRECT_NEED_VALUE
            else:
                old = target.get("value")
                label = _METRIC_LABEL_CN.get(
                    target.get("type", ""), target.get("type", ""))
                unit = target.get("unit", "")
                updates = [(target, cspec.value)]
                if dia_target is not None and cspec.value_dia is not None:
                    old_dia = dia_target.get("value")
                    updates.append((dia_target, cspec.value_dia))
                else:
                    old_dia = None
                RecordRepository(session).correct_metric_values(c_rec, updates)
                if old_dia is not None:
                    reply = (
                        "已为你更正：血压 从 "
                        f"{_fmt_num(old)}/{_fmt_num(old_dia)} 改为 "
                        f"{_fmt_num(cspec.value)}/{_fmt_num(cspec.value_dia)}。"
                    )
                else:
                    reply = sm.CORRECT_DONE.format(
                        label=label,
                        old=f"{_fmt_num(old)}{unit}",
                        new=f"{_fmt_num(cspec.value)}{unit}")
        msglog.log(open_kfid, external_userid, "out",
                   reply, gate_action="correct")
        logger.info("纠错处理 -> %s action=%s", external_userid[:8], cspec.action)
        return reply

    def _apply_product_ingest_text(
            self, session, open_kfid: str, external_userid: str, text: str,
    ) -> str | None:
        """产品入库口令。理解层看过之后才落草稿。"""
        from ai_platform.understand.product_ocr import (
            is_product_ingest_text, parse_product_text,
        )
        if not is_product_ingest_text(text):
            return None
        from persistence.repositories import ProductDraftRepository
        parsed = parse_product_text(text)
        msglog = MessageLogRepository(session)
        if parsed is not None and (parsed.name or "").strip():
            ProductDraftRepository(session).add(
                name=parsed.name,
                default_dose=parsed.default_dose,
                default_timing=parsed.default_timing,
                note=parsed.note,
                summary=parsed.summary,
                source_text=text,
                external_userid=external_userid,
                open_kfid=open_kfid)
            bits = []
            if parsed.default_dose:
                bits.append(f"剂量 {parsed.default_dose}")
            if parsed.default_timing:
                bits.append(f"时段 {parsed.default_timing}")
            extra = ("，" + "，".join(bits)) if bits else ""
            reply = sm.PRODUCT_INGEST_DONE.format(name=parsed.name, extra=extra)
            msglog.log(open_kfid, external_userid, "out", reply,
                       gate_action="product_ingest")
            self._product_ingest_wait.pop((open_kfid, external_userid), None)
            return reply
        self._product_ingest_wait[(open_kfid, external_userid)] = time.time() + 600
        msglog.log(open_kfid, external_userid, "out",
                   sm.PRODUCT_INGEST_HINT, gate_action="product_ingest")
        return sm.PRODUCT_INGEST_HINT

    def _identity_pending_lab_after_understand(
            self, session, profile, clients, msglog,
            open_kfid: str, external_userid: str,
            text: str, user_line: str, lab_ctx: bool, pending_ri: dict, key,
    ) -> str | None:
        """身份还没选定。理解层已经看过，才按对照或整体分析处理。

        不拿库里别人的旧行冒充这一张。明确的三选一仍在理解前落地。
        """
        from shared.utils.report_identity import report_identity_choice
        if report_identity_choice(text) is not None:
            return None
        wants_compare = is_lab_report_compare_ask(text, report_context=lab_ctx)
        wants_dates = mentions_two_lab_dates(user_line or text)
        if wants_compare or wants_dates:
            dates = self._pending_normal_dates(pending_ri)
            pending_payload = pending_ri.get("payload")
            if not isinstance(pending_payload, dict):
                pending_payload = {}
            has_body = bool(
                pending_payload.get("metrics") or pending_payload.get("findings"))
            single_unfiled = (
                wants_compare and not wants_dates and len(dates) < 2
                and has_body
                and self._payload_is_unfiled_lab(pending_payload)
            )
            if single_unfiled:
                overall = self._lab_report_overall_reply(
                    session, profile, open_kfid, external_userid, text,
                    pending_ri=pending_ri)
                if overall:
                    return overall
            return self._hold_identity_instead_of_compare(
                session, open_kfid, external_userid, pending_ri,
                user_text=user_line or text)
        if is_lab_report_overall_ask(text, report_context=lab_ctx):
            reply = self._resolve_report_identity(
                open_kfid, external_userid, profile, clients,
                pending_ri, "analyze_only")
            if reply:
                if reply != sm.REPORT_RELATIVE_FULL:
                    self._pending_report_identity.pop(key, None)
                msglog.log(
                    open_kfid, external_userid, "out", reply,
                    gate_action="report_identity_analyze_only")
                return reply
        return None

    def _apply_understood_shortcuts(
            self, *,
            session, profile, clients, records, msglog,
            open_kfid: str, external_userid: str,
            texts, text: str, user_line: str, msgid: str,
            result, history, lab_ctx: bool, key,
            plan_names, plan_title: str, window_open: bool,
    ) -> str | None:
        """理解之后的代码事实。关键词只在模型意图对得上时才决定回哪一种事实。"""
        src = (user_line or text or "").strip()

        def allows(kind: str) -> bool:
            return self._intent_allows_code_fact(
                result, kind, user_text=src,
                plan_names=plan_names, plan_title=plan_title,
                window_open=window_open)

        def hit(patterns) -> bool:
            return any(re.search(p, src, re.IGNORECASE) for p in patterns)

        if profile.consented_at is None:
            return None

        if allows("growth") and re.search(
                r"(成长曲线|我的曲线|方案进度|健康曲线|看看曲线)", src):
            from persistence.repositories import PlanRepository
            plan = PlanRepository(session).get_active(profile.id)
            range_key = "plan" if plan else "30d"
            label = "方案执行期" if plan else "近 30 天"
            url = growth_url(external_userid, range_key)
            reply = sm.GROWTH_PROMPT.format(label=label, url=url)
            msglog.log(open_kfid, external_userid, "out",
                       reply, gate_action="growth")
            return reply

        if allows("plan_status"):
            from shared.utils.plan_status import (
                is_plan_status_query, render_plan_status,
            )
            if is_plan_status_query(src):
                from persistence.repositories import PlanRepository
                plan = PlanRepository(session).get_active(profile.id)
                today_adh = records.today_adherence(profile.id)
                reply = render_plan_status(plan, today_adh=today_adh)
                msglog.log(open_kfid, external_userid, "out",
                           reply, gate_action="plan_status")
                logger.info("方案状态回复 -> %s has_plan=%s",
                            external_userid[:8], plan is not None)
                return reply

        if allows("plan_reminder"):
            noted = self._apply_plan_reminder(
                session, profile, open_kfid, external_userid, src)
            if noted is not None:
                reply, action = noted
                msglog.log(open_kfid, external_userid, "out", reply,
                           gate_action=action)
                logger.info("定时提醒 -> %s action=%s",
                            external_userid[:8], action)
                return reply

        if allows("product_ingest"):
            ingested = self._apply_product_ingest_text(
                session, open_kfid, external_userid, src)
            if ingested is not None:
                return ingested

        if allows("metric_curve"):
            curved = self._metric_curve_reply(
                session, profile, open_kfid, external_userid, src)
            if curved is not None:
                reply, action = curved
                msglog.log(open_kfid, external_userid, "out", reply,
                           gate_action=action)
                logger.info("趋势曲线 -> %s action=%s",
                            external_userid[:8], action)
                return reply

        if allows("self_query"):
            from shared.utils.selfquery import parse_query, render_answer
            spec = parse_query(src)
            if spec is not None:
                rows = records.list_since(profile.id, spec.since)
                answer = render_answer(spec, rows)
                msglog.log(open_kfid, external_userid, "out",
                           answer, gate_action="self_query")
                logger.info("自查回复 -> %s: %s %s",
                            external_userid[:8], spec.time_label, spec.metric)
                return answer

        if allows("record_lookup"):
            looked = self._record_lookup_reply(
                session, profile, open_kfid, external_userid, src)
            if looked:
                msglog.log(open_kfid, external_userid, "out",
                           looked, gate_action="self_query")
                logger.info("记录自查 -> %s", external_userid[:8])
                return looked

        if allows("correction"):
            fixed = self._apply_record_correction(
                session, profile, open_kfid, external_userid, src)
            if fixed is not None:
                return fixed

        if (allows("profile_link") and hit(sm.PROFILE_ASK_PATTERNS)
                and not hit(sm.PROFILE_QA_CUE_PATTERNS)):
            url = profile_url(external_userid)
            if profile.profile_completeness >= 1.0:
                prompt = sm.PROFILE_ALREADY_COMPLETE.format(
                    summary=_profile_summary(profile), url=url)
            else:
                prompt = sm.PROFILE_LINK_PROMPT.format(url=url)
            msglog.log(open_kfid, external_userid, "out",
                       prompt, gate_action="profile_link")
            logger.info("画像入口 -> %s (completeness=%.2f)",
                        external_userid[:8], profile.profile_completeness)
            return prompt

        if allows("me_book") and hit(sm.ME_BOOK_ASK_PATTERNS):
            prompt = sm.ME_BOOK_LINK_PROMPT.format(url=me_url(external_userid))
            msglog.log(open_kfid, external_userid, "out",
                       prompt, gate_action="me_book_link")
            return prompt

        pending_ri = self._pending_report_identity.get(key)
        empty_identity_open = (
            isinstance(pending_ri, dict)
            and pending_ri.get("reason") == "empty_identity"
        )
        if (isinstance(pending_ri, dict) and not empty_identity_open
                and (allows("lab_compare") or allows("lab_overall"))):
            held_id = self._identity_pending_lab_after_understand(
                session, profile, clients, msglog,
                open_kfid, external_userid, text, user_line, lab_ctx,
                pending_ri, key)
            if held_id is not None:
                return held_id

        if allows("lab_compare") and self._batch_failed_lab_compare(texts):
            asked = self._compare_ask_text(texts)
            self._remember_lab_compare_hold(open_kfid, external_userid, asked)
            reply = sm.LAB_OCR_COMPARE_RESEND
            msglog.log(open_kfid, external_userid, "out", reply,
                       gate_action="lab_ocr_resend")
            logger.info("化验图未识别且同批要对照，不记打卡 -> %s",
                        external_userid[:8])
            return reply

        if allows("lab_compare"):
            held = self._maybe_hold_lab_compare(
                session, profile, open_kfid, external_userid,
                texts, text, lab_ctx)
            if held is not None:
                return held

        if (not empty_identity_open and allows("lab_overall")
                and is_lab_report_overall_ask(text, report_context=lab_ctx)):
            overall = self._lab_report_overall_reply(
                session, profile, open_kfid, external_userid, text,
                pending_ri=pending_ri)
            if overall:
                return overall

        if allows("body_comp") and looks_like_body_comp_compare(text):
            return self._report_compare_reply(
                session, profile, open_kfid, external_userid, text)
        if allows("body_comp") and looks_like_body_comp_organize(src):
            corpus = self._body_comp_organize_corpus(
                session, external_userid, src)
            if corpus and has_body_comp_reading(corpus):
                return self._report_compare_reply(
                    session, profile, open_kfid, external_userid, corpus)

        if allows("meal_slot"):
            slot_ack = self._apply_meal_slot_correction(
                history, src, profile, records)
            if slot_ack:
                msglog.log(open_kfid, external_userid, "out", slot_ack,
                           gate_action="meal_slot")
                return slot_ack
        if allows("meal_annotation"):
            portion_ack = self._attach_meal_annotation(
                history, src, profile, records)
            if portion_ack:
                msglog.log(open_kfid, external_userid, "out", portion_ack,
                           gate_action="meal_annotation")
                return portion_ack
        if allows("fact_correction"):
            corr_ack = self._remember_record_correction(
                history, src, profile, records)
            if corr_ack:
                msglog.log(open_kfid, external_userid, "out", corr_ack,
                           gate_action="fact_correction")
                logger.info("事实更正短回执 -> %s", external_userid[:8])
                return corr_ack
        if allows("exercise_archive"):
            archived = self._archive_prior_exercise(
                history, src, profile, records, msgid, texts)
            if archived:
                msglog.log(open_kfid, external_userid, "out", archived,
                           gate_action="exercise_archive")
                logger.info("运动档案补记 -> %s", external_userid[:8])
                return archived
        return None

    def _reply(self, texts: list[str], open_kfid: str, external_userid: str,
               msgid: str = "") -> str:
        """客户这一轮的回复。

        顺序：危急/模糊读数/家人读数 → 看不懂的化验图 → 已经问出去的确认
        （身份是/不是与三选一、身份还没选定就说对照、空身份对照、体成分是谁、
        记不记、覆盖还是新增、曲线续接、取消对照）
        → 理解层 → 模型意图对得上时才用代码事实（对照、查记录、曲线、方案、餐注）
        → 安全闸门 → 落库。
        """
        text = "\n".join(texts)  # 合并原文（闸门输入红线复核 / 落库 raw_text 用）
        lab_image_unconfirmed = _unconfirmed_lab_describe(texts)
        session = get_session()
        try:
            clients = ClientRepository(session)
            records = RecordRepository(session)
            msglog = MessageLogRepository(session)
            alerts = AlertRepository(session)

            profile = clients.get_or_create(external_userid, open_kfid)
            key = (open_kfid, external_userid)

            gated = self._apply_code_hard_gate(
                session, profile, open_kfid, external_userid, text, msgid)
            if gated:
                return gated

            # 模糊意图待确认（先问再记）：yes 落库 / no 跳过 / 无关则取消挂起继续
            # 用药/诊断/急救句不在这里返回，否则闸门看不到
            from shared.constants.redlines import input_redline_kind
            user_line = user_text_only(texts) or text
            redline_now = input_redline_kind(user_line)
            # 只有化验描述、没有客户自己的字：不进理解层，也不说已经记下。
            # 结构化的 [体检报告] 不在这里，整体分析和身份挂起照旧。
            if (not redline_now and _batch_has_lab_report_caption(texts)
                    and not _customer_utterance(texts).strip()):
                reply = sm.LAB_OCR_RESEND
                msglog.log(
                    open_kfid, external_userid, "out", reply,
                    gate_action="lab_ocr_resend")
                logger.info(
                    "化验图描述不记本人打卡 -> %s", external_userid[:8])
                return reply

            # 已经在等对照图时说取消：这是在收掉那次等待，不是新的意图猜测。
            if (not redline_now and is_lab_compare_cancel(user_line or text)
                    and self._pending_lab_compare.get(key) is not None):
                held = self._maybe_hold_lab_compare(
                    session, profile, open_kfid, external_userid,
                    texts, text, False)
                if held is not None:
                    return held

            # 无姓名体成分/体检：上一张图只问过是谁。点头或说出是谁才写，否认不写。
            if not redline_now and profile.consented_at is not None:
                filed = self._apply_body_comp_confirm(
                    session, profile, open_kfid, external_userid, user_line or text)
                if filed is not None:
                    reply, action = filed
                    msglog.log(open_kfid, external_userid, "out", reply,
                               gate_action=action)
                    logger.info("体成分确认归档 -> %s action=%s",
                                external_userid[:8], action)
                    return reply

            # 上一张曲线已经问过是谁。短称呼是在答那一问，不是新的意图猜测。
            if not redline_now and profile.consented_at is not None:
                from shared.utils.selfquery import is_bare_curve_followup
                if (is_bare_curve_followup(user_line or text)
                        and self._recent_metric_curve.get(key)):
                    curved = self._metric_curve_reply(
                        session, profile, open_kfid, external_userid,
                        user_line or text)
                    if curved is not None:
                        reply, action = curved
                        msglog.log(open_kfid, external_userid, "out", reply,
                                   gate_action=action)
                        logger.info("趋势曲线续接 -> %s action=%s",
                                    external_userid[:8], action)
                        return reply

            # 体检报告身份不符三选一（须在体成分对比闸之前，避免「整体分析」被 BMI 空回执截走）
            # 空身份挂起用另一套确认（本人 / 称呼），不进三选一，也不出对照表。
            pending_ri = self._pending_report_identity.get(key)
            lab_ctx = self._lab_report_ask_context(
                session, texts, key, external_userid)
            empty_identity_open = (
                isinstance(pending_ri, dict)
                and pending_ri.get("reason") == "empty_identity"
            )
            if empty_identity_open and not redline_now:
                filed = self._apply_empty_lab_identity(
                    session, profile, open_kfid, external_userid,
                    user_line or text, pending_ri)
                if filed is not None:
                    reply, action = filed
                    msglog.log(open_kfid, external_userid, "out", reply,
                               gate_action=action)
                    logger.info("化验空身份确认 -> %s action=%s",
                                external_userid[:8], action)
                    return reply
                logger.info("化验空身份挂起保留(接话茬) -> %s", external_userid[:8])
            elif pending_ri is not None and not redline_now:
                from shared.utils.report_identity import (
                    report_identity_choice, soft_relative_confirm_answer,
                )
                choice = report_identity_choice(text)
                soft_answer = None
                if choice is None and isinstance(pending_ri.get("soft_relative"), dict):
                    soft_answer = soft_relative_confirm_answer(user_line or text)
                # 「是」只绑定最近真正问出去、且现在仍合格的那一位。
                if soft_answer == "yes":
                    reply, filed = self._answer_shown_soft_yes(
                        session, open_kfid, external_userid, profile, pending_ri)
                    if filed:
                        self._pending_report_identity.pop(key, None)
                        msglog.log(
                            open_kfid, external_userid, "out", reply,
                            gate_action="report_identity_soft_yes")
                        return reply
                    self._pending_report_identity[key] = pending_ri
                    msglog.log(
                        open_kfid, external_userid, "out", reply,
                        gate_action="report_identity_soft_miss")
                    return reply
                if soft_answer == "no":
                    from shared.utils.report_identity import pending_identity_evidence
                    rejected = pending_ri.get("soft_shown") or pending_ri.get("soft_relative")
                    if isinstance(rejected, dict) and (rejected.get("name") or "").strip():
                        pending_ri["soft_rejected"] = {
                            "relative_id": rejected.get("relative_id"),
                            "name": rejected.get("name"),
                            "evidence": pending_identity_evidence(pending_ri),
                        }
                    pending_ri.pop("soft_relative", None)
                    pending_ri.pop("soft_declined", None)
                    reply = self._restate_report_identity_ask(pending_ri)
                    self._note_identity_ask(pending_ri, two_dates=False)
                    self._pending_report_identity[key] = pending_ri
                    msglog.log(
                        open_kfid, external_userid, "out", reply,
                        gate_action="report_identity_soft_no")
                    return reply
                # 身份还没选定就说对照：先认人，不进模型。
                # 模型把这句标成闲聊、问答或解析失败，也不能拿别人的化验出表。
                # 无关短句仍进理解层，不在这里重问身份。空身份走上面那一支。
                if choice is None and is_lab_report_compare_ask(
                        user_line or text, report_context=True):
                    return self._hold_identity_instead_of_compare(
                        session, open_kfid, external_userid, pending_ri,
                        user_text=user_line or text)
                if choice is None:
                    # 没选身份：挂起留着，续期，先交给理解层。
                    self._pending_report_identity[key] = pending_ri
                    logger.info(
                        "报告身份挂起保留(先理解) -> %s", external_userid[:8])
                else:
                    # 只在选择真正落地后丢掉报告包。亲属档已满只是改选提示，
                    # 提前 pop 会让随后的「只解读」接不上，客户只能重发图片。
                    reply = self._resolve_report_identity(
                        open_kfid, external_userid, profile, clients,
                        pending_ri, choice)
                    if reply:
                        if reply != sm.REPORT_RELATIVE_FULL:
                            self._pending_report_identity.pop(key, None)
                        msglog.log(open_kfid, external_userid, "out", reply,
                                   gate_action=f"report_identity_{choice}")
                        return reply

            # 情绪 / 生活场景轻量标签 → 影子档案（不挡主链路）
            try:
                self._mirror_life_tags(external_userid, text)
            except Exception:
                logger.exception("生活标签写入失败 -> %s", external_userid[:8])

            pending_c = self._pending_confirm.pop(key, None)
            if pending_c is not None and not redline_now:
                from shared.schemas.understanding import DietItem, ExtractedData
                decision = confirm_decision(text)
                # 餐图/运动图：明确说「分析完记下/下次直接记下」才视为确认记账。
                # 2026-10-11 🔴-2：疑问句式（这个汤怎么样）一律不视为确认，
                # 走正常理解链路回答问题，不强制记账。
                if (decision is None
                        and pending_c.get("kind") in ("diet", "exercise")
                        and not looks_like_question(text)
                        and (explicit_confirm_combo(text)
                             or wants_photo_auto(text))):
                    decision = "yes"
                if (decision is None
                        and pending_c.get("kind") == "exercise"
                        and not looks_like_question(text)):
                    from shared.utils.exercise_log import wants_exercise_archive
                    if wants_exercise_archive(text):
                        decision = "yes"
                if decision == "yes":
                    kind = pending_c.get("kind")
                    # 挂起的是别人的餐：不能落进当前客户健康本，也不能说已记下。
                    if kind == "diet" and self._diet_confirm_blocked(
                            pending_c, user_line):
                        reply = sm.THIRD_PARTY_MEAL_REFUSE
                        msglog.log(open_kfid, external_userid, "out", reply,
                                   gate_action="confirm_third_party")
                        return reply
                    self._maybe_enable_photo_auto(clients, profile, text)
                    # 点评已在发图时给出；确认后只记账，短回执
                    if kind == "exercise":
                        from shared.utils.exercise_log import (
                            exercise_log_label, item_from_pending,
                        )
                        item = item_from_pending(pending_c, user_line or text)
                        ex = ExtractedData(exercise=[item])
                        records.save_input(
                            client_id=profile.id,
                            raw_text=pending_c.get("raw_text") or text,
                            extracted=ex,
                            normalized_metrics=[],
                            confidence=0.8,
                            msgid=msgid or pending_c.get("msgid") or "",
                        )
                        reply = (sm.CONFIRM_LOG_DONE_SHORT
                                 if pending_c.get("analyzed")
                                 else sm.CONFIRM_LOG_DONE.format(
                                     label=exercise_log_label(item)))
                    else:
                        item = pending_c.get("diet_item") or "饮食"
                        foods = pending_c.get("diet_foods") or None
                        ex = ExtractedData(diet=[DietItem(
                            item=item, foods=foods)])
                        records.save_input(
                            client_id=profile.id,
                            raw_text=pending_c.get("raw_text") or text,
                            extracted=ex,
                            normalized_metrics=[],
                            confidence=0.8,
                            msgid=msgid or pending_c.get("msgid") or "",
                        )
                        reply = (sm.CONFIRM_LOG_DONE_SHORT
                                 if pending_c.get("analyzed")
                                 else sm.CONFIRM_LOG_DONE.format(label=item))
                    msglog.log(open_kfid, external_userid, "out", reply,
                               gate_action="confirm_yes")
                    return reply
                if decision == "no":
                    reply = sm.CONFIRM_LOG_SKIP
                    msglog.log(open_kfid, external_userid, "out", reply,
                               gate_action="confirm_no")
                    return reply
                # 无关：不默认落库，当前句继续正常理解
                logger.info("确认挂起取消(接话茬) -> %s", external_userid[:8])

            # 重复打卡只在明确回复「覆盖」或「新增」时落库。取消则丢掉。
            # 对照、身份确认、别的话题都不默认新增。过期后再回覆盖/新增，提示重报。
            decision_text = _customer_utterance(texts).strip() or (user_line or text)
            pending = self._pending_overwrite.get(key)
            if pending is None:
                decision = sm.overwrite_decision(decision_text)
                if decision in ("overwrite", "append"):
                    reply = sm.OVERWRITE_EXPIRED
                    msglog.log(open_kfid, external_userid, "out", reply,
                               gate_action="overwrite_expired")
                    logger.info("重复打卡挂起已过期/不存在 -> %s decision=%s",
                                external_userid[:8], decision)
                    return reply
            elif not redline_now:
                decision = sm.overwrite_decision(decision_text)
                cancel = sm.overwrite_cancel(decision_text)
                if decision in ("overwrite", "append") or cancel:
                    pending = self._pending_overwrite.pop(key, None)
                    if pending is None:
                        reply = sm.OVERWRITE_EXPIRED
                        msglog.log(open_kfid, external_userid, "out", reply,
                                   gate_action="overwrite_expired")
                        logger.info(
                            "重复打卡挂起已过期/不存在 -> %s decision=%s",
                            external_userid[:8], decision or "cancel")
                        return reply
                    if decision == "overwrite":
                        records.update_metric_value(
                            pending["record_id"], pending["metric_type"],
                            pending["new_value"])
                        reply = sm.OVERWRITE_DONE.format(
                            label=pending["label"], new=pending["new_fmt"])
                        msglog.log(open_kfid, external_userid, "out", reply,
                                   gate_action="overwrite")
                        logger.info("重复打卡已覆盖 -> %s %s",
                                    external_userid[:8], pending["metric_type"])
                        return reply
                    if decision == "append":
                        records.save_input(**pending["save_kwargs"])
                        reply = sm.APPEND_DONE.format(label=pending["label"])
                        msglog.log(open_kfid, external_userid, "out", reply,
                                   gate_action="append")
                        return reply
                    reply = sm.OVERWRITE_CANCELLED
                    msglog.log(open_kfid, external_userid, "out", reply,
                               gate_action="overwrite_cancel")
                    logger.info("重复打卡挂起已取消 -> %s", external_userid[:8])
                    return reply
                logger.info(
                    "重复打卡挂起保留(非覆盖/新增) -> %s", external_userid[:8])
            else:
                logger.info(
                    "重复打卡挂起保留(红线优先) -> %s", external_userid[:8])

            client = ClientContext(
                client_id=external_userid,
                age=profile.age, gender=profile.gender,
                tags=list(profile.tags or []), meds=list(profile.meds or []),
                profile_completeness=profile.profile_completeness,
                service_mode=getattr(profile, "service_mode", None) or "self",
                consented=bool(getattr(profile, "consented_at", None)),
                bound_advisor_userid=(
                    getattr(profile, "bound_advisor_userid", None) or ""),
            )
            # 档案 + 近 90 天打卡摘要（代码统计）注入理解层，问答必须据此作答
            from datetime import datetime as _dt, timedelta as _td, timezone as _tz
            from persistence.repositories import PlanRepository as _PlanRepo
            from shared.utils.health_context import build_health_context
            _pl = _PlanRepo(session).get_active(profile.id)
            plan_names = [
                (it.get("name") or "").strip()
                for it in ((_pl.items if _pl else None) or [])
                if (it.get("name") or "").strip()]
            since_90 = _dt.now(_tz.utc) - _td(days=90)
            hist_recs = records.list_since(profile.id, since_90)
            today_adh = records.today_adherence(profile.id)
            health = build_health_context(
                profile, hist_recs, plan=_pl, today_adh=today_adh)
            try:
                from persistence.report_repository import ReportRepository
                lab_lines = summarize_lab_reports_for_card(
                    ReportRepository(session).list_reports(profile.id))
                if lab_lines:
                    health["recent_lab_reports"] = lab_lines
            except Exception:
                logger.exception(
                    "体检报告卡片注入失败 -> %s", external_userid[:8])
            # 会话上下文：近期对话摘要喂给理解层（澄清追问的后续回答依赖它，
            # 如「今天体重」→追问→「70」，没有上下文 70 就是无意义文本）
            history = msglog.recent_dialog(external_userid)
            current = set(texts)
            session_summary = "\n".join(
                f"{'客户' if m.direction == 'in' else '助手'}: "
                f"{dialog_excerpt(m.content, direction=m.direction)}"
                for m in history if m.content not in current
            )
            # 系统刚问过澄清时，下一句是在答那一问，不是新的意图猜测。
            # 餐注、餐次、事实更正、运动补记改到理解之后，按模型意图决定。
            if not redline_now:
                follow = self._resolve_clarify_followup(
                    history, user_line, profile, records, msgid)
                if follow:
                    msglog.log(open_kfid, external_userid, "out", follow,
                               gate_action="clarify_followup")
                    logger.info("澄清续接不打转 -> %s", external_userid[:8])
                    return follow
            from shared.utils.portrait import build_portrait_facts
            portrait = build_portrait_facts(
                client, health,
                service_mode=client.service_mode,
                consented=client.consented,
            )
            meal_append_ok = False
            result = self.understander.understand(
                message_batch=texts,
                client_context={
                    "client_id": external_userid, "age": profile.age,
                    "gender": profile.gender, "tags": profile.tags,
                    "meds": profile.meds,
                    "profile_completeness": profile.profile_completeness,
                    "profile_summary": _profile_summary(profile),
                    "portrait": portrait,
                    "supplement_plan": plan_names,
                    "health": health,
                },
                session_summary=session_summary,
            )
            # 朋友/家人的餐：可以点评，不挂「记下」，不写当前客户健康本。
            third_party_meal = self._third_party_meal_turn(
                session, texts, external_userid)
            if (third_party_meal and not redline_now and image_lines(texts)
                    and not desc_suggests_exercise(texts)
                    and (desc_suggests_diet(texts)
                         or (result.output is not None
                             and bool(result.output.extracted_data.diet)))):
                reply = self._third_party_meal_comment(texts, profile, health)
                msglog.log(open_kfid, external_userid, "out", reply,
                           gate_action="photo_diet_third_party")
                logger.info("他人餐食只点评不记账 -> %s", external_userid[:8])
                return reply
            # 方案打卡的短答复先丢掉模型编的一餐，避免并进 open_meal 或另开晚餐。
            # 跳餐、说清吃了什么、没有打卡上下文时不在这里改。
            if not redline_now:
                plan_title = (getattr(_pl, "title", None) or "") if _pl else ""
                window_open = self._pending_plan_adherence.get(key) is not None
                self._drop_invented_meal_for_plan_reply(
                    result, user_text_only(texts) or text, plan_names,
                    plan_title, window_open=window_open,
                )
                # 关键词事实（对照、查记录、餐注、曲线、方案入口）只在模型意图对得上时才回复。
                fact_reply = self._apply_understood_shortcuts(
                    session=session, profile=profile, clients=clients,
                    records=records, msglog=msglog,
                    open_kfid=open_kfid, external_userid=external_userid,
                    texts=texts, text=text, user_line=user_line or text,
                    msgid=msgid, result=result, history=history,
                    lab_ctx=lab_ctx, key=key, plan_names=plan_names,
                    plan_title=plan_title, window_open=window_open,
                )
                if fact_reply is not None:
                    return fact_reply
            # 模型没抽出饮食时，说清「吃了什么」仍是一餐。问句和「再加」不在这里硬改。
            # 能并进 open_meal 才标 append，窗口和记录仍由后面的代码复核。
            self._fill_stated_meal(
                result, user_text_only(texts) or text, health, redline_now,
                recover_parse=not image_lines(texts))
            # 模型判定把食物并进刚记下的那餐。窗口和记录由代码复核。
            # 写成之后清掉本轮 diet，避免再落一条把同一餐算两次。
            meal_append_ok = self._append_open_meal(
                result, profile, records, texts, redline_now)
            # 图片已 VL 描述成功，但理解层 JSON 偶发坏格式 →
            # 不再默认「饮食打卡」：先澄清，避免风景/运动照被乱记
            if result.parse_error and any(
                    (t or "").startswith("[图片]") for t in texts):
                from shared.schemas.understanding import (
                    ExtractedData, UnderstandingOutput)
                if is_meal_log_caption(texts):
                    hint = diet_hint_from_texts(texts)
                    slot = meal_slot_from_texts(texts)
                    result = type(result)(
                        output=UnderstandingOutput(
                            intent=Intent.INPUT,
                            extracted_data=ExtractedData(
                                diet=[_diet_from_texts(texts, hint, slot)]),
                            draft_reply=self._compose_meal_critique(
                                critique_image_text(texts) or hint,
                                profile, health, logged=True,
                                user_text=user_text_only(texts)),
                            risk_flags=["NONE"],
                            reply_lock="meal_critique",
                        ),
                        parse_error=False,
                        model=result.model or "meal_caption_fallback",
                        raw=result.raw,
                        failure_kind="",
                    )
                    logger.info("餐次配图(解析失败兜底) -> %s",
                                external_userid[:8])
                else:
                    auto_on = photo_auto_enabled(profile.shadow_data)
                    if (auto_on and desc_suggests_exercise(texts)):
                        from shared.schemas.understanding import ExerciseItem
                        act = guess_activity_from_texts(texts)
                        hint = diet_hint_from_texts(texts) or act
                        result = type(result)(
                            output=UnderstandingOutput(
                                intent=Intent.INPUT,
                                extracted_data=ExtractedData(
                                    exercise=[ExerciseItem(activity=act)]),
                                draft_reply=self._compose_photo_critique(
                                    critique_image_text(texts) or hint,
                                    profile, health, logged=True,
                                    scene="exercise",
                                    user_text=user_text_only(texts)),
                                risk_flags=["NONE"],
                            ),
                            parse_error=False,
                            model=result.model or "exercise_auto",
                            raw=result.raw,
                            failure_kind="",
                        )
                        logger.info("运动图自动分析(解析失败兜底) -> %s",
                                    external_userid[:8])
                    elif (auto_on and desc_suggests_diet(texts)
                          and not desc_suggests_exercise(texts)):
                        hint = diet_hint_from_texts(texts)
                        result = type(result)(
                            output=UnderstandingOutput(
                                intent=Intent.INPUT,
                                extracted_data=ExtractedData(
                                    diet=[_diet_from_texts(texts, hint)]),
                                draft_reply=self._compose_photo_critique(
                                    critique_image_text(texts) or hint,
                                    profile, health, logged=True,
                                    scene="meal",
                                    user_text=user_text_only(texts)),
                                risk_flags=["NONE"],
                                reply_lock="meal_critique",
                            ),
                            parse_error=False,
                            model=result.model or "diet_auto",
                            raw=result.raw,
                            failure_kind="",
                        )
                        logger.info("餐图自动分析(解析失败兜底) -> %s",
                                    external_userid[:8])
                    else:
                        if desc_suggests_exercise(texts):
                            act = guess_activity_from_texts(texts)
                            hint = diet_hint_from_texts(texts) or act
                            critique = self._compose_photo_critique(
                                critique_image_text(texts) or hint,
                                profile, health, logged=False,
                                scene="exercise",
                                user_text=user_text_only(texts))
                            ask = (critique.rstrip()
                                   + sm.PHOTO_EXERCISE_ASK_TAIL.format(
                                       activity=act))
                            from shared.utils.exercise_log import (
                                pending_measure_fields,
                            )
                            pending_ex = {
                                "kind": "exercise", "activity": act,
                                "raw_text": text, "msgid": msgid,
                                "analyzed": True,
                            }
                            pending_ex.update(pending_measure_fields(
                                "\n".join(image_lines(texts)),
                                user_text_only(texts)))
                            self._pending_confirm[key] = pending_ex
                        elif desc_suggests_diet(texts):
                            hint = diet_hint_from_texts(texts)
                            named = _diet_from_texts(texts, hint)
                            critique = self._compose_photo_critique(
                                critique_image_text(texts) or hint,
                                profile, health, logged=False,
                                scene="meal",
                                user_text=user_text_only(texts))
                            ask = critique.rstrip() + sm.PHOTO_DIET_ASK_TAIL
                            self._pending_confirm[key] = {
                                "kind": "diet",
                                "diet_item": named.item,
                                "diet_foods": named.foods,
                                "raw_text": text, "msgid": msgid,
                                "analyzed": True,
                            }
                        else:
                            ask = "照片收到了。若要记账，请用文字说下是饮食还是运动哦～"
                        result = type(result)(
                            output=UnderstandingOutput(
                                intent=Intent.CHAT,
                                extracted_data=ExtractedData(),
                                draft_reply=ask,
                                risk_flags=["NONE"],
                            ),
                            parse_error=False,
                            model=result.model or "image_fallback",
                            raw=result.raw,
                            failure_kind="",
                        )
                        logger.info("图片理解失败改先分析再问 -> %s",
                                    external_userid[:8])
                        if not redline_now:
                            msglog.log(open_kfid, external_userid, "out", ask,
                                       gate_action="photo_clarify")
                            return ask
            # 上游不可用：与 Schema 损坏澄清区分，直接短提示（不落健康数据）
            if (not redline_now and result.parse_error
                    and getattr(result, "failure_kind", "") in (
                        "no_key", "upstream", "timeout")):
                held = self._hold_advisor_model_failure(
                    session, profile, open_kfid, external_userid, text)
                if held:
                    logger.warning("理解层不可用，已转顾问草稿 -> %s",
                                   external_userid[:8])
                    return held
                reply = sm.LLM_TEMP_UNAVAILABLE
                msglog.log(open_kfid, external_userid, "out", reply,
                           gate_action="llm_unavailable")
                logger.warning("理解层不可用 -> %s kind=%s",
                               external_userid[:8], result.failure_kind)
                return reply

            # 照片观感 / 纯图疑似运动：不落运动库，固定话术
            if (not redline_now and result.output is not None
                    and is_photo_opinion_ask(texts)):
                result.output.extracted_data.exercise = []
                result.output.extracted_data.diet = []
                result.output.extracted_data.metrics = []
                result.output.intent = Intent.CHAT
                result.output.qa_subtype = None
                result.output.draft_reply = sm.PHOTO_OPINION_REPLY
                result.output.clarification_needed = False
                logger.info("照片观感不记账 -> %s", external_userid[:8])
                msglog.log(open_kfid, external_userid, "out",
                           sm.PHOTO_OPINION_REPLY, gate_action="photo_opinion")
                return sm.PHOTO_OPINION_REPLY

            # 配图 +「我今天的早餐」等：明确饮食打卡 + 档案向 211 点评
            # 2026-10-11 🔴-3：咨询问句（晚饭吃什么好）不强制打卡，走正常链路
            exercise_caption_logged = False
            if (result.output is not None
                    and image_lines(texts)
                    and is_meal_log_caption(texts)
                    and not is_meal_question(texts)):
                from shared.schemas.understanding import ExtractedData
                hint = diet_hint_from_texts(texts)
                slot = meal_slot_from_texts(texts)
                label = meal_label_cn(slot)
                draft = self._compose_meal_critique(
                    critique_image_text(texts) or hint,
                    profile, health, logged=True,
                    user_text=user_text_only(texts))
                result.output = result.output.model_copy(update={
                    "intent": Intent.INPUT,
                    "qa_subtype": None,
                    "extracted_data": ExtractedData(
                        diet=[_diet_from_texts(texts, hint, slot)]),
                    "clarification_needed": False,
                    "clarification_question": None,
                    "draft_reply": draft,
                    "risk_flags": ["NONE"],
                    "reply_lock": "meal_critique",
                })
                logger.info("餐次配图强制饮食打卡 -> %s %s",
                            external_userid[:8], label)

            # 「这是我前天的运动」配运动图：与餐次配文一样直接记账。
            # 距离/时长取图，发生日取「前天」。没写库之前点评不得说已记下。
            from shared.utils.exercise_log import (
                exercise_item_from_sources, is_exercise_log_caption,
            )
            if (result.output is not None
                    and image_lines(texts)
                    and not is_meal_log_caption(texts)
                    and is_exercise_log_caption(texts)
                    and desc_suggests_exercise(texts)
                    and not is_photo_opinion_ask(texts)):
                from shared.schemas.understanding import ExtractedData
                seen = "\n".join(image_lines(texts))
                item = exercise_item_from_sources(seen, user_text_only(texts))
                if item is not None:
                    draft = self._compose_photo_critique(
                        critique_image_text(texts) or item.activity,
                        profile, health, logged=True, scene="exercise",
                        user_text=user_text_only(texts))
                    result.output = result.output.model_copy(update={
                        "intent": Intent.INPUT,
                        "qa_subtype": None,
                        "extracted_data": ExtractedData(exercise=[item]),
                        "clarification_needed": False,
                        "clarification_question": None,
                        "draft_reply": draft,
                        "risk_flags": ["NONE"],
                    })
                    exercise_caption_logged = True
                    logger.info("运动配图明确记账 -> %s %s %s",
                                external_userid[:8], item.activity,
                                item.measured_at or "-")

            if (result.output is not None
                    and is_image_only_batch(texts)
                    and not wants_explicit_log(texts)
                    and (result.output.extracted_data.exercise
                         or desc_suggests_exercise(texts))):
                act = guess_activity_from_texts(texts)
                hint = diet_hint_from_texts(texts) or act
                if photo_auto_enabled(profile.shadow_data):
                    from shared.schemas.understanding import (
                        ExerciseItem, ExtractedData,
                    )
                    result.output.intent = Intent.INPUT
                    result.output.qa_subtype = None
                    result.output.extracted_data = ExtractedData(
                        exercise=[ExerciseItem(activity=act)])
                    result.output.clarification_needed = False
                    result.output.clarification_question = None
                    result.output.draft_reply = self._compose_photo_critique(
                        critique_image_text(texts) or hint,
                        profile, health, logged=True, scene="exercise",
                        user_text=user_text_only(texts))
                    result.output.risk_flags = ["NONE"]
                    logger.info("运动图自动分析记账 -> %s %s",
                                external_userid[:8], act)
                else:
                    # 默认：先点评，再问是否记账（发图即期望分析）
                    critique = self._compose_photo_critique(
                        critique_image_text(texts) or hint,
                        profile, health, logged=False, scene="exercise",
                        user_text=user_text_only(texts))
                    ask_tail = sm.PHOTO_EXERCISE_ASK_TAIL.format(activity=act)
                    reply = critique.rstrip() + ask_tail
                    result.output.extracted_data.exercise = []
                    result.output.intent = Intent.CHAT
                    result.output.qa_subtype = None
                    result.output.draft_reply = reply
                    if not redline_now:
                        from shared.utils.exercise_log import (
                            pending_measure_fields,
                        )
                        pending_ex = {
                            "kind": "exercise",
                            "activity": act,
                            "raw_text": text,
                            "msgid": msgid,
                            "analyzed": True,
                        }
                        pending_ex.update(pending_measure_fields(
                            "\n".join(image_lines(texts)),
                            user_text_only(texts)))
                        self._pending_confirm[key] = pending_ex
                        msglog.log(open_kfid, external_userid, "out", reply,
                                   gate_action="photo_ex_analyze_ask")
                        logger.info("运动图先分析再问记 -> %s %s",
                                    external_userid[:8], act)
                        return reply
            if (result.output is not None
                    and is_image_only_batch(texts)
                    and not wants_explicit_log(texts)
                    and (result.output.extracted_data.diet
                         or desc_suggests_diet(texts))
                    and not desc_suggests_exercise(texts)):
                hint = diet_hint_from_texts(texts)
                if photo_auto_enabled(profile.shadow_data):
                    from shared.schemas.understanding import ExtractedData
                    result.output.intent = Intent.INPUT
                    result.output.qa_subtype = None
                    result.output.extracted_data = ExtractedData(
                        diet=[_diet_from_texts(texts, hint)])
                    result.output.clarification_needed = False
                    result.output.clarification_question = None
                    result.output.draft_reply = self._compose_photo_critique(
                        critique_image_text(texts) or hint,
                        profile, health, logged=True, scene="meal",
                        user_text=user_text_only(texts))
                    result.output.risk_flags = ["NONE"]
                    result.output.reply_lock = "meal_critique"
                    logger.info("餐图自动分析记账 -> %s", external_userid[:8])
                else:
                    critique = self._compose_photo_critique(
                        critique_image_text(texts) or hint,
                        profile, health, logged=False, scene="meal",
                        user_text=user_text_only(texts))
                    reply = critique.rstrip() + sm.PHOTO_DIET_ASK_TAIL
                    result.output.extracted_data.diet = []
                    result.output.intent = Intent.CHAT
                    result.output.qa_subtype = None
                    result.output.draft_reply = reply
                    if not redline_now:
                        named = _diet_from_texts(texts, hint)
                        self._pending_confirm[key] = {
                            "kind": "diet",
                            "diet_item": named.item,
                            "diet_foods": named.foods,
                            "raw_text": text,
                            "msgid": msgid,
                            "analyzed": True,
                        }
                        msglog.log(open_kfid, external_userid, "out", reply,
                                   gate_action="photo_diet_analyze_ask")
                        logger.info("餐图先分析再问记 -> %s", external_userid[:8])
                        return reply

            # 餐图点评只走点评层。理解层草稿再长也不直发，
            # 否则旧的长分段会在「未点名要分析且草稿≥80字」时漏给客户。
            u_only = user_text_only(texts) or text
            self._maybe_enable_photo_auto(clients, profile, u_only)
            if (result.output is not None
                    and image_lines(texts)
                    and desc_suggests_diet(texts)
                    and result.output.extracted_data.diet):
                # 前面的餐次配图分支已经点评过就不再打第二次模型。
                # 理解层自己写的长草稿没有这把锁，这里仍会换成点评层。
                if getattr(result.output, "reply_lock", None) != "meal_critique":
                    seen = critique_image_text(texts)
                    if not seen:
                        item0 = result.output.extracted_data.diet[0]
                        seen = (getattr(item0, "item", None)
                                or diet_hint_from_texts(texts))
                    result.output.intent = Intent.INPUT
                    result.output.qa_subtype = None
                    result.output.clarification_needed = False
                    result.output.draft_reply = self._compose_photo_critique(
                        seen, profile, health, logged=True, scene="meal",
                        user_text=user_text_only(texts))
                    result.output.reply_lock = "meal_critique"
                    logger.info("餐图点评增强 -> %s", external_userid[:8])
                # 餐食细描述的原文优先写入健康本，模型回执里的确定菜名不能覆盖。
                # 没有细描述时，仍从回执拆菜名，供后续「白的是X」按项替换。
                from shared.utils.meal_critique import meal_record_from_texts
                row = result.output.extracted_data.diet[0]
                vl_label, vl_names = meal_record_from_texts(texts)
                if vl_names:
                    row.item = vl_label
                    row.foods = list(vl_names)
                elif not row.foods:
                    from shared.utils.meal_correction import foods_from_critique
                    _foods = foods_from_critique(result.output.draft_reply)
                    if _foods:
                        row.foods = _foods
            if (result.output is not None
                    and not exercise_caption_logged
                    and image_lines(texts)
                    and desc_suggests_exercise(texts)
                    and result.output.extracted_data.exercise
                    and (wants_photo_analysis(u_only)
                         or len((result.output.draft_reply or "").strip()) < 80)):
                seen = critique_image_text(texts) or guess_activity_from_texts(
                    texts)
                result.output.intent = Intent.INPUT
                result.output.qa_subtype = None
                result.output.clarification_needed = False
                result.output.draft_reply = self._compose_photo_critique(
                    seen, profile, health, logged=True, scene="exercise",
                    user_text=user_text_only(texts))
                logger.info("运动图点评增强 -> %s", external_userid[:8])

            # 无新图但客户在评价刚吃的一餐：用餐评层重写，整段发给客户。
            # 刚记下的食材+热量回执不是评价。若改走普通问答，挂顾问的
            # lifestyle/medical 会被发成「已转达顾问」。
            # 模型只是把纯餐评标成 medical，仍走这里。
            # 抽出了症状或危急指标就不走：那些要留给顾问，不能清掉。
            # 用药、危急原文、症状词、改方案、指标读数、点名转人工也不进。
            # 会话餐图全文优先；有时间戳时更新的文字饮食可以盖过旧餐评。
            if (result.output is not None and not redline_now
                    and not image_lines(texts)
                    and single_meal_eval_for_customer(u_only)
                    and not extracted_symptom_or_critical(result.output)):
                meal_hint = followup_meal_hint(history, health)
                from shared.schemas.understanding import QaSubtype
                ex_now = result.output.extracted_data
                result.output.intent = Intent.QA
                result.output.qa_subtype = QaSubtype.LIFESTYLE
                result.output.clarification_needed = False
                result.output.clarification_question = None
                # 定稿锁：生成层不再让模型把这句重写成一餐。没有 hint 时也不调用餐评。
                result.output.reply_lock = "meal_critique"
                result.output.needs_human = False
                result.output.needs_human_reason = ""
                result.output.risk_flags = ["NONE"]
                ex_now.diet = []
                ex_now.exercise = []
                ex_now.symptoms = []
                ex_now.metrics = []
                ex_now.adherence = None
                if meal_hint:
                    result.output.draft_reply = self._compose_photo_critique(
                        meal_hint, profile, health, logged=False,
                        scene="meal", followup=True,
                        user_text=user_text_only(texts))
                    if not (result.output.draft_reply or "").strip():
                        fallback = followup_fallback_text(meal_hint)
                        if fallback:
                            result.output.draft_reply = fallback
                    logger.info(
                        "追问餐点评(用近餐) hint=%.60s -> %s",
                        meal_hint[:60], external_userid[:8])
                else:
                    # D6：没有近期记餐。不调用餐评，也不采用模型草稿里的菜名。
                    result.output.draft_reply = NO_MEAL_CRITIQUE_REPLY
                    logger.info(
                        "追问餐评无近餐，不编不点评 -> %s",
                        external_userid[:8])

            # 跳餐叙述：记饮食事实，清掉误判的方案依从（无方案也不走 NO_PLAN 罐头）
            if result.output is not None:
                skip_src = user_text_only(texts) or text
                if is_meal_skip_report(skip_src):
                    skipped = infer_skipped_meal(skip_src)
                    ex_skip = result.output.extracted_data
                    if skipped is not None:
                        already = any(
                            (getattr(d, "item", None) or "") == skipped.item
                            for d in (ex_skip.diet or [])
                        )
                        if not already:
                            ex_skip.diet.append(skipped)
                    ex_skip.adherence = None
                    # 必须落成 input，否则 QA 路径不写 diet
                    if result.output.intent in (Intent.CHAT, Intent.QA):
                        result.output.intent = Intent.INPUT
                        result.output.qa_subtype = None
                    logger.info("跳餐记饮食非方案依从 -> %s %s",
                                external_userid[:8],
                                skipped.item if skipped else "?")
            # 饮食史仍不是方案打卡。打卡窗、食物宾语、窗外裸「吃了」在这里收紧。
            # 回执主语在关窗前取好；窗口已关或这轮不是打卡时，再向当前方案补一次。
            self._adh_dated_plan = []
            adh_subject = self._apply_adherence_window(
                result, user_text_only(texts) or text, open_kfid,
                external_userid, _pl, plan_names, redline_now)
            adh_dated_plan = list(getattr(self, "_adh_dated_plan", None) or [])
            if not adh_subject:
                adh_subject = adherence_subject_name(None, _pl)
            # 运动兜底：只看客户原文，不看 [图片] VL 描述（避免图里「骑车」误记）。
            # 查历史（「上个月也没有骑行记录吗」「上次骑行」「最近运动」
            # 「上个月骑行」「上周运动」「本周骑行」「下个月骑行」）不是打卡：
            # 不抽、不改成 input、不进重复拦截。没带语气词的回头看也走这里。
            if result.output is not None and is_exercise_history_question(
                    user_text_only(texts)):
                ex_data = result.output.extracted_data
                if ex_data is not None and ex_data.exercise:
                    ex_data.exercise = []
                only_exercise_shaped = (
                    ex_data is None
                    or (
                        not ex_data.metrics and not ex_data.diet
                        and not ex_data.symptoms and ex_data.adherence is None
                    )
                )
                if only_exercise_shaped and result.output.intent in (
                        Intent.CHAT, Intent.INPUT):
                    from shared.schemas.understanding import QaSubtype
                    result.output.intent = Intent.QA
                    if result.output.qa_subtype is None:
                        result.output.qa_subtype = QaSubtype.LIFESTYLE
                    result.output.clarification_needed = False
                    result.output.clarification_question = None
            elif result.output is not None:
                ex_data = result.output.extracted_data
                if not ex_data.exercise:
                    guessed_ex = infer_exercise(user_text_only(texts))
                    if guessed_ex:
                        ex_data.exercise = guessed_ex
                        if result.output.intent in (Intent.CHAT, Intent.QA):
                            result.output.intent = Intent.INPUT
                            result.output.qa_subtype = None
                        result.output.clarification_needed = False
                        result.output.clarification_question = None
                        if not (result.output.draft_reply or "").strip():
                            bits = [guessed_ex[0].activity]
                            if guessed_ex[0].distance_text:
                                bits.append(guessed_ex[0].distance_text)
                            elif guessed_ex[0].duration_text:
                                bits.append(guessed_ex[0].duration_text)
                            result.output.draft_reply = f"已记下{' '.join(bits)}～"
                        logger.info("运动规则兜底 -> %s %s",
                                    external_userid[:8], guessed_ex[0].activity)
            # 方案依从只在有启用方案时记录；无方案 → 不落库 + 引导建计划
            no_plan_adh_only = False
            if (result.output is not None
                    and result.output.extracted_data.adherence is not None
                    and _pl is None):
                ex0 = result.output.extracted_data
                only_adh = (not ex0.metrics and not ex0.diet
                            and not ex0.symptoms and not ex0.exercise)
                result.output.extracted_data.adherence = None
                if only_adh:
                    no_plan_adh_only = True
                    logger.info("无方案拒绝依从打卡 -> %s", external_userid[:8])
            _adh_src = user_text_only(texts) or text
            if (no_plan_adh_only and not redline_now
                    and not is_meal_skip_report(_adh_src)
                    and not is_meal_history(_adh_src)):
                reply = sm.NO_PLAN_GUIDE
                msglog.log(open_kfid, external_userid, "out", reply,
                           gate_action="no_plan_adh")
                return reply
            dialog_text = "\n".join(
                m.content for m in history
                if getattr(m, "direction", "") == "in" and m.content not in current
            )
            # 2026-10-11 运动重复打卡 guard：无新证据 + 今天已记同类运动 →
            # 视为追聊：不清不记（防重复落库），回执剥掉"已记下"前缀（防复读）。
            # intent 保持 input：清空 exercise 后落库段自然跳过；生成层 input
            # 路径在 exercise 为空且无"已记下"时原样返回剥离后的 draft。
            if (result.output is not None
                    and result.output.intent.value == "input"
                    and result.output.extracted_data is not None
                    and result.output.extracted_data.exercise
                    and not redline_now):
                from shared.utils.exercise_dedup import (
                    has_new_exercise_evidence, is_duplicate_exercise,
                    strip_exercise_receipt, today_exercise_activities,
                )
                _ex_items = result.output.extracted_data.exercise
                if (not has_new_exercise_evidence(texts, text)
                        and is_duplicate_exercise(
                            _ex_items,
                            today_exercise_activities(records, profile.id))):
                    logger.info("运动重复打卡拦截 -> %s %s",
                                external_userid[:8],
                                getattr(_ex_items[0], "activity", "?"))
                    result.output.extracted_data.exercise = []
                    _stripped = strip_exercise_receipt(result.output.draft_reply)
                    result.output.draft_reply = _stripped or "收到～"
            from shared.constants.redlines import (
                asks_about_drug, is_medication_checkin,
            )
            checkin = is_medication_checkin(user_line)
            if result.output is not None and (
                    checkin or asks_about_drug(user_line)):
                result.output.extracted_data.diet = []
                if checkin:
                    result.output.extracted_data.metrics = []
                    result.output.extracted_data.adherence = None
            if result.output is not None and not subject_is_self(user_line):
                result.output.extracted_data.metrics = []
            if lab_image_unconfirmed and result.output is not None:
                result.output.extracted_data.metrics = []
            # 同批有化验描述时，只保留客户自己打出来的读数。图上的血糖不进打卡。
            stated_from_customer = None
            if _batch_has_lab_report_caption(texts):
                stated_from_customer = _metrics_stated_by_customer(
                    _customer_utterance(texts))
                if result.output is not None:
                    result.output.extracted_data.metrics = stated_from_customer
                logger.info(
                    "化验图描述不进本人打卡 kept=%d -> %s",
                    len(stated_from_customer), external_userid[:8])
            gate_result = self.gate.run(
                raw_text=text, output=result.output,
                client=client, parse_error=result.parse_error,
                dialog_text=dialog_text,
            )
            if (not subject_is_self(user_line) or lab_image_unconfirmed
                    or stated_from_customer == []):
                gate_result.normalized_metrics = []
            if lab_image_unconfirmed and result.output is not None:
                result.output.extracted_data.metrics = []
            if stated_from_customer == [] and result.output is not None:
                result.output.extracted_data.metrics = []
            logger.info(
                "闸门判定: action=%s confidence=%.2f reasons=%s model=%s",
                gate_result.action.value, gate_result.confidence,
                gate_result.reasons, result.model or "-",
            )

            # 打卡落库（msgid 去重，防重试重复记账）
            # 两种情况都存：
            # 1) intent=input 常规打卡；
            # 2) 闸门判定危急（alert）且提取到指标——LLM 遇到危急值常把意图标成
            #    escalate，但危急读数恰是最必须进档案的数据，不能依赖意图标签
            saved_claim_types: set[str] = set()
            saved_metric_types: set[str] = set()
            is_critical_with_metrics = (
                gate_result.action.value == "alert"
                and bool(gate_result.normalized_metrics)
            )
            if (
                result.output is not None
                and (result.output.intent.value == "input" or is_critical_with_metrics)
                and not records.already_saved(msgid)
            ):
                ex = result.output.extracted_data
                # 未确认的化验描述：指标不进本人打卡。
                if lab_image_unconfirmed:
                    ex.metrics = []
                    gate_result.normalized_metrics = []
                # 别人的餐即使理解层抽成了饮食，也不进当前档案
                if third_party_meal and ex.diet:
                    ex.diet = []
                restore_adh = None
                if adh_dated_plan and ex.adherence is not None:
                    # 昨天/前天按那个日历日写，今天另写。不要再走下面的「只记今天」。
                    wrote_dated = self._write_dated_adherence(
                        records, profile.id, text, adh_dated_plan,
                        gate_result.confidence, msgid)
                    only_adh = (not ex.metrics and not ex.diet
                                and not ex.symptoms and not ex.exercise)
                    if not wrote_dated and only_adh:
                        reply = ADH_RECEIPT_ALREADY
                        msglog.log(open_kfid, external_userid, "out", reply,
                                   gate_action="adh_dup")
                        logger.info("跨日依从都已记下 -> %s", external_userid[:8])
                        return reply
                    if wrote_dated:
                        saved_claim_types.add("logged_adherence")
                        restore_adh = ex.adherence
                    ex.adherence = None
                if (ex.adherence is not None
                        and records.today_adherence(profile.id) is not None):
                    only_adh = (not ex.metrics and not ex.diet
                                and not ex.symptoms and not ex.exercise)
                    ex.adherence = None
                    if only_adh:
                        reply = ADH_RECEIPT_ALREADY
                        msglog.log(open_kfid, external_userid, "out", reply,
                                   gate_action="adh_dup")
                        logger.info("当日依从已记下，不重复写 -> %s",
                                    external_userid[:8])
                        return reply
                if ex.metrics or ex.diet or ex.symptoms or ex.exercise or ex.adherence is not None:
                    # 当日同指标重复打卡拦截（危急值除外：立即落库不等确认）。
                    # 血糖/血压/心率一天多次正常，仅同测量语境（空腹/餐后）才算重复
                    dup = None
                    if not is_critical_with_metrics and ex.metrics:
                        dup = _find_today_duplicate(
                            records, profile.id,
                            gate_result.normalized_metrics or list(ex.metrics))
                    if dup is not None:
                        old_rec, old_m, new_m = dup
                        ntype = old_m.get("type", "")
                        label = _METRIC_LABEL_CN.get(ntype, ntype)
                        nval = float(getattr(new_m, "value", None) or new_m.get("value"))
                        nunit = getattr(new_m, "unit", None) or new_m.get("unit") or old_m.get("unit", "")
                        self._pending_overwrite[(open_kfid, external_userid)] = {
                            "record_id": old_rec.id, "metric_type": ntype,
                            "new_value": nval, "label": label,
                            "new_fmt": f"{_fmt_num(nval)}{nunit}",
                            "save_kwargs": dict(
                                client_id=profile.id, raw_text=text, extracted=ex,
                                normalized_metrics=gate_result.normalized_metrics,
                                confidence=gate_result.confidence, msgid=msgid),
                        }
                        ask = sm.OVERWRITE_ASK.format(
                            label=label,
                            old=f"{_fmt_num(old_m.get('value', 0))}{old_m.get('unit', '')}",
                            new=f"{_fmt_num(nval)}{nunit}")
                        msglog.log(open_kfid, external_userid, "out", ask,
                                   gate_action="dup_ask")
                        logger.info("重复打卡拦截 -> %s %s", external_userid[:8], ntype)
                        return ask
                    records.save_input(
                        client_id=profile.id, raw_text=text, extracted=ex,
                        normalized_metrics=gate_result.normalized_metrics,
                        confidence=gate_result.confidence,
                        msgid=None if restore_adh is not None else (msgid or None),
                    )
                    if ex.metrics or gate_result.normalized_metrics:
                        saved_claim_types.add("logged_metric")
                        for item in list(ex.metrics or []) + list(
                                gate_result.normalized_metrics or []):
                            saved_metric_types.add(getattr(item, "type", "") or "")
                    if ex.diet:
                        saved_claim_types.add("logged_meal")
                    if ex.exercise:
                        saved_claim_types.add("logged_exercise")
                        from shared.utils.claims import exercise_data_recorded
                        if exercise_data_recorded(ex.exercise):
                            saved_claim_types.add("logged_exercise_data")
                    if ex.adherence is not None:
                        saved_claim_types.add("logged_adherence")
                    logger.info(
                        "打卡已落库 client=%s metrics=%d diet=%d exercise=%d",
                        external_userid[:8], len(ex.metrics), len(ex.diet),
                        len(ex.exercise))
                if restore_adh is not None:
                    ex.adherence = restore_adh
            if meal_append_ok:
                saved_claim_types.add("logged_meal")
                saved_claim_types.add("updated_meal")

            # 告警落库（危急值 / 转人工，工作台队列数据源）
            if gate_result.alerts:
                self._raise_alerts(
                    alerts, open_kfid, external_userid,
                    gate_result.alerts, gate_result.reasons, text)

            # C 生成层：意图路由 / 阈值拒答 / RAG 咨询分流（闸门之后、发送之前）
            final_reply = gate_result.reply
            about_other = False
            if result.output is not None:
                def _kb_search(q: str):
                    sess = get_session()
                    try:
                        return KnowledgeRepository(sess).search(q, top_k=3)
                    finally:
                        sess.close()
                self._mark_explicit_human(result.output, user_line)
                self._mark_plan_change(result.output, user_line)
                final_reply = self.generator.generate(
                    user_text=text, gate_result=gate_result,
                    understanding_output=result.output, client=client,
                    knowledge_search=_kb_search, health=health,
                    history=history)
                # 单餐评价不转顾问。终审若又标了 needs_human，这里清掉。
                # 抽出症状或危急指标的不在此列。点名转人工由紧接着的标记重新设上。
                if (result.output is not None
                        and single_meal_eval_for_customer(user_line)
                        and not extracted_symptom_or_critical(result.output)):
                    result.output.needs_human = False
                    result.output.needs_human_reason = ""
                # 终审若把旗标清掉，原文点名要人、改方案仍然算。
                self._mark_explicit_human(result.output, user_line)
                self._mark_plan_change(result.output, user_line)
                # 亲属的记录事实问先让模型认主语，再由代码按档案回答。
                # 这里清掉 needs_human，避免模型把「老公吃了什么」当成要转人工。
                from shared.utils.plan_status import is_plan_change_request
                from shared.utils.record_lookup import is_record_fact_question
                about_other = (
                    not redline_now
                    and not subject_is_self(user_line)
                    and is_record_fact_question(user_line)
                    and not sm.explicit_human_request(user_line)
                    and not is_plan_change_request(user_line)
                )
                if about_other and result.output is not None:
                    result.output.needs_human = False
                    result.output.needs_human_reason = ""
                if not about_other:
                    self._raise_symptom_handoff(
                        alerts, gate_result, result.output, profile,
                        open_kfid, external_userid, user_line)
                    self._raise_symptom_cause_handoff(
                        alerts, gate_result, profile,
                        open_kfid, external_userid, user_line)
                self._raise_model_handoff(
                    alerts, gate_result, result.output, profile,
                    open_kfid, external_userid, text)

            # 仅依从打卡：系统短回执盖掉空稿、泛澄清，以及模型随口「好的～」。
            # 依从没进置信度时会问「记饮食还是运动」；置信度修好后模型短草稿
            # 又会直接放行。已经写下打卡时，用回执换掉这些。没写入就不说已记下。
            # 同轮还有指标/饮食等时保留模型稿（例如「吃了，血糖 6.1」）。
            _generic_clarify = (
                (final_reply or "").strip()
                == gate_templates.CLARIFICATION_FALLBACK.strip()
            )
            _only_adh_logged = (
                "logged_adherence" in saved_claim_types
                and not (saved_claim_types & {
                    "logged_metric", "logged_meal", "logged_exercise"})
            )
            _span_reply = ""
            if (adh_dated_plan
                    and "logged_adherence" in saved_claim_types
                    and result.output is not None
                    and result.output.extracted_data.adherence is not None):
                # 哪几天记下了由代码决定。模型稿可以换说法，但不能只留今天或只留催办日。
                _span_reply = adherence_span_receipt(adh_subject, adh_dated_plan)
                if (not (final_reply or "").strip()
                        or _generic_clarify
                        or _only_adh_logged
                        or not reply_covers_day_facts(final_reply, adh_dated_plan)):
                    final_reply = _span_reply
            elif (result.output is not None
                    and result.output.intent.value == "input"
                    and result.output.extracted_data.adherence is not None
                    and "logged_adherence" in saved_claim_types
                    and (
                        not (final_reply or "").strip()
                        or _generic_clarify
                        or _only_adh_logged
                    )):
                adh = result.output.extracted_data.adherence
                if adh == AdherenceStatus.YES:
                    final_reply = adherence_receipt(True, adh_subject)
                elif adh == AdherenceStatus.NO:
                    final_reply = adherence_receipt(False, adh_subject)
                else:
                    final_reply = "收到，先帮你记下，有不清楚的再告诉我。"

            # 没做成的「已记下 / 已改 / 已删」，以及没有告警、也不是顾问暂缓的转交句：
            # 开着终审就重写一次，然后删句。用药打卡不允许声称已记录。
            # 闸门的转人工 / 危急 / 升级模板不进这里。
            from shared.utils.record_lookup import parse_record_lookup
            advisor_userid = (
                getattr(profile, "bound_advisor_userid", None) or "").strip()
            advisor_bound = bool(advisor_userid)
            claims_stripped = False
            _lookup = None
            if not redline_now and subject_is_self(user_line):
                _lookup = parse_record_lookup(user_line)
            if _lookup is not None and gate_result.action.value == "allow":
                # 早退没接住时的兜底：本人的存在性问句仍以库为准。
                looked = self._record_lookup_reply(
                    session, profile, open_kfid, external_userid, user_line)
                if looked:
                    final_reply = looked
            elif (about_other and gate_result.action.value == "allow"):
                from shared.utils.relative_records import relative_record_reply
                looked = relative_record_reply(session, profile, user_line)
                if looked:
                    final_reply = looked
                    _lookup = True
            if gate_result.action.value == "allow":
                from shared.utils.send_policy import decide_client_send
                _intent = (result.output.intent.value
                           if result.output is not None else None)
                _qa = None
                if result.output is not None and result.output.qa_subtype is not None:
                    _qa = result.output.qa_subtype.value
                _locked = customer_sees_meal_critique(
                    reply_lock=getattr(result.output, "reply_lock", None)
                    if result.output is not None else None,
                    reply=final_reply or "",
                    user_text=user_line,
                    output=result.output,
                )
                _needs_human = bool(
                    result.output is not None
                    and getattr(result.output, "needs_human", False))
                from shared.utils.clarify_followup import symptom_for_advisor_hold
                from shared.utils.reply_boundary import is_symptom_cause_question
                _cause = is_symptom_cause_question(user_line)
                _tentative = decide_client_send(
                    gate_action=gate_result.action.value,
                    intent=_intent,
                    alerts=list(gate_result.alerts or []),
                    reply=final_reply or "",
                    qa_subtype=_qa,
                    service_mode=getattr(profile, "service_mode", None) or "self",
                    preserve_full=_locked,
                    symptom_topic=symptom_for_advisor_hold(
                        user_line, result.output),
                    symptom_cause=_cause,
                    user_text=user_line,
                    needs_human=_needs_human,
                    record_lookup=_lookup is not None,
                    advisor_userid=advisor_userid,
                )
                _draft_saved = bool(
                    _tentative.mode == "hold"
                    and _tentative.save_draft
                    and (_tentative.draft_text or "").strip()
                )
                claim_ok = set() if checkin else saved_claim_types
                claim_metrics = set() if checkin else saved_metric_types
                _before_resolve = final_reply or ""
                _handoff_ok = handoff_backed(
                    gate_result.alerts, hold_draft=_draft_saved,
                    advisor_bound=advisor_bound, reply=final_reply)
                final_reply = resolve_false_claims(
                    final_reply or "", claim_ok, claim_metrics,
                    rewrite_once=lambda current: self._rewrite_false_claim_once(
                        current, text),
                    handoff_ok=_handoff_ok)
                if (not _handoff_ok
                        and handoff_claimed(_before_resolve)
                        and not handoff_claimed(final_reply or "")):
                    claims_stripped = True

                # 画像事实题：模型若否认档案里已有的年龄/性别/档案，代码改口
                from shared.utils.portrait import guard_portrait_reply
                final_reply = guard_portrait_reply(
                    text, final_reply or "", locals().get("portrait"))
                from shared.utils.health_context import guard_false_empty_exercise
                final_reply = guard_false_empty_exercise(
                    user_line, final_reply or "", locals().get("health"))

            # 发送策略：问答直出。挂顾问不再按 lifestyle/medical 整段暂缓。
            # needs_human、红线、点名转人工才进草稿。记录查询即使漏进模型也不暂缓。
            from shared.utils.send_policy import SendDecision, decide_client_send
            from persistence.repositories import AdviceDraftRepository
            intent_val = (result.output.intent.value
                          if result.output is not None else None)
            qa_sub = None
            if result.output is not None and result.output.qa_subtype is not None:
                qa_sub = result.output.qa_subtype.value
            critique_locked = customer_sees_meal_critique(
                reply_lock=getattr(result.output, "reply_lock", None)
                if result.output is not None else None,
                reply=final_reply or "",
                user_text=user_line,
                output=result.output,
            )
            _needs_human_now = bool(
                result.output is not None
                and getattr(result.output, "needs_human", False))
            from shared.utils.clarify_followup import symptom_for_advisor_hold
            from shared.utils.reply_boundary import is_symptom_cause_question
            decision = decide_client_send(
                gate_action=gate_result.action.value,
                intent=intent_val,
                alerts=list(gate_result.alerts or []),
                reply=final_reply or "",
                qa_subtype=qa_sub,
                service_mode=getattr(profile, "service_mode", None) or "self",
                preserve_full=critique_locked,
                symptom_topic=symptom_for_advisor_hold(
                    user_line, result.output),
                symptom_cause=is_symptom_cause_question(user_line),
                user_text=user_line,
                needs_human=_needs_human_now,
                record_lookup=_lookup is not None,
                advisor_userid=advisor_userid,
            )
            # 未绑定客户要求改方案：不发模型写的调整，不存这份草稿，不建空单。
            # 档案不完备会把方案正文包进补档话术，这里同样换掉。危急和红线不盖。
            from shared.utils.plan_status import is_plan_change_request
            _plan_flags = set(gate_result.alerts or [])
            _plan_redline = [
                flag for flag in _plan_flags
                if str(flag).startswith(("REDLINE_", "CRITICAL_"))
                or flag == "DRUG_CONFLICT_TRANSFER"
            ]
            unbound_plan_change = (
                not advisor_userid
                and is_plan_change_request(user_line)
                and gate_result.action.value not in ("alert", "transfer_human")
                and not _plan_redline
            )
            if unbound_plan_change:
                decision = SendDecision(
                    "send", gate_templates.NO_ASSIGNED_ADVISOR, False)
            draft_saved = False
            if decision.save_draft and (decision.draft_text or "").strip():
                AdviceDraftRepository(session).save(
                    client_id=profile.id,
                    external_userid=external_userid,
                    open_kfid=open_kfid,
                    kind="qa" if intent_val == "qa" else "hold",
                    user_text=text,
                    draft_text=decision.draft_text,
                    dedupe=True)
                draft_saved = True
                logger.info("话术草稿已存 -> %s kind=%s subtype=%s mode=%s",
                            external_userid[:8], intent_val or "hold",
                            qa_sub, decision.mode)
            out_text = decision.client_reply
            # 档案不完备：把「假链接」话术换成真实 H5 签名链接
            if ("PROFILE_INCOMPLETE" in (gate_result.alerts or [])
                    and not critique_locked
                    and not unbound_plan_change):
                # 闸门回复已含科普正文+引导句；先剥掉引导句。
                # 10-13：同一客户 7 天最多带一次真实链接引导，其余只发正文。
                from shared.utils.profile_tip import mark_tip_shown, tip_due
                body = gate_templates.strip_profile_incomplete_tip(out_text)
                if tip_due(getattr(profile, "shadow_data", None)):
                    out_text = gate_templates.profile_incomplete_reply(
                        body, url=profile_url(external_userid))
                    try:
                        mark_tip_shown(profile)
                        session.commit()
                    except Exception:
                        logger.exception("补档引导时间写回失败（不影响发送）")
                else:
                    out_text = body or out_text
            # 补档告警不是转人工。没挂顾问时，告警也不撑模型写的转交句。
            # 危急/急救只留代码模板里的句子。
            from shared.utils.claims import _has_emergency_alert
            keep_templates = (not advisor_bound) and _has_emergency_alert(
                gate_result.alerts)
            if not handoff_backed(
                    gate_result.alerts,
                    hold_draft=decision.mode == "hold" and draft_saved,
                    advisor_bound=advisor_bound, reply=out_text):
                from shared.utils.claims import without_unbacked_handoff
                _before_strip = out_text or ""
                out_text = without_unbacked_handoff(
                    out_text,
                    drop_soft_contact=not advisor_bound,
                    keep_template_clauses=keep_templates)
                if (_before_strip != (out_text or "")
                        and handoff_claimed(_before_strip)):
                    claims_stripped = True
            # 原文点名要人：挂了顾问发升级模板并只留一条告警；没挂顾问不建空单。
            # 危急 / 用药冲突 / 代码升级已经定了回复，这里不盖。
            # 普通 needs_human（方案打卡、餐评、生活方式）不换成这句模板。
            escalated_reply = False
            if (sm.explicit_human_request(user_line)
                    and result.output is not None
                    and gate_result.action.value == "allow"):
                handed_off = "ESCALATE_HANDOFF" in (gate_result.alerts or [])
                if advisor_userid and handed_off:
                    out_text = gate_templates.escalate_handoff_reply()
                    escalated_reply = True
                elif not advisor_userid:
                    out_text = gate_templates.NO_ASSIGNED_ADVISOR
            # 模型要转交、但没挂顾问：不建空单。有正文就留下，并补上没有顾问。
            # 危急 / 用药冲突 / 升级模板不经过这里。
            elif (result.output is not None
                    and getattr(result.output, "needs_human", False)
                    and not advisor_bound
                    and gate_result.action.value == "allow"
                    and decision.mode == "send"):
                out_text = self.gate._escalate_text_for_client(profile, out_text)
            if unbound_plan_change:
                out_text = gate_templates.NO_ASSIGNED_ADVISOR
                escalated_reply = False
            _solar_symptoms: list = []
            _solar_metrics: list = []
            if result.output is not None and result.output.extracted_data is not None:
                _solar_symptoms = list(result.output.extracted_data.symptoms or [])
                _solar_metrics = list(result.output.extracted_data.metrics or [])
            out_text = self._shape_offtopic_boundary(
                session, profile,
                user_text=user_line or text,
                reply=out_text or "",
                gate_action=gate_result.action.value,
                open_kfid=open_kfid,
                external_userid=external_userid,
            )
            out_text = self._apply_solar_reply(
                session, profile,
                user_text=user_line or text,
                reply=out_text or "",
                gate_action=gate_result.action.value,
                alerts=list(gate_result.alerts or []),
                extracted_symptoms=_solar_symptoms,
                extracted_metrics=_solar_metrics,
                advisor_userid=advisor_userid,
                open_kfid=open_kfid,
                external_userid=external_userid,
                alerts_persisted=bool(gate_result.alerts),
            )
            needs_human_value = None
            if result.output is not None:
                needs_human_value = bool(
                    getattr(result.output, "needs_human", False))
            symptom_hold = bool(
                symptom_for_advisor_hold(user_line, result.output)
                and "ESCALATE_HANDOFF" in (gate_result.alerts or []))
            outbound_action = gate_result.action.value
            if lab_image_unconfirmed:
                out_text = sm.LAB_OCR_RESEND
                outbound_action = "lab_ocr_resend"
            elif empty_identity_open and _SELF_LAB_ATTR.search(out_text or ""):
                who = ((pending_ri or {}).get("who") or "").strip()
                if (pending_ri or {}).get("mode") == "confirm" and who:
                    out_text = sm.LAB_EMPTY_CONFIRM_RETRY.format(who=who)
                else:
                    out_text = sm.LAB_EMPTY_WHO_RETRY
                outbound_action = "lab_empty_ask"
            return self._finalize_outbound(
                msglog,
                open_kfid=open_kfid,
                external_userid=external_userid,
                reply=out_text,
                gate_action=outbound_action,
                confidence=gate_result.confidence,
                model=result.model or None,
                msgid=msgid,
                intent=intent_val,
                alerts=list(gate_result.alerts or []),
                needs_human=needs_human_value,
                claims_stripped=claims_stripped,
                decision_mode=decision.mode,
                draft_saved=draft_saved,
                symptom_hold=symptom_hold,
                has_advisor=advisor_bound,
                escalated_reply=escalated_reply,
            )
        finally:
            session.close()

    def _archive_prior_exercise(
        self, history, user_text: str, profile, records, msgid: str,
        texts: list[str],
    ) -> str | None:
        """「记在我的运动档案里」绑到上一张运动图，写库之后才说已记下。

        已经有同一条（活动+距离）就说明在档案里，不再写第二条，也不再说已记下。
        没有运动图则不编记录，交给后面的声称剥离。
        """
        from shared.constants import service_messages as sm
        from shared.schemas.understanding import ExtractedData
        from shared.utils.exercise_log import (
            ALREADY_IN_ARCHIVE, exercise_item_from_sources, exercise_log_label,
            find_saved_exercise, prior_exercise_from_history,
            wants_exercise_archive,
        )
        from shared.utils.photo_intent import (
            desc_suggests_exercise, image_lines, user_text_only,
        )

        if not wants_exercise_archive(user_text):
            return None
        item = None
        raw = ""
        if image_lines(texts) and desc_suggests_exercise(texts):
            raw = "\n".join(image_lines(texts))
            item = exercise_item_from_sources(
                raw, user_text_only(texts) or user_text)
        if item is None:
            item, raw = prior_exercise_from_history(history, user_text)
        if item is None:
            return None
        if find_saved_exercise(records, profile.id, item) is not None:
            return ALREADY_IN_ARCHIVE
        records.save_input(
            client_id=profile.id,
            raw_text=raw or user_text,
            extracted=ExtractedData(exercise=[item]),
            normalized_metrics=[],
            confidence=0.85,
            msgid=msgid or "",
        )
        return sm.CONFIRM_LOG_DONE.format(label=exercise_log_label(item))

    def _resolve_clarify_followup(
        self, history, user_text: str, profile, records, msgid: str,
    ) -> str | None:
        """上一句是澄清时，把「记录/餐饮/前一个」落成刚才那餐，不再重问。"""
        from shared.schemas.understanding import DietItem, ExtractedData

        last_out = last_assistant_text(history)
        # 没在答澄清时，餐注交给理解之后的代码事实，不在这里猜。
        if not is_clarify_prompt(last_out):
            return None
        note = recent_portion_note(history, user_text)
        kind = followup_kind(user_text)
        if kind != "diet":
            return None
        desc = latest_meal_desc(history)
        if meal_already_acked(history):
            if note and note != user_text.strip():
                self._attach_meal_annotation(history, note, profile, records)
                return f"这餐已经记下了。分量按你说的「{note}」一起记着。"
            if note and is_meal_portion_note(user_text):
                return f"记下了，这餐按「{user_text.strip()}」。"
            return "这餐已经在健康本里了，不用再记一遍。要补分量直接说，比如「一家三口的量」。"
        if not desc:
            return "要记饮食的话，直接说吃了什么，或再发一张餐图。我按这个记，不再重复问。"
        records.save_input(
            client_id=profile.id,
            raw_text=desc,
            extracted=ExtractedData(diet=[DietItem(
                item=desc, amount_text=note or None)]),
            normalized_metrics=[],
            confidence=0.85,
            msgid=msgid or "",
        )
        extra = f"分量：{note}。" if note else ""
        short = desc if len(desc) <= 36 else desc[:36] + "…"
        return f"好的，按刚才那餐记下了：{short}。{extra}"

    def _fill_stated_meal(
            self, result, user_text: str, health, redline_now,
            *, recover_parse: bool) -> None:
        """理解层空了或没抽出饮食时，补上已经说清的那一餐。

        带图且 JSON 损坏时不在这里造结果，留给后面的图片兜底。
        餐次和 open_meal 对得上才 append；对不上就新开一餐。
        """
        from shared.schemas.understanding import ExtractedData, UnderstandingOutput
        from shared.utils.meal_utterance import infer_stated_meal, stated_meal_receipt
        from shared.utils.utterance_safety import subject_is_self

        if redline_now or result is None:
            return
        src = (user_text or "").strip()
        if not src or not subject_is_self(src):
            return
        broken = result.output is None or result.parse_error
        if broken and not recover_parse:
            return
        stated = infer_stated_meal(src)
        if stated is None:
            return
        open_meal = health.get("open_meal") if isinstance(health, dict) else None
        action = "append" if stated.merges_into(open_meal) else "new"
        receipt = stated_meal_receipt(stated)
        if broken:
            result.output = UnderstandingOutput(
                intent=Intent.INPUT,
                extracted_data=ExtractedData(diet=list(stated.items)),
                meal_action=action,
                clarification_needed=False,
                draft_reply=receipt,
                risk_flags=["NONE"],
            )
            result.parse_error = False
            result.failure_kind = ""
            logger.info("说清的一餐(理解失败兜底) -> %s", src[:24])
            return
        output = result.output
        if output.intent not in (Intent.CHAT, Intent.QA, Intent.INPUT):
            return
        ex = output.extracted_data
        if ex is None:
            output.extracted_data = ExtractedData()
            ex = output.extracted_data
        if ex.diet:
            return
        ex.diet.extend(stated.items)
        ex.adherence = None
        if output.intent in (Intent.CHAT, Intent.QA):
            output.intent = Intent.INPUT
            output.qa_subtype = None
        if not getattr(output, "meal_action", None):
            # 这轮还有指标、运动或症状时不并餐，避免把别的打卡写进上一餐。
            if ex.metrics or ex.exercise or ex.symptoms:
                output.meal_action = "new"
            else:
                output.meal_action = action
        output.clarification_needed = False
        output.clarification_question = None
        draft = (output.draft_reply or "")
        if not all(item.item in draft for item in stated.items):
            output.draft_reply = receipt
        logger.info("说清的一餐(模型未抽出) -> %s", src[:24])

    def _append_open_meal(
        self, result, profile, records, texts: list[str], redline_now,
    ) -> bool:
        """模型说 meal_action=append 时，把新食物写回窗口内的那一餐。

        不看「再加」这类词。窗口外、库里没有这餐、或这轮还有指标/运动/症状，
        就不改旧记录，交给后面的正常记账。回执只用写下的菜名。
        """
        from shared.schemas.understanding import ExtractedData, Intent
        from shared.utils.health_context import OPEN_MEAL_MINUTES
        from shared.utils.meal_correction import (
            display_food_names, food_names_from_extracted,
        )
        from shared.utils.meal_critique import render_critique_text
        from shared.utils.photo_intent import user_text_only

        if redline_now or result is None or getattr(result, "output", None) is None:
            return False
        output = result.output
        if getattr(output, "meal_action", None) != "append":
            return False
        ex = output.extracted_data
        if ex is None or not ex.diet:
            return False
        if ex.exercise or ex.metrics or ex.symptoms:
            return False
        names = food_names_from_extracted(ex.diet)
        if not names:
            return False
        rec = records.latest_logged(
            profile.id, minutes=OPEN_MEAL_MINUTES, kind="diet")
        if rec is None:
            return False
        preview = display_food_names(rec.diet)
        for name in names:
            if name not in preview:
                preview.append(name)
        if len(preview) == len(display_food_names(rec.diet)):
            return False
        receipt = render_critique_text(items=preview, logged=True)
        if not (receipt or "").strip():
            return False
        if SafetyGate._check_output_redlines(receipt) is not None:
            logger.info("加菜回执触红线，不写入 -> %s", str(profile.id))
            return False
        merged = records.append_diet_foods(
            rec, names, source_text=user_text_only(texts))
        if not merged:
            return False
        receipt = render_critique_text(items=merged, logged=True) or receipt
        output.intent = Intent.CHAT
        output.qa_subtype = None
        output.extracted_data = ExtractedData()
        output.clarification_needed = False
        output.clarification_question = None
        output.draft_reply = receipt
        output.needs_human = False
        output.needs_human_reason = ""
        output.reply_lock = "meal_critique"
        logger.info("食物并入最近一餐 -> %s +%s", str(profile.id), "、".join(names))
        return True

    def _apply_meal_slot_correction(self, history, user_text: str, profile, records) -> str | None:
        """「我的晚餐 / 改成午餐」只改最近一餐的 meal 字段，不新开一条。"""
        from shared.utils.photo_intent import meal_label_cn
        slot = meal_slot_correction(user_text)
        if not slot or last_logged_kind(history) != "diet":
            return None
        rec = records.latest_logged(profile.id, hours=6, kind="diet")
        if rec is None:
            return None
        if not records.attach_diet_annotation(rec, meal=slot):
            return None
        return f"已把这餐记成{meal_label_cn(slot)}。"

    def _attach_meal_annotation(self, history, user_text: str, profile, records) -> str | None:
        """分量或补剂备注贴到最近一餐，避免再记一条把饮食统计翻倍。"""
        note = (user_text or "").strip()
        if not is_meal_annotation(note):
            return None
        if last_logged_kind(history) not in ("diet", None) and not meal_already_acked(history):
            return None
        rec = records.latest_logged(profile.id, hours=6, kind="diet")
        if rec is None:
            return None
        if not records.attach_diet_annotation(rec, amount_text=note):
            return None
        return f"记下了，这餐按「{note}」，不另开一条。"

    def _remember_record_correction(self, history, user_text: str, profile, records) -> str | None:
        """刚记下之后的事实补充，写回那条打卡。成功则短回执并让调用方 return。

        硬闸③：只有回读核验通过才说「改成了」。食材指认（白的是X / 不是A是B）
        按项替换菜名并重算点评；定位不到就如实说没改，问清是哪一样。
        同一餐拆成多行要一起改，任一兄弟行还留着旧菜就不声称已改。
        当前这餐的点评没有菜名清单时，不借用上一餐的清单。
        其余补充只是备注，回执也只说「加上备注」，不声称已更正。
        """
        from shared.utils.meal_correction import (
            apply_item_correction, correction_verified, drop_old_dish_calorie_lines,
            foods_from_latest_meal_critique, foods_from_records, is_eater_not_dish,
            parse_item_correction,
        )
        note = (user_text or "").strip()
        kind = last_logged_kind(history)
        if not is_fact_correction(note) or not kind:
            return None
        rec = records.latest_logged(profile.id, hours=4, kind=kind)
        if rec is None:
            rec = records.latest_logged(profile.id, hours=4)
        if rec is None:
            return None
        uid8 = (profile.external_userid or "")[:8]

        corr = parse_item_correction(note) if (kind == "diet" and rec.diet) else None
        if corr is not None and is_eater_not_dish(corr.new_item):
            logger.info("食材更正被拒：候选不是菜名 -> %s", uid8)
            return ("这条我没改到记录里：这句像是在说谁吃的，不是菜名。"
                    "菜名我先不动。要换哪一样，直接说「某某改成某某」。")
        if corr is not None:
            siblings = records.same_meal_records(rec)
            foods = foods_from_records(siblings)
            if not foods:
                # 只看这一餐最近一条点评；没有菜名就停，不回头借上一餐
                foods = foods_from_latest_meal_critique(history)
            applied = apply_item_correction(foods, corr, rec.raw_text or "") if foods else None
            if applied is None:
                logger.info("食材更正未定位 -> %s foods=%d", uid8, len(foods or []))
                if foods:
                    opts = "」还是「".join(foods[:3])
                    return (f"这条我没改到记录里：没认准你说的是这餐里哪一样。"
                            f"是「{opts}」？直接说「{foods[0]}是{corr.new_item}」就行。")
                return ("这条我没改到记录里：这餐没有拆出菜名，我不确定改哪一样。"
                        f"直接说「某某是{corr.new_item}」，我按你说的改。")
            new_foods, old, shown = applied
            ok = records.replace_diet_foods(rec, new_foods, note=note)
            if ok:
                ok = records.detach_sibling_meals(rec, siblings)
            combined: list[dict] = []
            try:
                for sib in siblings:
                    records.s.refresh(sib)
                    combined.extend(sib.diet or [])
            except Exception:
                logger.exception("更正回读失败 -> %s", uid8)
                ok = False
            if not (ok and correction_verified(
                    combined, old, shown, hint=corr.old_hint)):
                logger.warning("食材更正核验失败 -> %s", uid8)
                return "这条我没改到记录里，麻烦再说一次是哪一样、改成什么。"
            logger.info("食材更正已核验 -> %s %s => %s", uid8, old, shown)
            ack = f"已把这餐里的「{old}」改成「{shown}」，健康本里同步更新了。"
            desc = f"客户更正后的这餐：{'、'.join(new_foods)}。"
            try:
                redo = self._compose_photo_critique(
                    desc, profile, None, logged=True, scene="meal",
                    followup=True, user_text=user_text)
            except Exception:
                logger.exception("更正后重算点评失败 -> %s", uid8)
                redo = ""
            redo = drop_old_dish_calorie_lines(
                redo or "", old, shown, hint=corr.old_hint)
            return f"{ack}\n\n{redo}".strip() if redo else ack

        if records.append_record_correction(rec, note, kind=kind):
            logger.info("打卡备注已写入档案 -> %s kind=%s", uid8, kind)
            where = "这餐" if kind == "diet" else "这条记录"
            return f"已在{where}加上备注：{note}"
        return None

    # ---------- 健康相关图片点评（餐食/运动共用，不靠逐图定规则）----------

    def _compose_meal_critique(
        self,
        meal_desc: str,
        profile,
        health: dict | None = None,
        *,
        logged: bool = True,
        user_text: str = "",
    ) -> str:
        """兼容旧调用 → meal scene。"""
        return self._compose_photo_critique(
            meal_desc, profile, health, logged=logged, scene="meal",
            user_text=user_text)

    def _compose_photo_critique(
        self,
        image_desc: str,
        profile,
        health: dict | None = None,
        *,
        logged: bool = True,
        scene: str = "meal",
        followup: bool = False,
        user_text: str = "",
    ) -> str:
        """LLM 点评优先；失败则薄规则兜底。scene: meal|exercise|other。
        followup=True 表示追问旧餐（无新图），正文用「刚才那顿是…」，不写分段标题。"""
        tags = list(getattr(profile, "tags", None) or [])
        meds = list(getattr(profile, "meds", None) or [])
        health = dict(health or {})
        if health.get("age") is None:
            age = getattr(profile, "age", None)
            if age is not None:
                health["age"] = age
        try:
            text = self.understander.critique_photo(
                image_desc, tags=tags, meds=meds, health=health,
                logged=logged, scene=scene, followup=followup,
                user_text=user_text)
            if text:
                hit = SafetyGate._check_output_redlines(text)
                if hit is None:
                    return text
                logger.info("图片点评触红线，改规则兜底 scene=%s", scene)
        except Exception:
            logger.exception("图片点评调用异常 scene=%s", scene)
        focus = profile_focus_lines(tags=tags, meds=meds, health=health)
        return rule_fallback_critique(
            image_desc, focus=focus, logged=logged, scene=scene,
            followup=followup)

    def _maybe_enable_diet_auto(self, clients: ClientRepository,
                                profile, user_text: str) -> bool:
        return self._maybe_enable_photo_auto(clients, profile, user_text)

    def _maybe_enable_photo_auto(self, clients: ClientRepository,
                                 profile, user_text: str) -> bool:
        if not wants_photo_auto(user_text or ""):
            return False
        ok = clients.patch_shadow_prefs(
            profile.id, photo_auto_critique=True, diet_photo_auto=True)
        if ok:
            data = dict(profile.shadow_data or {})
            prefs = dict(data.get("prefs") or {})
            prefs["photo_auto_critique"] = True
            prefs["diet_photo_auto"] = True
            data["prefs"] = prefs
            profile.shadow_data = data
            logger.info("已开启图片自动分析记账 -> client=%s", profile.id)
        return ok

    # ---------- 发送 ----------


    def _third_party_meal_turn(self, session, texts, external_userid: str) -> bool:
        """本批或紧挨着的上一句在说朋友/家人的餐。本人餐次说明优先。"""
        user_line = user_text_only(texts)
        if is_third_party_meal(user_line):
            return True
        if user_line and is_meal_log_caption(texts):
            return False
        if not image_lines(texts):
            return False
        try:
            rows = MessageLogRepository(session).recent_dialog(
                external_userid, minutes=15, limit=8)
        except Exception:
            return False
        current = {t.strip() for t in (texts or []) if (t or "").strip()}
        checked = 0
        for row in reversed(list(rows)):
            if getattr(row, "direction", "") != "in":
                continue
            content = (getattr(row, "content", "") or "").strip()
            if (not content or content in current
                    or content.startswith("[图片]")
                    or content.startswith("[报告]")
                    or content.startswith("[体检")):
                continue
            checked += 1
            if is_third_party_meal(content):
                return True
            if checked >= 2:
                break
        return False

    def _diet_confirm_blocked(self, pending: dict, user_line: str) -> bool:
        """挂起确认若是别人的餐，记下也不能写入。"""
        if not isinstance(pending, dict) or pending.get("kind") != "diet":
            return False
        if pending.get("third_party"):
            return True
        if is_third_party_meal(user_line or ""):
            return True
        return is_third_party_meal(pending.get("raw_text") or "")

    def _third_party_meal_comment(self, texts, profile, health) -> str:
        """点评别人的餐，并写明不会进健康本。不说已记下。"""
        from shared.utils.claims import NEUTRAL_ACK, without_false_claims
        hint = diet_hint_from_texts(texts)
        critique = self._compose_photo_critique(
            critique_image_text(texts) or hint,
            profile, health, logged=False, scene="meal",
            user_text=user_text_only(texts))
        body = without_false_claims((critique or "").strip())
        note = sm.THIRD_PARTY_MEAL_NOTE
        if body in ("", NEUTRAL_ACK) or note in body:
            return note if body in ("", NEUTRAL_ACK) else body
        return body.rstrip() + "\n\n" + note

    @staticmethod
    def _batch_has_report_media(texts) -> bool:
        """合批里已经有图或报告行。这种批次不要改成「只等体检图」。"""
        for item in texts or []:
            for line in (item or "").splitlines():
                stripped = line.strip()
                if stripped.startswith(("[图片]", "[报告]", "[体检报告")):
                    return True
        return False

    @staticmethod
    def _count_lab_periods(periods) -> int:
        folded = [
            period for period in collapse_lab_periods(periods)
            if period.get("metrics") or str(period.get("exam_date") or "").strip()
        ]
        return len(folded)

    def _lab_periods_ready(self, session, profile) -> bool:
        """库里已经能对照：至少两期，或有好几位就诊人对不上（要先问是谁）。"""
        count, note = self._stored_lab_period_count(session, profile, "对比")
        return note == "ambiguous" or count >= 2

    def _stored_lab_period_count(self, session, profile, text: str) -> tuple[int, str]:
        periods, note = self._collect_lab_compare_periods(
            session, profile, text or "对比", {})
        if note == "ambiguous":
            return 2, note
        return self._count_lab_periods(periods), note

    def _remember_lab_compare_hold(
            self, open_kfid: str, external_userid: str, raw_text: str,
    ) -> None:
        """记下对照意图，不另发「请发图」。下一张清晰报告仍可接上。"""
        key = (open_kfid, external_userid)
        self._pending_lab_compare[key] = {
            "asked_at": time.time(),
            "raw_text": (raw_text or "")[:80],
        }
        self._arm_lab_compare_timeout(open_kfid, external_userid)

    def _buffer_is_lab_compare(self, open_kfid: str, external_userid: str) -> bool:
        """防抖里是否已经有对照句。只看，不取走。"""
        lines = []
        for msg in self._buffered_lines(open_kfid, external_userid):
            content = (getattr(msg, "content", "") or "").strip()
            if not content:
                continue
            if not (is_lab_report_compare_ask(content, report_context=False)
                    or is_sticky_lab_compare_ask(content)):
                return False
            lines.append(content)
        return bool(lines)

    def _buffered_lines(self, open_kfid: str, external_userid: str) -> list:
        key = Debouncer.make_key(open_kfid, external_userid)
        backend = getattr(self.debouncer, "backend", None)
        bufs = getattr(backend, "_buffers", None)
        if not isinstance(bufs, dict):
            return []
        return list(bufs.get(key) or [])

    def _consume_buffered_lab_compare(
            self, open_kfid: str, external_userid: str,
    ) -> str:
        """缓冲里只有对照句时取走，避免识图失败后再冲刷出第二条回复。"""
        msgs = self._buffered_lines(open_kfid, external_userid)
        lines = []
        for msg in msgs:
            content = (getattr(msg, "content", "") or "").strip()
            if not content:
                continue
            if not (
                    is_lab_report_compare_ask(content, report_context=False)
                    or is_sticky_lab_compare_ask(content)):
                return ""
            lines.append(content)
        if not lines:
            return ""
        key = Debouncer.make_key(open_kfid, external_userid)
        backend = getattr(self.debouncer, "backend", None)
        bufs = getattr(backend, "_buffers", None)
        if isinstance(bufs, dict):
            bufs.pop(key, None)
        expires = getattr(backend, "_expires", None)
        if isinstance(expires, dict):
            expires.pop(key, None)
        task = getattr(self.debouncer, "_tasks", {}).get(key)
        if task is not None and not task.done():
            task.cancel()
        dropped = len(msgs)
        self._unflushed[open_kfid] = max(
            0, self._unflushed.get(open_kfid, 0) - dropped)
        self._maybe_persist_cursor(open_kfid)
        return "\n".join(lines)[:80]

    @staticmethod
    def _compare_ask_text(texts) -> str:
        for raw in reversed(list(texts or [])):
            for line in reversed((raw or "").splitlines()):
                stripped = line.strip()
                if not stripped or stripped.startswith(
                        ("[图片]", "[报告]", "[体检报告")):
                    continue
                if (is_lab_report_compare_ask(stripped, report_context=False)
                        or is_sticky_lab_compare_ask(stripped)):
                    return stripped[:80]
        return (user_text_only(list(texts or [])) or "")[:80]

    @staticmethod
    def _batch_failed_lab_compare(texts) -> bool:
        """同批有未结构化的化验描述，并且客户在要对照。

        已经结构化的 [体检报告] 不算失败。体成分图没有化验单用语，不拦。
        """
        saw_failed = False
        for raw in texts or []:
            for line in (raw or "").splitlines():
                stripped = line.strip()
                if not stripped:
                    continue
                if stripped.startswith("[体检报告"):
                    return False
                if stripped.startswith(("[报告]", "[图片]")) and (
                        looks_like_lab_sheet(stripped)
                        or looks_like_lab_report_caption(stripped)):
                    saw_failed = True
        if not saw_failed:
            return False
        blob = "\n".join(texts or [])
        return (
            is_lab_report_compare_ask(blob, report_context=False)
            or is_sticky_lab_compare_ask(blob)
        )

    def _arm_lab_compare_timeout(self, open_kfid: str, external_userid: str) -> None:
        """到点发一句过期提示。测试不跑满 10 分钟时，直接调过期检查即可。"""
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        key = (open_kfid, external_userid)
        old = self._lab_compare_timers.get(key)
        if old is not None and not old.done():
            old.cancel()
        seconds = self._pending_lab_compare.ttl.total_seconds()

        async def _fire():
            try:
                await asyncio.sleep(seconds)
            except asyncio.CancelledError:
                return
            prev = self._effect_msgids
            self._effect_msgids = []
            try:
                self._expire_lab_compare_if_due(open_kfid, external_userid)
            finally:
                self._effect_msgids = prev

        task = loop.create_task(_fire())
        self._lab_compare_timers[key] = task
        self._track_background(task)

    def _expire_lab_compare_if_due(self, open_kfid: str, external_userid: str) -> bool:
        """挂起已过期：发一句提示并清掉。没过期或已经没有，则什么都不做。"""
        payload = self._pending_lab_compare.pop_expired((open_kfid, external_userid))
        if not payload:
            return False
        reply = sm.LAB_COMPARE_EXPIRED
        session = get_session()
        try:
            MessageLogRepository(session).log(
                open_kfid, external_userid, "out", reply,
                gate_action="lab_compare_expired")
        finally:
            session.close()
        self._send(open_kfid, external_userid, reply)
        logger.info("体检对比等待过期 -> %s", external_userid[:8])
        return True

    def _pend_lab_compare(
            self, session, open_kfid: str, external_userid: str, raw_text: str,
    ) -> str:
        key = (open_kfid, external_userid)
        self._pending_lab_compare[key] = {
            "asked_at": time.time(),
            "raw_text": (raw_text or "")[:80],
        }
        self._arm_lab_compare_timeout(open_kfid, external_userid)
        reply = sm.LAB_COMPARE_WAIT_IMAGE
        MessageLogRepository(session).log(
            open_kfid, external_userid, "out", reply,
            gate_action="lab_compare_pending")
        logger.info("体检对比挂起等图 -> %s", external_userid[:8])
        return reply

    def _maybe_hold_lab_compare(
            self, session, profile, open_kfid: str, external_userid: str,
            texts, text: str, lab_ctx: bool,
    ) -> str | None:
        """裸对比且还不能出表：挂起等图。能出表则交给原有对照，不挂起。

        返回要发给客户的话；None 表示这条继续走后面的链路。
        闲聊不清挂起。饮食/运动对比不进这里。
        """
        key = (open_kfid, external_userid)
        user_line = user_text_only(texts) or (text or "")
        sticky = is_sticky_lab_compare_ask(user_line)
        has_media = self._batch_has_report_media(texts)
        if sticky and not has_media:
            # 新的对比口令接上即可，不必再报上一轮已过期。
            self._pending_lab_compare.pop_expired(key)
        else:
            self._expire_lab_compare_if_due(open_kfid, external_userid)

        pending = self._pending_lab_compare.get(key)
        if pending is not None and is_lab_compare_cancel(user_line):
            self._pending_lab_compare.pop(key, None)
            reply = sm.LAB_COMPARE_CANCELLED
            MessageLogRepository(session).log(
                open_kfid, external_userid, "out", reply,
                gate_action="lab_compare_cancel")
            logger.info("体检对比挂起已取消 -> %s", external_userid[:8])
            return reply
        if has_media or not sticky:
            return None
        recognized = is_lab_report_compare_ask(user_line, report_context=False)
        period_count, note = self._stored_lab_period_count(
            session, profile, user_line)
        ready = note == "ambiguous" or period_count >= 2
        # 没有入库报告时，点名对照仍挂起等图（与「对比这两份体检报告」相同）。
        # 已经有至少一期：立刻对照，一期就老实说，不改成空等。
        if lab_ctx or ready or (recognized and period_count >= 1):
            self._pending_lab_compare.pop(key, None)
            # 有报告上下文，或这句话点了化验报告：原有闸门会立刻对照。
            if lab_ctx or recognized:
                return None
            return self._lab_compare_reply(
                session, profile, open_kfid, external_userid, user_line, None)
        return self._pend_lab_compare(
            session, open_kfid, external_userid, user_line)

    def _send_and_log(
            self, open_kfid: str, external_userid: str, reply: str,
            gate_action: str,
    ) -> bool:
        """发出之后补写出站 message_log。没发出去就不记。"""
        if not self._send(open_kfid, external_userid, reply):
            return False
        session = get_session()
        try:
            MessageLogRepository(session).log(
                open_kfid, external_userid, "out", reply,
                gate_action=gate_action)
        finally:
            session.close()
        return True

    def _refuse_unconfirmed_lab_desc(
            self, open_kfid: str, external_userid: str, desc: str,
    ) -> bool:
        """化验/体检描述不进本人打卡。不像报告则返回 False，调用方继续原路径。"""
        text = (desc or "").strip()
        if not text:
            return False
        if not (looks_like_health_report(text) or looks_like_lab_report_caption(text)):
            return False
        # 缓冲里已经有对照句：不在识图失败时猜意图。描述跟那句一起进理解层。
        if ((looks_like_lab_sheet(text) or looks_like_lab_report_caption(text))
                and self._buffer_is_lab_compare(open_kfid, external_userid)):
            return False
        content = f"[报告] {text}"
        self._log_incoming(open_kfid, external_userid, content, "image")
        buffered = ""
        if looks_like_lab_sheet(text) or looks_like_lab_report_caption(text):
            buffered = self._consume_buffered_lab_compare(
                open_kfid, external_userid)
        if buffered:
            self._remember_lab_compare_hold(
                open_kfid, external_userid, buffered)
            reply = sm.LAB_OCR_COMPARE_RESEND
        else:
            reply = sm.LAB_OCR_RESEND
        self._send_and_log(
            open_kfid, external_userid, reply, "lab_ocr_resend")
        logger.info("化验图未识别完整，不记本人打卡 -> %s", external_userid[:8])
        return True

    def _hold_lab_compare_on_ocr_fail(
            self, open_kfid: str, external_userid: str,
    ) -> bool:
        """识别失败仍留着挂起，并拦住图片描述。没有挂起则返回 False。

        挂起刚好过期时也拦住描述：只发过期那一句，避免再回「已记录」。
        """
        if self._expire_lab_compare_if_due(open_kfid, external_userid):
            return True
        key = (open_kfid, external_userid)
        pending = self._pending_lab_compare.get(key)
        if pending is None:
            return False
        self._pending_lab_compare[key] = {
            "asked_at": pending.get("asked_at") or time.time(),
            "raw_text": pending.get("raw_text") or "",
        }
        self._arm_lab_compare_timeout(open_kfid, external_userid)
        reply = sm.LAB_COMPARE_OCR_RETRY
        session = get_session()
        try:
            MessageLogRepository(session).log(
                open_kfid, external_userid, "out", reply,
                gate_action="lab_compare_ocr_retry")
        finally:
            session.close()
        self._send(open_kfid, external_userid, reply)
        logger.info("体检对比识别失败，保留挂起 -> %s", external_userid[:8])
        return True

    def _apply_pending_lab_compare_after_lab_image(
            self, session, profile, open_kfid: str, external_userid: str,
            payload: dict, compare_now: str | None,
    ) -> str | None:
        """图已入库。挂起还在：两期及以上出表并清掉；只有一期就老实说，并续期。"""
        key = (open_kfid, external_userid)
        if compare_now:
            self._pending_lab_compare.pop(key, None)
            return compare_now
        # 对比这句话还在防抖缓冲里：留给冲刷出一张表，避免同轮打两遍。
        _intent, buffered, _blob = self._lab_compare_intent_state(
            open_kfid, external_userid)
        if buffered:
            return None
        if self._expire_lab_compare_if_due(open_kfid, external_userid):
            return None
        pending = self._pending_lab_compare.get(key)
        if not pending:
            return None
        raw = (pending.get("raw_text") or "对比").strip() or "对比"
        periods, _note = self._collect_lab_compare_periods(
            session, profile, raw, payload)
        multi = self._count_lab_periods(periods) >= 2
        reply = self._lab_compare_reply(
            session, profile, open_kfid, external_userid, raw, payload)
        if multi:
            self._pending_lab_compare.pop(key, None)
        else:
            self._pending_lab_compare[key] = {
                "asked_at": pending.get("asked_at") or time.time(),
                "raw_text": pending.get("raw_text") or raw,
            }
            self._arm_lab_compare_timeout(open_kfid, external_userid)
        return reply

    @staticmethod
    def _draft_saved_recently(draft, minutes: int = 30) -> bool:
        from datetime import datetime, timedelta, timezone
        created = getattr(draft, "created_at", None)
        if created is None:
            return False
        if getattr(created, "tzinfo", None) is not None:
            created = created.replace(tzinfo=None)
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        return created >= now - timedelta(minutes=minutes)

    def _lab_report_ask_context(self, session, texts, key, external_userid: str) -> bool:
        """这一轮能不能把裸「分析下」当成体检整体分析。

        合批里的 [体检报告]、身份挂起、刚保存的报告草稿，或近半小时的报告入站。
        不凭一句「分析下」发明就诊人姓名。
        """
        if any(text_has_lab_report_context(t) for t in (texts or [])):
            return True
        if self._pending_report_identity.get(key) is not None:
            return True
        draft = DraftRepository(session).get_draft(external_userid)
        if draft is not None and self._draft_saved_recently(draft, minutes=30):
            payload = draft.payload or {}
            # 体成分草稿不是化验整体分析的上下文，避免「分析下」抢走数字对比。
            if payload.get("doc_kind") != "body_comp" and (
                    payload.get("metrics") or payload.get("findings")
                    or (payload.get("summary") or "").strip()
                    or payload.get("doc_kind") in ("lab_report", "physical_exam")):
                return True
        try:
            rows = MessageLogRepository(session).recent_dialog(
                external_userid, minutes=30, limit=40)
        except Exception:
            return False
        for row in rows:
            content = getattr(row, "content", "") or ""
            if getattr(row, "direction", "") == "in" and text_has_lab_report_context(content):
                return True
        return False

    def _recent_bare_overall_ask(self, open_kfid: str, external_userid: str) -> bool:
        key = Debouncer.make_key(open_kfid, external_userid)
        backend = getattr(self.debouncer, "backend", None)
        bufs = getattr(backend, "_buffers", None)
        if isinstance(bufs, dict):
            for msg in bufs.get(key) or []:
                content = (getattr(msg, "content", "") or "").strip()
                if content and is_bare_lab_overall_ask(content):
                    return True
        session = get_session()
        try:
            rows = MessageLogRepository(session).recent_dialog(
                external_userid, minutes=20, limit=30)
        except Exception:
            return False
        finally:
            session.close()
        for row in rows:
            if getattr(row, "direction", "") != "in":
                continue
            if is_bare_lab_overall_ask(getattr(row, "content", "") or ""):
                return True
        return False

    @staticmethod
    def _lab_slice_payload(extraction) -> dict:
        """一份体检日的草稿。去掉 periods，避免嵌进 health_report / 草稿。"""
        dumped = extraction.model_dump()
        dumped.pop("periods", None)
        return dumped

    @staticmethod
    def _unassessed_lab_slices(slice_payloads: list[dict]) -> list[dict]:
        from ai_platform.understand.report_ocr import metrics_fingerprint

        prepared = []
        for dumped in slice_payloads:
            item = dict(dumped)
            item.pop("periods", None)
            item["comments"] = ""
            item["metrics_fp"] = metrics_fingerprint(item.get("metrics") or [])
            prepared.append(item)
        return prepared

    @staticmethod
    def _pending_normal_dates(pending: dict) -> list[str]:
        """挂起包里能收成日期的体检日。不从摘要里编日期。"""
        from ai_platform.understand.report_ocr import (
            is_normal_exam_date, normalize_exam_date,
        )

        payloads = [
            item for item in (pending.get("period_payloads") or [])
            if isinstance(item, dict)
        ]
        if not payloads and isinstance(pending.get("payload"), dict):
            payloads = [pending["payload"]]
        dates: list[str] = []
        for item in payloads:
            text = normalize_exam_date(item.get("exam_date"))
            if not text or not is_normal_exam_date(text) or text in dates:
                continue
            dates.append(text)
        return dates

    def _soft_candidate_label(self, pending: dict) -> str:
        from shared.utils.report_identity import format_soft_relative_label

        soft = pending.get("soft_relative")
        if not isinstance(soft, dict):
            return ""
        return format_soft_relative_label(soft.get("name"), soft.get("relation"))

    def _arm_lab_ocr(self, open_kfid: str, external_userid: str) -> None:
        key = (open_kfid, external_userid)
        ev = self._lab_ocr_inflight.get(key)
        if ev is None:
            ev = asyncio.Event()
            self._lab_ocr_inflight[key] = ev
        self._lab_ocr_gen[key] = self._lab_ocr_gen.get(key, 0) + 1
        ev.clear()

    def _release_lab_ocr(self, open_kfid: str, external_userid: str) -> None:
        ev = self._lab_ocr_inflight.get((open_kfid, external_userid))
        if ev is not None:
            ev.set()

    async def _wait_lab_ocr_before_identity_hold(
            self, open_kfid: str, external_userid: str, texts: list[str],
    ) -> None:
        """同一轮识图还没写完挂起包时，对照句先短等。超时仍按当前挂起回复。"""
        user_line = user_text_only(texts) or "\n".join(
            t for t in (texts or []) if t)
        if not (is_lab_report_compare_ask(user_line, report_context=True)
                or mentions_two_lab_dates(user_line)):
            return
        key = (open_kfid, external_userid)
        pending = self._pending_report_identity.get(key)
        if not isinstance(pending, dict) or pending.get("reason") == "empty_identity":
            return
        ev = self._lab_ocr_inflight.get(key)
        if ev is None or ev.is_set():
            return
        logger.info("身份对照短等本轮识图 -> %s", external_userid[:8])
        try:
            await asyncio.wait_for(ev.wait(), timeout=LAB_IDENTITY_OCR_WAIT_S)
        except asyncio.TimeoutError:
            logger.info(
                "身份对照短等识图未完成，先按挂起回复 -> %s", external_userid[:8])

    async def _wait_compare_media_grace(
            self, open_kfid: str, external_userid: str, texts: list[str],
    ) -> str:
        """文字「对比」先到时，短等随后的体检图。库里只有旧的一份时不拿它充拼图。

        返回 noop | ocr_done | ocr_timeout | no_image。不拉长 OCR 超时。
        """
        user_line = user_text_only(texts) or "\n".join(
            t for t in (texts or []) if t)
        if self._batch_has_report_media(texts):
            return "noop"
        if not (is_sticky_lab_compare_ask(user_line)
                or is_lab_report_compare_ask(user_line, report_context=True)
                or mentions_two_lab_dates(user_line)):
            return "noop"
        if self._pending_report_identity.get((open_kfid, external_userid)):
            return "noop"
        grace = float(LAB_COMPARE_MEDIA_GRACE_S)
        if grace <= 0:
            return "noop"
        session = get_session()
        try:
            profile = ClientRepository(session).get_or_create(
                external_userid, open_kfid)
            count, note = self._stored_lab_period_count(
                session, profile, user_line)
        finally:
            session.close()
        if note == "ambiguous" or count >= 2:
            return "noop"
        key = (open_kfid, external_userid)
        start_gen = self._lab_ocr_gen.get(key, 0)
        deadline = time.monotonic() + grace
        logger.info("对比短等可能随后到达的体检图 -> %s", external_userid[:8])
        while time.monotonic() < deadline:
            ev = self._lab_ocr_inflight.get(key)
            started = self._lab_ocr_gen.get(key, 0) > start_gen
            inflight = ev is not None and not ev.is_set()
            if started or inflight:
                remaining = max(0.01, deadline - time.monotonic())
                if inflight:
                    try:
                        await asyncio.wait_for(ev.wait(), timeout=remaining)
                        return "ocr_done"
                    except asyncio.TimeoutError:
                        logger.info(
                            "对比短等识图未完成，不拿库里旧单充数 -> %s",
                            external_userid[:8])
                        return "ocr_timeout"
                return "ocr_done"
            await asyncio.sleep(0.05)
        logger.info("对比短等结束，没有新的体检图 -> %s", external_userid[:8])
        return "no_image"

    def _compare_without_single_db_row(
            self, open_kfid: str, external_userid: str, texts: list[str],
    ) -> str:
        """短等之后仍没有图：请用户发两期，不说库里那一份就是这张拼图。"""
        user_line = user_text_only(texts) or "\n".join(
            t for t in (texts or []) if t)
        session = get_session()
        try:
            return self._pend_lab_compare(
                session, open_kfid, external_userid, user_line or "对比")
        finally:
            session.close()

    def _apply_pending_ocr_name(self, pending: dict, payload: dict) -> bool:
        """新 OCR 姓名写回 mismatch。变了才返回 True。空姓名不冲掉已有的。"""
        mm = dict(pending.get("mismatch") or {})
        new_name = str(payload.get("patient_name") or "").strip()
        old_name = str(mm.get("report_name") or "").strip()
        changed = bool(new_name and new_name != old_name)
        if new_name and (changed or not old_name):
            mm["report_name"] = new_name
        if payload.get("age") is not None and (
                changed or mm.get("report_age") is None):
            mm["report_age"] = payload.get("age")
        if payload.get("gender") and (changed or not mm.get("report_gender")):
            mm["report_gender"] = payload.get("gender")
        pending["mismatch"] = mm
        return changed

    def _load_relative_people(self, session, profile, external_userid: str) -> list:
        from persistence.report_repository import ReportRepository
        from shared.utils.report_identity import merge_relative_people

        return merge_relative_people(
            ReportRepository(session).list_relatives(profile.id),
            ClientRepository(session).list_relatives(external_userid),
        )

    def _identity_ask_signature(self, pending: dict, *, two_dates: bool) -> dict:
        soft = pending.get("soft_relative")
        if not isinstance(soft, dict) or not (soft.get("name") or "").strip():
            soft = None
        rid = soft.get("relative_id") if soft else None
        if rid in ("",):
            rid = None
        return {
            "relative_id": rid,
            "name": (soft.get("name") if soft else "") or "",
            "relation": (soft.get("relation") if soft else "") or "",
            "two_dates": bool(two_dates),
        }

    def _note_identity_ask(self, pending: dict, *, two_dates: bool) -> None:
        """记下刚刚真正发给用户的候选。没写进这句话的人，不能靠「是」绑上。"""
        sig = self._identity_ask_signature(pending, two_dates=two_dates)
        pending["ask_shown"] = sig
        if sig["name"]:
            pending["soft_shown"] = {
                "relative_id": sig["relative_id"],
                "name": sig["name"],
                "relation": sig["relation"],
            }
        else:
            pending.pop("soft_shown", None)

    @staticmethod
    def _ask_refresh_is_meaningful(shown, new_sig: dict) -> bool:
        """无候选→有候选、换了一个人、或单日→两日，才值得再问一次。"""
        if not isinstance(shown, dict):
            return True
        from shared.utils.report_identity import same_soft_target

        same_person = same_soft_target(shown, new_sig)
        shown_named = bool((shown.get("name") or "").strip())
        new_named = bool((new_sig.get("name") or "").strip())
        if (shown.get("name") or "").strip() != (new_sig.get("name") or "").strip():
            return True
        if shown_named != new_named or (shown_named and new_named and not same_person):
            return True
        if not shown.get("two_dates") and new_sig.get("two_dates"):
            return True
        return False

    def _refresh_pending_soft(
            self, session, profile, external_userid: str, pending: dict,
    ) -> bool:
        """按当前亲属槽重算软候选。已有候选也要重新核对 id、唯一性和性别。

        重算只更新候选，不落档。同一证据下用户说过「不是」的人不会被填回来。
        精确同名留在已挂起的包里时，也只是候选，不在这里落档。
        """
        if not isinstance(pending, dict):
            return False
        if (pending.get("reason") == "empty_identity"
                or pending.get("ask_kind") == "empty_identity"):
            return False
        from shared.utils.report_identity import (
            open_pending_soft_relative, rejected_soft_blocks,
        )

        relatives = self._load_relative_people(session, profile, external_userid)
        mm = pending.get("mismatch") if isinstance(pending.get("mismatch"), dict) else {}
        payload = pending.get("payload") if isinstance(pending.get("payload"), dict) else {}
        report_name = mm.get("report_name") or payload.get("patient_name")
        report_gender = mm.get("report_gender") or payload.get("gender")
        candidate = open_pending_soft_relative(
            relatives, report_name, report_gender, allow_exact=True)
        if rejected_soft_blocks(pending, candidate):
            candidate = None
        existing = pending.get("soft_relative")
        has_soft = (
            isinstance(existing, dict) and (existing.get("name") or "").strip()
        )
        if not candidate:
            if has_soft:
                pending.pop("soft_relative", None)
                return True
            return False
        new_soft = {
            "relative_id": candidate.get("relative_id"),
            "name": candidate.get("name"),
            "relation": candidate.get("relation") or "",
        }
        if existing == new_soft:
            return False
        pending["soft_relative"] = new_soft
        return True

    def _refresh_merged_identity_ask(
            self, session, profile, open_kfid: str, external_userid: str,
            pending: dict, payload: dict,
    ) -> str | None:
        """并入后重算候选。只有无→有、换人、或单日→两日才补问一次。"""
        if pending.get("reason") == "empty_identity":
            self._apply_pending_ocr_name(pending, payload)
            return None
        self._apply_pending_ocr_name(pending, payload)
        self._refresh_pending_soft(
            session, profile, external_userid, pending)
        two_dates = len(self._pending_normal_dates(pending)) >= 2
        new_sig = self._identity_ask_signature(pending, two_dates=two_dates)
        if not self._ask_refresh_is_meaningful(pending.get("ask_shown"), new_sig):
            return None
        if (open_kfid, external_userid) in self._hold_reply_inflight:
            return None
        self._note_identity_ask(pending, two_dates=two_dates)
        pending["asked_at"] = time.time()
        return self._identity_pending_compare_reply(pending)

    def _restate_report_identity_ask(self, pending: dict) -> str:
        from shared.utils.report_identity import (
            format_report_identity_prompt, mismatch_from_pending,
        )

        return format_report_identity_prompt(
            mismatch_from_pending(pending),
            candidate=self._soft_candidate_label(pending),
            two_dates=False,
        )

    def _identity_pending_compare_reply(
            self, pending: dict, *, user_text: str = "",
    ) -> str:
        """身份未确认时的对照句。两期只说实话，不拿库里旧行冒充这一张图。"""
        two = (
            len(self._pending_normal_dates(pending)) >= 2
            or mentions_two_lab_dates(user_text or "")
        )
        if not two:
            return self._restate_report_identity_ask(pending)
        from shared.utils.report_identity import (
            format_report_identity_prompt, mismatch_from_pending,
        )

        return format_report_identity_prompt(
            mismatch_from_pending(pending),
            candidate=self._soft_candidate_label(pending),
            two_dates=True,
        )

    def _hold_identity_instead_of_compare(
            self, session, open_kfid: str, external_userid: str, pending: dict,
            *, user_text: str = "",
    ) -> str:
        if pending.get("reason") != "empty_identity":
            profile = ClientRepository(session).get_or_create(
                external_userid, open_kfid)
            self._refresh_pending_soft(
                session, profile, external_userid, pending)
        reply = self._identity_pending_compare_reply(
            pending, user_text=user_text)
        two_dates = (
            len(self._pending_normal_dates(pending)) >= 2
            or mentions_two_lab_dates(user_text or "")
        )
        self._note_identity_ask(pending, two_dates=two_dates)
        self._pending_report_identity[(open_kfid, external_userid)] = pending
        MessageLogRepository(session).log(
            open_kfid, external_userid, "out", reply,
            gate_action="report_identity_hold")
        logger.info(
            "身份未确认，先不对照 -> %s dates=%s soft=%s",
            external_userid[:8],
            self._pending_normal_dates(pending),
            bool(self._soft_candidate_label(pending)))
        return reply

    def _answer_shown_soft_yes(
            self, session, open_kfid: str, external_userid: str, profile,
            pending: dict,
    ) -> tuple[str, bool]:
        """「是」只确认最近展示过、而且现在仍是唯一合格亲属的那一位。"""
        from shared.utils.report_identity import same_soft_target

        shown = pending.get("soft_shown")
        if pending.get("reason") != "empty_identity":
            self._refresh_pending_soft(session, profile, external_userid, pending)
        current = pending.get("soft_relative")
        shown_name = (shown.get("name") or "").strip() if isinstance(shown, dict) else ""
        current_name = (current.get("name") or "").strip() if isinstance(current, dict) else ""
        # id 可能被复用或改名。必须姓名也对得上，才算用户刚才点头的那一位。
        shown_ok = (
            bool(shown_name) and shown_name == current_name
            and same_soft_target(shown, current)
        )
        if shown_ok:
            reply = self._file_soft_relative_confirm(
                open_kfid, external_userid, profile, pending)
            if reply:
                return reply, True
        reply = self._identity_pending_compare_reply(pending)
        self._note_identity_ask(
            pending,
            two_dates=len(self._pending_normal_dates(pending)) >= 2)
        return reply, False

    @staticmethod
    def _archive_relative_name(session, client_id, relative_id) -> str:
        """已确认亲属档上的姓名。对不上这个客户时当没有。"""
        from persistence.models import RelativeProfile

        if relative_id in (None, ""):
            return ""
        try:
            row = session.get(RelativeProfile, int(relative_id))
        except (TypeError, ValueError):
            return ""
        if row is None or row.client_id != client_id:
            return ""
        return (row.name or "").strip()

    @staticmethod
    def _bind_confirmed_relative_draft(
            payload: dict, *, external_userid: str, relative_id, archive_name: str,
    ) -> dict:
        """客户已经确认挂到某一档之后，草稿姓名改成该档档案名。

        清掉识图残留的称呼（如「张雯爸爸」），避免档案页按姓名对不上再开第二位。
        不在这里新建亲属，也不把称呼静默对到另一位。
        """
        from shared.utils.report_identity import looks_like_kinship_nickname

        stamped = dict(payload or {})
        stamped["archive_target"] = "relative"
        stamped["archive_owner"] = external_userid
        stamped["subject_type"] = "relative"
        stamped["subject_relative_id"] = relative_id
        name = (archive_name or "").strip()
        if name:
            stamped["patient_name"] = name
        elif looks_like_kinship_nickname(stamped.get("patient_name")):
            stamped["patient_name"] = ""
        return stamped

    @staticmethod
    def _issued_compare_lock(compare_text: str) -> dict | None:
        """从刚发出的对照链接取出 who 与 a/b。没有链接则不锁。"""
        from urllib.parse import parse_qs, urlparse

        for part in str(compare_text or "").split():
            if "/h5/lab-compare?" not in part:
                continue
            query = parse_qs(urlparse(part).query)
            who = (query.get("who") or [""])[0].strip()
            try:
                report_ids = [
                    int((query.get("a") or [""])[0]),
                    int((query.get("b") or [""])[0]),
                ]
            except (TypeError, ValueError):
                return None
            if not who or any(item <= 0 for item in report_ids):
                return None
            return {"who": who, "report_ids": report_ids}
        return None

    def _remember_issued_compare(
            self, session, external_userid: str, open_kfid: str,
            payload: dict, compare_text: str,
    ) -> dict:
        """本回合签发的 who/a/b 写进草稿。之后的档案保存不能按姓名改挂这几行。"""
        lock = self._issued_compare_lock(compare_text)
        if not lock:
            return payload
        stamped = dict(payload or {})
        stamped["lab_compare_who"] = lock["who"]
        stamped["lab_compare_report_ids"] = list(lock["report_ids"])
        DraftRepository(session).save_draft(external_userid, open_kfid, stamped)
        return stamped

    def _file_soft_relative_confirm(
            self, open_kfid: str, external_userid: str, profile, pending: dict,
    ) -> str | None:
        """客户回「是」：报告归到已问过的那一档。不新建亲属，不改本人，不改该档姓名。"""
        from ai_platform.understand.report_ocr import (
            ReportExtraction, metrics_fingerprint,
        )
        from persistence.models import RelativeProfile
        from persistence.report_repository import ReportRepository

        soft = pending.get("soft_relative")
        if not isinstance(soft, dict) or not (soft.get("name") or "").strip():
            return None
        payload = dict(pending.get("payload") or {})
        session = get_session()
        try:
            repo = ReportRepository(session)
            rel = None
            rid = soft.get("relative_id")
            if rid not in (None, ""):
                try:
                    row = session.get(RelativeProfile, int(rid))
                except (TypeError, ValueError):
                    row = None
                if row is not None and row.client_id == profile.id:
                    rel = row
            wanted = str(soft.get("name") or "").strip()
            if rel is None and wanted:
                for row in repo.list_relatives(profile.id):
                    if (row.name or "").strip() == wanted:
                        rel = row
                        break
            if rel is None and wanted:
                for entry in ClientRepository(session).list_relatives(external_userid):
                    if (isinstance(entry, dict)
                            and (entry.get("name") or "").strip() == wanted):
                        rel = repo.sync_relative(profile.id, entry)
                        break
            if rel is None:
                return None
            kept_name = rel.name
            periods = self._pending_period_payloads(pending, payload)
            filed = None
            for item in periods:
                item = dict(item)
                item.pop("periods", None)
                filed = repo.add_report(
                    profile.id, subject_type="relative", relative_id=rel.id,
                    doc_kind=item.get("doc_kind") or "lab_report",
                    exam_date=item.get("exam_date"),
                    summary=item.get("summary") or "",
                    conclusions=item.get("findings") or [],
                    metrics=item.get("metrics") or [],
                    ai_comment=(item.get("comments") or None),
                )
            if kept_name and rel.name != kept_name:
                rel.name = kept_name
                session.commit()
            if filed is None:
                return None
            payload = dict(periods[-1])
            payload.pop("periods", None)
            archive_name = (kept_name or "").strip() or (rel.name or "").strip()
            payload = self._bind_confirmed_relative_draft(
                payload,
                external_userid=external_userid,
                relative_id=rel.id,
                archive_name=archive_name,
            )
            payload["history_report_id"] = filed.id
            payload["comments"] = payload.get("comments") or ""
            payload["metrics_fp"] = payload.get("metrics_fp") or metrics_fingerprint(
                payload.get("metrics") or [])
            DraftRepository(session).save_draft(external_userid, open_kfid, payload)
            dates = {
                str(item.get("exam_date") or "").strip()
                for item in periods
                if str(item.get("exam_date") or "").strip()
                and (item.get("metrics") or [])
            }
            compare_now = None
            if len(dates) >= 2:
                compare_now = self._same_turn_lab_compare(
                    session, profile, open_kfid, external_userid, payload)
            if compare_now:
                payload = self._remember_issued_compare(
                    session, external_userid, open_kfid, payload, compare_now)
            expected_fp = payload.get("metrics_fp") or ""
            try:
                comment_ext = ReportExtraction.model_validate(
                    {k: v for k, v in payload.items()
                     if k in ReportExtraction.model_fields})
            except Exception:
                comment_ext = None
        finally:
            session.close()
        if compare_now:
            self._send(open_kfid, external_userid, compare_now)
        key = (open_kfid, external_userid)
        self._lab_report_last_page[key] = time.time()
        self._lab_report_link_sent.pop(key, None)
        if comment_ext is not None:
            try:
                self._track_background(asyncio.create_task(
                    self._assess_and_settle_report_link(
                        open_kfid, external_userid, comment_ext,
                        expected_fp=expected_fp,
                        prefill_who=wanted,
                        summary=payload.get("summary") or "已识别主要指标",
                        coalesce_sec=0)))
            except RuntimeError:
                logger.info(
                    "当前没有事件循环，软确认后的评估稍后再跑 -> %s",
                    external_userid[:8])
        return sm.REPORT_WAIT_ACK

    def _pending_period_payloads(self, pending: dict, payload: dict) -> list[dict]:
        """身份确认后要落库的各期。没有拆过的旧挂起包仍是一份。

        有指标或结论的期次优先落库。全部没有指标时，仍保留可规范化的体检日，
        不编造数值。没有日期的空期不另开一行。
        """
        from ai_platform.understand.report_ocr import (
            is_normal_exam_date, merge_period_payloads,
        )

        raw = [
            item for item in (pending.get("period_payloads") or [])
            if isinstance(item, dict)
        ]
        substantive = [
            item for item in raw
            if item.get("metrics") or item.get("findings")
        ]
        chosen = substantive or [
            item for item in raw
            if is_normal_exam_date(item.get("exam_date"))
        ]
        if not chosen:
            return [dict(payload)]
        merged = merge_period_payloads([], chosen)
        return merged or [dict(payload)]

    def _lab_compare_intent_state(
            self, open_kfid: str, external_userid: str,
    ) -> tuple[bool, bool, str]:
        """本轮是否已经在说对比。

        返回 (有对比意图, 这句话还在防抖缓冲里, 客户原文)。
        缓冲里的对比留给冲刷，避免同一轮打出两张表。
        """
        key = Debouncer.make_key(open_kfid, external_userid)
        buf_lines: list[str] = []
        backend = getattr(self.debouncer, "backend", None)
        bufs = getattr(backend, "_buffers", None)
        if isinstance(bufs, dict):
            for msg in bufs.get(key) or []:
                content = (getattr(msg, "content", "") or "").strip()
                if content:
                    buf_lines.append(content)
        session = get_session()
        try:
            rows = MessageLogRepository(session).recent_dialog(
                external_userid, minutes=20, limit=30)
        except Exception:
            rows = []
        finally:
            session.close()
        log_lines: list[str] = []
        for row in rows:
            if getattr(row, "direction", "") != "in":
                continue
            content = (getattr(row, "content", "") or "").strip()
            if content:
                log_lines.append(content)
        extra = [line for line in buf_lines if line not in log_lines]
        blob = "\n".join(log_lines + extra)
        # 取消之后不再用更早的「对比」当同轮兜底；闲聊不擦掉这句。
        intent = lab_compare_intent_in_lines(log_lines + extra)
        buffered = lab_compare_intent_in_lines(buf_lines)
        return intent, buffered, blob

    def _same_turn_lab_compare(
            self, session, profile, open_kfid: str, external_userid: str,
            payload: dict,
    ) -> str | None:
        """同图已经拆出至少两期，且这轮说过对比：直接出表，不必再等一句「对比」。"""
        intent, buffered, blob = self._lab_compare_intent_state(
            open_kfid, external_userid)
        if not intent or buffered:
            return None
        return self._lab_compare_reply(
            session, profile, open_kfid, external_userid, blob, payload)

    @staticmethod
    def _exam_date_changed(sent_id: tuple, payload: dict | None) -> bool:
        sent_exam = (sent_id[1] if len(sent_id) > 1 else "") or ""
        sent_exam = str(sent_exam).strip()
        new_exam = str((payload or {}).get("exam_date") or "").strip()
        return bool(sent_exam and new_exam and sent_exam != new_exam)

    def _maybe_send_upload_overall(self, open_kfid: str, external_userid: str) -> None:
        """上传会话里客户已经在说「分析下」时，补一次整体分析，而不是再发一条预填。"""
        if not self._recent_bare_overall_ask(open_kfid, external_userid):
            return
        key = (open_kfid, external_userid)
        if time.time() - self._lab_overall_sent_at.get(key, 0) < 90:
            return
        session = get_session()
        try:
            profile = ClientRepository(session).get_or_create(
                external_userid, open_kfid)
            reply = self._lab_report_overall_reply(
                session, profile, open_kfid, external_userid, "分析下",
                pending_ri=self._pending_report_identity.get(key))
        finally:
            session.close()
        if reply:
            self._send(open_kfid, external_userid, reply)

    def _relative_lab_payload(self, session, external_userid: str,
                              text: str) -> dict | None:
        """挂起包和草稿都空时，只读 shadow_data.relatives 拼解读包。

        问句点了姓名就按 name 对齐；没点名且仅一位亲属有指标/结论时用该位。
        不写本人年龄、性别、打卡，也不改亲属档。
        """
        rels = [
            r for r in ClientRepository(session).list_relatives(external_userid)
            if isinstance(r, dict)
        ]
        usable = [r for r in rels if r.get("metrics") or r.get("findings")]
        if not usable:
            return None
        subject = lab_report_overall_subject(text or "")
        chosen = None
        if subject:
            for rel in usable:
                if str(rel.get("name") or "").strip() == subject:
                    chosen = rel
                    break
            if chosen is None:
                return None
        elif len(usable) == 1:
            chosen = usable[0]
        else:
            return None
        metrics = [
            dict(m) for m in (chosen.get("metrics") or [])[:40]
            if isinstance(m, dict)
        ]
        findings = [
            str(f).strip() for f in (chosen.get("findings") or [])[:40]
            if str(f).strip()
        ]
        return {
            "doc_kind": "lab_report",
            "archive_target": "relative",
            "patient_name": str(chosen.get("name") or "").strip(),
            "age": chosen.get("age"),
            "gender": chosen.get("gender"),
            "exam_date": chosen.get("exam_date"),
            "summary": str(chosen.get("summary") or ""),
            "findings": findings,
            "metrics": metrics,
            "comments": str(chosen.get("comments") or ""),
        }

    def _lab_compare_reply(
        self, session, profile, open_kfid: str, external_userid: str,
        text: str, payload: dict | None,
    ) -> str:
        """体检报告对比：只列同名指标的数值和参考标记，不走终审，也不走体成分模板。"""
        periods, note = self._collect_lab_compare_periods(
            session, profile, text, payload)
        if note == "ambiguous":
            reply = (
                "您名下有不止一位亲属（朋友也记在亲属档，最多 2 位）。"
                "请说一下要对照哪一位的体检报告。我不会把不同人的指标混在一起。"
            )
        elif note == "no_friend":
            reply = (
                "目前没有识别到这位朋友的体检报告。朋友和亲属记在同一档（最多 2 位）。"
                "请再传一份报告，我按同名项目列数值和参考标记，不下结论。"
            )
        else:
            shown = lab_compare_link_periods(periods)
            link = ""
            if len(shown) == 2:
                try:
                    link = lab_compare_url(
                        external_userid,
                        lab_compare_subject_token(shown),
                        int(shown[0]["report_id"]),
                        int(shown[1]["report_id"]),
                    )
                except Exception:
                    logger.exception("两期对照链接签名失败")
                    link = ""
            if link:
                body = format_lab_period_compare_chat(
                    shown, link=link, who_label=lab_compare_who_label(shown))
            else:
                body = format_lab_period_compare(periods)
            reply = body or (
                "目前还没有识别到可对照的体检报告。"
                "请再传一份，我按同名项目列数值和参考标记，不下结论。"
            )
        MessageLogRepository(session).log(
            open_kfid, external_userid, "out", reply,
            gate_action="lab_report_overall")
        self._lab_overall_sent_at[(open_kfid, external_userid)] = time.time()
        logger.info(
            "体检报告对照整理 -> %s periods=%d note=%s",
            external_userid[:8], len(periods or []), note or "-")
        return reply

    def _collect_lab_compare_periods(
        self, session, profile, text: str, payload: dict | None,
    ) -> tuple[list[dict], str]:
        """同一位就诊人的各体检日。不把本人和亲属混在一份对照里，也不编第二期。"""
        from persistence.report_repository import ReportRepository

        payload = payload if isinstance(payload, dict) else {}
        if self._payload_is_unfiled_lab(payload):
            one = self._period_from_lab_payload(payload)
            return ([one] if one else []), ""

        repo = ReportRepository(session)
        client_id = profile.id
        rows = [
            row for row in repo.list_reports(client_id)
            if (row.doc_kind or "") != "body_comp"
        ]
        relatives = {rel.id: rel for rel in repo.list_relatives(client_id)}

        def subject_key(row):
            if (row.subject_type or "") == "relative":
                return ("relative", row.relative_id)
            return ("self", None)

        keys: list[tuple] = []
        for row in rows:
            key = subject_key(row)
            if key not in keys:
                keys.append(key)

        friend = bool(re.search(r"朋友|亲属|家人", text or ""))
        pinned = self._pin_lab_compare_subject(payload, text, relatives, friend)
        relative_keys = [key for key in keys if key[0] == "relative"]
        if pinned is None and friend:
            if len(relative_keys) == 1:
                pinned = relative_keys[0]
            elif len(relative_keys) > 1:
                return [], "ambiguous"
            else:
                one = self._period_from_lab_payload(payload)
                archive = payload.get("archive_target") or ""
                if one and (
                        payload.get("subject_type") == "relative"
                        or archive == "relative"):
                    return [one], ""
                return [], "no_friend"
        if pinned is None:
            if len(keys) == 1:
                pinned = keys[0]
            elif len(keys) > 1:
                return [], "ambiguous"
            else:
                one = self._period_from_lab_payload(payload)
                return ([one] if one else []), ""

        chosen = [row for row in rows if subject_key(row) == pinned]
        who = ""
        if pinned[0] == "relative" and pinned[1] in relatives:
            who = (relatives[pinned[1]].name or "").strip()
        if not who:
            who = str(payload.get("patient_name") or "").strip()
        subject_type = "relative" if pinned[0] == "relative" else "self"
        relative_id = pinned[1] if pinned[0] == "relative" else None
        periods = [{
            "exam_date": str(row.exam_date or "").strip(),
            "patient_name": who,
            "report_id": row.id,
            "subject_type": subject_type,
            "relative_id": relative_id,
            "metrics": [
                {
                    "name": (ind.raw_name or ind.name or "").strip(),
                    "value": ind.value,
                    "unit": ind.unit or "",
                    "ref_range": ind.ref_range or "",
                    "flag": ind.abnormal_flag or "",
                }
                for ind in (row.indicators or [])
            ],
        } for row in chosen]
        if not periods:
            one = self._period_from_lab_payload(payload)
            if one:
                if who and not one.get("patient_name"):
                    one["patient_name"] = who
                periods = [one]
        return periods, ""

    @staticmethod
    def _payload_is_unfiled_lab(payload: dict) -> bool:
        """身份还没落档的挂起包：只整理这一份，不拿其他亲属的历史来凑第二期。

        指标是空的但已经认出化验日期或姓名，同样算未落档。不能因为没指标就改读库。
        """
        kind = payload.get("doc_kind") or ""
        has_body = bool(
            payload.get("metrics") or payload.get("findings")
            or (
                kind in ("lab_report", "physical_exam")
                and (
                    str(payload.get("summary") or "").strip()
                    or str(payload.get("exam_date") or "").strip()
                    or str(payload.get("patient_name") or "").strip()
                )
            )
        )
        if not has_body:
            return False
        if payload.get("subject_relative_id"):
            return False
        if payload.get("subject_type") in ("self", "relative"):
            return False
        if payload.get("archive_target") in ("relative", "self"):
            return False
        return True

    @staticmethod
    def _period_from_lab_payload(payload: dict) -> dict | None:
        metrics = [
            item for item in (payload.get("metrics") or [])
            if isinstance(item, dict)
        ]
        date = str(payload.get("exam_date") or "").strip()
        if not metrics and not date:
            return None
        return {
            "exam_date": date,
            "patient_name": str(payload.get("patient_name") or "").strip(),
            "metrics": metrics,
        }

    @staticmethod
    def _pin_lab_compare_subject(payload, text, relatives, friend):
        subject_type = payload.get("subject_type") or ""
        archive = payload.get("archive_target") or ""
        relative_id = payload.get("subject_relative_id")
        if subject_type == "relative" or archive == "relative":
            if relative_id:
                return ("relative", relative_id)
            name = str(payload.get("patient_name") or "").strip()
            matches = [
                rid for rid, rel in relatives.items()
                if name and (rel.name or "").strip() == name
            ]
            if len(matches) == 1:
                return ("relative", matches[0])
        named = lab_report_overall_subject(text or "")
        if named:
            matches = [
                rid for rid, rel in relatives.items()
                if (rel.name or "").strip() == named
            ]
            if len(matches) == 1:
                return ("relative", matches[0])
        if not friend and subject_type == "self":
            return ("self", None)
        return None

    def _lab_report_overall_reply(
        self, session, profile, open_kfid: str, external_userid: str, text: str,
        *, pending_ri: dict | None = None,
    ) -> str | None:
        """整体分析体检报告：优先用身份挂起包 / 档案草稿，两者都空则只读亲属档。

        有内容才拦截；没有报告上下文则返回 None，让理解层继续。
        绝不调用 compare_report_numbers（那是体成分读数模板）。
        亲属档只拼解读，不写本人年龄/性别/打卡。
        模板分段（企微可读）为底；COMPOSER_ENABLED 时用终审按用户问句改写。
        身份挂起时的对比句在这里直接拦住，不读库。
        """
        if (isinstance(pending_ri, dict)
                and is_lab_report_compare_ask(text or "", report_context=True)):
            if pending_ri.get("reason") == "empty_identity":
                who = (pending_ri.get("who") or "").strip()
                if len(self._pending_normal_dates(pending_ri)) >= 2:
                    reply = sm.LAB_IDENTITY_TWO_DATES_ASK
                elif pending_ri.get("mode") == "confirm" and who:
                    reply = sm.LAB_EMPTY_CONFIRM_RETRY.format(who=who)
                else:
                    reply = sm.LAB_EMPTY_WHO_RETRY
                self._pending_report_identity[(open_kfid, external_userid)] = pending_ri
                MessageLogRepository(session).log(
                    open_kfid, external_userid, "out", reply,
                    gate_action="lab_empty_ask")
                return reply
            pending_payload = pending_ri.get("payload")
            if not isinstance(pending_payload, dict):
                pending_payload = {}
            # 两个体检日，或这份还没有可对照的指标：不要改去读库。
            if (len(self._pending_normal_dates(pending_ri)) >= 2
                    or not self._payload_is_unfiled_lab(pending_payload)):
                return self._hold_identity_instead_of_compare(
                    session, open_kfid, external_userid, pending_ri,
                    user_text=text)
        payload = None
        if pending_ri and isinstance(pending_ri.get("payload"), dict):
            payload = pending_ri["payload"]
        if payload is None or not (
                payload.get("metrics") or payload.get("findings")
                or (payload.get("comments") or "").strip()):
            draft = DraftRepository(session).get_draft(external_userid)
            if draft is not None and isinstance(draft.payload, dict):
                payload = draft.payload
        if not payload or not (
                payload.get("metrics") or payload.get("findings")
                or (payload.get("comments") or "").strip()
                or (payload.get("summary") or "").strip()):
            # H5 保存亲属档会 clear_draft；此处只读 relatives，不落本人档
            rel_payload = self._relative_lab_payload(
                session, external_userid, text)
            if rel_payload:
                payload = rel_payload
        if is_lab_report_compare_ask(text or "", report_context=True):
            return self._lab_compare_reply(
                session, profile, open_kfid, external_userid, text, payload)
        if not payload:
            return None
        if not (payload.get("metrics") or payload.get("findings")
                or (payload.get("comments") or "").strip()
                or (payload.get("summary") or "").strip()):
            return None

        comments = (payload.get("comments") or "").strip()
        if not comments and (payload.get("metrics") or payload.get("findings")):
            try:
                from ai_platform.understand.health_comments import HealthCommenter
                from ai_platform.understand.report_ocr import ReportExtraction
                ext = ReportExtraction.model_validate(
                    {k: v for k, v in payload.items()
                     if k in ReportExtraction.model_fields})
                comments = (HealthCommenter().generate(ext) or "").strip()
                if comments:
                    payload = dict(payload)
                    payload["comments"] = comments
            except Exception as e:
                logger.warning("整体分析评估生成失败: %s", e)

        body = format_lab_report_brief(payload, user_ask=text or "")
        if not body:
            return None
        template = (
            "按您这份体检报告整理如下（只对照已识别项目，不做诊断）：\n"
            + body
        )
        reply = template
        # COMPOSER 开着时：用结构化模板当草稿，按用户原问改写（答「怎么回事/补充什么」）
        try:
            from ai_platform.generate.composer import (
                build_composer_payload, compose, composer_enabled,
            )
            if composer_enabled():
                from ai_platform.generate.composer import reply_text
                composed = reply_text(compose(build_composer_payload(
                    text or "请整体分析这份体检报告",
                    [],
                    {},
                    template,
                    {
                        "action": "allow",
                        "instruction": (
                            "按 reference_draft 的分段结构回复，必须保留换行与「· 」条目，"
                            "不要把指标堆成一段。对准 user_text："
                            "若问异常怎么回事，用通俗非诊断说明；"
                            "若问需要补充什么，写缺页/常见复查（问医生口径），非医嘱。"
                            "禁止疾病诊断、用药建议、危急数值判定。"
                            "结尾保留「正式结论须顾问复核」。总长 ≤600 字。"
                        ),
                    },
                )))
                if composed and len(composed.strip()) >= 40:
                    # 终审是新文本。再过输出红线，命中就退回结构化模板。
                    cleaned = composed.strip()
                    hit = SafetyGate._check_output_redlines(cleaned)
                    if hit is not None:
                        logger.warning(
                            "整体分析终审触输出红线 kind=%s，退回模板", hit[0])
                    else:
                        reply = cleaned
        except Exception as e:
            logger.warning("整体分析终审合成失败，用模板: %s", e)

        MessageLogRepository(session).log(
            open_kfid, external_userid, "out", reply,
            gate_action="lab_report_overall")
        self._lab_overall_sent_at[(open_kfid, external_userid)] = time.time()
        logger.info("体检报告整体分析 -> %s metrics=%d",
                    external_userid[:8], len(payload.get("metrics") or []))
        return reply

    def _resolve_report_identity(
        self, open_kfid: str, external_userid: str, profile, clients,
        pending: dict, choice: str,
    ) -> str:
        """身份不符三选一：亲属档 / 只解读不建档 / 新建客户。绝不改写本人 age/gender。"""
        from ai_platform.understand.report_ocr import (
            ReportExtraction, metrics_fingerprint,
        )
        from shared.utils.report_identity import IdentityMismatch

        payload = dict(pending.get("payload") or {})
        mm = pending.get("mismatch") or {}
        mismatch = IdentityMismatch(
            profile_age=mm.get("profile_age"),
            profile_gender=mm.get("profile_gender"),
            report_age=mm.get("report_age"),
            report_gender=mm.get("report_gender"),
            report_name=mm.get("report_name"),
            profile_name=mm.get("profile_name"),
            reasons=mm.get("reasons") or [],
        )
        summary = payload.get("summary") or "已识别报告内容"

        if choice == "analyze_only":
            # 不落草稿、不改档案；尽量给分段解读，失败则短回执
            comments = (payload.get("comments") or "").strip()
            if not comments:
                try:
                    from ai_platform.understand.health_comments import HealthCommenter
                    ext = ReportExtraction.model_validate(
                        {k: v for k, v in payload.items()
                         if k in ReportExtraction.model_fields})
                    comments = (HealthCommenter().generate(ext) or "").strip()
                    if comments:
                        payload = dict(payload)
                        payload["comments"] = comments
                except Exception as e:
                    logger.warning("只解读评估失败: %s", e)
                    comments = ""
            body = format_lab_report_brief(payload)
            if body:
                return sm.REPORT_ANALYZE_ONLY_PREFIX + body
            if comments:
                return sm.REPORT_ANALYZE_ONLY_PREFIX + comments
            return sm.REPORT_ANALYZE_ONLY_EMPTY.format(summary=summary)

        if choice == "relative":
            from shared.utils.report_identity import can_accept_relative
            session = get_session()
            try:
                crepo = ClientRepository(session)
                rels = crepo.list_relatives(external_userid)
                if not can_accept_relative(
                        rels, age=payload.get("age"),
                        gender=payload.get("gender"),
                        name=payload.get("patient_name")):
                    return sm.REPORT_RELATIVE_FULL
                from persistence.report_repository import ReportRepository
                entry = crepo.upsert_relative_archive(
                    external_userid,
                    age=payload.get("age"), gender=payload.get("gender"),
                    name=payload.get("patient_name"),
                    exam_date=payload.get("exam_date"),
                    summary=payload.get("summary") or "",
                    findings=payload.get("findings") or [],
                    metrics=payload.get("metrics") or [],
                    comments=payload.get("comments") or "",
                )
                if entry is None:
                    return sm.REPORT_RELATIVE_FULL
                rrepo = ReportRepository(session)
                rel = rrepo.sync_relative(profile.id, entry)
                periods = self._pending_period_payloads(pending, payload)
                filed = None
                for item in periods:
                    item = dict(item)
                    item.pop("periods", None)
                    filed = rrepo.add_report(
                        profile.id, subject_type="relative", relative_id=rel.id,
                        doc_kind=item.get("doc_kind") or "lab_report",
                        exam_date=item.get("exam_date"),
                        summary=item.get("summary") or "",
                        conclusions=item.get("findings") or [],
                        metrics=item.get("metrics") or [],
                        ai_comment=(item.get("comments") or None),
                    )
                payload = dict(periods[-1])
                payload.pop("periods", None)
                payload = self._bind_confirmed_relative_draft(
                    payload,
                    external_userid=external_userid,
                    relative_id=rel.id,
                    archive_name=(rel.name or "").strip(),
                )
                payload["history_report_id"] = filed.id
                payload["comments"] = payload.get("comments") or ""
                payload["metrics_fp"] = payload.get("metrics_fp") or metrics_fingerprint(
                    payload.get("metrics") or [])
                # 草稿挂最近一期。多期已各写一行，不把 periods 嵌进这一行。
                DraftRepository(session).save_draft(
                    external_userid, open_kfid, payload)
                expected_fp = payload.get("metrics_fp") or ""
                comment_ext = ReportExtraction.model_validate(
                    {k: v for k, v in payload.items()
                     if k in ReportExtraction.model_fields})
                compare_now = None
                dates = {
                    str(item.get("exam_date") or "").strip()
                    for item in periods
                    if str(item.get("exam_date") or "").strip()
                    and (item.get("metrics") or [])
                }
                if len(dates) >= 2:
                    compare_now = self._same_turn_lab_compare(
                        session, profile, open_kfid, external_userid, payload)
                if compare_now:
                    payload = self._remember_issued_compare(
                        session, external_userid, open_kfid, payload, compare_now)
            finally:
                session.close()
            if compare_now:
                self._send(open_kfid, external_userid, compare_now)
            key = (open_kfid, external_userid)
            self._lab_report_last_page[key] = time.time()
            self._lab_report_link_sent.pop(key, None)
            self._track_background(asyncio.create_task(
                self._assess_and_settle_report_link(
                    open_kfid, external_userid, comment_ext,
                    expected_fp=expected_fp,
                    prefill_who=mismatch.report_who(),
                    summary=summary,
                    coalesce_sec=0)))
            return sm.REPORT_WAIT_ACK

        if choice == "new_client":
            session = get_session()
            try:
                crepo = ClientRepository(session)
                nick = (payload.get("patient_name") or "报告就诊人")
                dep = crepo.create_dependent_client(
                    external_userid, open_kfid,
                    age=payload.get("age"), gender=payload.get("gender"),
                    nickname=nick)
                from persistence.report_repository import ReportRepository
                periods = self._pending_period_payloads(pending, payload)
                repo = ReportRepository(session)
                filed = None
                for item in periods:
                    item = dict(item)
                    item.pop("periods", None)
                    filed = repo.add_report(
                        dep.id, subject_type="self",
                        doc_kind=item.get("doc_kind") or "lab_report",
                        exam_date=item.get("exam_date"),
                        summary=item.get("summary") or "",
                        conclusions=item.get("findings") or [],
                        metrics=item.get("metrics") or [],
                        ai_comment=(item.get("comments") or None),
                    )
                payload = dict(periods[-1])
                payload.pop("periods", None)
                payload["archive_target"] = "new_client"
                payload["archive_owner"] = external_userid
                payload["subject_type"] = "self"
                payload["history_report_id"] = filed.id
                payload["comments"] = payload.get("comments") or ""
                payload["metrics_fp"] = payload.get("metrics_fp") or metrics_fingerprint(
                    payload.get("metrics") or [])
                DraftRepository(session).save_draft(
                    dep.external_userid, open_kfid, payload)
                expected_fp = payload.get("metrics_fp") or ""
                comment_ext = ReportExtraction.model_validate(
                    {k: v for k, v in payload.items()
                     if k in ReportExtraction.model_fields})
                dep_uid = dep.external_userid
            finally:
                session.close()
            key = (open_kfid, dep_uid)
            self._lab_report_last_page[key] = time.time()
            self._lab_report_link_sent.pop(key, None)
            self._track_background(asyncio.create_task(
                self._assess_and_settle_report_link(
                    open_kfid, dep_uid, comment_ext,
                    expected_fp=expected_fp,
                    prefill_who=mismatch.report_who(),
                    summary=summary,
                    coalesce_sec=0,
                    new_client=True)))
            return sm.REPORT_WAIT_ACK

        return sm.REPORT_IDENTITY_HINT

    # ---------- 体检报告：图片去重 / 评估单飞 / 稍等后再发链接 ----------

    def _lab_image_cache_keys(self, external_userid: str, media_id: str,
                              image_bytes: bytes | None) -> list[str]:
        """客户原图的 media_id 与 sha1。传入缩边后的 VL 载荷会对不上再次上传。"""
        keys = []
        if media_id:
            keys.append(f"{external_userid}:mid:{media_id}")
        if image_bytes:
            digest = hashlib.sha1(image_bytes).hexdigest()
            keys.append(f"{external_userid}:sha1:{digest}")
        return keys

    def _lab_image_cache_get(self, external_userid: str, media_id: str,
                             image_bytes: bytes | None):
        """命中短时缓存则还原 ReportExtraction，跳过 OCR。"""
        from ai_platform.understand.report_ocr import ReportExtraction
        now = time.time()
        # 顺手清过期
        expired = [k for k, (exp, _) in self._lab_image_cache.items() if exp <= now]
        for k in expired:
            self._lab_image_cache.pop(k, None)
        for key in self._lab_image_cache_keys(external_userid, media_id, image_bytes):
            hit = self._lab_image_cache.get(key)
            if not hit:
                continue
            exp, dump = hit
            if exp <= now:
                self._lab_image_cache.pop(key, None)
                continue
            try:
                return ReportExtraction.model_validate(dump)
            except Exception:
                self._lab_image_cache.pop(key, None)
        return None

    def _lab_image_cache_put(self, external_userid: str, media_id: str,
                             image_bytes: bytes | None, extraction) -> None:
        try:
            dump = extraction.model_dump()
        except Exception:
            return
        exp = time.time() + LAB_REPORT_IMAGE_DEDUP_SEC
        for key in self._lab_image_cache_keys(external_userid, media_id, image_bytes):
            self._lab_image_cache[key] = (exp, dump)

    def _assess_should_skip(self, external_userid: str, expected_fp: str) -> bool:
        """指纹未变且已有评估 / 正在跑 / 刚失败过 → 不再重跑 HealthCommenter。"""
        from ai_platform.understand.report_ocr import metrics_fingerprint
        fp = expected_fp or ""
        flight_key = (external_userid, fp)
        task = self._assess_inflight.get(flight_key)
        if task is not None and not task.done():
            return True
        failed_at = self._assess_failed_at.get(flight_key)
        if failed_at and (time.time() - failed_at) < LAB_REPORT_ASSESS_FAIL_COOLDOWN_SEC:
            return True
        session = get_session()
        try:
            draft = DraftRepository(session).get_draft(external_userid)
            if draft is None:
                return False
            payload = draft.payload or {}
            cur_fp = (payload.get("metrics_fp")
                      or metrics_fingerprint(payload.get("metrics") or []))
            if not fp or cur_fp != fp:
                return False
            # 指纹未变且已有文案，或已标记「评估过（可为暂无）」→ 不重跑
            if (payload.get("comments") or "").strip():
                return True
            if payload.get("comments_assessed"):
                return True
        finally:
            session.close()
        return False

    async def _assess_and_settle_report_link(
            self, open_kfid: str, external_userid: str, extraction,
            expected_fp: str = "", prefill_who: str | None = None,
            summary: str = "已识别主要指标",
            coalesce_sec: float | None = None,
            new_client: bool = False) -> None:
        """评估写回（或确认暂无）后，等连发窗口安静，再发一次档案链接。"""
        key = (open_kfid, external_userid)
        try:
            if not self._assess_should_skip(external_userid, expected_fp):
                await self._fill_report_comments(
                    external_userid, open_kfid, extraction,
                    expected_fp=expected_fp)
            else:
                logger.info(
                    "跳过重复健康评估 -> %s fp=%s",
                    external_userid[:8], expected_fp)
        except Exception as e:
            logger.warning("评估调度异常: %s", e)

        window = LAB_REPORT_COALESCE_SEC if coalesce_sec is None else coalesce_sec
        gen = self._lab_report_settle_gen.get(key, 0) + 1
        self._lab_report_settle_gen[key] = gen
        while True:
            last = self._lab_report_last_page.get(key, time.time())
            delay = max(0.0, last + float(window) - time.time())
            if delay > 0:
                await asyncio.sleep(delay)
            if self._lab_report_settle_gen.get(key) != gen:
                return  # 被更新页作废
            last2 = self._lab_report_last_page.get(key, last)
            if last2 > last + 0.05:
                continue
            break
        await self._send_report_link_if_ready(
            open_kfid, external_userid,
            expected_fp=expected_fp,
            prefill_who=prefill_who,
            summary=summary,
            new_client=new_client)

    @staticmethod
    def _report_link_identity(payload: dict | None) -> tuple[str, str, str]:
        """同一上传/检查的链接去重键：指标指纹 + 体检日 + 历次报告 id。"""
        from ai_platform.understand.report_ocr import metrics_fingerprint
        payload = payload or {}
        fp = (payload.get("metrics_fp")
              or metrics_fingerprint(payload.get("metrics") or []))
        exam = str(payload.get("exam_date") or "").strip()
        hid = payload.get("history_report_id")
        hid_s = "" if hid in (None, "") else str(hid)
        return (str(fp or ""), exam, hid_s)

    async def _send_report_link_if_ready(
            self, open_kfid: str, external_userid: str,
            expected_fp: str = "", prefill_who: str | None = None,
            summary: str = "已识别主要指标",
            new_client: bool = False) -> None:
        """评估已落定（有文案 / 已标记暂无）才发链接；同一报告身份只发一次。

        企微发送失败不写入已发标记，同一身份还可以再试。
        """
        from ai_platform.understand.report_ocr import metrics_fingerprint
        key = (open_kfid, external_userid)
        session = get_session()
        try:
            draft = DraftRepository(session).get_draft(external_userid)
            if draft is None:
                return
            payload = dict(draft.payload or {})
            cur_fp = (payload.get("metrics_fp")
                      or metrics_fingerprint(payload.get("metrics") or []))
            if expected_fp and cur_fp and expected_fp != cur_fp:
                # 指纹已变，等新一轮评估任务发链接
                return
            cur_id = self._report_link_identity(payload)
            sent_id = self._lab_report_link_sent.get(key)
            if sent_id and cur_id and sent_id == cur_id:
                return
            comments = (payload.get("comments") or "").strip()
            flight_key = (external_userid, cur_fp or expected_fp)
            inflight = self._assess_inflight.get(flight_key)
            if inflight is not None and not inflight.done():
                return
            settled = bool(comments) or bool(payload.get("comments_assessed"))                 or flight_key in self._assess_done_empty                 or flight_key in self._assess_failed_at
            if not settled and (payload.get("metrics") or []):
                # 评估被 noop/跳过时仍放行一次，避免客户永远等不到链接
                settled = True
            if not settled:
                return
            if prefill_who:
                if new_client:
                    reply = sm.REPORT_NEW_CLIENT_PREFILL.format(
                        report_who=prefill_who,
                        url=profile_url(external_userid))
                else:
                    reply = sm.REPORT_RELATIVE_PREFILL.format(
                        report_who=prefill_who,
                        url=profile_url(external_userid))
            else:
                reply = sm.REPORT_PREFILL_PROMPT.format(
                    summary=summary or payload.get("summary") or "已识别主要指标",
                    url=profile_url(external_userid))
            # 企微发送失败时 _send 只记日志不抛错。未真正发出则不占已发标记，
            # 否则同一报告身份会被去重永久卡住，客户再也收不到链接。
            if not self._send(open_kfid, external_userid, reply):
                logger.warning(
                    "体检报告链接未发出，不记已发，同一报告可再试 -> %s id=%s",
                    external_userid[:8], cur_id)
                return
            self._lab_report_link_sent[key] = cur_id
            MessageLogRepository(session).log(
                open_kfid, external_userid, "out", reply,
                gate_action="report_profile_link")
            logger.info(
                "体检报告链接已发送 -> %s fp=%s id=%s",
                external_userid[:8], cur_fp or expected_fp, cur_id)
        finally:
            session.close()

    async def _fill_report_comments(self, external_userid: str, open_kfid: str,
                                    extraction, expected_fp: str = "") -> None:
        """异步生成 AI 健康评估并写回草稿；单飞 + 失败冷却 + comments_assessed。

        expected_fp：生成时所依据的 metrics 指纹。写回时若草稿已被更新的报告合并/
        覆盖（指纹变化），丢弃本次评估，避免「生化文案盖到 CT 核对表」错位。
        """
        from ai_platform.understand.health_comments import HealthCommenter
        from ai_platform.understand.report_ocr import metrics_fingerprint

        fp = expected_fp or ""
        if not fp and extraction is not None:
            try:
                fp = metrics_fingerprint(getattr(extraction, "metrics", None) or [])
            except Exception:
                fp = ""
        flight_key = (external_userid, fp)

        if self._assess_should_skip(external_userid, fp):
            return

        existing = self._assess_inflight.get(flight_key)
        if existing is not None and not existing.done():
            try:
                await existing
            except Exception:
                pass
            return

        async def _run() -> None:
            try:
                comments = await asyncio.to_thread(
                    HealthCommenter().generate, extraction)
                session = get_session()
                try:
                    repo = DraftRepository(session)
                    draft = repo.get_draft(external_userid)
                    if draft is None:  # 客户已确认并清空草稿
                        self._assess_done_empty.add(flight_key)
                        return
                    payload = dict(draft.payload or {})
                    current_fp = (payload.get("metrics_fp")
                                  or metrics_fingerprint(payload.get("metrics") or []))
                    if expected_fp and current_fp != expected_fp:
                        logger.info(
                            "跳过过期健康评估写回 -> %s expected=%s current=%s",
                            external_userid[:8], expected_fp, current_fp)
                        return
                    if comments:
                        payload["comments"] = comments
                        self._assess_done_empty.discard(flight_key)
                    else:
                        # 一次尝试后确认暂无，H5 显示「暂无」而非一直「生成中」
                        self._assess_done_empty.add(flight_key)
                    payload["comments_assessed"] = True
                    payload["metrics_fp"] = current_fp
                    repo.save_draft(external_userid, open_kfid, payload)
                    logger.info(
                        "AI 健康评估已写回草稿 -> %s fp=%s empty=%s",
                        external_userid[:8], current_fp, not bool(comments))
                finally:
                    session.close()
            except Exception as e:
                logger.warning("异步健康评估生成异常: %s", e)
                self._assess_failed_at[flight_key] = time.time()
                self._assess_done_empty.add(flight_key)
                # 尽量标记 assessed，避免 H5 永久「生成中」
                try:
                    session = get_session()
                    try:
                        repo = DraftRepository(session)
                        draft = repo.get_draft(external_userid)
                        if draft is not None:
                            payload = dict(draft.payload or {})
                            cur = (payload.get("metrics_fp")
                                   or metrics_fingerprint(
                                       payload.get("metrics") or []))
                            if not expected_fp or cur == expected_fp:
                                payload["comments_assessed"] = True
                                repo.save_draft(external_userid, open_kfid, payload)
                    finally:
                        session.close()
                except Exception:
                    pass
            finally:
                self._assess_inflight.pop(flight_key, None)

        task = self._track_background(asyncio.create_task(_run()))
        self._assess_inflight[flight_key] = task
        await task

    def _effect_ids(self) -> list[str]:
        return [m for m in (self._effect_msgids or []) if m]

    def _claim_effect(self, kind: str) -> str:
        """回复/告警对 msgid 只发生一次。

        返回 skip：上次进程已经做过，这次不要再做。
        owned：这次进程已经认领，同一轮里的后续发送/告警照常。
        fresh：刚刚写入，调用失败时要放开。
        open：没有 msgid，无法去重。
        """
        ids = self._effect_ids()
        if not ids:
            return "open"
        owned = self._reply_owned if kind == "reply" else self._alert_owned
        if all(m in owned for m in ids):
            return "owned"
        from persistence.repositories import MsgEffectRepository
        session = get_session()
        try:
            repo = MsgEffectRepository(session)
            if repo.all_marked(ids, kind):
                return "skip"
            repo.mark(ids, kind)
        finally:
            session.close()
        owned.update(ids)
        return "fresh"

    def _release_effect(self, kind: str) -> None:
        ids = self._effect_ids()
        if not ids:
            return
        owned = self._reply_owned if kind == "reply" else self._alert_owned
        from persistence.repositories import MsgEffectRepository
        session = get_session()
        try:
            MsgEffectRepository(session).release(ids, kind)
        finally:
            session.close()
        owned.difference_update(ids)

    def _raise_alerts(self, alerts, open_kfid: str, external_userid: str,
                      flags: list[str], reasons: list[str], raw_text: str) -> None:
        """告警按 msgid 只落一次。补拉见到已告警的消息就跳过。"""
        if not flags:
            return
        claim = self._claim_effect("alert")
        if claim == "skip":
            logger.info("跳过已告警 msgid=%s", ",".join(self._effect_ids())[:40])
            return
        try:
            alerts.raise_alerts(
                open_kfid, external_userid, flags, reasons, raw_text)
        except Exception:
            if claim == "fresh":
                self._release_effect("alert")
            raise

    def _shape_offtopic_boundary(
        self, session, profile, *, user_text: str, reply: str,
        gate_action: str, open_kfid: str, external_userid: str,
    ) -> str:
        """无关问题先答完，再按北京自然日计数。第 4 条起才在末尾加健康引导。"""
        from sqlalchemy import func, select

        from persistence.models import HealthRecord
        from persistence.repositories import OfftopicTurnRepository
        from shared.utils.reply_boundary import (
            append_health_guide, beijing_day, boundary_now,
            boundary_should_count, prepare_offtopic_answer,
            scrub_weather_pushaway,
        )

        moment = boundary_now()
        if not boundary_should_count(user_text, reply, gate_action or ""):
            # 问法漏判时，天气话题上的推走话术仍换节气承接。健康回复不改。
            # 红线模板不是 allow，不从这里放行。
            if (gate_action or "") == "allow":
                scrubbed = scrub_weather_pushaway(
                    user_text, reply or "", now=moment,
                    customer_key=external_userid or "")
                if scrubbed is not None:
                    return scrubbed
            return reply or ""
        answered = prepare_offtopic_answer(
            user_text, reply or "", now=moment,
            customer_key=external_userid or "")
        client_id = getattr(profile, "id", None)
        if client_id is None:
            return answered
        count = OfftopicTurnRepository(session).record(
            client_id=client_id,
            external_userid=external_userid or "",
            open_kfid=open_kfid or "",
            calendar_date=beijing_day(moment).isoformat(),
            user_text=user_text or "",
        )
        has_record = bool(session.scalar(
            select(func.count()).select_from(HealthRecord).where(
                HealthRecord.client_id == client_id)) or 0)
        return append_health_guide(
            answered, count=count, moment=moment, has_record=has_record)

    def _apply_solar_reply(
        self, session, profile, *, user_text: str, reply: str,
        gate_action: str | None, alerts: list | None,
        extracted_symptoms: list | None, extracted_metrics: list | None,
        advisor_userid: str | None, open_kfid: str, external_userid: str,
        alerts_persisted: bool,
    ) -> str:
        """客服号回复定稿前接节气层。失败则原回复照发，不让这一层挡住正事。"""
        from shared.solar.facts import guard_solar_term_reply
        reply = guard_solar_term_reply(user_text, reply or "")
        try:
            from shared.solar.apply import apply_kf_turn
            return apply_kf_turn(
                session,
                external_userid=external_userid,
                open_kfid=open_kfid,
                client_id=getattr(profile, "id", None),
                user_text=user_text,
                reply=reply,
                gate_action=gate_action,
                alerts=list(alerts or []),
                extracted_symptoms=extracted_symptoms,
                extracted_metrics=extracted_metrics,
                advisor_userid=advisor_userid,
                alerts_persisted=alerts_persisted,
            )
        except Exception:
            logger.exception("节气层未接入本轮回复")
            return reply

    def _finalize_outbound(
        self,
        msglog,
        *,
        open_kfid: str,
        external_userid: str,
        reply: str,
        gate_action: str | None,
        confidence: float | None = None,
        model: str | None = None,
        msgid: str = "",
        intent: str | None = None,
        alerts: list | None = None,
        needs_human: bool | None = None,
        claims_stripped: bool = False,
        decision_mode: str | None = None,
        draft_saved: bool = False,
        symptom_hold: bool = False,
        has_advisor: bool = False,
        escalated_reply: bool = False,
    ) -> str:
        """客户可见回复定稿后的唯一记录点。

        写原来的出站审计，并打一条落点快照。不决定文案。
        """
        from ai_platform.generate.generator import composer_enabled
        from shared.utils.landing import build_landing_snapshot, log_landing_snapshot

        snapshot = build_landing_snapshot(
            message_id=msgid,
            customer_id=external_userid,
            has_advisor=has_advisor,
            intent=intent,
            gate_action=gate_action,
            alerts=alerts,
            needs_human=needs_human,
            claims_stripped=claims_stripped,
            decision_mode=decision_mode,
            draft_saved=draft_saved,
            symptom_hold=symptom_hold,
            escalated_reply=escalated_reply,
            composer_enabled=composer_enabled(),
        )
        log_landing_snapshot(snapshot)
        self.last_landing = snapshot
        msglog.log(
            open_kfid, external_userid, "out", reply,
            gate_action=gate_action, confidence=confidence, model=model)
        return reply

    def _send(self, open_kfid: str, external_userid: str, content: str) -> bool:
        """发出一条文本。成功返回 True；无接收人、人工接管静默或企微发送失败返回 False。

        同一个 msgid 已经回复过就不再发。认领写在发送之前，kill -9 之后补拉不会重发。
        """
        if not external_userid:
            return False
        # N3：该客户若已被营养师在工作台接管（human 态），AI 不向客户发消息，
        # 避免「AI 抢话 / 双簧」。理解层、落库、告警仍照常（数据不丢、危急值入队列）。
        try:
            from persistence.repositories import HandoffRepository
            hs = get_session()
            try:
                if HandoffRepository(hs).is_human(external_userid):
                    logger.info("客户 %s 处于人工接管态，AI 静默（不回复客户）",
                                external_userid[:8])
                    return False
            finally:
                hs.close()
        except Exception as e:
            logger.warning("接管态判断异常，按 AI 接待放行: %s", e)
        claim = self._claim_effect("reply")
        if claim == "skip":
            logger.info("跳过已回复 msgid=%s", ",".join(self._effect_ids())[:40])
            return False
        try:
            # API 发消息前须把会话接管为「智能助手接待」(state=1)
            self.kf.trans_service_state(open_kfid, external_userid, service_state=1)
        except WeComKfApiError as e:
            # 95017=会话状态无需变更（已是该状态），其余错误仅记录不阻断发送
            if e.errcode != 95017:
                logger.warning("接管会话失败 %s: %s", e.errcode, e.errmsg)
        try:
            self.kf.send_text(external_userid, open_kfid, content)
            logger.info("回复已发送 -> %s: %s", external_userid[:8], content[:50])
            return True
        except WeComKfApiError as e:
            logger.error("发送失败 %s: %s", e.errcode, e.errmsg)
            if claim == "fresh":
                self._release_effect("reply")
            return False
