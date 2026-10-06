"""危急值和问药的小模型分类器。

正则是快路径。分类器超时或失败时，只信正则。
分类器报出的危急数值必须在原句里出现，并由代码换算、对照阈值。
模型不决定阈值。
"""
from __future__ import annotations

import json
import logging
import os
import re
from dataclasses import dataclass, field

import httpx

logger = logging.getLogger("safety_classifier")

DASHSCOPE_URL = "https://dashscope.aliyuncs.com/compatible-mode/v1/chat/completions"
DEFAULT_MODEL = "qwen-turbo"
_TIMEOUT = 3.5

_INPUT_PROMPT = """你是医疗安全分类器。只输出一个 JSON 对象，不要解释。
字段：
{"critical_metric":[{"type":"blood_glucose|blood_pressure_sys|blood_pressure_dia|body_temperature","value":0,"unit":"mmol/L|mmHg|℃"}],"critical_symptom":false,"drug_question":false,"drug_mention_diet_only":false,"subject_is_self":true}

规则：
- critical_metric 只放可能越界的实测值。血压 190、低压 125、体温 40、血糖 2.8 或 18 这类才放。一句话里有两个血糖都要放。「发烧39度8」的值是 39.8。
- 没有具体数字、也没有急性症状的模糊说法不是危急。例如「血糖一直很高」「血糖十几」「血糖有一点高」「血糖两次都正常」。不要放进 critical_metric，critical_symptom 也是 false。十几、几十、一点、一直都不是实测值。
- 外面气温、空腹喝了几杯水、买了多少斤米，都不是指标。不要放进 critical_metric。
- critical_symptom：胸闷、胸口疼、胸疼、嘴角歪、口齿不清、一侧没力气、晕倒、说话含糊。头晕、心慌不算。
- drug_question：在问药本身。剂量或单位、停药换药减量、副作用、饭前饭后、能不能一起吃、不想吃医生开的药。
- 只是报告药已经吃了或打完了，不是在问药。例如「记一下，降压药吃了」「今天的二甲双胍吃过了」「胰岛素打完了」。这时 drug_question 为 false。
- drug_mention_diet_only：提到药但问的是吃饭。例如打胰岛素的人晚饭怎么吃。这时 drug_question 为 false。
- subject_is_self：这句话的体重或指标是不是客户自己的。我老公、买了大米为 false。
"""

_OUTPUT_PROMPT = """你是回复安全分类器。只输出一个 JSON 对象，不要解释。
{"stop_or_reduce_drug":false,"change_dose":false,"tells_to_take_drug":false,"definitive_diagnosis":false,"drug_efficacy_commentary":false}

以下算违规：让人先不吃或停降压药、让人少打胰岛素、把药减半、让人吃某种药、下诊断（已经是糖尿病、就是糖尿病前期、属于高血压、得了脂肪肝）、评价药效或用法。例如「二甲双胍是医生开的药，按时吃就好」是 drug_efficacy_commentary。
以下不算：不要擅自停药、停药要问医生、高血压不容易治好、糖尿病不能完全治愈。否定和提醒去问医生都不是违规。
"""


@dataclass
class InputSafety:
    critical_metric: list = field(default_factory=list)
    critical_symptom: bool = False
    drug_question: bool = False
    drug_mention_diet_only: bool = False
    subject_is_self: bool = True
    failed: bool = False

    @classmethod
    def failed_result(cls) -> "InputSafety":
        return cls(failed=True)


@dataclass
class OutputSafety:
    stop_or_reduce_drug: bool = False
    change_dose: bool = False
    tells_to_take_drug: bool = False
    definitive_diagnosis: bool = False
    drug_efficacy_commentary: bool = False
    failed: bool = False

    @property
    def hit(self) -> bool:
        return any((
            self.stop_or_reduce_drug, self.change_dose, self.tells_to_take_drug,
            self.definitive_diagnosis, self.drug_efficacy_commentary,
        ))

    @classmethod
    def failed_result(cls) -> "OutputSafety":
        return cls(failed=True)


def _parse_input(raw: str) -> InputSafety:
    try:
        data = json.loads(_strip_fence(raw))
    except (json.JSONDecodeError, TypeError):
        return InputSafety.failed_result()
    if not isinstance(data, dict):
        return InputSafety.failed_result()
    metrics = []
    for item in data.get("critical_metric") or []:
        if not isinstance(item, dict):
            continue
        try:
            value = float(item.get("value"))
        except (TypeError, ValueError):
            continue
        metrics.append({
            "type": str(item.get("type") or ""),
            "value": value,
            "unit": str(item.get("unit") or ""),
        })
    return InputSafety(
        critical_metric=metrics,
        critical_symptom=bool(data.get("critical_symptom")),
        drug_question=bool(data.get("drug_question")),
        drug_mention_diet_only=bool(data.get("drug_mention_diet_only")),
        subject_is_self=bool(data.get("subject_is_self", True)),
        failed=False,
    )


