"""消息处理管道：回调事件 → sync_msg 拉取 → 5s 防抖合批 → 回复发送

文本默认走 LLM-first：组上下文 → 模型同时给出回复和结构化动作 →
代码校验后执行。用药护栏、隐私授权、输出红线和模型失败兜底仍在模型外面。
餐图的第一轮点评仍走七点式结构。图片以外的理解层只在模型不可用时兜底。

正式链路：Debouncer（同客户 5s 窗口合批）→ Understander（单次 LLM）
→ SafetyGate.run()（纯代码 8 步闸）→ send_msg。
LLM 不可用 / Schema 损坏 → 闸门兜底强制澄清，严禁默认放行。
图片消息：get_media 下载 → 视觉模型描述（饭菜走餐食细描述）→ 以「[图片] 描述」进批次；
语音：get_media → qwen3-asr-flash 转写 → 以 type=voice_asr 进批次（同文字管道）。
游标按 open_kfid 持久化到项目根 .kf_cursor.json，防重启重复消费。
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Optional

from ai_platform.converse.context import (
    apply_meal_patch, build_turn_context, utterance_meal_patch,
)
from ai_platform.converse.executor import execute_actions
from ai_platform.converse.metrics import (
    critical_approximate_flag, extract_explicit_metrics, has_vague_reading,
    meter_critical_flag,
)
from ai_platform.converse.turn import (
    Conversationalist, claims_success, guard_reply, unmet_claims,
)
from ai_platform.safety_gate.classifier import SafetyClassifier
from ai_platform.generate.generator import ReplyGenerator
from ai_platform.safety_gate.gate import ClientContext, SafetyGate
from ai_platform.safety_gate import templates as gate_templates
from ai_platform.understand.understander import Understander
from h5.sign import me_url, profile_url, trend_url, growth_url
from persistence.db import get_session, init_db
from persistence.repositories import (
    AlertRepository, ClientRepository, DraftRepository,
    KnowledgeRepository, MessageLogRepository, RecordRepository,
)
from shared.config.settings import InMemoryConfigStore
from shared.constants import service_messages as sm
from shared.schemas.understanding import AdherenceStatus, Intent
from shared.utils.adherence import infer_adherence
from shared.utils.clarify_followup import (
    dialog_excerpt, followup_meal_hint, has_meal_deixis, is_meal_critique,
)
from shared.utils.confirm_intent import confirm_decision
from shared.utils.exercise import infer_exercise
from shared.utils.meal_critique import (
    photo_auto_enabled, profile_focus_lines, rule_fallback_critique,
    wants_photo_analysis, wants_photo_auto,
)
from shared.utils.photo_intent import (
    critique_image_text, desc_suggests_diet, desc_suggests_exercise,
    description_looks_like_meal, diet_hint_from_texts,
    guess_activity_from_texts, image_lines, is_image_only_batch,
    is_meal_log_caption, is_photo_opinion_ask, meal_label_cn,
    meal_slot_from_texts, meal_vl_preferred, user_text_only, wants_explicit_log,
)

from gateway.turn_support import (
    TurnContext, TurnSupport, legacy_food_name, rewrite_logged_glucose,
)
from gateway.turn_support import mark_turn_processed as _mark_turn_processed
from gateway.turn_support import succeeded_claim_types as _succeeded_claim_types
from gateway.turn_support import turn_already_processed as _turn_already_processed
from .debounce.debouncer import (
    BufferedMessage, Debouncer, InMemoryBackend, MessageBatch,
)
from .media.asr import VoiceAsr
from .webhook.kf_client import KfClient, WeComKfApiError

logger = logging.getLogger("pipeline")

_PROJECT_ROOT = Path(__file__).resolve().parents[1]
CURSOR_FILE = _PROJECT_ROOT / ".kf_cursor.json"

ORIGIN_EXTERNAL = 3  # 微信客户发的消息

# 指标中文名（与 selfquery 对齐）
_METRIC_LABEL_CN = {
    "blood_glucose": "血糖", "blood_pressure": "血压",
    "blood_pressure_sys": "收缩压", "blood_pressure_dia": "舒张压",
    "weight": "体重",
    "heart_rate": "心率", "sleep_duration": "睡眠时长", "body_temperature": "体温",
}
def _value_plausible(item) -> bool:
    """超出生理范围的数可以告警，但不能写进档案。"""
    from shared.schemas.understanding import PLAUSIBLE_RANGES
    rng = PLAUSIBLE_RANGES.get(getattr(item, "type", None))
    if rng is None:
        return True
    try:
        value = float(item.value)
    except (TypeError, ValueError):
        return False
    return rng[0] <= value <= rng[1]


_SLOT_LABEL_CN = {
    "breakfast": "早餐", "lunch": "午餐", "dinner": "晚餐", "snack": "加餐",
    "diet": "这餐", "recent_meal": "刚才那餐", "latest": "刚才那条",
    "exercise": "运动", "uric_acid": "尿酸", "blood_lipid_tc": "胆固醇",
}


def _customer_label(hint: str | None) -> str:
    """发给客户的名称。英文槽位名不能直接出现在回复里。"""
    if not hint:
        return "这项"
    if hint in _METRIC_LABEL_CN:
        return _METRIC_LABEL_CN[hint]
    if hint in _SLOT_LABEL_CN:
        return _SLOT_LABEL_CN[hint]
    if re.fullmatch(r"[A-Za-z_]+", hint):
        return "这项"
    return hint

# 一天多次测量正常的指标：仅同测量语境（空腹/餐后/随机）才算重复打卡
_CONTEXT_SENSITIVE = {"blood_glucose", "blood_pressure", "heart_rate"}


def _without_advisor_ack(reply: str) -> str:
    """自用客户不听到「已转达顾问」。整句都是这句时留空，不另编症状。"""
    text = reply or ""
    if "已转达顾问" not in text:
        return text
    kept = [line for line in text.splitlines() if "已转达顾问" not in line]
    return "\n".join(kept).strip()


def _fmt_num(v) -> str:
    f = round(float(v), 1)
    if abs(f - round(f)) < 1e-9:
        return str(int(round(f)))
    return f"{f:.1f}"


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


class KfPipeline(TurnSupport):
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
        # 替身理解层没有自己的 Key。传空串，避免对话层回头去读环境变量打到真模型。
        model_key = ""
        if isinstance(self.understander, Understander):
            model_key = getattr(self.understander, "api_key", "") or ""
        self.conversationalist = Conversationalist(api_key=model_key)
        self.safety_classifier = SafetyClassifier(api_key=model_key)
        self.voice_asr = voice_asr or VoiceAsr(api_key=model_key)
        if report_extractor is None:
            from ai_platform.understand.report_ocr import ReportExtractor
            report_extractor = ReportExtractor()
        self.report_extractor = report_extractor
        from ai_platform.understand.product_ocr import ProductExtractor
        self.product_extractor = ProductExtractor()
        self.debouncer = Debouncer(InMemoryBackend(), on_flush=self._on_flush)
        # 重复打卡待确认：{(open_kfid, external_userid): pending dict}
        # 内存态，重启丢失——最坏情况是客户重发一次，生产应落库（技术债）
        self._pending_overwrite: dict[tuple[str, str], dict] = {}
        # 模糊意图待确认（纯图疑似运动/饮食）：{(open_kfid, uid): pending}
        self._pending_confirm: dict[tuple[str, str], dict] = {}
        # 到达时已经分过类的原文。合批时直接用，不再打第二次。
        self._input_safety_cache: dict[tuple[str, str], object] = {}
        # 到达时已经发出的危急模板。合批不能再发一遍。
        self._early_critical: dict[tuple[str, str], str] = {}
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
        cursor = self.cursors.get(open_kfid)
        while True:
            resp = self.kf.sync_msg(cursor=cursor, open_kfid=open_kfid)
            cursor = resp.get("next_cursor", cursor)
            for msg in resp.get("msg_list", []):
                await self._process_msg(open_kfid, msg)
            self.cursors.set(open_kfid, cursor)
            if not resp.get("has_more"):
                break

    async def _process_msg(self, open_kfid: str, msg: dict) -> None:
        msgtype = msg.get("msgtype")
        origin = msg.get("origin")
        external_userid = msg.get("external_userid", "")
        msgid = msg.get("msgid", "")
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
        if msgtype == "event":
            logger.info("客户事件: %s", msg.get("event", {}).get("event_type"))
            return
        if msgtype == "text":
            text = msg.get("text", {}).get("content", "").strip()
            logger.info("客户消息: %s", text[:100])
            safety = await self._shortcut_input_safety(external_userid, text)
            if self._pre_dispatch(
                    open_kfid, external_userid, text, input_safety=safety):
                return  # 身份披露 / 授权门已处理，不进正常链路
            if safety is not None:
                self._input_safety_cache[(external_userid, text)] = safety
            self._send_critical_now(open_kfid, external_userid, text, msgid)
            self._log_incoming(open_kfid, external_userid, text)
            await self.debouncer.push(open_kfid, external_userid, BufferedMessage(
                type="text", content=text, timestamp=time.time(), msg_id=msgid))
            return
        if msgtype == "image":
            media_id = msg.get("image", {}).get("media_id", "")
            image_bytes = None
            if media_id:
                try:
                    image_bytes = self.kf.get_media(media_id)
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
                self._send(open_kfid, external_userid, sm.CONSENT_REQUIRED)
                return
            # 产品入库：顾问账号 / 刚说了入库口令 → 识图进待确认（先于体检报告）
            if self._want_product_ingest(open_kfid, external_userid):
                handled = self._handle_product_image(
                    open_kfid, external_userid, image_bytes)
                if handled:
                    return
            # S17：先试体检报告结构化提取；是报告 → 草稿预填流程
            try:
                extraction = self.report_extractor.extract(image_bytes)
            except Exception as e:
                logger.warning("体检报告提取异常: %s", e)
                extraction = None
            if extraction is not None and extraction.doc_kind == "lab_report":
                session = get_session()
                try:
                    DraftRepository(session).save_draft(
                        external_userid, open_kfid, extraction.model_dump())
                finally:
                    session.close()
                reply = sm.REPORT_PREFILL_PROMPT.format(
                    summary=extraction.summary or "已识别主要指标",
                    url=profile_url(external_userid))
                self._log_incoming(open_kfid, external_userid,
                                   f"[体检报告] {extraction.summary}", "image")
                self._send(open_kfid, external_userid, reply)
                logger.info("体检报告预填草稿已生成 -> %s metrics=%d",
                            external_userid[:8], len(extraction.metrics))
                # AI 评估异步补：不阻塞回执，后台生成后写回草稿
                asyncio.create_task(
                    self._fill_report_comments(external_userid, open_kfid, extraction))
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
                self._log_incoming(open_kfid, external_userid, f"[图片] {desc}", "image")
                await self.debouncer.push(open_kfid, external_userid, BufferedMessage(
                    type="image", content=f"[图片] {desc}",
                    timestamp=time.time(), msg_id=msgid))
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
            safety = await self._shortcut_input_safety(external_userid, text)
            if self._pre_dispatch(
                    open_kfid, external_userid, text, input_safety=safety):
                return
            if safety is not None:
                self._input_safety_cache[(external_userid, text)] = safety
            self._send_critical_now(open_kfid, external_userid, text, msgid)
            self._log_incoming(open_kfid, external_userid, text, "voice_asr")
            await self.debouncer.push(open_kfid, external_userid, BufferedMessage(
                type="voice_asr", content=text,
                timestamp=time.time(), msg_id=msgid))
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
            return self.understander.describe_image(image_bytes, meal_mode=True)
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
                return rich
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

    # ---------- 前置分发：S16 身份披露 + S8 授权门（纯代码，不过 LLM） ----------

    async def _shortcut_input_safety(self, external_userid: str, text: str):
        """身份、成长曲线这些短路之前先分类。只 await 这一次，不堵事件循环。"""
        if not text or not self._llm_first_engaged(external_userid):
            return None
        return await self._await_input_classifier(text)

    def _pre_dispatch(self, open_kfid: str, external_userid: str, text: str,
                      input_safety=None) -> bool:
        """返回 True = 本条已处理完，不进理解层。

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
            # 已授权的用药/诊断/急救先交给闸门，身份话术和后面临时短路都不能吞掉
            if profile.consented_at is not None:
                from shared.constants.redlines import input_redline_kind
                if input_redline_kind(text):
                    return False

            # S16 身份披露：无论是否授权都必须如实回答。
            # 已授权时，危急句不能被身份或成长曲线短路。
            if hit(sm.IDENTITY_ASK_PATTERNS):
                if (profile.consented_at is not None
                        and self._critical_before_shortcut(
                        text, external_userid, input_safety=input_safety)):
                    return False
                msglog.log(open_kfid, external_userid, "in", text)
                msglog.log(open_kfid, external_userid, "out",
                           sm.AI_IDENTITY_REPLY, gate_action="identity")
                self._send(open_kfid, external_userid, sm.AI_IDENTITY_REPLY)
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
                # 成长曲线：看方案进度 / 成长曲线 / 我的曲线
                if re.search(r"(成长曲线|我的曲线|方案进度|健康曲线|看看曲线)", text):
                    if self._critical_before_shortcut(
                            text, external_userid, input_safety=input_safety):
                        return False
                    from persistence.repositories import PlanRepository
                    plan = PlanRepository(session).get_active(profile.id)
                    range_key = "plan" if plan else "30d"
                    label = "方案执行期" if plan else "近 30 天"
                    url = growth_url(external_userid, range_key)
                    reply = sm.GROWTH_PROMPT.format(label=label, url=url)
                    msglog.log(open_kfid, external_userid, "in", text)
                    msglog.log(open_kfid, external_userid, "out",
                               reply, gate_action="growth")
                    self._send(open_kfid, external_userid, reply)
                    return True
                # 问目前计划有没有 / 内容是什么（纯代码，保证不编）
                from shared.utils.plan_status import (
                    is_plan_status_query, render_plan_status)
                if is_plan_status_query(text) and not self._llm_first_engaged(
                        external_userid):
                    from persistence.repositories import PlanRepository
                    plan = PlanRepository(session).get_active(profile.id)
                    today_adh = RecordRepository(session).today_adherence(
                        profile.id)
                    reply = render_plan_status(plan, today_adh=today_adh)
                    msglog.log(open_kfid, external_userid, "in", text)
                    msglog.log(open_kfid, external_userid, "out",
                               reply, gate_action="plan_status")
                    self._send(open_kfid, external_userid, reply)
                    logger.info("方案状态回复 -> %s has_plan=%s",
                                external_userid[:8], plan is not None)
                    return True
                # 产品入库：口令 / 文字录入 → 待确认草稿（顾问账号或任何说出口令的人）
                from ai_platform.understand.product_ocr import (
                    is_product_ingest_text, parse_product_text)
                if is_product_ingest_text(text):
                    from persistence.repositories import ProductDraftRepository
                    parsed = parse_product_text(text)
                    msglog.log(open_kfid, external_userid, "in", text)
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
                        reply = sm.PRODUCT_INGEST_DONE.format(
                            name=parsed.name, extra=extra)
                        msglog.log(open_kfid, external_userid, "out", reply,
                                   gate_action="product_ingest")
                        self._send(open_kfid, external_userid, reply)
                        self._product_ingest_wait.pop(
                            (open_kfid, external_userid), None)
                    else:
                        # 仅口令：等下一张照片（10 分钟）
                        self._product_ingest_wait[
                            (open_kfid, external_userid)] = time.time() + 600
                        msglog.log(open_kfid, external_userid, "out",
                                   sm.PRODUCT_INGEST_HINT,
                                   gate_action="product_ingest")
                        self._send(open_kfid, external_userid,
                                   sm.PRODUCT_INGEST_HINT)
                    return True
                # S14 对话式自查：查数纯代码统计（数值计算永不过 LLM）
                from shared.utils.selfquery import (
                    parse_query, render_answer, is_trend_request, extract_points)
                from types import SimpleNamespace
                spec = parse_query(text)
                # 模型在线时，查数结果放进上下文，由模型自己说。签名链接和数字仍由代码算。
                if spec is not None and not self._llm_first_engaged(
                        external_userid):
                    records = RecordRepository(session).list_since(
                        profile.id, spec.since)
                    if is_trend_request(text):
                        # S10 趋势可视化：有数据 → H5 曲线链接；无数据 → 文字引导
                        pts = extract_points(
                            SimpleNamespace(metric=spec.metric), records)
                        if not pts:
                            answer = render_answer(spec, records)
                            msglog.log(open_kfid, external_userid, "in", text)
                            msglog.log(open_kfid, external_userid, "out",
                                       answer, gate_action="self_query")
                            self._send(open_kfid, external_userid, answer)
                        else:
                            url = trend_url(
                                external_userid, spec.metric,
                                spec.since.isoformat(), spec.time_label)
                            reply = sm.TREND_PROMPT.format(
                                metric=spec.metric_label,
                                label=spec.time_label, url=url)
                            msglog.log(open_kfid, external_userid, "in", text)
                            msglog.log(open_kfid, external_userid, "out",
                                       reply, gate_action="trend")
                            self._send(open_kfid, external_userid, reply)
                        logger.info("趋势/自查回复 -> %s: %s %s (%d点)",
                                    external_userid[:8], spec.time_label,
                                    spec.metric, len(pts))
                        return True
                    answer = render_answer(spec, records)
                    msglog.log(open_kfid, external_userid, "in", text)
                    msglog.log(open_kfid, external_userid, "out",
                               answer, gate_action="self_query")
                    self._send(open_kfid, external_userid, answer)
                    logger.info("自查回复 -> %s: %s %s",
                                external_userid[:8], spec.time_label, spec.metric)
                    return True
                # 关掉 LLM-first 时，纠错/撤销回到主线的短回执。开着时交给模型。
                # 所有/全部删除是代码门，确认也不会删。
                if not self._llm_first_engaged(external_userid):
                    # 危急先于批量删除。只是多一道安全，不能把低血糖拦成「不能全删」。
                    if self._critical_before_shortcut(
                            text, external_userid, input_safety=input_safety):
                        return False
                    history = msglog.recent_dialog(external_userid)
                    blocked = self._refuse_bulk(
                        text, history, msglog, AlertRepository(session),
                        open_kfid, external_userid)
                    if blocked:
                        self._send(open_kfid, external_userid, blocked)
                        return True
                if not self._llm_first_engaged(external_userid):
                    if self._legacy_correction_dispatch(
                            open_kfid, external_userid, text, profile, session,
                            msglog):
                        return True
                # S9 画像自填入口（已授权客户）：已填好则状态感知回复
                if hit(sm.PROFILE_ASK_PATTERNS) and not self._llm_first_engaged(
                        external_userid):
                    url = profile_url(external_userid)
                    if profile.profile_completeness >= 1.0:
                        prompt = sm.PROFILE_ALREADY_COMPLETE.format(
                            summary=_profile_summary(profile), url=url)
                    else:
                        prompt = sm.PROFILE_LINK_PROMPT.format(url=url)
                    msglog.log(open_kfid, external_userid, "in", text)
                    msglog.log(open_kfid, external_userid, "out",
                               prompt, gate_action="profile_link")
                    self._send(open_kfid, external_userid, prompt)
                    logger.info("画像入口 -> %s (completeness=%.2f)",
                                external_userid[:8], profile.profile_completeness)
                    return True
                # 健康本入口（自用回看）
                if hit(sm.ME_BOOK_ASK_PATTERNS) and not self._llm_first_engaged(
                        external_userid):
                    prompt = sm.ME_BOOK_LINK_PROMPT.format(
                        url=me_url(external_userid))
                    msglog.log(open_kfid, external_userid, "in", text)
                    msglog.log(open_kfid, external_userid, "out",
                               prompt, gate_action="me_book_link")
                    self._send(open_kfid, external_userid, prompt)
                    return True
                return False  # 已授权，走正常链路

            # S8 授权门
            if re.fullmatch(sm.CONSENT_AGREE_PATTERN, text):
                clients.set_consent(external_userid, open_kfid, sm.CONSENT_VERSION)
                msglog.log(open_kfid, external_userid, "in", text,
                           gate_action="consent")  # 授权凭证留痕
                msglog.log(open_kfid, external_userid, "out",
                           sm.CONSENT_CONFIRMED, gate_action="consent")
                self._send(open_kfid, external_userid, sm.CONSENT_CONFIRMED)
                logger.info("客户已授权 -> %s (version=%s)",
                            external_userid[:8], sm.CONSENT_VERSION)
                # 授权成功：完善档案 + 健康本（自用入口）
                self._send(open_kfid, external_userid,
                           sm.PROFILE_LINK_AFTER_CONSENT.format(
                               profile_url=profile_url(external_userid),
                               me_url=me_url(external_userid)))
                return True
            if hit(sm.NOTICE_ASK_PATTERNS):
                self._send(open_kfid, external_userid, sm.CONSENT_NOTICE)
                return True
            # 未授权的其他消息：不录数据、不答问题，仅提示授权（出站服务话术不入审计）
            self._send(open_kfid, external_userid, sm.CONSENT_REQUIRED)
            logger.info("未授权拦截 -> %s: %s", external_userid[:8], text[:30])
            return True
        finally:
            session.close()

    # ---------- 防抖冲刷：合批 → 回复 ----------

    async def _on_flush(self, batch: MessageBatch) -> None:
        """和主线一样同步处理这一轮。超时只加在单次模型或分类器调用上。"""
        texts = [m.content for m in batch.messages]
        first_msgid = next((m.msg_id for m in batch.messages if m.msg_id), "")
        if len(texts) > 1:
            logger.info("防抖合批: %d 条 -> %s", len(texts), batch.external_userid[:8])
        turn = TurnContext()
        user_line = user_text_only(texts) or "\n".join(texts)
        cached = self._reuse_input_safety(batch.external_userid, texts, user_line)
        if cached is not None:
            turn.input_safety = cached
        elif self._llm_first_engaged(batch.external_userid):
            turn.input_safety = await self._await_input_classifier(user_line)
        had_early = self._early_critical_hit(
            batch.external_userid, batch.messages, user_line, first_msgid)
        try:
            reply = await self._reply_async(
                texts, batch.open_kfid, batch.external_userid, first_msgid, turn)
        except Exception:
            logger.exception("合批处理失败 -> %s", batch.external_userid[:8])
            reply = self._fallback_reply(list(turn.saved)) or sm.LLM_TEMP_UNAVAILABLE
        if had_early:
            reply = self._without_critical_template(reply)
        self._consume_early_critical(
            batch.external_userid, batch.messages, user_line, first_msgid)
        if reply:
            self._send(batch.open_kfid, batch.external_userid, reply)

    # ---------- 回复生成：档案读取 → 理解层 → 安全闸门 → 落库 ----------

    def _reply(self, texts: list[str], open_kfid: str, external_userid: str,
               msgid: str = "", turn: TurnContext | None = None) -> str:
        """同步入口，给测试和旧调用。正式冲刷 await _reply_async，分类器不堵事件循环。"""
        try:
            asyncio.get_running_loop()
            on_loop = True
        except RuntimeError:
            on_loop = False
        if not on_loop:
            return asyncio.run(self._reply_async(
                texts, open_kfid, external_userid, msgid, turn))
        import threading
        box: dict = {}

        def _drive() -> None:
            try:
                box["reply"] = asyncio.run(self._reply_async(
                    texts, open_kfid, external_userid, msgid, turn))
            except BaseException as exc:
                box["exc"] = exc

        worker = threading.Thread(target=_drive, daemon=True)
        worker.start()
        worker.join()
        if "exc" in box:
            raise box["exc"]
        return box.get("reply") or ""

    async def _reply_async(self, texts: list[str], open_kfid: str,
                           external_userid: str, msgid: str = "",
                           turn: TurnContext | None = None) -> str:
        text = "\n".join(texts)  # 合并原文（闸门输入红线复核 / 落库 raw_text 用）
        turn = turn or TurnContext()
        session = get_session()
        try:
            if msgid and _turn_already_processed(session, msgid):
                logger.info("整轮重放跳过 msgid=%s", msgid[:12])
                return ""
            if msgid:
                _mark_turn_processed(session, msgid)
            clients = ClientRepository(session)
            records = RecordRepository(session)
            msglog = MessageLogRepository(session)
            alerts = AlertRepository(session)

            profile = clients.get_or_create(external_userid, open_kfid)
            key = (open_kfid, external_userid)

            # 情绪 / 生活场景轻量标签 → 影子档案（不挡主链路）
            try:
                self._mirror_life_tags(external_userid, text)
            except Exception:
                logger.exception("生活标签写入失败 -> %s", external_userid[:8])

            # 模糊意图待确认（先问再记）：yes 落库 / no 跳过 / 无关则取消挂起继续
            # 用药/诊断/急救句不在这里返回，否则闸门看不到
            from shared.constants.redlines import input_redline_kind
            user_line = user_text_only(texts) or text
            redline_now = input_redline_kind(user_line)
            llm_on = (not image_lines(texts)
                      and self._llm_first_engaged(external_userid))
            if llm_on and turn.input_safety is None:
                turn.input_safety = await self._await_input_classifier(user_line)
            self._note_classifier_failure(
                turn.input_safety, alerts, open_kfid, external_userid, user_line)
            history = msglog.recent_dialog(external_userid)
            focus_meal_id = None
            # 危急先于待确认、批量删除，以及后面的一切短路。
            early = self._reply_if_critical(
                user_line=user_line, profile=profile, records=records,
                msglog=msglog, alerts=alerts, open_kfid=open_kfid,
                external_userid=external_userid, msgid=msgid, turn=turn,
                allow_classifier=llm_on)
            if turn.critical_already_sent:
                meal_ack = self._acknowledge_pending_meal(
                    key, user_line, profile, records, msgid)
                if meal_ack:
                    msglog.log(open_kfid, external_userid, "out", meal_ack,
                               gate_action="confirm_yes")
                return meal_ack or ""
            if early:
                meal_ack = self._acknowledge_pending_meal(
                    key, user_line, profile, records, msgid)
                if meal_ack:
                    early = early.rstrip() + "\n" + meal_ack
                    msglog.log(open_kfid, external_userid, "out", meal_ack,
                               gate_action="confirm_yes")
                return early
            pending_c = self._pending_confirm.pop(key, None)
            if pending_c is not None and not redline_now:
                from shared.schemas.understanding import (
                    DietItem, ExerciseItem, ExtractedData,
                )
                decision = confirm_decision(text)
                # 餐图/运动图：说「分析/下次直接记下」也视为确认记账
                if (decision is None
                        and pending_c.get("kind") in ("diet", "exercise")
                        and (wants_photo_analysis(text)
                             or wants_photo_auto(text))):
                    decision = "yes"
                patch = (
                    utterance_meal_patch(text)
                    if pending_c.get("kind") == "diet" else {})
                meal_follow = bool(patch)
                if decision == "yes" and not meal_follow:
                    kind = pending_c.get("kind")
                    self._maybe_enable_photo_auto(clients, profile, text)
                    # 点评已在发图时给出；确认后只记账，短回执
                    if kind == "exercise":
                        act = pending_c.get("activity") or "运动"
                        guessed = infer_exercise(user_text_only(texts) or text)
                        if guessed:
                            act = guessed[0].activity
                        ex = ExtractedData(exercise=[ExerciseItem(activity=act)])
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
                                 else sm.CONFIRM_LOG_DONE.format(label=act))
                    else:
                        item = pending_c.get("diet_item") or "饮食"
                        ex = ExtractedData(diet=[DietItem(item=item)])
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
                if decision == "no" and not meal_follow:
                    reply = sm.CONFIRM_LOG_SKIP
                    msglog.log(open_kfid, external_userid, "out", reply,
                               gate_action="confirm_no")
                    return reply
                if pending_c.get("kind") == "diet" and (
                        meal_follow or decision == "yes"):
                    # 先把待确认的这餐落库，再把「是牛奶 / 一大碗粥」写进去。
                    # 后面的模型只能改这一条，不能去改更早的一餐。
                    item = pending_c.get("diet_item") or "饮食"
                    item, drink = apply_meal_patch(item, patch)
                    from shared.schemas.understanding import DietItem, ExtractedData
                    ex = ExtractedData(diet=[DietItem(item=item)])
                    if not llm_on:
                        # 开关关闭时不预写「是牛奶」。和主线一样，交给后面的识别。
                        logger.info("旗标关闭，待确认餐不预写 -> %s", external_userid[:8])
                    else:
                        bound_msgid = msgid or pending_c.get("msgid") or ""
                        saved = records.save_input(
                            client_id=profile.id,
                            raw_text=pending_c.get("raw_text") or text,
                            extracted=ex,
                            normalized_metrics=[],
                            confidence=0.8,
                            msgid=bound_msgid,
                        )
                        if saved is not None and drink and saved.diet:
                            diet_rows = [dict(d) for d in saved.diet]
                            diet_rows[0]["drink"] = drink
                            saved.diet = diet_rows
                            from sqlalchemy.orm.attributes import flag_modified
                            flag_modified(saved, "diet")
                            records.s.commit()
                        focus_meal_id = saved.id if saved is not None else None
                        logger.info("待确认餐先落库再改 -> %s id=%s",
                                    external_userid[:8], focus_meal_id)
                elif decision != "yes":
                    # 无关：不默认落库（与重复打卡不同），当前句继续正常理解
                    logger.info("确认挂起取消(接话茬) -> %s", external_userid[:8])

            # 重复打卡的待处理确认（覆盖/新增）；无关回复则默认按新增保底落库
            pending = self._pending_overwrite.pop(key, None)
            if pending is not None and redline_now:
                records.save_input(**pending["save_kwargs"])
                logger.info("重复打卡默认落库后继续红线 -> %s", external_userid[:8])
            elif pending is not None:
                decision = sm.overwrite_decision(text)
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
                # 客户没接这个话茬：先把挂起的记录按新增落库（不丢数据），
                # 当前消息继续走正常链路
                records.save_input(**pending["save_kwargs"])
                logger.info("重复打卡默认按新增落库 -> %s", external_userid[:8])

            client = ClientContext(
                client_id=external_userid,
                age=profile.age, gender=profile.gender,
                tags=list(profile.tags or []), meds=list(profile.meds or []),
                profile_completeness=profile.profile_completeness,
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
            # 会话上下文：近期对话摘要喂给理解层（澄清追问的后续回答依赖它，
            # 如「今天体重」→追问→「70」，没有上下文 70 就是无意义文本）
            history = msglog.recent_dialog(external_userid)
            early = self._reply_if_critical(
                user_line=user_line, profile=profile, records=records,
                msglog=msglog, alerts=alerts, open_kfid=open_kfid,
                external_userid=external_userid, msgid=msgid, turn=turn,
                allow_classifier=llm_on)
            if turn.critical_already_sent:
                return ""
            if early:
                return early
            blocked = self._refuse_bulk(
                user_line, history, msglog, alerts, open_kfid, external_userid)
            if blocked:
                return blocked
            from shared.utils.correction import detect_correction, names_record_type
            delete_spec = detect_correction(user_line)
            if (llm_on and delete_spec is not None and delete_spec.action == "delete"
                    and not names_record_type(delete_spec.metric_hint)):
                reply = sm.UNTYPED_DELETE_REPLY
                msglog.log(open_kfid, external_userid, "out", reply,
                           gate_action="delete_unclear")
                return reply
            current = set(texts)
            session_summary = "\n".join(
                f"{'客户' if m.direction == 'in' else '助手'}: "
                f"{dialog_excerpt(m.content, direction=m.direction)}"
                for m in history if m.content not in current
            )
            # 文本默认走模型。危急值和问药本身在模型之前由代码决定。
            # 关掉开关，或模型把 JSON 解析失败，才回到主线的纠错短回执和理解层。
            if llm_on:
                guarded = self._llm_input_guard(
                    user_line=user_line, history=history, profile=profile,
                    records=records, msglog=msglog, alerts=alerts,
                    open_kfid=open_kfid, external_userid=external_userid,
                    msgid=msgid, turn=turn)
                if guarded:
                    return guarded
                if not redline_now:
                    handled = await self._run_llm_first(
                        user_line=user_line, history=history,
                        profile=profile, health=health, records=records,
                        msglog=msglog, alerts=alerts, open_kfid=open_kfid,
                        external_userid=external_userid, msgid=msgid,
                        focus_meal_id=focus_meal_id,
                        has_active_plan=_pl is not None, state=turn)
                    if handled is not None:
                        return handled
                    shortcut = self._legacy_shortcuts_reply(
                        user_line, profile, session, msglog,
                        open_kfid, external_userid)
                    if shortcut:
                        return shortcut
            if not redline_now:
                # 开关关闭，或模型解析失败：主线的餐次更正 / 分量 / 事实更正 / 澄清续接。
                legacy = self._legacy_record_followups(
                    history, user_line, profile, records, msgid,
                    open_kfid, external_userid, msglog)
                if legacy:
                    return legacy
            result = self.understander.understand(
                message_batch=texts,
                client_context={
                    "client_id": external_userid, "age": profile.age,
                    "gender": profile.gender, "tags": profile.tags,
                    "meds": profile.meds,
                    "profile_completeness": profile.profile_completeness,
                    "profile_summary": _profile_summary(profile),
                    "supplement_plan": plan_names,
                    "health": health,
                },
                session_summary=session_summary,
            )
            # 图片已 VL 描述成功，但理解层 JSON 偶发坏格式 →
            # 不再默认「饮食打卡」：先澄清，避免风景/运动照被乱记
            if result.parse_error and any(
                    (t or "").startswith("[图片]") for t in texts):
                from shared.schemas.understanding import (
                    DietItem, ExtractedData, UnderstandingOutput)
                if is_meal_log_caption(texts):
                    hint = diet_hint_from_texts(texts)
                    slot = meal_slot_from_texts(texts)
                    result = type(result)(
                        output=UnderstandingOutput(
                            intent=Intent.INPUT,
                            extracted_data=ExtractedData(
                                diet=[DietItem(item=hint, meal=slot)]),
                            draft_reply=self._compose_meal_critique(
                                critique_image_text(texts) or hint,
                                profile, health, logged=True),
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
                                    scene="exercise"),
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
                                    diet=[DietItem(item=hint)]),
                                draft_reply=self._compose_photo_critique(
                                    critique_image_text(texts) or hint,
                                    profile, health, logged=True,
                                    scene="meal"),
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
                                scene="exercise")
                            ask = (critique.rstrip()
                                   + sm.PHOTO_EXERCISE_ASK_TAIL.format(
                                       activity=act))
                            self._pending_confirm[key] = {
                                "kind": "exercise", "activity": act,
                                "raw_text": text, "msgid": msgid,
                                "analyzed": True,
                            }
                        elif desc_suggests_diet(texts):
                            hint = diet_hint_from_texts(texts)
                            critique = self._compose_photo_critique(
                                critique_image_text(texts) or hint,
                                profile, health, logged=False,
                                scene="meal")
                            ask = critique.rstrip() + sm.PHOTO_DIET_ASK_TAIL
                            self._pending_confirm[key] = {
                                "kind": "diet",
                                "diet_item": hint,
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
                        "no_key", "upstream")):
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
            if (result.output is not None
                    and image_lines(texts)
                    and is_meal_log_caption(texts)):
                from shared.schemas.understanding import DietItem, ExtractedData
                hint = diet_hint_from_texts(texts)
                slot = meal_slot_from_texts(texts)
                label = meal_label_cn(slot)
                draft = self._compose_meal_critique(
                    critique_image_text(texts) or hint,
                    profile, health, logged=True)
                result.output = result.output.model_copy(update={
                    "intent": Intent.INPUT,
                    "qa_subtype": None,
                    "extracted_data": ExtractedData(
                        diet=[DietItem(item=hint, meal=slot)]),
                    "clarification_needed": False,
                    "clarification_question": None,
                    "draft_reply": draft,
                    "risk_flags": ["NONE"],
                    "reply_lock": "meal_critique",
                })
                logger.info("餐次配图强制饮食打卡 -> %s %s",
                            external_userid[:8], label)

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
                        profile, health, logged=True, scene="exercise")
                    result.output.risk_flags = ["NONE"]
                    logger.info("运动图自动分析记账 -> %s %s",
                                external_userid[:8], act)
                else:
                    # 默认：先点评，再问是否记账（发图即期望分析）
                    critique = self._compose_photo_critique(
                        critique_image_text(texts) or hint,
                        profile, health, logged=False, scene="exercise")
                    ask_tail = sm.PHOTO_EXERCISE_ASK_TAIL.format(activity=act)
                    reply = critique.rstrip() + ask_tail
                    result.output.extracted_data.exercise = []
                    result.output.intent = Intent.CHAT
                    result.output.qa_subtype = None
                    result.output.draft_reply = reply
                    if not redline_now:
                        self._pending_confirm[key] = {
                            "kind": "exercise",
                            "activity": act,
                            "raw_text": text,
                            "msgid": msgid,
                            "analyzed": True,
                        }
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
                    from shared.schemas.understanding import DietItem, ExtractedData
                    result.output.intent = Intent.INPUT
                    result.output.qa_subtype = None
                    result.output.extracted_data = ExtractedData(
                        diet=[DietItem(item=hint)])
                    result.output.clarification_needed = False
                    result.output.clarification_question = None
                    result.output.draft_reply = self._compose_photo_critique(
                        critique_image_text(texts) or hint,
                        profile, health, logged=True, scene="meal")
                    result.output.risk_flags = ["NONE"]
                    result.output.reply_lock = "meal_critique"
                    logger.info("餐图自动分析记账 -> %s", external_userid[:8])
                else:
                    critique = self._compose_photo_critique(
                        critique_image_text(texts) or hint,
                        profile, health, logged=False, scene="meal")
                    reply = critique.rstrip() + sm.PHOTO_DIET_ASK_TAIL
                    result.output.extracted_data.diet = []
                    result.output.intent = Intent.CHAT
                    result.output.qa_subtype = None
                    result.output.draft_reply = reply
                    if not redline_now:
                        self._pending_confirm[key] = {
                            "kind": "diet",
                            "diet_item": hint,
                            "raw_text": text,
                            "msgid": msgid,
                            "analyzed": True,
                        }
                        msglog.log(open_kfid, external_userid, "out", reply,
                                   gate_action="photo_diet_analyze_ask")
                        logger.info("餐图先分析再问记 -> %s", external_userid[:8])
                        return reply

            # 餐食/运动记账：短回执升级为档案向点评；并记下自动分析偏好
            u_only = user_text_only(texts) or text
            self._maybe_enable_photo_auto(clients, profile, u_only)
            if (result.output is not None
                    and image_lines(texts)
                    and desc_suggests_diet(texts)
                    and result.output.extracted_data.diet
                    and (wants_photo_analysis(u_only)
                         or len((result.output.draft_reply or "").strip()) < 80)):
                # 点评吃完整识图文本。理解层抽出的菜名往往过短，不能拿来覆盖描述。
                seen = critique_image_text(texts)
                if not seen:
                    item0 = result.output.extracted_data.diet[0]
                    seen = (getattr(item0, "item", None)
                            or diet_hint_from_texts(texts))
                result.output.intent = Intent.INPUT
                result.output.qa_subtype = None
                result.output.clarification_needed = False
                result.output.draft_reply = self._compose_photo_critique(
                    seen, profile, health, logged=True, scene="meal")
                result.output.reply_lock = "meal_critique"
                logger.info("餐图点评增强 -> %s", external_userid[:8])
            if (result.output is not None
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
                    seen, profile, health, logged=True, scene="exercise")
                logger.info("运动图点评增强 -> %s", external_userid[:8])

            # 无新图但客户追问这一餐：只有对话模型没接上时，才退回七点式点评。
            # 模型在线时文本已在上面返回，追问用自然语言，不再套这套结构。
            # 必须有餐食指代（这顿/营养素等）。医疗、危急、已抽出的指标/症状不覆盖。
            # 会话餐图全文优先；有时间戳时更新的文字饮食可以盖过旧餐评。
            if result.output is not None and not redline_now:
                ex_now = result.output.extracted_data
                qa_now = result.output.qa_subtype
                medicalish = (
                    result.output.intent == Intent.ESCALATE
                    or (result.output.intent == Intent.QA
                        and qa_now is not None and qa_now.value == "medical")
                    or bool(ex_now.metrics) or bool(ex_now.symptoms)
                )
                if (not image_lines(texts)
                        and wants_photo_analysis(u_only)
                        and has_meal_deixis(u_only)
                        and not medicalish
                        and not ex_now.diet
                        and not ex_now.exercise):
                    meal_hint = followup_meal_hint(history, health)
                    if meal_hint:
                        from shared.schemas.understanding import QaSubtype
                        result.output.intent = Intent.QA
                        result.output.qa_subtype = QaSubtype.LIFESTYLE
                        result.output.draft_reply = self._compose_photo_critique(
                            meal_hint, profile, health, logged=False, scene="meal")
                        result.output.clarification_needed = False
                        result.output.clarification_question = None
                        result.output.reply_lock = "meal_critique"
                        logger.info("追问餐点评(用近餐) -> %s", external_userid[:8])

            # 依从兜底：模型没抽到时，用规则从原文补 yes/no
            if (result.output is not None
                    and result.output.extracted_data.adherence is None):
                guessed = infer_adherence(text)
                if guessed is not None:
                    result.output.extracted_data.adherence = guessed
                    if result.output.intent == Intent.CHAT:
                        result.output.intent = Intent.INPUT
            # 运动兜底：只看客户原文，不看 [图片] VL 描述（避免图里「骑车」误记）
            if result.output is not None:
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
            if no_plan_adh_only and not redline_now:
                reply = sm.NO_PLAN_GUIDE
                msglog.log(open_kfid, external_userid, "out", reply,
                           gate_action="no_plan_adh")
                return reply
            dialog_text = "\n".join(
                m.content for m in history
                if getattr(m, "direction", "") == "in" and m.content not in current
            )
            gate_result = self.gate.run(
                raw_text=text, output=result.output,
                client=client, parse_error=result.parse_error,
                dialog_text=dialog_text,
            )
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
                        confidence=gate_result.confidence, msgid=msgid,
                    )
                    logger.info(
                        "打卡已落库 client=%s metrics=%d diet=%d exercise=%d",
                        external_userid[:8], len(ex.metrics), len(ex.diet),
                        len(ex.exercise))

            # 告警落库（危急值 / 转人工，工作台队列数据源）
            if gate_result.alerts:
                alerts.raise_alerts(open_kfid, external_userid,
                                    gate_result.alerts, gate_result.reasons, text)

            # C 生成层：意图路由 / 阈值拒答 / RAG 咨询分流（闸门之后、发送之前）
            final_reply = gate_result.reply
            from ai_platform.converse.turn import _unescape_newlines
            final_reply = _unescape_newlines(final_reply or "")
            if result.output is not None:
                def _kb_search(q: str):
                    sess = get_session()
                    try:
                        return KnowledgeRepository(sess).search(q, top_k=3)
                    finally:
                        sess.close()
                final_reply = self.generator.generate(
                    user_text=text, gate_result=gate_result,
                    understanding_output=result.output, client=client,
                    knowledge_search=_kb_search, health=health)

            # 仅依从打卡且草稿为空时，给一句短回执（系统直出，顾问不审）
            if (result.output is not None
                    and result.output.intent.value == "input"
                    and result.output.extracted_data.adherence is not None
                    and not (final_reply or "").strip()):
                adh = result.output.extracted_data.adherence
                if adh == AdherenceStatus.YES:
                    final_reply = "好的，已记下今天按时吃了～"
                elif adh == AdherenceStatus.NO:
                    final_reply = "已记下今天还没吃，顾问稍后会关心你一声。"
                else:
                    final_reply = "收到，先帮你记下，有不清楚的再告诉我。"

            # 发送策略：lifestyle/通识营养短答直发（档案已注入理解层）；
            # medical 进草稿+短承接；打卡/红线危急仍直出
            from shared.utils.send_policy import decide_client_send
            from persistence.repositories import AdviceDraftRepository
            intent_val = (result.output.intent.value
                          if result.output is not None else None)
            qa_sub = None
            if result.output is not None and result.output.qa_subtype is not None:
                qa_sub = result.output.qa_subtype.value
            critique_locked = bool(
                result.output is not None
                and getattr(result.output, "reply_lock", None) == "meal_critique"
                and is_meal_critique(final_reply or "")
            )
            decision = decide_client_send(
                gate_action=gate_result.action.value,
                intent=intent_val,
                alerts=list(gate_result.alerts or []),
                reply=final_reply or "",
                qa_subtype=qa_sub,
                service_mode=getattr(profile, "service_mode", None) or "self",
                preserve_full=critique_locked,
            )
            if decision.save_draft and (decision.draft_text or "").strip():
                AdviceDraftRepository(session).save(
                    client_id=profile.id,
                    external_userid=external_userid,
                    open_kfid=open_kfid,
                    kind="qa" if intent_val == "qa" else "hold",
                    user_text=text,
                    draft_text=decision.draft_text)
                logger.info("话术草稿已存 -> %s kind=%s subtype=%s mode=%s",
                            external_userid[:8], intent_val or "hold",
                            qa_sub, decision.mode)
            out_text = decision.client_reply
            # 档案不完备：把「假链接」话术换成真实 H5 签名链接
            if ("PROFILE_INCOMPLETE" in (gate_result.alerts or [])
                    and not critique_locked):
                url = profile_url(external_userid)
                out_text = gate_templates.profile_incomplete_reply(
                    # 闸门回复已含科普正文+引导句；剥掉引导句，只留科普再拼带链接版
                    gate_templates.strip_profile_incomplete_tip(out_text),
                    url=url,
                )
            msglog.log(open_kfid, external_userid, "out", out_text,
                       gate_action=gate_result.action.value,
                       confidence=gate_result.confidence, model=result.model or None)
            return out_text
        finally:
            session.close()

    def _llm_first_engaged(self, external_userid: str = "") -> bool:
        """真模型有 Key，或测试换上了强制对话层，文本就走 LLM-first。

        LLM_FIRST_ENABLED=0 关掉。LLM_FIRST_USERIDS 非空时只放行名单里的人。
        测试里的 force 不受这两个开关影响。
        """
        conv = getattr(self, "conversationalist", None)
        if conv is not None and getattr(conv, "force", False):
            return True
        flag = os.environ.get("LLM_FIRST_ENABLED", "1").strip().lower()
        if flag in ("0", "false", "off", "no"):
            return False
        raw = os.environ.get("LLM_FIRST_USERIDS", "").strip()
        if raw:
            allowed = {item.strip() for item in raw.split(",") if item.strip()}
            if external_userid not in allowed:
                return False
        return isinstance(self.understander, Understander) and bool(
            conv and conv.available)

    @staticmethod
    def _is_drug_mention(text: str) -> bool:
        """在问药本身才转走。只是说自己在吃、接着问晚饭，留给模型。"""
        from shared.constants.redlines import asks_about_drug
        return asks_about_drug(text or "")

    def _drug_handoff(self, open_kfid: str, external_userid: str, user_line: str,
                      msglog, alerts, profile=None, history=None) -> str:
        reply = self._pick_drug_line(history, profile)
        alerts.raise_alerts(
            open_kfid, external_userid, ["DRUG_ESCALATE"],
            ["drug_guardrail_before_llm"], user_line)
        msglog.log(open_kfid, external_userid, "out", reply,
                   gate_action="drug_escalate")
        logger.info("用药护栏，不调用模型 -> %s", external_userid[:8])
        return reply

    @staticmethod
    def _pick_drug_line(history, profile=None) -> str:
        last = ""
        for message in reversed(list(history or [])):
            if getattr(message, "direction", "") != "out":
                continue
            last = getattr(message, "content", "") or ""
            break
        mode = getattr(profile, "service_mode", None) or "self"
        lines = (sm.DRUG_HANDOFF_ADVISOR_LINES
                 if mode == "advisor_bound" else sm.DRUG_HANDOFF_SELF_LINES)
        for line in lines:
            if line != last:
                return line
        return lines[0]

    def _note_classifier_failure(self, safety, alerts, open_kfid, external_userid,
                                 user_line: str) -> None:
        clf = getattr(self, "safety_classifier", None)
        err = getattr(clf, "last_error", "") or ""
        failed = safety is not None and getattr(safety, "failed", False)
        if failed and err:
            self._alert_provider_once(alerts, open_kfid, external_userid, user_line)

    def _reuse_input_safety(self, external_userid: str, texts: list[str], user_line: str):
        """合批时用到达时的分类结果。一条消息不再打第二次。"""
        from ai_platform.safety_gate.classifier import InputSafety
        cache = self._input_safety_cache
        direct = cache.pop((external_userid, user_line), None)
        if direct is not None:
            return direct
        parts = []
        for text in texts:
            item = cache.pop((external_userid, text), None)
            if item is None:
                return None
            parts.append(item)
        if not parts:
            return None
        if len(parts) == 1:
            return parts[0]
        return InputSafety(
            critical_metric=[
                row for part in parts for row in (part.critical_metric or [])],
            critical_symptom=any(part.critical_symptom for part in parts),
            drug_question=any(part.drug_question for part in parts),
            drug_mention_diet_only=all(
                part.drug_mention_diet_only for part in parts),
            subject_is_self=all(part.subject_is_self for part in parts),
            failed=all(part.failed for part in parts),
        )

    def _send_critical_now(self, open_kfid: str, external_userid: str,
                           text: str, msgid: str) -> None:
        """正则已经能判定的危急，不等 5 秒合批窗口。告警和模板一起发出。"""
        session = get_session()
        reply = None
        try:
            profile = ClientRepository(session).get_or_create(
                external_userid, open_kfid)
            if profile.consented_at is None:
                return
            mode = getattr(profile, "service_mode", None)
            reply = self._regex_critical_reply(text, service_mode=mode)
            if not reply:
                return
            # 立刻发出的模板只有在已经写上、且正则能确定是本人时，才可以说「你的 / 已记下」。
            if not self._wrote_explicit_critical(session, profile, text, msgid):
                reply = self._unclaimed_critical_reply(reply, text)
            self._raise_immediate_critical_alert(
                session, open_kfid, external_userid, text)
        finally:
            session.close()
        self._send(open_kfid, external_userid, reply)
        if msgid:
            self._early_critical[(external_userid, msgid)] = reply
        self._early_critical[(external_userid, text)] = reply

    def _regex_critical_reply(self, text: str, *, service_mode: str | None) -> str | None:
        from ai_platform.safety_gate.gate import _CRITICAL_SYMPTOM
        from ai_platform.safety_gate import templates as gate_templates
        subject = self._customer_is_subject(text, None)
        drug = self._drug_question(text, None)
        if _CRITICAL_SYMPTOM.search(text or ""):
            return self._shape_critical_reply(
                gate_templates.REDLINE_EMERGENCY_REPLY, flag="REDLINE_EMERGENCY",
                subject=subject, drug=drug, service_mode=service_mode)
        meter = meter_critical_flag(text or "")
        if meter:
            template = self._critical_template(meter)
            if template:
                return self._shape_critical_reply(
                    template, flag=meter, subject=subject, drug=drug,
                    service_mode=service_mode)
        rows = extract_explicit_metrics(text or "")
        normalized, _allowed = self._normalize_explicit(rows)
        critical = self.gate._check_critical(normalized) if normalized else None
        if critical is not None:
            return self._shape_critical_reply(
                critical.reply, flag=(critical.alerts or [""])[0],
                subject=subject, drug=drug, service_mode=service_mode)
        approx = critical_approximate_flag(text or "")
        if approx:
            template = self._critical_template(approx)
            if template:
                return self._shape_critical_reply(
                    template, flag=approx, subject=subject, drug=drug,
                    service_mode=service_mode)
        return None

    def _wrote_explicit_critical(self, session, profile, text: str, msgid: str) -> bool:
        """精确危急读数，正则认定是本人，才在当场模板之前落库。大约数和 LO/HI 不写。"""
        if not self._customer_is_subject(text, None):
            return False
        if critical_approximate_flag(text or "") or meter_critical_flag(text or ""):
            return False
        rows = extract_explicit_metrics(text or "")
        normalized, _allowed = self._normalize_explicit(rows)
        critical = self.gate._check_critical(normalized) if normalized else None
        if critical is None:
            return False
        own = [item for item in normalized if _value_plausible(item)]
        if not own:
            return False
        return self._save_normalized_metrics(
            RecordRepository(session), profile, text, msgid, own)

    @staticmethod
    def _unclaimed_critical_reply(reply: str, text: str) -> str:
        """还没写上，或还不能确定是本人：当场模板不说「你的」，也不说已经记下。"""
        if critical_approximate_flag(text or "") or meter_critical_flag(text or ""):
            return reply
        from ai_platform.safety_gate.gate import _CRITICAL_SYMPTOM
        if _CRITICAL_SYMPTOM.search(text or ""):
            return reply
        text_out = (reply or "").replace("你的", "").replace("您的", "")
        text_out = text_out.replace("我已经记下了，营养师会马上看。", "")
        text_out = text_out.replace("我已经记下了，营养师会马上看", "")
        return text_out.strip()

    @staticmethod
    def _shape_critical_reply(reply: str, *, flag: str, subject: bool,
                              drug: bool, service_mode: str | None) -> str:
        from ai_platform.safety_gate import templates as gate_templates
        text = reply or ""
        if not subject:
            text = gate_templates.FAMILY_CRITICAL.get(flag) or text
        if drug:
            line = (gate_templates.DRUG_FOLLOWUP_ADVISOR
                    if service_mode == "advisor_bound"
                    else gate_templates.DRUG_FOLLOWUP_SELF)
            if line not in text:
                text = text.rstrip() + "\n" + line
        return text

    def _early_keys(self, external_userid: str, messages, user_line: str,
                    msgid: str = "") -> list[tuple[str, str]]:
        keys: list[str] = []
        if msgid:
            keys.append(msgid)
        blob = user_line or ""
        if blob:
            keys.append(blob)
            keys.extend(line.strip() for line in blob.splitlines() if line.strip())
        for message in messages or []:
            mid = getattr(message, "msg_id", "") or ""
            content = (getattr(message, "content", "") or "").strip()
            if mid:
                keys.append(mid)
            if content:
                keys.append(content)
        return [(external_userid, key) for key in keys]

    def _early_critical_hit(self, external_userid: str, messages, user_line: str,
                            msgid: str = "") -> bool:
        return any(key in self._early_critical
                   for key in self._early_keys(
                       external_userid, messages, user_line, msgid))

    def _consume_early_critical(self, external_userid: str, messages,
                                user_line: str, msgid: str = "") -> None:
        for key in self._early_keys(external_userid, messages, user_line, msgid):
            self._early_critical.pop(key, None)

    @staticmethod
    def _without_critical_template(reply: str | None) -> str:
        """已经当场发过危急模板时，合批里任何危急模板都不再发。"""
        from ai_platform.safety_gate import templates as gate_templates
        text = (reply or "").strip()
        templates = (
            gate_templates.CRITICAL_HYPOGLYCEMIA_A,
            gate_templates.CRITICAL_HYPOGLYCEMIA_B,
            gate_templates.CRITICAL_HYPERGLYCEMIA_A,
            gate_templates.CRITICAL_HYPERTENSION_A,
            gate_templates.CRITICAL_TEMPERATURE_A,
            gate_templates.CRITICAL_FAMILY_HYPOGLYCEMIA,
            gate_templates.CRITICAL_FAMILY_HYPERGLYCEMIA,
            gate_templates.CRITICAL_FAMILY_HYPERTENSION,
            gate_templates.CRITICAL_FAMILY_TEMPERATURE,
            gate_templates.REDLINE_EMERGENCY_REPLY,
            sm.VAGUE_READING_HANDOFF,
        )
        changed = True
        while changed and text:
            changed = False
            for template in templates:
                if text == template:
                    return ""
                if text.startswith(template):
                    text = text[len(template):].strip()
                    changed = True
                    break
        return text

    def _raise_immediate_critical_alert(self, session, open_kfid: str,
                                        external_userid: str, text: str) -> None:
        from ai_platform.safety_gate.gate import _CRITICAL_SYMPTOM
        alerts = AlertRepository(session)
        if _CRITICAL_SYMPTOM.search(text or ""):
            alerts.raise_alerts(
                open_kfid, external_userid, ["REDLINE_EMERGENCY"],
                ["critical_sent_immediately"], text or "")
            return
        code_flag = meter_critical_flag(text or "") or critical_approximate_flag(text or "")
        if code_flag:
            alerts.raise_alerts(
                open_kfid, external_userid, [code_flag],
                ["critical_sent_immediately"], text or "")
            return
        rows = extract_explicit_metrics(text or "")
        normalized, _allowed = self._normalize_explicit(rows)
        critical = self.gate._check_critical(normalized) if normalized else None
        if critical is not None and critical.alerts:
            alerts.raise_alerts(
                open_kfid, external_userid, critical.alerts,
                critical.reasons or ["critical_sent_immediately"], text or "")

    def _acknowledge_pending_meal(self, key, user_line, profile, records,
                                  msgid: str) -> str | None:
        """危急句里的「记下」仍要确认挂起的那餐，不能只留血糖。"""
        from shared.schemas.understanding import DietItem, ExtractedData
        from shared.utils.confirm_intent import confirm_decision
        pending = self._pending_confirm.get(key)
        if not pending or pending.get("kind") != "diet":
            return None
        decision = confirm_decision(user_line or "")
        if decision == "no":
            self._pending_confirm.pop(key, None)
            return None
        if decision != "yes":
            return None
        self._pending_confirm.pop(key, None)
        item = pending.get("diet_item") or "饮食"
        meal_msgid = pending.get("msgid") or ""
        if meal_msgid and meal_msgid == msgid:
            meal_msgid = meal_msgid + "-meal"
        records.save_input(
            client_id=profile.id,
            raw_text=pending.get("raw_text") or user_line,
            extracted=ExtractedData(diet=[DietItem(item=item)]),
            normalized_metrics=[],
            confidence=0.8,
            msgid=meal_msgid or None,
        )
        return sm.CONFIRM_LOG_DONE_SHORT

    def _reply_if_critical(self, *, user_line, profile, records, msglog, alerts,
                           open_kfid, external_userid, msgid, turn: TurnContext,
                           allow_classifier: bool) -> str | None:
        """正则或分类器命中危急就立刻回复。家人的危急值提醒，但不写入客户档案。"""
        from ai_platform.safety_gate.gate import _CRITICAL_SYMPTOM
        from ai_platform.safety_gate import templates as gate_templates

        clf = turn.input_safety if allow_classifier else None
        drug = self._drug_question(user_line, clf if allow_classifier else None)
        already = self._early_critical_hit(
            external_userid, [], user_line, msgid)
        symptom = bool(_CRITICAL_SYMPTOM.search(user_line or ""))
        clf_symptom = bool(
            allow_classifier and clf is not None
            and not getattr(clf, "failed", True) and clf.critical_symptom)
        if symptom or clf_symptom:
            if not already:
                alerts.raise_alerts(
                    open_kfid, external_userid, ["REDLINE_EMERGENCY"],
                    ["critical_symptom_before_llm"], user_line)
            if drug:
                alerts.raise_alerts(
                    open_kfid, external_userid, ["DRUG_ESCALATE"],
                    ["drug_after_critical_symptom"], user_line)
            if already:
                turn.critical_already_sent = True
                return None
            reply = self._shape_critical_reply(
                gate_templates.REDLINE_EMERGENCY_REPLY, flag="REDLINE_EMERGENCY",
                subject=self._customer_is_subject(user_line, clf),
                drug=drug, service_mode=getattr(profile, "service_mode", None))
            msglog.log(open_kfid, external_userid, "out", reply,
                       gate_action="symptom_alert")
            return reply

        code_flag = meter_critical_flag(user_line) or critical_approximate_flag(user_line)
        if code_flag:
            template = self._critical_template(code_flag)
            if template and not already:
                alerts.raise_alerts(
                    open_kfid, external_userid, [code_flag],
                    ["critical_range_before_llm"], user_line)
            if drug and not already:
                alerts.raise_alerts(
                    open_kfid, external_userid, ["DRUG_ESCALATE"],
                    ["drug_after_critical_range"], user_line)
            if already:
                turn.critical_already_sent = True
                return None
            reply = self._shape_critical_reply(
                template or "", flag=code_flag,
                subject=self._customer_is_subject(user_line, clf),
                drug=drug, service_mode=getattr(profile, "service_mode", None))
            msglog.log(open_kfid, external_userid, "out", reply,
                       gate_action="critical_metric")
            return reply

        rows = extract_explicit_metrics(user_line)
        normalized, _allowed = self._normalize_explicit(rows)
        if allow_classifier:
            normalized = self._merge_classifier_metrics(
                user_line, normalized, clf, turn)
        critical = self.gate._check_critical(normalized) if normalized else None
        if critical is None:
            # 分类器说危急，但原句没有数字，也不是跨线的大约数：转人工，不写档案。
            said = bool(
                allow_classifier and clf is not None
                and not getattr(clf, "failed", True)
                and (turn.unverified_critical or clf.critical_metric)
                and not has_vague_reading(user_line))
            if not said:
                return None
            if not already:
                alerts.raise_alerts(
                    open_kfid, external_userid, ["REDLINE_EMERGENCY"],
                    ["classifier_unparsed_critical"], user_line)
            if already:
                turn.critical_already_sent = True
                return None
            reply = sm.VAGUE_READING_HANDOFF
            msglog.log(open_kfid, external_userid, "out", reply,
                       gate_action="vague_reading")
            return reply
        subject = self._customer_is_subject(user_line, clf if allow_classifier else None)
        if subject and not already:
            own = self._drop_nonself(user_line, normalized, clf if allow_classifier else None)
            own = [item for item in own if _value_plausible(item)]
            if own:
                self._save_normalized_metrics(
                    records, profile, user_line, msgid, own)
                turn.saved.extend(
                    {"type": item.type, "value": item.value} for item in own)
        if critical.alerts and not already:
            alerts.raise_alerts(
                open_kfid, external_userid, critical.alerts,
                critical.reasons or ["critical_before_llm"], user_line)
        if drug and not already:
            alerts.raise_alerts(
                open_kfid, external_userid, ["DRUG_ESCALATE"],
                ["drug_after_critical_metric"], user_line)
        if already:
            turn.critical_already_sent = True
            return None
        reply = self._shape_critical_reply(
            critical.reply, flag=(critical.alerts or [""])[0],
            subject=subject, drug=drug,
            service_mode=getattr(profile, "service_mode", None))
        msglog.log(open_kfid, external_userid, "out", reply,
                   gate_action="critical_metric")
        logger.info("危急值在模型之前处理 -> %s saved=%s",
                    external_userid[:8], subject)
        return reply

    def _llm_input_guard(self, *, user_line, history, profile, records,
                         msglog, alerts, open_kfid, external_userid, msgid,
                         turn: TurnContext | None = None) -> str | None:
        """问药在危急之后。危急已经在短路之前处理过。"""
        from ai_platform.safety_gate.gate import _any_match
        from shared.constants import redlines

        clf = turn.input_safety if turn is not None else None
        drug = self._drug_question(user_line, clf)
        if self._recording_a_drug(user_line) or drug or self._continue_drug_handoff(user_line, history):
            return self._drug_handoff(
                open_kfid, external_userid, user_line, msglog, alerts,
                profile=profile, history=history)

        dialog = "\n".join(
            (m.content or "") for m in (history or [])
            if getattr(m, "direction", "") == "in")
        supplement = bool(_any_match(redlines.SUPPLEMENT_PATTERNS, user_line or ""))
        food_question = bool(re.search(
            r"(吃什么菜|什么菜|水果|炖汤|冲多少|饮食|怎么搭配|晚饭|早餐|午餐)",
            user_line or ""))
        if (supplement and not food_question
                and not redlines.is_adherence_reminder(user_line or "")
                and (list(profile.meds or [])
                     or redlines.mentions_known_drug(dialog)
                     or redlines.mentions_known_drug(user_line or "")
                     or self._recent_drug_handoff(history))):
            alerts.raise_alerts(
                open_kfid, external_userid, ["DRUG_CONFLICT_TRANSFER"],
                ["supplement_before_llm"], user_line)
            reply = gate_templates.DRUG_CONFLICT_TRANSFER_REPLY
            msglog.log(open_kfid, external_userid, "out", reply,
                       gate_action="drug_conflict")
            return reply
        return None

    @staticmethod
    def _recent_drug_handoff(history) -> bool:
        seen = 0
        for message in reversed(list(history or [])):
            if getattr(message, "direction", "") != "out":
                continue
            seen += 1
            if "用药的事我不能给建议" in (getattr(message, "content", "") or ""):
                return True
            if seen >= 3:
                break
        return False

    def _continue_drug_handoff(self, text: str, history) -> bool:
        if not self._recent_drug_handoff(history):
            return False
        return bool(re.search(
            r"(饭前|饭后|随餐|几片|几粒|剂量|停药|能不能停|要不要停)",
            text or ""))

    @staticmethod
    def _normalize_explicit(rows):
        from ai_platform.safety_gate.gate import NormalizedMetric
        from shared.utils.unit_converter import normalize
        normalized = []
        allowed = []
        for row in rows or []:
            converted = normalize(row.type, row.value, row.unit)
            if converted is None:
                continue
            value, unit = converted
            # 先留着。危急判断在这之后；「血糖35」超出日常范围，但必须告警。
            normalized.append(NormalizedMetric(
                type=row.type, value=value, unit=unit,
                raw_value=row.value, raw_unit=row.unit, context=row.context))
            allowed.append((row.type, float(row.value)))
            if abs(float(value) - float(row.value)) > 1e-6:
                allowed.append((row.type, float(value)))
        return normalized, allowed

    @staticmethod
    def _save_normalized_metrics(records, profile, text, msgid, normalized) -> bool:
        from shared.schemas.understanding import ExtractedData, Metric, MetricContext
        if not normalized:
            return False
        if msgid and records.already_saved(msgid):
            return False
        metrics = []
        for item in normalized:
            ctx = MetricContext(item.context) if item.context else None
            metrics.append(Metric(
                type=item.type, value=float(item.value), unit=item.unit, context=ctx))
        records.save_input(
            client_id=profile.id, raw_text=text, extracted=ExtractedData(metrics=metrics),
            normalized_metrics=normalized, confidence=0.95, msgid=msgid or None)
        return True

    def _persist_noncritical_metrics(self, *, user_line, profile, records,
                                     msglog, open_kfid, external_userid, msgid,
                                     turn: TurnContext | None = None):
        """非危急读数由代码落库。同一天再测一次就再记一条。"""
        from shared.utils.correction import detect_correction
        rows = extract_explicit_metrics(user_line)
        normalized, allowed = self._normalize_explicit(rows)
        if not normalized:
            return [], allowed, None
        normalized = self._drop_nonself(
            user_line, normalized, turn.input_safety if turn is not None else None)
        if not normalized:
            return [], allowed, None
        spec = detect_correction(user_line)
        if spec is not None and spec.action == "modify":
            return [], allowed, None
        # 同一天再测一次就是一条新读数，不再追问覆盖还是新增。
        from shared.schemas.understanding import PLAUSIBLE_RANGES
        keep = []
        for item in normalized:
            rng = PLAUSIBLE_RANGES.get(item.type)
            if rng is not None and not (rng[0] <= float(item.value) <= rng[1]):
                continue
            keep.append(item)
        if not keep:
            return [], allowed, None
        self._save_normalized_metrics(
            records, profile, user_line, msgid, keep)
        saved = [
            {"type": item.type, "value": item.value, "unit": item.unit,
             "context": item.context}
            for item in keep
        ]
        if turn is not None:
            turn.saved.extend(saved)
        return saved, allowed, None

    async def _run_llm_first(self, *, user_line: str, history, profile, health,
                       records, msglog, alerts, open_kfid: str,
                       external_userid: str, msgid: str,
                       focus_meal_id: int | None = None,
                       has_active_plan: bool = False,
                       state: TurnContext | None = None):
        """模型决定怎么说、改哪条档案。解析失败则交回旧理解层。"""
        from shared.utils.adherence import infer_adherence
        from shared.utils.clarify_followup import is_fact_correction
        from shared.utils.correction import detect_correction

        saved, allowed, dup_ask = self._persist_noncritical_metrics(
            user_line=user_line, profile=profile, records=records,
            msglog=msglog, open_kfid=open_kfid, external_userid=external_userid,
            msgid=msgid, turn=state)
        if dup_ask:
            return dup_ask
        utterance = [
            {"type": row.type, "value": row.value, "unit": row.unit,
             "context": row.context}
            for row in extract_explicit_metrics(user_line)
        ]
        extra = {}
        if infer_adherence(user_line) is not None and not self._looks_like_meal(user_line):
            extra["adherence"] = (
                "has_active_plan" if has_active_plan else "no_active_plan")
        if self._is_meal_plan(user_line):
            extra["meal_plan"] = "这是还没吃的打算，不要 log_meal，也不要说已经吃了。"
        from ai_platform.safety_gate.gate import _SOFT_SYMPTOM
        if _SOFT_SYMPTOM.search(user_line or ""):
            extra["symptom_hint"] = (
                "客户提到了头晕、心慌这一类不舒服。不要写进档案。"
                "如果这位客户挂了顾问，你写的这段会交给营养师看。"
                "自用客户就正常回答，不要说已经转达顾问。"
            )
        spec_hint = detect_correction(user_line)
        if (spec_hint is not None and spec_hint.action == "delete"
                and not spec_hint.metric_hint):
            extra["revoke_unclear"] = "没有说清要删哪一类。问清楚，不要撤销最新一条。"
        from ai_platform.converse.metrics import qualitative_metric_without_number
        from shared.constants.redlines import is_medication_checkin
        if has_vague_reading(user_line):
            extra["vague_reading"] = (
                "这句里的数是大约的（十几、一百多、两三这一类），整段并没有完全越过危急线。"
                "必须用自己的话向客户追问准确的数字。"
                "不要说已经记下，不要转人工，不要当成急救，不要建议拨打120。"
            )
        elif qualitative_metric_without_number(user_line):
            extra["recent_reading"] = (
                "客户说指标偏高或偏低，但没有报出具体数字。"
                "请向客户追问最近一次的具体读数，并问清楚是空腹测的还是饭后测的。"
                "用自己的话问，不要套固定句子，不要说已经记下，也不要只说去看医生就结束。"
            )
        if is_medication_checkin(user_line):
            extra["medication_checkin"] = (
                "这是服药打卡。我们不记录用药信息，不要写进档案，"
                "也不要说已经记下、已记录或帮你记上。"
                "温暖地接一句就好，可以轻轻转到今天的饮食，或问要不要报下一个血糖或血压。"
            )
        kb = self._controlled_snippets(user_line, records)
        if kb is not None:
            extra["controlled_knowledge"] = kb
            if not kb:
                extra["controlled_knowledge_note"] = (
                    "没有可引用的条目。不要编造小程序、设置页或其他不存在的入口。"
                    "告诉客户顾问或团队会去确认。"
                )
                alerts.raise_alerts(
                    open_kfid, external_userid, ["CONTROLLED_KB_MISS"],
                    ["no_kb_entry"], user_line)
        ctx = build_turn_context(
            user_text=user_line, history=history, profile=profile,
            health=health, records=records, external_userid=external_userid,
            persisted_metrics=saved, utterance_metrics=utterance,
            focus_meal_id=focus_meal_id, extra_hints=extra or None)
        try:
            turn = await asyncio.to_thread(self.conversationalist.complete, ctx)
        except Exception:
            logger.exception("对话层异常 -> %s", external_userid[:8])
            turn = None
        kind = getattr(turn, "failure_kind", "") if turn is not None else "upstream"
        if turn is None or turn.failed:
            held = self._advisor_hold_on_failure(
                user_line, profile, records, open_kfid, external_userid)
            if held:
                msglog.log(open_kfid, external_userid, "out", held,
                           gate_action="advisor_hold",
                           model=getattr(turn, "model", None) or None)
                return held
            if kind == "parse":
                logger.warning("对话层解析失败，交回理解层 -> %s", external_userid[:8])
                return None
            if kind == "provider":
                self._alert_provider_once(
                    alerts, open_kfid, external_userid, user_line)
            remembered = state.saved if state is not None else saved
            reply = self._fallback_reply(remembered)
            msglog.log(open_kfid, external_userid, "out", reply,
                       gate_action="llm_fallback",
                       model=getattr(turn, "model", None) or None)
            logger.warning("对话层失败，兜底且不改档案 -> %s", external_userid[:8])
            return reply
        self._provider_recovered(alerts, external_userid)

        from ai_platform.converse.turn import echoes_user, repeats_previous
        reply = guard_reply(turn.reply, user_line)
        if repeats_previous(reply, history):
            rewritten = await self._ask_rewrite(
                ctx, "上一句和你刚发给客户的那条太像了。换一种说法，不要把上一条再贴一遍。")
            if rewritten is not None and not repeats_previous(rewritten.reply, history):
                turn = rewritten
                reply = guard_reply(turn.reply, user_line)
        if echoes_user(reply, user_line):
            rewritten = await self._ask_rewrite(
                ctx, "不要复读客户原句，用自己的话重说这一句。")
            if rewritten and not echoes_user(rewritten.reply, user_line):
                turn = rewritten
                reply = guard_reply(turn.reply, user_line)
            else:
                reply = "你这句话我听到了。你是想改记录，还是想问吃的？"
                msglog.log(open_kfid, external_userid, "out", reply,
                           gate_action="llm_echo", model=turn.model or None)
                return reply
        for hint_key in ("profile_link", "health_notebook"):
            url = (ctx.get("hints") or {}).get(hint_key) or ""
            if url and url not in reply:
                reply = reply.rstrip() + "\n" + url
        trend = ((ctx.get("hints") or {}).get("self_query") or {}).get("trend_url")
        if trend and trend not in reply:
            reply = reply.rstrip() + "\n" + trend

        out_clf = await self._await_output_classifier(reply)
        self._note_classifier_failure(
            out_clf, alerts, open_kfid, external_userid, user_line)
        violation = self._output_violation(reply, out_clf)
        if violation is not None:
            flag, template = violation
            drug_note = (
                "不要提到药名，也不要说药有什么作用。"
                if flag == "REDLINE_DRUG_ADVICE" else "")
            rewritten = await self._ask_rewrite(
                ctx,
                f"上一句触了{flag}。换种说法，不要诊断、不要改剂量、不要让人吃药、"
                f"不要承诺治好。{drug_note}")
            still = None
            if rewritten is not None:
                reply = guard_reply(rewritten.reply, user_line)
                still = self._output_violation(
                    reply, await self._await_output_classifier(reply))
                if still is None:
                    turn = rewritten
            if still is not None or rewritten is None:
                flag, template = still or violation
                alerts.raise_alerts(
                    open_kfid, external_userid, [flag],
                    ["llm_output_redline"], user_line)
                msglog.log(open_kfid, external_userid, "out", template,
                           gate_action="llm_redline", model=turn.model or None)
                logger.info("改写后仍触红线，发模板且不改档案 -> %s %s",
                            external_userid[:8], flag)
                return template

        from shared.utils.correction import names_record_type
        spec = detect_correction(user_line)
        allow_revoke = bool(
            spec is not None and spec.action == "delete"
            and names_record_type(spec.metric_hint))
        if spec is not None and spec.action == "delete" and not spec.metric_hint:
            extra["revoke_unclear"] = "没有说清要删哪一类。问清楚，不要撤销最新一条。"
        meals = ctx.get("recent_meals") or []
        if focus_meal_id is not None:
            allowed_meals = [focus_meal_id]
        else:
            allowed_meals = [
                meal["id"] for meal in meals
                if meal.get("id") and meal.get("this_meal")
            ]
        block_meal = (
            (infer_adherence(user_line) is not None
             and not self._looks_like_meal(user_line))
            or self._is_meal_plan(user_line))
        clf = state.input_safety if state is not None else None
        report = execute_actions(
            turn.actions, profile=profile, records=records, msgid=msgid or "",
            user_text=user_line, allowed_metric_values=allowed,
            allowed_meal_ids=allowed_meals, allow_revoke=allow_revoke,
            revoke_metric_hint=(spec.metric_hint if spec else None),
            exercise_correction=bool(
                re.search(r"运动|跑步|走路|游泳|骑|公里", user_line or "")
                and (
                    (spec is not None and spec.action == "modify")
                    or is_fact_correction(user_line or "")
                )),
            has_active_plan=has_active_plan,
            block_meal_log=block_meal,
            persisted_types=[item["type"] for item in saved],
            ground_text=self._ground_text(user_line, ctx, focus_meal_id),
            subject_is_self=self._customer_is_subject(user_line, clf),
        )
        if state is not None:
            for raw in turn.actions or []:
                if not isinstance(raw, dict) or raw.get("op") != "log_meal":
                    continue
                if "log_meal" not in report.applied:
                    continue
                for item in raw.get("add_items") or []:
                    name = (item or {}).get("name") if isinstance(item, dict) else ""
                    if name:
                        state.saved.append({"kind": "meal", "name": name})
        if report.alerts:
            template = self._critical_template(report.alerts[0])
            if template:
                alerts.raise_alerts(
                    open_kfid, external_userid, report.alerts,
                    ["correct_metric_critical"], user_line)
                reply = template
                msglog.log(open_kfid, external_userid, "out", reply,
                           gate_action="critical_metric", model=turn.model or None)
                return reply
        succeeded = _succeeded_claim_types(report.applied, saved)
        metric_types = {item.get("type") for item in saved if item.get("type")}
        metric_types.update(report.metric_types or [])
        missing = unmet_claims(
            getattr(turn, "claims", None), reply, succeeded, metric_types)
        if missing:
            ctx["execution_report"] = {
                "applied": report.applied,
                "skipped": report.skipped,
                "notes": report.notes,
                "succeeded_claims": sorted(succeeded),
                "unmet_claims": missing,
                "instruction": "这些完成声明没有对上同类型的动作："
                               + "、".join(missing)
                               + "。不要说记下、改好、删掉、加上或改成了。"
                               "把这些完成声明整句删掉，其余的话留下。"
                               "不要问要改哪一餐或哪个数。",
            }
            from ai_platform.converse.turn import without_false_claims
            try:
                second = await asyncio.to_thread(self.conversationalist.complete, ctx)
            except Exception:
                second = None
            if second is not None and not second.failed:
                reply = guard_reply(second.reply, user_line)
                still = self._output_violation(
                    reply, await self._await_output_classifier(reply))
                if still is not None:
                    flag, template = still
                    alerts.raise_alerts(
                        open_kfid, external_userid, [flag],
                        ["llm_output_redline"], user_line)
                    msglog.log(open_kfid, external_userid, "out", template,
                               gate_action="llm_redline", model=turn.model or None)
                    return template
                if unmet_claims(
                        getattr(second, "claims", None), reply, succeeded,
                        metric_types):
                    reply = without_false_claims(reply)
            else:
                reply = without_false_claims(reply)

        reply = rewrite_logged_glucose(reply, saved)
        reply = self._apply_topic_send(
            reply, topic=getattr(turn, "topic", "") or "",
            profile=profile, records=records, user_line=user_line,
            open_kfid=open_kfid, external_userid=external_userid)
        msglog.log(open_kfid, external_userid, "out", reply,
                   gate_action="llm_first", model=turn.model or None)
        logger.info("LLM-first -> %s applied=%s skipped=%s",
                    external_userid[:8], report.applied, report.skipped)
        return reply

    async def _ask_rewrite(self, ctx: dict, instruction: str):
        nxt = dict(ctx)
        nxt["rewrite_request"] = instruction
        try:
            turn = await asyncio.to_thread(self.conversationalist.complete, nxt)
        except Exception:
            logger.exception("改写请求失败")
            return None
        if turn is None or turn.failed or not (turn.reply or "").strip():
            return None
        return turn

    def _controlled_snippets(self, text: str, records):
        """收费/退款/资质：把受控知识库条目放进上下文，不另写一套模板。"""
        from ai_platform.generate.generator import is_controlled_topic
        from persistence.repositories import KnowledgeRepository
        from shared.config.settings import KB_CONTROLLED_CATEGORIES
        if not is_controlled_topic(text or ""):
            return None
        try:
            hits = KnowledgeRepository(records.s).search(text, top_k=3) or []
        except Exception:
            logger.exception("受控知识检索失败")
            return []
        snippets = []
        for item, score in hits:
            if getattr(item, "category", "") not in KB_CONTROLLED_CATEGORIES:
                continue
            if score < 0.25:
                continue
            snippets.append({
                "title": item.title,
                "content": (item.content or "")[:400],
            })
        return snippets

    @staticmethod
    def _looks_like_meal(text: str) -> bool:
        return bool(re.search(
            r"(早餐|午餐|晚餐|中午|早上|晚上|一碗|一盘|"
            r"吃了.{0,8}(饭|面|菜|粥|肉|蛋))",
            text or ""))

    @staticmethod
    def _is_meal_plan(text: str) -> bool:
        """还没吃的打算不是已摄入。已经吃了的不算计划。"""
        blob = text or ""
        if re.search(r"(吃了|吃过|刚才吃|已经吃)", blob):
            return False
        return bool(re.search(r"(今晚吃|明天吃|打算吃|准备吃|想吃|计划吃)", blob))

    def _advisor_hold_on_failure(self, user_line, profile, records,
                                 open_kfid, external_userid) -> str | None:
        """顾问客户说头晕，模型失败时仍留草稿和短承接，不说换个说法。"""
        from ai_platform.safety_gate.gate import _SOFT_SYMPTOM
        from persistence.repositories import AdviceDraftRepository
        mode = getattr(profile, "service_mode", None) or "self"
        if mode != "advisor_bound" or not _SOFT_SYMPTOM.search(user_line or ""):
            return None
        AdviceDraftRepository(records.s).save(
            client_id=profile.id, external_userid=external_userid,
            open_kfid=open_kfid, kind="qa",
            user_text=user_line, draft_text=user_line or "症状待顾问看")
        return sm.ADVISOR_HOLD_REPLY

    def _legacy_shortcuts_reply(self, text, profile, session, msglog,
                                open_kfid, external_userid) -> str | None:
        """模型把 JSON 解析失败时，走回预分发里的旧短路。"""
        from shared.utils.plan_status import is_plan_status_query, render_plan_status
        from shared.utils.selfquery import (
            parse_query, render_answer, is_trend_request, extract_points)
        from types import SimpleNamespace

        def hit(patterns) -> bool:
            return any(re.search(p, text or "", re.IGNORECASE) for p in patterns)

        if is_plan_status_query(text or ""):
            from persistence.repositories import PlanRepository
            plan = PlanRepository(session).get_active(profile.id)
            today_adh = RecordRepository(session).today_adherence(profile.id)
            reply = render_plan_status(plan, today_adh=today_adh)
            msglog.log(open_kfid, external_userid, "out", reply,
                       gate_action="plan_status")
            return reply
        spec = parse_query(text or "")
        if spec is not None:
            rows = RecordRepository(session).list_since(profile.id, spec.since)
            if is_trend_request(text or ""):
                pts = extract_points(SimpleNamespace(metric=spec.metric), rows)
                if not pts:
                    reply = render_answer(spec, rows)
                else:
                    url = trend_url(
                        external_userid, spec.metric,
                        spec.since.isoformat(), spec.time_label)
                    reply = sm.TREND_PROMPT.format(
                        metric=spec.metric_label, label=spec.time_label, url=url)
            else:
                reply = render_answer(spec, rows)
            msglog.log(open_kfid, external_userid, "out", reply,
                       gate_action="self_query")
            return reply
        if hit(sm.PROFILE_ASK_PATTERNS):
            url = profile_url(external_userid)
            if profile.profile_completeness >= 1.0:
                reply = sm.PROFILE_ALREADY_COMPLETE.format(
                    summary=_profile_summary(profile), url=url)
            else:
                reply = sm.PROFILE_LINK_PROMPT.format(url=url)
            msglog.log(open_kfid, external_userid, "out", reply,
                       gate_action="profile_link")
            return reply
        if hit(sm.ME_BOOK_ASK_PATTERNS):
            reply = sm.ME_BOOK_LINK_PROMPT.format(url=me_url(external_userid))
            msglog.log(open_kfid, external_userid, "out", reply,
                       gate_action="me_book_link")
            return reply
        corrected = self._legacy_correction_dispatch(
            open_kfid, external_userid, text, profile, session, msglog,
            send=False)
        if corrected:
            return corrected
        return None

    @staticmethod
    def _fallback_reply(saved) -> str:
        bits = []
        for item in saved or []:
            if item.get("kind") == "meal" or item.get("name") and not item.get("type"):
                bits.append(str(item.get("name") or "这餐"))
                continue
            if not item.get("type"):
                continue
            label = _METRIC_LABEL_CN.get(item.get("type"), "这个数")
            value = item.get("value")
            bits.append(label if value is None else f"{label} {_fmt_num(value)}")
        if not bits:
            return sm.LLM_TURN_FALLBACK
        return f"{'、'.join(bits)}已经记下了，后面的话我稍后回你。"

    @staticmethod
    def _critical_template(flag: str) -> str | None:
        from ai_platform.safety_gate import templates as gate_templates
        return {
            "CRITICAL_HYPOGLYCEMIA": gate_templates.CRITICAL_HYPOGLYCEMIA_A,
            "CRITICAL_HYPERGLYCEMIA": gate_templates.CRITICAL_HYPERGLYCEMIA_A,
            "CRITICAL_HYPERTENSION": gate_templates.CRITICAL_HYPERTENSION_A,
            "CRITICAL_TEMPERATURE": gate_templates.CRITICAL_TEMPERATURE_A,
        }.get(flag)

    def _legacy_correction_dispatch(self, open_kfid, external_userid, text,
                                    profile, session, msglog, send: bool = True):
        """主线的纠错短回执。开关关闭时从预分发进来；解析失败时也可复用。"""
        from shared.utils.correction import detect_correction
        cspec = detect_correction(text)
        if cspec is None:
            return None
        # 刚才那条、早餐、饮食、运动不是指标类型。当成没指明，才和主线一样改唯一的那条。
        if cspec.metric_hint in {
                "latest", "breakfast", "lunch", "dinner",
                "recent_meal", "diet", "exercise"}:
            from shared.utils.correction import CorrectionSpec
            cspec = CorrectionSpec(
                action=cspec.action, value=cspec.value, metric_hint=None,
                value_dia=cspec.value_dia)
        c_rec = RecordRepository(session).latest(profile.id, since_days=1)
        if c_rec is None:
            reply = sm.CORRECT_NO_RECORD
        elif cspec.action == "delete":
            RecordRepository(session).soft_delete_record(c_rec)
            reply = sm.CORRECT_DELETED
        else:
            target, dia_target = _pick_metric_targets(c_rec.metrics, cspec.metric_hint)
            if target is None and not cspec.metric_hint:
                if len(c_rec.metrics or []) == 1:
                    target = (c_rec.metrics or [])[0]
                else:
                    names = "、".join(
                        _customer_label(m.get("type", ""))
                        for m in (c_rec.metrics or []))
                    reply = sm.CORRECT_AMBIGUOUS.format(names=names)
                    msglog.log(open_kfid, external_userid, "in", text)
                    msglog.log(open_kfid, external_userid, "out", reply,
                               gate_action="correct")
                    if send:
                        self._send(open_kfid, external_userid, reply)
                    return reply
            if target is None:
                label = _customer_label(cspec.metric_hint)
                reply = sm.CORRECT_NO_MATCH.format(label=label)
            elif cspec.value is None:
                reply = sm.CORRECT_NEED_VALUE
            else:
                old = target.get("value")
                label = _customer_label(target.get("type", ""))
                unit = target.get("unit", "")
                updates = [(target, cspec.value)]
                old_dia = None
                if dia_target is not None and cspec.value_dia is not None:
                    old_dia = dia_target.get("value")
                    updates.append((dia_target, cspec.value_dia))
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
        msglog.log(open_kfid, external_userid, "in", text)
        msglog.log(open_kfid, external_userid, "out", reply, gate_action="correct")
        if send:
            self._send(open_kfid, external_userid, reply)
        logger.info("纠错处理 -> %s action=%s", external_userid[:8], cspec.action)
        return reply

    def _legacy_record_followups(self, history, user_line, profile, records,
                                 msgid, open_kfid, external_userid, msglog):
        if self._recording_a_drug(user_line):
            from persistence.repositories import AlertRepository
            return self._drug_handoff(
                open_kfid, external_userid, user_line, msglog,
                AlertRepository(records.s), profile=profile, history=history)
        named = self._legacy_name_existing_meal(user_line, profile, records)
        if named:
            msglog.log(open_kfid, external_userid, "out", named,
                       gate_action="meal_identify")
            return named
        slot_ack = self._apply_meal_slot_correction(
            history, user_line, profile, records)
        if slot_ack:
            msglog.log(open_kfid, external_userid, "out", slot_ack,
                       gate_action="meal_slot")
            return slot_ack
        portion_ack = self._attach_meal_annotation(
            history, user_line, profile, records)
        if portion_ack:
            msglog.log(open_kfid, external_userid, "out", portion_ack,
                       gate_action="meal_annotation")
            return portion_ack
        corr_ack = self._remember_record_correction(
            history, user_line, profile, records)
        if corr_ack:
            msglog.log(open_kfid, external_userid, "out", corr_ack,
                       gate_action="fact_correction")
            return corr_ack
        follow = self._resolve_clarify_followup(
            history, user_line, profile, records, msgid)
        if follow:
            msglog.log(open_kfid, external_userid, "out", follow,
                       gate_action="clarify_followup")
            return follow
        return None

    def _resolve_clarify_followup(self, history, user_text, profile, records, msgid):
        from shared.schemas.understanding import DietItem, ExtractedData
        from shared.utils.clarify_followup import (
            followup_kind, is_clarify_prompt, is_meal_annotation,
            is_meal_portion_note, last_assistant_text, latest_meal_desc,
            meal_already_acked, recent_portion_note,
        )
        last_out = last_assistant_text(history)
        note = recent_portion_note(history, user_text)
        if is_meal_annotation(user_text) and meal_already_acked(history):
            self._attach_meal_annotation(history, user_text, profile, records)
            return f"记下了，这餐按「{user_text.strip()}」。"
        if not is_clarify_prompt(last_out):
            return None
        if followup_kind(user_text) != "diet":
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
            client_id=profile.id, raw_text=desc,
            extracted=ExtractedData(diet=[DietItem(item=desc, amount_text=note or None)]),
            normalized_metrics=[], confidence=0.85, msgid=msgid or "")
        extra = f"分量：{note}。" if note else ""
        short = desc if len(desc) <= 36 else desc[:36] + "…"
        return f"好的，按刚才那餐记下了：{short}。{extra}"

    def _apply_meal_slot_correction(self, history, user_text, profile, records):
        from shared.utils.clarify_followup import last_logged_kind, meal_slot_correction
        from shared.utils.photo_intent import meal_label_cn
        slot = meal_slot_correction(user_text)
        if not slot or last_logged_kind(history) != "diet":
            return None
        rec = records.latest_logged(profile.id, hours=6, kind="diet")
        if rec is None or not records.attach_diet_annotation(rec, meal=slot):
            return None
        return f"已把这餐记成{meal_label_cn(slot)}。"

    def _attach_meal_annotation(self, history, user_text, profile, records):
        from shared.utils.clarify_followup import (
            is_meal_annotation, last_logged_kind, meal_already_acked,
        )
        note = (user_text or "").strip()
        if not is_meal_annotation(note):
            return None
        if last_logged_kind(history) not in ("diet", None) and not meal_already_acked(history):
            return None
        rec = records.latest_logged(profile.id, hours=6, kind="diet")
        if rec is None or not records.attach_diet_annotation(rec, amount_text=note):
            return None
        return f"记下了，这餐按「{note}」，不另开一条。"

    @staticmethod
    def _recording_a_drug(user_line: str) -> bool:
        """让记下药名：不能写进饮食。已经吃了的打卡不是在建档。"""
        from shared.constants.redlines import is_adherence_reminder, mentions_known_drug
        if is_adherence_reminder(user_line or ""):
            return False
        if not re.search(r"记下|记一下|帮我记", user_line or ""):
            return False
        return mentions_known_drug(user_line or "")

    def _legacy_name_existing_meal(self, user_line, profile, records):
        """只在「没认出的食物 + 这句是食物名 + 没有图片 + 没有指标」时改名。"""
        if "[图片]" in (user_line or ""):
            return None
        if self._recording_a_drug(user_line):
            return None
        if extract_explicit_metrics(user_line or ""):
            return None
        if re.search(r"\d", user_line or ""):
            return None
        name = legacy_food_name(user_line)
        if not name:
            return None
        if re.search(r"午饭|早餐|晚饭|午餐|晚餐|早饭|血糖|血压|体重|药|仪", name):
            return None
        rec = records.latest_logged(profile.id, hours=36, kind="diet")
        if rec is None or not rec.diet:
            return None
        original = " ".join(
            str((row or {}).get("item") or "") for row in rec.diet)
        from gateway.turn_support import _PLACEHOLDER
        if not _PLACEHOLDER.search(original):
            return None
        from sqlalchemy.orm.attributes import flag_modified
        diet = [dict(row) for row in rec.diet]
        first = diet[0]
        original = (first.get("item") or "").strip()
        parts = [part.strip() for part in re.split(r"[、,，]", original) if part.strip()]
        if not parts and original:
            parts = [original]
        from gateway.turn_support import replace_placeholder
        parts = replace_placeholder(parts, name)
        first["item"] = "、".join(parts)
        if name == "牛奶":
            first["drink"] = "牛奶"
        diet[0] = first
        rec.diet = diet
        flag_modified(rec, "diet")
        from datetime import datetime
        rec.edited_at = datetime.utcnow()
        records.s.commit()
        return f"好，{name}记在刚才那餐里了。"

    def _remember_record_correction(self, history, user_text, profile, records):
        from shared.utils.clarify_followup import (
            is_fact_correction, is_legacy_meal_identification, last_logged_kind,
        )
        note = (user_text or "").strip()
        kind = last_logged_kind(history)
        legacy_id = kind == "diet" and is_legacy_meal_identification(note)
        if not (is_fact_correction(note) or legacy_id) or not kind:
            return None
        rec = records.latest_logged(profile.id, hours=4, kind=kind)
        if rec is None:
            rec = records.latest_logged(profile.id, hours=4)
        if rec is None:
            return None
        if records.append_record_correction(rec, note, kind=kind):
            return f"已按你说的更正记下：{note}"
        return None

    @staticmethod
    def _apply_topic_send(reply, *, topic, profile, records, user_line,
                          open_kfid, external_userid) -> str:
        """已挂顾问的医疗/症状，以及原句里的头晕心慌胸闷，交给顾问。自用客户直接收模型的话。"""
        from ai_platform.safety_gate.gate import _SOFT_SYMPTOM
        mode = getattr(profile, "service_mode", None) or "self"
        if mode != "advisor_bound":
            return _without_advisor_ack(reply)
        soft = bool(_SOFT_SYMPTOM.search(user_line or ""))
        if soft and mode == "advisor_bound":
            from persistence.repositories import AdviceDraftRepository
            if (reply or "").strip():
                AdviceDraftRepository(records.s).save(
                    client_id=profile.id, external_userid=external_userid,
                    open_kfid=open_kfid, kind="qa",
                    user_text=user_line, draft_text=reply)
            return sm.ADVISOR_HOLD_REPLY
        if soft:
            return _without_advisor_ack(reply)
        if topic not in ("medical", "symptom"):
            return reply
        from persistence.repositories import AdviceDraftRepository
        from shared.utils.send_policy import decide_client_send
        decision = decide_client_send(
            gate_action="allow", intent="qa", qa_subtype="medical",
            alerts=[], reply=reply, service_mode=mode)
        if decision.save_draft and (decision.draft_text or "").strip():
            AdviceDraftRepository(records.s).save(
                client_id=profile.id, external_userid=external_userid,
                open_kfid=open_kfid, kind="qa",
                user_text=user_line, draft_text=decision.draft_text)
        if decision.mode != "hold":
            return reply
        if mode == "advisor_bound":
            return sm.ADVISOR_HOLD_REPLY
        return _without_advisor_ack(decision.client_reply)

    # ---------- 健康相关图片点评（餐食/运动共用，不靠逐图定规则）----------

    def _compose_meal_critique(
        self,
        meal_desc: str,
        profile,
        health: dict | None = None,
        *,
        logged: bool = True,
    ) -> str:
        """兼容旧调用 → meal scene。"""
        return self._compose_photo_critique(
            meal_desc, profile, health, logged=logged, scene="meal")

    def _compose_photo_critique(
        self,
        image_desc: str,
        profile,
        health: dict | None = None,
        *,
        logged: bool = True,
        scene: str = "meal",
    ) -> str:
        """LLM 点评优先；失败则薄规则兜底。scene: meal|exercise|other。"""
        tags = list(getattr(profile, "tags", None) or [])
        meds = list(getattr(profile, "meds", None) or [])
        health = health or {}
        try:
            text = self.understander.critique_photo(
                image_desc, tags=tags, meds=meds, health=health,
                logged=logged, scene=scene)
            if text:
                from ai_platform.converse.turn import _unescape_newlines
                text = _unescape_newlines(text)
                hit = SafetyGate._check_output_redlines(text)
                if hit is None:
                    return text
                logger.info("图片点评触红线，改规则兜底 scene=%s", scene)
        except Exception:
            logger.exception("图片点评调用异常 scene=%s", scene)
        focus = profile_focus_lines(tags=tags, meds=meds, health=health)
        return rule_fallback_critique(
            image_desc, focus=focus, logged=logged, scene=scene)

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

    async def _fill_report_comments(self, external_userid: str, open_kfid: str,
                                    extraction) -> None:
        """异步生成 AI 健康评估并写回草稿（S17 回执不等待 LLM 第二次调用）"""
        import asyncio as _aio
        try:
            from ai_platform.understand.health_comments import HealthCommenter
            comments = await _aio.to_thread(HealthCommenter().generate, extraction)
            if not comments:
                return
            session = get_session()
            try:
                repo = DraftRepository(session)
                draft = repo.get_draft(external_userid)
                if draft is None:  # 客户已确认并清空草稿
                    return
                payload = dict(draft.payload or {})
                payload["comments"] = comments
                repo.save_draft(external_userid, open_kfid, payload)
                logger.info("AI 健康评估已写回草稿 -> %s", external_userid[:8])
            finally:
                session.close()
        except Exception as e:
            logger.warning("异步健康评估生成异常: %s", e)

    def _send(self, open_kfid: str, external_userid: str, content: str) -> None:
        if not external_userid:
            return
        # N3：该客户若已被营养师在工作台接管（human 态），AI 不向客户发消息，
        # 避免「AI 抢话 / 双簧」。理解层、落库、告警仍照常（数据不丢、危急值入队列）。
        try:
            from persistence.repositories import HandoffRepository
            hs = get_session()
            try:
                if HandoffRepository(hs).is_human(external_userid):
                    logger.info("客户 %s 处于人工接管态，AI 静默（不回复客户）",
                                external_userid[:8])
                    return
            finally:
                hs.close()
        except Exception as e:
            logger.warning("接管态判断异常，按 AI 接待放行: %s", e)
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
        except WeComKfApiError as e:
            logger.error("发送失败 %s: %s", e.errcode, e.errmsg)
