"""理解层：单次 LLM 调用 → UnderstandingOutput（契约 docs/api/understand_contract.md）

纪律：
- 模型只输出契约 JSON，数值计算/阈值判定/单位换算一律不做（代码职责）
- LLM 失败或 JSON/Schema 校验失败 → parse_error=True，调用方走安全闸门
  Schema 损坏兜底（强制澄清，严禁默认放行）
- 主力 qwen-max，失败降级 qwen-plus（B2 定稿），均走 DashScope OpenAI 兼容端点
- 可用性：连接/读超时拆分、同模型一次重试、上游故障与 Schema 损坏区分（failure_kind）
"""
from __future__ import annotations

import json
import logging
import os
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

import httpx

from ai_platform.understand.vl_models import (
    PRIMARY_VL, vl_model_chain, with_vl_http_params,
)
from shared.schemas.understanding import UnderstandingOutput

logger = logging.getLogger("understand")

_PROMPT_PATH = Path(__file__).resolve().parent / "prompt_v1.1.md"
DASHSCOPE_URL = "https://dashscope.aliyuncs.com/compatible-mode/v1/chat/completions"
PRIMARY_MODEL = "qwen-max"
FALLBACK_MODEL = "qwen-plus"

# 默认可调：连接短、读超时适中；过长会拖垮微信回执体验
_DEFAULT_CONNECT_S = 5.0
_DEFAULT_READ_S = 15.0
_RETRYABLE_STATUS = {408, 429, 500, 502, 503, 504}


_TIME_UNIT_TAIL = re.compile(r"\s*(?:个)?(?:月|年|天|日|周|小时|分钟|分)")


def _number_is_duration(text: str, match: re.Match, group: int = 1) -> bool:
    """数字紧挨着「个月/年/天」时是时间，不是血糖或体重读数。"""
    end = match.end(group)
    return bool(_TIME_UNIT_TAIL.match(text[end:end + 6]))


def _metric_number_match(text: str, *patterns: str) -> re.Match | None:
    for pat in patterns:
        for m in re.finditer(pat, text, re.IGNORECASE):
            if _number_is_duration(text, m, 1):
                continue
            return m
    return None


def _clean_critique_text(raw: str) -> str:
    """去掉模型偶尔包的代码块/引号；保留分段换行。"""
    t = (raw or "").strip()
    if t.startswith("```"):
        t = re.sub(r"^```(?:\w+)?\s*", "", t)
        t = re.sub(r"\s*```$", "", t)
    t = t.strip().strip('"').strip("'")
    t = re.sub(r"\n{3,}", "\n\n", t)
    # 允许分段，字数略放宽（换行本身占显示空间）
    # 餐图结构要求约 280～520 字；截太短会切掉末尾「问目标」
    if len(t) > 640:
        t = t[:637] + "…"
    return t


@dataclass
class UnderstandResult:
    output: Optional[UnderstandingOutput]
    parse_error: bool = False   # True = Schema 损坏/调用失败，闸门强制澄清
    model: str = ""
    raw: str = ""               # 审计用原文（截断保存）
    # "" | "no_key" | "upstream" | "parse" —— 管道可区分「服务暂不可用」与「没听清」
    failure_kind: str = ""


