"""语音 ASR：嗅探 MIME / 转写解析 / 管道接入（桩）。"""
from __future__ import annotations

import asyncio
from pathlib import Path

import httpx
import pytest

from gateway.media.asr import (
    VoiceAsr, _extract_text, prepare_audio_for_asr, sniff_audio_mime,
)
from gateway.pipeline import CursorStore, KfPipeline
from persistence import db
from shared.constants import service_messages as sm
from ai_platform.understand.understander import Understander

KF = "kf_voice"
USER = "u_voice"


def test_sniff_wav_and_amr():
    assert sniff_audio_mime(b"RIFF....WAVE") == "audio/wav"
    assert sniff_audio_mime(b"#!AMR\n....") == "audio/amr"
    assert sniff_audio_mime(b"\x02#!SILK_V3") == "audio/silk"
    assert sniff_audio_mime(b"") == "audio/amr"


def test_extract_text_string_and_list():
    assert _extract_text("空腹血糖六点八") == "空腹血糖六点八"
    assert _extract_text([{"text": "体重"}, {"text": "七十"}]) == "体重七十"
    assert _extract_text(None) == ""


def test_prepare_wav_passthrough():
    raw = b"RIFF" + b"\x00" * 40
    data, mime = prepare_audio_for_asr(raw)
    assert mime == "audio/wav"
    assert data == raw


def test_transcribe_success(monkeypatch):
    asr = VoiceAsr(api_key="sk-test")

    class FakeResp:
        def raise_for_status(self):
            return None

        def json(self):
            return {
                "choices": [{
                    "message": {"content": "空腹血糖 6.8"},
                }],
            }

    def fake_post(url, headers=None, json=None):
        assert "qwen3-asr-flash" in json["model"]
        assert json["messages"][0]["content"][0]["type"] == "input_audio"
        assert json["asr_options"]["enable_itn"] is True
        data = json["messages"][0]["content"][0]["input_audio"]["data"]
        assert data.startswith("data:audio/")
        return FakeResp()

    monkeypatch.setattr(asr.client, "post", fake_post)
    # 用假 wav，避免依赖 ffmpeg
    text = asr.transcribe(b"RIFF" + b"\x00" * 64)
    assert text == "空腹血糖 6.8"


def test_transcribe_http_error(monkeypatch):
    asr = VoiceAsr(api_key="sk-test")

    def boom(*a, **k):
        raise httpx.HTTPError("fail")

    monkeypatch.setattr(asr.client, "post", boom)
    assert asr.transcribe(b"RIFF" + b"\x00" * 8) is None


class FakeKf:
    def __init__(self, audio: bytes = b"RIFF" + b"\x00" * 32):
        self.sent: list[str] = []
        self.audio = audio
        self.media_ids: list[str] = []

    def trans_service_state(self, *a, **k):
        pass

    def send_text(self, external_userid, open_kfid, content):
        self.sent.append(content)

    def get_media(self, media_id):
        self.media_ids.append(media_id)
        return self.audio


class FakeAsr:
    def __init__(self, text: str | None = "早上体重 70.5"):
        self.text = text
        self.calls = 0

    @property
    def available(self):
        return True

    def transcribe(self, audio_bytes: bytes):
        self.calls += 1
        return self.text


@pytest.fixture()
def env(monkeypatch):
    import tempfile
    workdir = tempfile.mkdtemp(prefix="ai_kf_voice_", dir="/tmp")
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{workdir}/t.db")
    db.reset_for_tests()
    kf = FakeKf()
    understander = Understander(api_key="")
    asr = FakeAsr()
    pipe = KfPipeline(
        kf=kf, understander=understander, voice_asr=asr,
        cursor_store=CursorStore(Path(workdir) / "c.json"),
    )
    # 授权
    s = db.get_session()
    try:
        from persistence.repositories import ClientRepository
        from datetime import datetime, timezone
        p = ClientRepository(s).get_or_create(USER, KF)
        p.consented_at = datetime.now(timezone.utc)
        s.commit()
    finally:
        s.close()
    return pipe, kf, asr


def _voice(pipe, media_id="mid_v1"):
    msg = {
        "msgtype": "voice", "origin": 3, "external_userid": USER,
        "msgid": "m_voice_1", "voice": {"media_id": media_id},
    }
    asyncio.run(pipe._process_msg(KF, msg))


def test_voice_enters_debounce_as_asr(env, monkeypatch):
    pipe, kf, asr = env
    pushed: list = []

    async def capture(open_kfid, uid, buf):
        pushed.append(buf)

    monkeypatch.setattr(pipe.debouncer, "push", capture)
    _voice(pipe)
    assert asr.calls == 1
    assert kf.media_ids == ["mid_v1"]
    assert len(pushed) == 1
    assert pushed[0].type == "voice_asr"
    assert pushed[0].content == "早上体重 70.5"
    assert kf.sent == []  # 进防抖，不立即回失败话术


def test_voice_asr_fail_reply(env):
    pipe, kf, asr = env
    asr.text = None
    _voice(pipe)
    assert kf.sent[-1] == sm.VOICE_ASR_FAIL
