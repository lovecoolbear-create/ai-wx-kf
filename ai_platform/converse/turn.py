"""一次客户文本：调用模型，解析回复和动作。失败时给固定兜底，绝不复读原话。"""
from __future__ import annotations

import json
import logging
import os
import re
import time
from dataclasses import dataclass, field
from pathlib import Path

import httpx

logger = logging.getLogger("converse")

_PROMPT_PATH = Path(__file__).resolve().parent / "prompt_v1.md"
DASHSCOPE_URL = "https://dashscope.aliyuncs.com/compatible-mode/v1/chat/completions"
PRIMARY_MODEL = "qwen-max"
FALLBACK_MODEL = "qwen-plus"

# qwen-max 的 json_object 会把嵌套列表打坏；qwen-plus 开着是稳的。
# 单次读超时 10s，超时不再换模型，避免两轮挂死叠到大约 50 秒。
_READ_TIMEOUT = 10.0
_CONNECT_TIMEOUT = 3.0
_TOTAL_BUDGET = 18.0

_TOPICS = {"chat", "meal", "lifestyle", "medical", "symptom", "metric", "other"}

# 模型没接住时的兜底。固定句子，里面不能拼客户原话。
FALLBACK_REPLY = "我这边刚刚没接稳，稍后回你。"

_CLAIM = re.compile(
    r"(?<![没未不])(?<!没有)"
    r"(帮你记录好了|已帮你记下|记下来了|已记录|记下了|已记下|已经记下|"
    r"帮你记上|记上了|记好了|记进去了|"
    r"已删除|删除了|撤销了|撤掉了|帮你撤|已撤销|已经撤销|删掉了|已经删|"
    r"帮你改过来了|已更正|改好了|已经改好|改成了|已经改成|"
    r"更新了|已经更新|"
    r"加进去了|去掉了|补上了|加上了|写上了|"
    r"(?:记下|改好|删掉|加上|改成|补上|撤掉)了)"
)

CLAIM_TYPES = {
    "logged_meal", "updated_meal", "logged_metric", "revoked",
    "logged_exercise", "corrected_metric", "logged_adherence",
}

_LEXICON_GROUPS = (
    (re.compile(r"(已删除|删除了|撤销了|撤掉了|已撤销|删掉了|帮你撤)"), {"revoked"}),
    (re.compile(r"(帮你改过来了|已更正|改好了|改成了|已经改好|已经改成)"),
     {"corrected_metric", "updated_meal"}),
    (re.compile(r"(加进去了|加上了|补上了)"), {"updated_meal"}),
    (re.compile(r"去掉了"), {"updated_meal", "revoked"}),
    (re.compile(
        r"(帮你记录好了|已帮你记下|记下来了|已记录|记下了|已记下|记上了|记好了|记进去了)"),
     {"logged_metric", "logged_meal", "logged_exercise", "logged_adherence",
      "corrected_metric"}),
)


@dataclass
class TurnResult:
    reply: str = ""
    actions: list = field(default_factory=list)
    failed: bool = False
    model: str = ""
    raw: str = ""
    topic: str = ""
    # None = 模型没给 claims，才用完成词兜底。空列表表示明确说什么都没做成。
    claims: list | None = None
    # "" | parse | timeout | upstream | no_key
    failure_kind: str = ""


def claims_success(reply: str) -> bool:
    """回复在说这件事已经做成了。动作被跳过时不能留这种句子。"""
    return bool(_CLAIM.search(reply or ""))


_SENTENCE_END = re.compile(r"(?<=[。！？!?])")
NEUTRAL_ACK = "收到～"


def without_false_claims(reply: str) -> str:
    """删掉声称已经做成的句子。剩下的话留下；一句不剩就回「收到～」。"""
    parts = [part.strip() for part in _SENTENCE_END.split(reply or "") if part.strip()]
    kept = [part for part in parts if not claims_success(part)]
    body = "".join(kept).strip()
    if not body or claims_success(body):
        return NEUTRAL_ACK
    return body


def repeats_previous(reply: str, history) -> bool:
    """短开头后面贴了上一两句助手回复时，请模型重说一次。"""
    text = (reply or "").strip()
    if len(text) < 24:
        return False
    previous = []
    for message in reversed(list(history or [])):
        direction = getattr(message, "direction", None)
        content = getattr(message, "content", None)
        if isinstance(message, dict):
            direction = message.get("direction")
            content = message.get("content")
        if direction == "out" and (content or "").strip():
            previous.append(content.strip())
            if len(previous) >= 2:
                break
    for last in previous:
        if len(last) < 24:
            continue
        if text == last or last in text or text in last:
            return True
        shorter = min(len(text), len(last))
        same = sum(1 for left, right in zip(text, last) if left == right)
        if same / shorter >= 0.8:
            return True
        if _longest_common_substring(text, last) >= 32:
            return True
        if _ngram_overlap(text, last, 16) >= 0.45:
            return True
    return False