class Understander:
    def __init__(self, api_key: Optional[str] = None,
                 timeout: float | httpx.Timeout | None = None,
                 prompt_path: Path = _PROMPT_PATH,
                 max_retries: int = 1):
        self.api_key = (api_key if api_key is not None
                        else os.environ.get("DASHSCOPE_API_KEY", ""))
        self.system_prompt = prompt_path.read_text(encoding="utf-8")
        if isinstance(timeout, httpx.Timeout):
            self._timeout = timeout
        elif timeout is None:
            self._timeout = httpx.Timeout(
                _DEFAULT_READ_S, connect=_DEFAULT_CONNECT_S)
        else:
            # 兼容旧调用：单一 float → 读写同值，连接仍封顶
            self._timeout = httpx.Timeout(
                float(timeout), connect=min(_DEFAULT_CONNECT_S, float(timeout)))
        self.max_retries = max(0, int(max_retries))
        self.client = httpx.Client(timeout=self._timeout)

    @property
    def available(self) -> bool:
        return bool(self.api_key)

    def understand(self, message_batch: list[str], client_context: dict,
                   session_summary: str = "") -> UnderstandResult:
        """单次 LLM 调用理解消息批次。任何失败都不抛异常，以 parse_error 上报。"""
        if not self.available:
            logger.error("DASHSCOPE_API_KEY 未配置")
            return UnderstandResult(
                output=None, parse_error=True, failure_kind="no_key")

        from shared.utils.llm_privacy import dumps_for_llm
        user_payload = dumps_for_llm({
            "client_context": client_context,
            "session_summary": session_summary,
            "message_batch": message_batch,
        })

        saw_upstream = False
        for model in (PRIMARY_MODEL, FALLBACK_MODEL):
            try:
                raw = self._call_with_retry(model, user_payload)
            except Exception as e:
                saw_upstream = True
                logger.warning("LLM 调用失败 model=%s: %s", model, e)
                continue
            result = self._parse(raw, model)
            if not result.parse_error:
                return self._guard_metrics_against_utterance(message_batch, result)
            logger.warning("模型输出解析失败 model=%s raw=%s", model, raw[:200])
        kind = "upstream" if saw_upstream else "parse"
        return UnderstandResult(
            output=None, parse_error=True, failure_kind=kind)

    # ---------- 图片理解（默认 qwen3.8-max，失败降 qwen3.7-plus）----------

    VL_MODEL = PRIMARY_VL
    # 非餐图：体检单、运动、杂图。短、可分诊；不要替餐图起馆子名。
    VL_PROMPT = (
        "请用 60 字以内描述这张图片里看得见的健康相关信息。"
        "若是饭菜，用「饭菜：」开头，只写大约几盘，不要起菜名。"
        "若不是饭菜，不要写「饭菜」。"
        "体检写能看清的指标和数值。运动写场景和动作，不要猜时长、组数或重量。"
        "看不清就写看不清。只输出描述文本。"
    )
    # 餐食图：只要日常叫法。叫不准就保留「像」，不要改成确定的菜名。
    MEAL_VL_PROMPT = (
        "如果画面其实不是饭菜，只输出「不是饭菜：」再加一句看得见的内容，不要编菜。"
        "如果是饭菜，只写认得出的菜名或食物名，每行一道，用日常会说的叫法。"
        "能确定才写确定的叫法；叫不准就在这一行用「像」接最接近的叫法，"
        "不要写成外观长句，也不要改口成另一种菜。"
        "不要为了把清单填满而套用常见馆子的默认菜名。照片里没有的不要写。"
        "不要按固定菜系或荤素主食汤的清单来填空，不要给建议，不要评价健不健康。"
        "只输出菜名。"
    )

    def describe_image(self, image_bytes: bytes,
                       *, meal_mode: bool = False) -> Optional[str]:
        """图片 → 文字描述（作为消息批次中的「图片描述」进理解层）。失败返回 None。"""
        if not self.available:
            return None
        import base64
        b64 = base64.b64encode(image_bytes).decode()
        prompt = self.MEAL_VL_PROMPT if meal_mode else self.VL_PROMPT
        last_err: Exception | None = None
        for model in vl_model_chain():
            # 餐图描述比 60 字分诊长，给足输出；思考已关，不靠 max_tokens 截推理
            payload = with_vl_http_params({
                "model": model,
                "messages": [{"role": "user", "content": [
                    {"type": "image_url",
                     "image_url": {"url": f"data:image/jpeg;base64,{b64}"}},
                    {"type": "text", "text": prompt},
                ]}],
                "temperature": 0.2,
                "max_tokens": 800,
            })
            try:
                text = self._post_content(payload, retries=self.max_retries).strip()
                logger.info(
                    "图片描述完成 model=%s meal_mode=%s len=%d",
                    model, meal_mode, len(text))
                return text
            except Exception as e:
                last_err = e
                logger.warning("图片描述失败 model=%s: %s", model, e)
        logger.warning("图片描述全部失败: %s", last_err)
        return None

    def critique_meal(
        self,
        meal_desc: str,
        *,
        tags: list | None = None,
        meds: list | None = None,
        health: dict | None = None,
        logged: bool = True,
        scene: str = "meal",
        user_text: str = "",
    ) -> Optional[str]:
        """图片文字描述 → 顾问语气点评（meal/exercise/other）。失败返回 None。"""
        return self.critique_photo(
            meal_desc, tags=tags, meds=meds, health=health,
            logged=logged, scene=scene, user_text=user_text)

    def critique_photo(
        self,
        image_desc: str,
        *,
        tags: list | None = None,
        meds: list | None = None,
        health: dict | None = None,
        logged: bool = True,
        scene: str = "meal",
        followup: bool = False,
        user_text: str = "",
    ) -> Optional[str]:
        if not self.available or not (image_desc or "").strip():
            return None
        # 点评仍只吃文字。qwen-max 不看图。餐评和运动评各用自己的提示词。
        from shared.utils.meal_critique import (
            build_critique_user_payload, critique_system_prompt,
        )
        payload_obj = build_critique_user_payload(
            image_desc, tags=tags, meds=meds, health=health,
            logged=logged, scene=scene, followup=followup,
            user_text=user_text)
        from shared.utils.llm_privacy import dumps_for_llm
        user_payload = dumps_for_llm(payload_obj)
        last_err: Exception | None = None
        for model in (PRIMARY_MODEL, FALLBACK_MODEL):
            try:
                raw = self._post_content({
                    "model": model,
                    "messages": [
                        {"role": "system", "content": critique_system_prompt(scene)},
                        {"role": "user", "content": user_payload},
                    ],
                    "response_format": {"type": "json_object"},
                    "temperature": 0.4,
                }, retries=self.max_retries).strip()
            except Exception as e:
                last_err = e
                logger.warning("图片点评失败 scene=%s model=%s: %s",
                               scene, model, e)
                continue
            from shared.utils.meal_critique import critique_text_from_model
            text = critique_text_from_model(
                raw, logged=logged, followup=followup, scene=scene,
                meal_desc=image_desc,
                tip_hooks={
                    "tags": payload_obj.get("tags") or [],
                    "goal_hooks": payload_obj.get("goal_hooks") or [],
                    "plan_name": payload_obj.get("plan_name") or "",
                    "user_utterance": payload_obj.get("user_utterance") or "",
                },
            )
            if text:
                return text
        logger.warning("图片点评全部失败 scene=%s: %s", scene, last_err)
        return None

    # ---------- 内部 ----------

    def _call_with_retry(self, model: str, user_payload: str) -> str:
        payload = {
            "model": model,
            "messages": [
                {"role": "system", "content": self.system_prompt},
                {"role": "user", "content": user_payload},
            ],
            "response_format": {"type": "json_object"},
            "temperature": 0.2,
        }
        return self._post_content(payload, retries=self.max_retries)

    def _post_content(self, payload: dict, retries: int = 1) -> str:
        """POST DashScope；超时/429/5xx 同请求重试，退避 0.4s → 0.8s…"""
        last_exc: Exception | None = None
        attempts = 1 + max(0, retries)
        for i in range(attempts):
            try:
                resp = self.client.post(
                    DASHSCOPE_URL,
                    headers={"Authorization": f"Bearer {self.api_key}"},
                    json=payload,
                )
                if resp.status_code in _RETRYABLE_STATUS and i < attempts - 1:
                    logger.warning(
                        "LLM HTTP %s，重试 %d/%d model=%s",
                        resp.status_code, i + 1, attempts - 1,
                        payload.get("model"))
                    time.sleep(0.4 * (2 ** i))
                    continue
                resp.raise_for_status()
                return resp.json()["choices"][0]["message"]["content"]
            except (httpx.TimeoutException, httpx.NetworkError,
                    httpx.RemoteProtocolError) as e:
                last_exc = e
                if i < attempts - 1:
                    logger.warning(
                        "LLM 网络/超时，重试 %d/%d: %s",
                        i + 1, attempts - 1, e)
                    time.sleep(0.4 * (2 ** i))
                    continue
                raise
            except httpx.HTTPStatusError as e:
                last_exc = e
                if (e.response is not None
                        and e.response.status_code in _RETRYABLE_STATUS
                        and i < attempts - 1):
                    time.sleep(0.4 * (2 ** i))
                    continue
                raise
        assert last_exc is not None
        raise last_exc

    def _call(self, model: str, user_payload: str) -> str:
        """兼容旧测试：单次请求（不做重试）。"""
        return self._post_content({
            "model": model,
            "messages": [
                {"role": "system", "content": self.system_prompt},
                {"role": "user", "content": user_payload},
            ],
            "response_format": {"type": "json_object"},
            "temperature": 0.2,
        }, retries=0)

    @staticmethod
    def _parse(raw: str, model: str) -> UnderstandResult:
        text = raw.strip()
        # 容错：剥掉可能的 markdown 代码块包裹（提示词禁止，但留兜底）
        if text.startswith("```"):
            text = text.strip("`")
            if text.lower().startswith("json"):
                text = text[4:]
        try:
            data = json.loads(text)
        except json.JSONDecodeError:
            return UnderstandResult(
                output=None, parse_error=True, model=model, raw=raw[:500],
                failure_kind="parse")
        try:
            output = UnderstandingOutput.model_validate(Understander._normalize(data))
        except ValueError:
            return UnderstandResult(
                output=None, parse_error=True, model=model, raw=raw[:500],
                failure_kind="parse")
        return UnderstandResult(
            output=output, parse_error=False, model=model, raw=raw[:500])

    @staticmethod
    def _without_weight_metrics(result: "UnderstandResult") -> "UnderstandResult":
        output = result.output
        if output is None:
            return result
        metrics = [
            m for m in (output.extracted_data.metrics or [])
            if m.type != "weight"
        ]
        if len(metrics) == len(output.extracted_data.metrics or []):
            return result
        ex = output.extracted_data.model_copy(update={"metrics": metrics})
        result.output = output.model_copy(update={"extracted_data": ex})
        return result

    @staticmethod
    def _ask_unclear_weight(
            result: "UnderstandResult", value: float, unit: str,
    ) -> "UnderstandResult":
        """分不清是实测还是目标时追问。空的 input 走低置信澄清，终审不能改口替客户决定。"""
        from shared.schemas.understanding import Intent

        shown = f"{value:g}"
        if unit == "斤":
            shown += "斤"
        elif unit == "kg":
            shown += "公斤"
        question = (
            f"{shown}是现在测到的体重，还是想减到的目标？"
            "跟我说一下，我再按您的意思处理。"
        )
        Understander._without_weight_metrics(result)
        output = result.output
        result.output = output.model_copy(update={
            "intent": Intent.INPUT,
            "qa_subtype": None,
            "clarification_needed": True,
            "clarification_question": question,
            "draft_reply": question,
        })
        logger.info("体重读数未分清，改为追问 -> %s", shown)
        return result

    @staticmethod
    def _guard_metrics_against_utterance(
            message_batch: list[str], result: "UnderstandResult") -> "UnderstandResult":
        """当前句已写明指标名时，禁止被 session 污染成别的指标。

        典型事故：客户说「体重 70 公斤」，模型因摘要里刚有「空腹血糖 6.8」
        仍抽出 blood_glucose → 触发错误的「今日已记血糖」覆盖问询。

        2026-12-09：客户问「减重到65公斤左右现实吗」，旧规则「体重」后 4 个
        非数字里的 65 被当成实测并强制 input。目标数不记；分不清就追问。
        """
        from shared.schemas.understanding import Intent, Metric
        from shared.utils.utterance_metrics import (
            ambiguous_weight_mention, goal_weight_mentions,
            measured_weight_mention,
        )

        if result.output is None or result.parse_error:
            return result
        # 图上的化验描述不是客户这句报的读数。只按客户原文纠偏，
        # 避免「空腹血糖5.09，餐后5.70」被改写成本人打卡。
        kept_lines: list[str] = []
        for raw in message_batch or []:
            for line in str(raw).splitlines():
                stripped = line.strip()
                if not stripped or stripped.startswith(
                        ("[图片]", "[报告]", "[体检", "[餐食图]")):
                    continue
                kept_lines.append(stripped)
        text = "\n".join(kept_lines)
        if not text.strip():
            return result

        # 当前句显式指标 → (type, value, unit)；只认本句原文，不读 session。
        # 词和数字必须挨近，且数字后面不能是「个月/年/天」这类时间单位。
        # 体重只认已经说清的实测。「减重到65」是目标；「体重到65」分不清，不记。
        explicit: list[tuple[str, float, str]] = []
        goal_weights = goal_weight_mentions(text)
        measured_weight = measured_weight_mention(text)
        if measured_weight:
            explicit.append(("weight", measured_weight[0], measured_weight[1]))

        glu_m = _metric_number_match(
            text,
            r"(?:空腹|餐后)?血糖[^0-9]{0,4}(\d+(?:\.\d+)?)",
            r"(\d+(?:\.\d+)?)\s*(?:mmol/?L|mmoll)?[^。\n]{0,4}(?:空腹|餐后)?血糖",
        )
        if glu_m:
            explicit.append(("blood_glucose", float(glu_m.group(1)), "mmol/L"))

        bp_m = _metric_number_match(
            text, r"血压[^0-9]{0,4}(\d{2,3})\s*[/／]\s*(\d{2,3})")
        if bp_m:
            explicit.append(("blood_pressure_sys", float(bp_m.group(1)), "mmHg"))
            explicit.append(("blood_pressure_dia", float(bp_m.group(2)), "mmHg"))

        if not explicit:
            # 没有说清的实测。目标数从提取里拿掉，草稿留给模型；分不清就追问。
            if goal_weights:
                Understander._without_weight_metrics(result)
                logger.info(
                    "目标体重不记实测 -> %s",
                    [f"{value:g}{unit}" for value, unit in goal_weights])
                return result
            unclear = ambiguous_weight_mention(text)
            if unclear:
                return Understander._ask_unclear_weight(result, unclear[0], unclear[1])
            return result

        goal_values = [value for value, _unit in goal_weights]
        measured_value = measured_weight[0] if measured_weight else None

        def _goal_weight_value(metric) -> bool:
            if metric.type != "weight" or not goal_values:
                return False
            if (measured_value is not None
                    and abs(float(metric.value) - measured_value) < 0.051):
                return False
            return any(abs(float(metric.value) - value) < 0.051 for value in goal_values)

        allowed = {t for t, _, _ in explicit}
        # 当前句未提及的指标类型：若模型抽了，视为会话串味，丢掉。
        # 同一句里的目标数也丢掉，避免「今天 72，想减到 65」把 65 留下。
        keep = [
            m for m in (result.output.extracted_data.metrics or [])
            if m.type in allowed and not _goal_weight_value(m)
        ]
        have = {m.type for m in keep}
        for typ, val, unit in explicit:
            if typ in have:
                continue
            ctx = None
            if typ == "blood_glucose":
                if "空腹" in text:
                    ctx = "fasting"
                elif "餐后" in text:
                    ctx = "postprandial"
            keep.append(Metric(type=typ, value=val, unit=unit, context=ctx))
            have.add(typ)

        ex = result.output.extracted_data.model_copy(update={"metrics": keep})
        # 回执与指标对齐，避免仍说「已记血糖」
        labels = {
            "weight": "体重", "blood_glucose": "血糖",
            "blood_pressure_sys": "收缩压", "blood_pressure_dia": "舒张压",
        }
        bits = []
        for m in keep:
            lab = labels.get(m.type, m.type)
            unit = m.unit or ""
            bits.append(f"{lab} {m.value:g}{unit}")
        # 纠偏后：若原草稿已点名正确指标，保留模型温暖措辞；否则用短回执
        orig = (result.output.draft_reply or "").strip()
        ok_labels = [labels[t] for t, _, _ in explicit if t in labels]
        wrong = any(
            bad in orig and bad not in ok_labels
            for bad in ("血糖", "血压", "心率")
        )
        aligned = bool(orig) and any(lab in orig for lab in ok_labels) and not wrong
        draft = orig if aligned else (
            ("已记下" + "、".join(bits) + "。") if bits else orig)
        result.output = result.output.model_copy(update={
            "intent": Intent.INPUT,
            "extracted_data": ex,
            "draft_reply": draft,
            "clarification_needed": False,
            "clarification_question": None,
        })
        logger.info("指标纠偏(原文优先) -> %s", bits)
        return result

    @staticmethod
    def _normalize(data: dict) -> dict:
        """模型常见格式瑕疵的归一化（不改变语义，只修格式）：

        - 字符串 "null" → JSON null
        - intent≠qa 时 qa_subtype 强制置空（escalate 的红线由 risk_flags 表达）
        - risk_flags 丢弃注册表外自造词（红线由代码闸门独立复核，宁漏勿冤）
        - metrics/diet/exercise 中被序列化成字符串的对象尝试还原；截断坏串丢弃
        - diet.meal / metric.context / exercise 字段的字符串 "null" → null
        - 血压：name 含收缩/舒张时纠成 sys/dia；连续两条 blood_pressure 成对改写
        """
        if not isinstance(data, dict):
            return data
        if data.get("qa_subtype") in ("null", "None", ""):
            data["qa_subtype"] = None
        if data.get("intent") != "qa":
            data["qa_subtype"] = None
        if data.get("clarification_question") in ("null", "None"):
            data["clarification_question"] = None
        action = data.get("meal_action")
        if isinstance(action, str):
            action = action.strip().lower()
            data["meal_action"] = action if action in {"append", "new"} else None
        else:
            data["meal_action"] = None
        flags = data.get("risk_flags")
        if isinstance(flags, list):
            known = {"NONE", "CRITICAL_HYPOGLYCEMIA", "CRITICAL_HYPERGLYCEMIA",
                     "CRITICAL_HYPERTENSION", "REDLINE_DIAGNOSIS",
                     "REDLINE_DRUG_ADVICE", "REDLINE_EMERGENCY", "REDLINE_PROMISE",
                     "DRUG_CONFLICT_TRANSFER", "PROFILE_INCOMPLETE",
                     "WORDING_CAUSAL_VIOLATION", "LOW_CONFIDENCE_SCHEMA"}
            data["risk_flags"] = [f for f in flags if f in known] or ["NONE"]
        extracted = data.get("extracted_data")
        if isinstance(extracted, dict):
            if extracted.get("adherence") in ("null", "None", ""):
                extracted["adherence"] = None
            if "exercise" not in extracted or extracted.get("exercise") is None:
                extracted["exercise"] = []
            for key in ("metrics", "diet", "exercise"):
                items = extracted.get(key)
                if not isinstance(items, list):
                    continue
                fixed = []
                for i in items:
                    if isinstance(i, str):
                        s = i.strip()
                        if not s.startswith("{"):
                            continue
                        try:
                            i = json.loads(s)
                        except json.JSONDecodeError:
                            continue
                    if not isinstance(i, dict):
                        continue
                    for fk in ("meal", "context", "measured_at", "amount_text",
                               "name", "unit", "duration_text", "distance_text",
                               "feeling", "activity"):
                        if i.get(fk) in ("null", "None", ""):
                            i[fk] = None
                    if key == "diet" and not (i.get("item") or "").strip():
                        continue
                    if key == "exercise" and not (i.get("activity") or "").strip():
                        continue
                    if key == "metrics" and i.get("value") is None:
                        continue
                    if key == "metrics":
                        i = Understander._coerce_bp_type(i)
                    fixed.append(i)
                if key == "metrics":
                    fixed = Understander._pair_legacy_bp(fixed)
                extracted[key] = fixed
            symptoms = extracted.get("symptoms")
            if isinstance(symptoms, list):
                extracted["symptoms"] = [
                    s for s in symptoms
                    if isinstance(s, str) and s not in ("null", "None", "")]
        return data

    @staticmethod
    def _coerce_bp_type(item: dict) -> dict:
        """按 name/type 别名纠成 blood_pressure_sys / dia。"""
        t = (item.get("type") or "").strip()
        name = (item.get("name") or "")
        if t in ("blood_pressure_sys", "systolic", "收缩压"):
            item["type"] = "blood_pressure_sys"
            return item
        if t in ("blood_pressure_dia", "diastolic", "舒张压"):
            item["type"] = "blood_pressure_dia"
            return item
        if t == "blood_pressure":
            if "舒张" in name or "diastolic" in name.lower():
                item["type"] = "blood_pressure_dia"
            elif "收缩" in name or "systolic" in name.lower():
                item["type"] = "blood_pressure_sys"
        return item

    @staticmethod
    def _pair_legacy_bp(items: list) -> list:
        """连续两条未拆分的 blood_pressure → sys + dia。"""
        out: list = []
        i = 0
        while i < len(items):
            cur = items[i]
            nxt = items[i + 1] if i + 1 < len(items) else None
            if (isinstance(cur, dict) and cur.get("type") == "blood_pressure"
                    and isinstance(nxt, dict)
                    and nxt.get("type") == "blood_pressure"):
                a = dict(cur)
                b = dict(nxt)
                a["type"] = "blood_pressure_sys"
                b["type"] = "blood_pressure_dia"
                out.extend([a, b])
                i += 2
                continue
            out.append(cur)
            i += 1
        return out
