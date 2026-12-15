import json
from pathlib import Path
from types import SimpleNamespace
import wave

import pytest

from tests.fakes import FakeASR, FakeVAD
import voice_server.app as app


async def test_runtime_stub_rejects_missing_history_after_restart(aiohttp_client, monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "scripts"))
    import smoke_runtime

    client = await aiohttp_client(smoke_runtime.dialogue_stub())
    messages = [{"role": "system", "content": "test"}, {"role": "user", "content": "first"}]

    async def send():
        async with client.post("/v1/chat/completions", json={"stream": True, "messages": messages}) as response:
            return response.status

    assert await send() == 200
    assert await send() == 400
    messages.extend([{"role": "assistant", "content": "测试通过。"}, {"role": "user", "content": "next"}])
    assert await send() == 200


@pytest.mark.parametrize("transcript,expected", [("private-utterance", True), ("", False)])
async def test_offline_voice_report(tmp_path, monkeypatch, transcript, expected):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "scripts"))
    import benchmark_voice_server as bench

    monkeypatch.chdir(tmp_path)
    config = tmp_path / "config.yaml"
    config.write_text("asr: {model_path: .}\nvad: {min_silence_duration_ms: 60}\n"
                      "mcp: {enabled: true}\ntts: {provider: command, command: never-run}\n")
    (tmp_path / "model.pt").touch()
    audio = tmp_path / "private-audio.wav"
    with wave.open(str(audio), "wb") as stream:
        stream.setparams((1, 2, 16000, 0, "NONE", "PCM"))
        stream.writeframes(bytes(1920))
    monkeypatch.setattr(app.SenseVoiceASRProvider, "from_model_path",
                        lambda *a, **kw: FakeASR(transcript))
    monkeypatch.setattr(app.SileroVADProvider, "create_session", staticmethod(lambda path: object()))
    monkeypatch.setattr(app.SileroVADProvider, "is_speech", FakeVAD([True, False]).is_speech)
    report = await bench.run(SimpleNamespace(config=config, audio=audio, repeat=1, warmup=0, offline=True))
    assert report["ok"] is expected
    assert report["model"] == report["tts_provider"] == "fixture"
    assert "private-" not in json.dumps(report)
    assert report["successful_measured_turns"] == int(expected)
    assert not (tmp_path / "data").exists()
