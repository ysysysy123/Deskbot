import sys
from dataclasses import replace

from voice_server.config import AppConfig, AuthConfig, TtsConfig
from voice_server.preflight import check_deployment
from voice_server.__main__ import main


def test_release_requires_bearer_and_private_admin():
    base = AppConfig()
    check = check_deployment(base, release=True)
    assert not check["device_auth"]
    config = replace(base, auth=AuthConfig(mode="bearer", token="fixture", ota_include_token=True),
                     admin_api=replace(base.admin_api, host="0.0.0.0"))
    check = check_deployment(config, release=True)
    assert check["device_auth"] and not check["private_admin"] and not check["private_token"]
    assert "device_auth" not in check_deployment(base)


def test_preflight_checks_only_selected_speech_backend(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("FFMPEG", "missing-executable")
    base = AppConfig()
    config = replace(base, tts=TtsConfig(provider="command", command=f'"{sys.executable}"'),
                     music=replace(base.music, enabled=False))
    checks = check_deployment(config)
    assert checks["tts_command"] and "ffmpeg" not in checks and "edge_tts" not in checks
    assert "torchaudio" in checks
    assert not checks["asr_model"] and not checks["vad_model"]
    assert not check_deployment(base)["ffmpeg"]
    bad = replace(config, tts=TtsConfig(provider="command", command='"'))
    assert not check_deployment(bad)["tts_command"]


def test_preflight_never_starts_service_or_echoes_values(tmp_path, capsys, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("VOICE_LLM_API_KEY", "private-fixture")
    (tmp_path / "config.yaml").write_text("{}")
    assert main(["--check", "--release"]) == 1
    output = capsys.readouterr()
    assert "FAIL asr_model" in output.out
    assert "private-fixture" not in output.out + output.err
    assert not (tmp_path / "data").exists()


def test_conflicting_ports_and_invalid_storage(tmp_path):
    base = AppConfig()
    config = replace(base, server=replace(base.server, ota_port=base.server.ws_port),
                     memory=replace(base.memory, database_path=str(tmp_path)))
    checks = check_deployment(config)
    assert not checks["ports"] and not checks["memory_storage"]
