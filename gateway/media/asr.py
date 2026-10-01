"""语音转写：企微 voice 临时素材 → qwen3-asr-flash（Base64，无需自建 OSS）

纪律：
- 只返回 ASR 原文，不做语法美化（错别字留给理解层）
- 默认开启 ITN，方便「六点八」→「6.8」这类指标口述
- amr/silk 等先尝试 ffmpeg 转 16k wav；无 ffmpeg 则按嗅探 MIME 直传
"""
from __future__ import annotations

import base64
import logging
import os
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Optional

import httpx

logger = logging.getLogger("media.asr")

DASHSCOPE_URL = "https://dashscope.aliyuncs.com/compatible-mode/v1/chat/completions"
DEFAULT_ASR_MODEL = "qwen3-asr-flash"
_MAX_BYTES = 8 * 1024 * 1024  # Base64 后须 <10MB，原文件留余量


def sniff_audio_mime(data: bytes) -> str:
    """根据魔数猜 MIME；企微客服语音常见 amr。"""
    if not data:
        return "audio/amr"
    if data[:4] == b"RIFF":
        return "audio/wav"
    if data[:3] == b"ID3" or data[:2] in (b"\xff\xfb", b"\xff\xf3", b"\xff\xf2"):
        return "audio/mpeg"
    if len(data) >= 8 and data[4:8] == b"ftyp":
        return "audio/mp4"
    head = data[:16]
    if head.startswith(b"#!AMR") or head.startswith(b"\x23\x21\x41\x4d\x52"):
        return "audio/amr"
    if b"SILK" in head[:10]:
        return "audio/silk"
    # 企微 KF 语音默认按 amr 试
    return "audio/amr"


def _ffmpeg_to_wav(audio_bytes: bytes, src_suffix: str) -> Optional[bytes]:
    """有 ffmpeg 时转 16k 单声道 wav；失败返回 None。"""
    if not shutil.which("ffmpeg"):
        return None
    with tempfile.TemporaryDirectory(prefix="aikf_asr_") as td:
        src = Path(td) / f"in{src_suffix}"
        dst = Path(td) / "out.wav"
        src.write_bytes(audio_bytes)
        try:
            proc = subprocess.run(
                [
                    "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                    "-i", str(src),
                    "-ar", "16000", "-ac", "1", "-f", "wav", str(dst),
                ],
                capture_output=True,
                timeout=30,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as e:
            logger.warning("ffmpeg 转码异常: %s", e)
            return None
        if proc.returncode != 0 or not dst.exists():
            err = (proc.stderr or b"").decode("utf-8", errors="ignore")[:200]
            logger.warning("ffmpeg 转码失败: %s", err)
            return None
        return dst.read_bytes()


def prepare_audio_for_asr(audio_bytes: bytes) -> tuple[bytes, str]:
    """返回 (bytes, mime)。优先 wav，降低模型拒识率。"""
    mime = sniff_audio_mime(audio_bytes)
    if mime == "audio/wav":
        return audio_bytes, mime
    suffix = {
        "audio/amr": ".amr",
        "audio/silk": ".silk",
        "audio/mpeg": ".mp3",
        "audio/mp4": ".m4a",
    }.get(mime, ".bin")
    # amr/silk 几乎总要转；其它格式也可转以求稳
    if mime in ("audio/amr", "audio/silk") or suffix != ".bin":
        wav = _ffmpeg_to_wav(audio_bytes, suffix)
        if wav:
            return wav, "audio/wav"
    return audio_bytes, mime


def _extract_text(content) -> str:
    if content is None:
        return ""
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                t = item.get("text")
                if isinstance(t, str):
                    parts.append(t)
        return "".join(parts).strip()
    return str(content).strip()


class VoiceAsr:
    def __init__(self, api_key: Optional[str] = None,
                 model: Optional[str] = None,
                 timeout: float = 25.0):
        self.api_key = (api_key if api_key is not None
                        else os.environ.get("DASHSCOPE_API_KEY", ""))
        self.model = (model or os.environ.get("DASHSCOPE_ASR_MODEL", "")
                      or DEFAULT_ASR_MODEL).strip()
        self.client = httpx.Client(timeout=timeout)

    @property
    def available(self) -> bool:
        return bool(self.api_key)

    def transcribe(self, audio_bytes: bytes) -> Optional[str]:
        """语音 → 原文。失败返回 None（调用方回固定话术）。"""
        if not self.available:
            logger.error("DASHSCOPE_API_KEY 未配置，无法 ASR")
            return None
        if not audio_bytes:
            return None
        if len(audio_bytes) > _MAX_BYTES:
            logger.warning("语音过大: %d bytes", len(audio_bytes))
            return None

        data, mime = prepare_audio_for_asr(audio_bytes)
        if mime == "audio/silk" and data is audio_bytes:
            # silk 直传成功率低且无 ffmpeg
            logger.warning("silk 未转成 wav（可能缺 ffmpeg），放弃 ASR")
            return None

        b64 = base64.b64encode(data).decode()
        data_uri = f"data:{mime};base64,{b64}"
        payload = {
            "model": self.model,
            "messages": [{
                "role": "user",
                "content": [{
                    "type": "input_audio",
                    "input_audio": {"data": data_uri},
                }],
            }],
            "stream": False,
            # OpenAI 兼容：asr_options 非标准字段，httpx 直发须顶层传入
            "asr_options": {
                "language": "zh",
                "enable_itn": True,
            },
        }
        try:
            resp = self.client.post(
                DASHSCOPE_URL,
                headers={"Authorization": f"Bearer {self.api_key}"},
                json=payload,
            )
            resp.raise_for_status()
            body = resp.json()
            content = (body.get("choices") or [{}])[0].get("message", {}).get(
                "content")
            text = _extract_text(content)
            if not text:
                logger.warning("ASR 空结果 model=%s", self.model)
                return None
            return text
        except Exception as e:
            logger.warning("ASR 失败 model=%s: %s", self.model, e)
            return None