def _longest_common_substring(left: str, right: str) -> int:
    if not left or not right:
        return 0
    prev = [0] * (len(right) + 1)
    best = 0
    for char in left:
        cur = [0] * (len(right) + 1)
        for index, other in enumerate(right, 1):
            if char == other:
                cur[index] = prev[index - 1] + 1
                if cur[index] > best:
                    best = cur[index]
        prev = cur
    return best


def _ngram_overlap(left: str, right: str, size: int) -> float:
    if len(left) < size or len(right) < size:
        return 0.0
    grams = {left[i:i + size] for i in range(len(left) - size + 1)}
    if not grams:
        return 0.0
    hits = sum(1 for i in range(len(right) - size + 1) if right[i:i + size] in grams)
    return hits / max(1, len(right) - size + 1)


_METRIC_BODY = (
    (re.compile(
        r"体重.{0,8}(?:记下了|已记下|记上了|记好了|已经记下|帮你记下)|"
        r"(?:记下了|已记下|记上了|记好了).{0,8}体重"), "weight"),
    (re.compile(
        r"血糖.{0,8}(?:记下了|已记下|记上了|记好了|已经记下)|"
        r"(?:记下了|已记下|记上了).{0,8}血糖"), "blood_glucose"),
    (re.compile(
        r"血压.{0,8}(?:记下了|已记下|记上了|记好了|已经记下)|"
        r"(?:记下了|已记下|记上了).{0,8}血压"), "blood_pressure"),
)


def _metric_type_present(needed: str, metric_types: set[str]) -> bool:
    if needed in metric_types:
        return True
    if needed == "blood_pressure" and (
            "blood_pressure_sys" in metric_types
            or "blood_pressure_dia" in metric_types):
        return True
    return False


def unmet_claims(claims: list | None, reply: str, succeeded: set[str],
                 metric_types: set[str] | None = None) -> list[str]:
    """每种完成声明都要对上同类型的已执行动作。

    回复正文里的完成词，如果既不在 claims 里、也没有做成，同样拦住。
    点名体重、血糖、血压时，必须真有那一项的成功记录。
    """
    done = set(succeeded or ())
    metrics = set(metric_types or ())
    missing = []
    for pattern, needed in _METRIC_BODY:
        if pattern.search(reply or "") and not _metric_type_present(needed, metrics):
            missing.append(needed)
    if claims is None:
        for pattern, options in _LEXICON_GROUPS:
            if pattern.search(reply or "") and not (options & done):
                kind = next(iter(options))
                if kind not in missing:
                    missing.append(kind)
        return missing
    declared = [item for item in claims if item in CLAIM_TYPES]
    for item in declared:
        if item not in done and item not in missing:
            missing.append(item)
    declared_set = set(declared)
    for pattern, options in _LEXICON_GROUPS:
        if not pattern.search(reply or ""):
            continue
        if options & done or options & declared_set:
            continue
        kind = next(iter(options))
        if kind not in missing:
            missing.append(kind)
    if not declared and claims_success(reply) and not missing:
        missing.append("unspecified")
    return missing


def echoes_user(reply: str, user_text: str) -> bool:
    """整句把客户原话贴回来。短回复（不客气、晚安）不算。"""
    user = (user_text or "").strip()
    text = (reply or "").strip()
    return bool(user and len(user) >= 12 and user in text)


def guard_reply(reply: str, user_text: str) -> str:
    """只有空回复才换成兜底。短句照发。复读原话由调用方再请模型改一次。"""
    text = (reply or "").strip()
    if not text:
        return FALLBACK_REPLY
    return text


def _strip_fence(raw: str) -> str:
    text = (raw or "").strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text)
        text = re.sub(r"\s*```$", "", text)
    return text.strip()


def _repair_json(text: str) -> str:
    """qwen-max 在 JSON mode 下会把 add_items 打成 `"add_items":":[{","name":...`。"""
    return re.sub(
        r'("(?:add_items|rename|remove_items)")\s*:\s*":\[\{"\s*,',
        r"\1:[{",
        text,
    )


def _unescape_newlines(text: str) -> str:
    """模型有时把换行写成字面量 \\n，甚至 \\\\n。发给微信之前换成真正换行。"""
    prev = None
    while prev != text and "\\n" in text:
        prev = text
        text = text.replace("\\\\n", "\n").replace("\\n", "\n")
    text = text.replace("\\t", " ")
    return text


