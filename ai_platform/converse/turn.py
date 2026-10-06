"""一次客户文本：调用模型，解析回复和动作。失败时给固定兜底，绝不复读原话。"""
from __future__ import annotations

import json
import logging
import os
import re
from dataclasses import dataclass, field
from pathlib import Path

import httpx

logger = logging.getLogger("converse")

_PROMPT_PATH = Path(__file__).resolve().parent / "prompt_v1.md"
DASHSCOPE_URL = "https://dashscope.aliyuncs.com/compatible-mode/v1/chat/completions"
PRIMARY_MODEL = "qwen-max"
FALLBACK_MODEL = "qwen-plus"

# 模型没接住时的兜底。固定句子，里面不能拼客户原话。
FALLBACK_REPLY = (
    "我这边刚刚没接稳。你换个说法再说一次就行，"
    "想改哪一餐、报个指标，或者直接问吃的，我接着看。"
)


@dataclass
class TurnResult:
    reply: str = ""
    actions: list = field(default_factory=list)
    failed: bool = False
    model: str = ""
    raw: str = ""


def guard_reply(reply: str, user_text: str) -> str:
    """整句复读客户原话就改用兜底。不要把「已按你说的」这类残句留下来。"""
    text = (reply or "").strip()
    user = (user_text or "").strip()
    if user and len(user) >= 12 and user in text:
        return FALLBACK_REPLY
    if len(text) < 8:
        return FALLBACK_REPLY
    return text


def _strip_fence(raw: str) -> str:
    text = (raw or "").strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text)
        text = re.sub(r"\s*```$", "", text)
    return text.strip()


def parse_turn(raw: str, *, model: str = "") -> TurnResult:
    try:
        data = json.loads(_strip_fence(raw))
    except (json.JSONDecodeError, TypeError):
        return TurnResult(failed=True, model=model, raw=(raw or "")[:500])
    if not isinstance(data, dict):
        return TurnResult(failed=True, model=model, raw=(raw or "")[:500])
    reply = data.get("reply") or data.get("draft_reply") or ""
    actions = data.get("actions") or []
    if isinstance(actions, dict):
        actions = [actions]
    if not isinstance(actions, list):
        actions = []
    if not str(reply).strip() and not actions:
        return TurnResult(failed=True, model=model, raw=(raw or "")[:500])
    return TurnResult(
        reply=str(reply).strip(),
        actions=actions[:3],
        failed=False,
        model=model,
        raw=(raw or "")[:500],
    )


class Conversationalist:
    """默认文本路径的模型。测试可以换成带 force 标记的替身。"""

    def __init__(self, api_key: str | None = None, timeout: float = 20.0):
        if api_key is None:
            api_key = os.environ.get("DASHSCOPE_API_KEY", "")
        self.api_key = api_key or ""
        self.force = False
        self._timeout = httpx.Timeout(timeout, connect=5.0)
        self.system_prompt = _PROMPT_PATH.read_text(encoding="utf-8")

    @property
    def available(self) -> bool:
        return bool(self.api_key)

    def complete(self, context: dict) -> TurnResult:
        if not self.available:
            return TurnResult(failed=True, model="no_key")
        payload = json.dumps(context, ensure_ascii=False, default=str)
        last_error: Exception | None = None
        with httpx.Client(timeout=self._timeout) as client:
            for model in (PRIMARY_MODEL, FALLBACK_MODEL):
                try:
                    raw = self._post(client, model, payload)
                except Exception as exc:
                    last_error = exc
                    logger.warning("对话模型失败 model=%s: %s", model, exc)
                    continue
                parsed = parse_turn(raw, model=model)
                if not parsed.failed:
                    return parsed
                logger.warning("对话模型输出无法解析 model=%s", model)
        logger.warning("对话模型不可用: %s", last_error)
        return TurnResult(failed=True, model="upstream")

    def _post(self, client: httpx.Client, model: str, user_payload: str) -> str:
        resp = client.post(
            DASHSCOPE_URL,
            headers={"Authorization": f"Bearer {self.api_key}"},
            json={
                "model": model,
                "messages": [
                    {"role": "system", "content": self.system_prompt},
                    {"role": "user", "content": user_payload},
                ],
                "response_format": {"type": "json_object"},
                # 略高一点，避免每条都一个腔调
                "temperature": 0.7,
                "max_tokens": 700,
            },
        )
        resp.raise_for_status()
        return resp.json()["choices"][0]["message"]["content"]
