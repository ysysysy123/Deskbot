"""Offline checks only. Never connect to devices or model services."""

from importlib.util import find_spec
import os
import shlex
import shutil
from pathlib import Path

from voice_server.config import AppConfig, _is_loopback
from voice_server.local_testing import readiness


def _storage_available(path: Path) -> bool:
    if path.exists() and (not path.is_file() or not os.access(path, os.R_OK | os.W_OK)):
        return False
    parent = next(p for p in path.absolute().parents if p.exists())
    return parent.is_dir() and os.access(parent, os.W_OK | os.X_OK)


def check_deployment(config: AppConfig, *, release: bool = False) -> dict[str, bool]:
    local = readiness(config)
    checks = dict(local["packages"])
    checks["torchaudio"] = find_spec("torchaudio") is not None
    checks.update(asr_model=local["asr_model"], vad_model=local["vad_model"])
    try:
        from voice_server.audio.opus import OpusCodec

        OpusCodec()
        checks["opus_runtime"] = True
    except Exception:
        checks["opus_runtime"] = False
    if config.tts.provider == "command":
        checks.pop("edge_tts")
        try:
            argv = shlex.split(config.tts.command)
            checks["tts_command"] = bool(argv and shutil.which(argv[0]))
        except ValueError:
            checks["tts_command"] = False
    else:
        checks["ffmpeg"] = local["ffmpeg"]
    if config.music.enabled:
        checks["music_ffmpeg"] = bool(shutil.which(config.music.ffmpeg_path))
    ports = (config.server.ws_port, config.server.ota_port, config.admin_api.port)
    checks["ports"] = len(set(ports)) == len(ports)
    checks["memory_storage"] = _storage_available(Path(config.memory.database_path))
    if release:
        checks["device_auth"] = config.auth.mode == "bearer" and bool(config.auth.token.strip())
        checks["private_token"] = not config.auth.ota_include_token
        checks["private_admin"] = _is_loopback(config.admin_api.host)
    return checks