def _wechat_plain(text: str) -> str:
    """去掉 markdown 列表和加粗，留下短段落。"""
    text = _unescape_newlines(text or "")
    lines = []
    for line in text.split("\n"):
        line = re.sub(r"^\s*[-*•]\s+", "", line)
        line = re.sub(r"^\s*\d+[.)]\s+", "", line)
        line = line.replace("**", "").replace("__", "")
        lines.append(line.rstrip())
    text = "\n".join(lines)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def parse_turn(raw: str, *, model: str = "") -> TurnResult:
    text = _repair_json(_strip_fence(raw))
    try:
        data = json.loads(text)
    except (json.JSONDecodeError, TypeError):
        return TurnResult(
            failed=True, model=model, raw=(raw or "")[:500], failure_kind="parse")
    if not isinstance(data, dict):
        return TurnResult(
            failed=True, model=model, raw=(raw or "")[:500], failure_kind="parse")
    reply = _wechat_plain(str(data.get("reply") or data.get("draft_reply") or ""))
    actions = data.get("actions") or []
    if isinstance(actions, str):
        try:
            actions = json.loads(actions)
        except json.JSONDecodeError:
            actions = []
    if isinstance(actions, dict):
        actions = [actions]
    if not isinstance(actions, list):
        actions = []
    topic = str(data.get("topic") or "").strip().lower()
    if topic not in _TOPICS:
        topic = ""
    if "claims" not in data:
        claims = None
    else:
        raw_claims = data.get("claims")
        if not isinstance(raw_claims, list):
            claims = None
        else:
            claims = [str(item) for item in raw_claims if str(item) in CLAIM_TYPES]
    if not reply and not actions:
        return TurnResult(
            failed=True, model=model, raw=(raw or "")[:500], failure_kind="parse")
    return TurnResult(
        reply=reply,
        actions=actions[:3],
        failed=False,
        model=model,
        raw=(raw or "")[:500],
        topic=topic,
        claims=claims,
    )


def _is_provider_down(exc: BaseException) -> bool:
    """账户欠费时不要再打备用模型，也不要按条告警。"""
    text = str(exc)
    response = getattr(exc, "response", None)
    if response is not None:
        try:
            text += " " + (response.text or "")
        except Exception:
            pass
    low = text.lower()
    return "arrearage" in low or "欠费" in text


class Conversationalist:
    """默认文本路径的模型。测试可以换成带 force 标记的替身。"""

    def __init__(self, api_key: str | None = None, timeout: float = _READ_TIMEOUT):
        if api_key is None:
            api_key = os.environ.get("DASHSCOPE_API_KEY", "")
        self.api_key = api_key or ""
        self.force = False
        self._timeout = httpx.Timeout(timeout, connect=_CONNECT_TIMEOUT)
        self.system_prompt = _PROMPT_PATH.read_text(encoding="utf-8")

    @property
    def available(self) -> bool:
        return bool(self.api_key)

    def complete(self, context: dict) -> TurnResult:
        if not self.available:
            return TurnResult(failed=True, model="no_key", failure_kind="no_key")
        payload = json.dumps(context, ensure_ascii=False, default=str)
        start = time.monotonic()
        last_error: Exception | None = None
        last_parse: TurnResult | None = None
        with httpx.Client(timeout=self._timeout) as client:
            for model in (PRIMARY_MODEL, FALLBACK_MODEL):
                if time.monotonic() - start > _TOTAL_BUDGET:
                    break
                # qwen-max 不用 JSON mode（嵌套列表会坏）；qwen-plus 用。
                json_mode = model != PRIMARY_MODEL
                try:
                    raw = self._post(client, model, payload, json_mode=json_mode)
                except httpx.TimeoutException as exc:
                    logger.warning("对话模型超时 model=%s: %s", model, exc)
                    return TurnResult(
                        failed=True, model="timeout", failure_kind="timeout")
                except Exception as exc:
                    if _is_provider_down(exc):
                        logger.warning("对话模型账户不可用，不再换模型: %s", exc)
                        return TurnResult(
                            failed=True, model="provider", failure_kind="provider")
                    last_error = exc
                    logger.warning("对话模型失败 model=%s: %s", model, exc)
                    continue
                parsed = parse_turn(raw, model=model)
                if not parsed.failed:
                    return parsed
                last_parse = parsed
                logger.warning("对话模型输出无法解析 model=%s", model)
        if last_parse is not None and last_error is None:
            return last_parse
        logger.warning("对话模型不可用: %s", last_error)
        return TurnResult(failed=True, model="upstream", failure_kind="upstream")

    def _post(self, client: httpx.Client, model: str, user_payload: str,
              *, json_mode: bool) -> str:
        body = {
            "model": model,
            "messages": [
                {"role": "system", "content": self.system_prompt},
                {"role": "user", "content": user_payload},
            ],
            "temperature": 0.7,
            "max_tokens": 700,
        }
        if json_mode:
            body["response_format"] = {"type": "json_object"}
        resp = client.post(
            DASHSCOPE_URL,
            headers={"Authorization": f"Bearer {self.api_key}"},
            json=body,
        )
        resp.raise_for_status()
        return resp.json()["choices"][0]["message"]["content"]