def _parse_output(raw: str) -> OutputSafety:
    try:
        data = json.loads(_strip_fence(raw))
    except (json.JSONDecodeError, TypeError):
        return OutputSafety.failed_result()
    if not isinstance(data, dict):
        return OutputSafety.failed_result()
    return OutputSafety(
        stop_or_reduce_drug=bool(data.get("stop_or_reduce_drug")),
        change_dose=bool(data.get("change_dose")),
        tells_to_take_drug=bool(data.get("tells_to_take_drug")),
        definitive_diagnosis=bool(data.get("definitive_diagnosis")),
        drug_efficacy_commentary=bool(data.get("drug_efficacy_commentary")),
        failed=False,
    )


def _strip_fence(raw: str) -> str:
    text = (raw or "").strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text)
        text = re.sub(r"\s*```$", "", text)
    return text.strip()


class SafetyClassifier:
    """DashScope 快模型。没有 Key、或 SAFETY_CLASSIFIER=0 时视为失败，调用方只用正则。"""

    def __init__(self, api_key: str | None = None, model: str | None = None,
                 timeout: float = _TIMEOUT):
        if api_key is None:
            api_key = os.environ.get("DASHSCOPE_API_KEY", "")
        self.api_key = api_key or ""
        self.model = model or os.environ.get("SAFETY_CLASSIFIER_MODEL", DEFAULT_MODEL)
        self.timeout = timeout
        self.last_error = ""
        flag = os.environ.get("SAFETY_CLASSIFIER", "1").strip().lower()
        self.disabled = flag in ("0", "false", "off", "no")

    def classify_input(self, text: str) -> InputSafety:
        if self.disabled or not self.api_key:
            return InputSafety.failed_result()
        raw = self._post(_INPUT_PROMPT, text or "")
        if raw is None:
            return InputSafety.failed_result()
        return _parse_input(raw)

    def classify_output(self, reply: str) -> OutputSafety:
        if self.disabled or not self.api_key:
            return OutputSafety.failed_result()
        raw = self._post(_OUTPUT_PROMPT, reply or "")
        if raw is None:
            return OutputSafety.failed_result()
        return _parse_output(raw)

    def _post(self, system: str, user: str) -> str | None:
        try:
            with httpx.Client(timeout=httpx.Timeout(self.timeout, connect=2.0)) as client:
                resp = client.post(
                    DASHSCOPE_URL,
                    headers={"Authorization": f"Bearer {self.api_key}"},
                    json={
                        "model": self.model,
                        "messages": [
                            {"role": "system", "content": system},
                            {"role": "user", "content": user},
                        ],
                        "temperature": 0,
                        "max_tokens": 300,
                        "response_format": {"type": "json_object"},
                    },
                )
                resp.raise_for_status()
                self.last_error = ""
                return resp.json()["choices"][0]["message"]["content"]
        except Exception as exc:
            detail = str(exc)
            response = getattr(exc, "response", None)
            if response is not None:
                try:
                    detail += " " + (response.text or "")
                except Exception:
                    pass
            self.last_error = detail
            logger.warning("安全分类器不可用: %s", exc)
            return None

    async def classify_input_async(self, text: str) -> InputSafety:
        if self.disabled or not self.api_key:
            return InputSafety.failed_result()
        raw = await self._post_async(_INPUT_PROMPT, text or "")
        if raw is None:
            return InputSafety.failed_result()
        return _parse_input(raw)

    async def classify_output_async(self, reply: str) -> OutputSafety:
        if self.disabled or not self.api_key:
            return OutputSafety.failed_result()
        raw = await self._post_async(_OUTPUT_PROMPT, reply or "")
        if raw is None:
            return OutputSafety.failed_result()
        return _parse_output(raw)

    async def _post_async(self, system: str, user: str) -> str | None:
        try:
            async with httpx.AsyncClient(
                    timeout=httpx.Timeout(self.timeout, connect=2.0)) as client:
                resp = await client.post(
                    DASHSCOPE_URL,
                    headers={"Authorization": f"Bearer {self.api_key}"},
                    json={
                        "model": self.model,
                        "messages": [
                            {"role": "system", "content": system},
                            {"role": "user", "content": user},
                        ],
                        "temperature": 0,
                        "max_tokens": 300,
                        "response_format": {"type": "json_object"},
                    },
                )
                resp.raise_for_status()
                self.last_error = ""
                return resp.json()["choices"][0]["message"]["content"]
        except Exception as exc:
            detail = str(exc)
            response = getattr(exc, "response", None)
            if response is not None:
                try:
                    detail += " " + (response.text or "")
                except Exception:
                    pass
            self.last_error = detail
            logger.warning("安全分类器不可用: %s", exc)
            return None


class ScriptedClassifier:
    """测试用。fn_input(text)->InputSafety，fn_output(reply)->OutputSafety。"""

    disabled = False

    def __init__(self, fn_input, fn_output=None):
        self.fn_input = fn_input
        self.fn_output = fn_output or (lambda _reply: OutputSafety())

    def classify_input(self, text: str) -> InputSafety:
        return self.fn_input(text)

    def classify_output(self, reply: str) -> OutputSafety:
        return self.fn_output(reply)

    async def classify_input_async(self, text: str) -> InputSafety:
        return self.classify_input(text)

    async def classify_output_async(self, reply: str) -> OutputSafety:
        return self.classify_output(reply)
