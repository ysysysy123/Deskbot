import json
from pathlib import Path
from types import SimpleNamespace
import wave

import pytest

from tests.fakes import FakeASR, FakeVAD
import voice_server.app as app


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
