from __future__ import annotations

import ipaddress
import math
import os
from dataclasses import dataclass, fields, field
from pathlib import Path
from typing import Any, Mapping, TypeVar

import yaml

from voice_server.dialogue import DEFAULT_SYSTEM_PROMPT
from voice_server.environment import load_environment, read_environment


class ConfigError(ValueError):
    pass


@dataclass(frozen=True)
class ServerConfig:
    host: str = "0.0.0.0"
    ws_port: int = 8000
    ota_host: str = "0.0.0.0"
    ota_port: int = 8003
    public_websocket_url: str = ""
    hello_timeout_s: float = 10.0
    idle_timeout_s: float = 120.0
    max_text_bytes: int = 16_384
    max_binary_bytes: int = 65_536
    max_recording_bytes: int = 2_000_000
    max_recording_seconds: float = 30.0
    max_connections: int = 8
    max_sessions_per_device: int = 1
    send_timeout_s: float = 15.0


@dataclass(frozen=True)
class AudioConfig:
    input_sample_rate: int = 16_000
    output_sample_rate: int = 24_000
    channels: int = 1
    frame_duration_ms: int = 60


@dataclass(frozen=True)
class AuthConfig:
    mode: str = "none"
    token: str = ""
    allowed_devices: tuple[str, ...] = ()
    ota_include_token: bool = False


@dataclass(frozen=True)
class AdminApiConfig:
    host: str = "127.0.0.1"
    port: int = 8004
    token: str = ""


@dataclass(frozen=True)
class VadConfig:
    model_path: str = "models/snakers4_silero-vad"
    speech_threshold: float = 0.5
    silence_threshold: float = 0.3
    min_silence_duration_ms: int = 600


@dataclass(frozen=True)
class AsrConfig:
    model_path: str = "models/SenseVoiceSmall"
    max_concurrency: int = 1
    timeout_s: float = 30.0
    language: str = "auto"


@dataclass(frozen=True)
class LlmConfig:
    base_url: str = "http://127.0.0.1:11434/v1"
    model: str = "qwen2.5"
    api_key: str = ""
    temperature: float = 0.7
    max_tokens: int = 1024
    summary_max_tokens: int = 256
    timeout_s: float = 60.0
    max_retries: int = 1


@dataclass(frozen=True)
class TtsConfig:
    provider: str = "edge"
    voice: str = "zh-CN-XiaoxiaoNeural"
    rate: str = "+0%"
    volume: str = "+0%"
    command: str = ""
    timeout_s: float = 30.0
    max_retries: int = 3
    error_text: str = "抱歉，服务暂时不可用。"
    connect_greeting: str = ""


@dataclass(frozen=True)
class DialogueConfig:
    system_prompt: str = DEFAULT_SYSTEM_PROMPT
    sentence_max_chars: int = 100
    sentence_queue_size: int = 2
    first_clause_chars: int = 18


@dataclass(frozen=True)
class MusicConfig:
    enabled: bool = True
    ffmpeg_path: str = "ffmpeg"
    max_duration_s: int = 300
    search_timeout_s: float = 20.0
    netease_api_url: str = "https://music.163.com"


@dataclass(frozen=True)
class MemoryConfig:
    database_path: str = "data/memory.db"
    recent_limit: int = 10
    summary_threshold: int = 12
    context_limit: int = 64
    max_messages_per_device: int = 5000
    context_max_chars: int = 8000
    facts_max_chars: int = 900
    facts_limit: int = 20
    idle_delay_s: float = 20.0
    consolidation_max_tokens: int = 768


@dataclass(frozen=True)
class LocalTestConfig:
    host: str = "127.0.0.1"
    port: int = 8006
    dualeye_port: str = ""


@dataclass(frozen=True)
class McpConfig:
    enabled: bool = False
    url: str = "http://127.0.0.1:8006/mcp"
    timeout_seconds: float = 20.0
    max_rounds: int = 3
    allowed_device_tools: tuple[str, ...] = (
        "self.get_device_status",
        "self.motion.drive",
        "self.motion.turn",
        "self.motion.stop",
        "self.motion.get_status",
        "self.sensor.get_imu",
        "self.camera.start",
        "self.camera.take_photo",
        "self.camera.stop",
        "self.audio_speaker.set_volume",
        "self.screen.set_brightness",
        "self.screen.set_theme",
    )


@dataclass(frozen=True)
class VisionConfig:
    enabled: bool = False
    base_url: str = ""
    api_key: str = ""
    model: str = "glm-4v-flash"
    timeout_seconds: float = 60.0


@dataclass(frozen=True)
class AppConfig:
    server: ServerConfig = field(default_factory=ServerConfig)
    audio: AudioConfig = field(default_factory=AudioConfig)
    auth: AuthConfig = field(default_factory=AuthConfig)
    admin_api: AdminApiConfig = field(default_factory=AdminApiConfig)
    vad: VadConfig = field(default_factory=VadConfig)
    asr: AsrConfig = field(default_factory=AsrConfig)
    llm: LlmConfig = field(default_factory=LlmConfig)
    tts: TtsConfig = field(default_factory=TtsConfig)
    music: MusicConfig = field(default_factory=MusicConfig)
    memory: MemoryConfig = field(default_factory=MemoryConfig)
    dialogue: DialogueConfig = field(default_factory=DialogueConfig)
    local_test: LocalTestConfig = field(default_factory=LocalTestConfig)
    mcp: McpConfig = field(default_factory=McpConfig)
    vision: VisionConfig = field(default_factory=VisionConfig)


ConfigSection = TypeVar("ConfigSection")
_SECRET_FIELDS = {("llm", "api_key"), ("vision", "api_key"), ("auth", "token"), ("admin_api", "token")}
_ENV_ALIASES = {
    ("admin_api", "token"): "VOICE_MEMORY_ADMIN_TOKEN",
    ("music", "netease_api_url"): "NETEASE_API_URL",
    ("music", "ffmpeg_path"): "FFMPEG",
}


def load_config(path: Path, environ: Mapping[str, str] | None = None) -> AppConfig:
    inherited = dict(os.environ if environ is None else environ)
    env_path = path.parent / ".env"
    local = load_environment(env_path) if environ is None else read_environment(env_path)
    try:
        raw_config = yaml.safe_load(path.read_text(encoding="utf-8"))
    except OSError as error:
        raise ConfigError(f"unable to read configuration: {path}") from error
    except yaml.YAMLError as error:
        raise ConfigError("invalid YAML configuration") from error

    if raw_config is None:
        raw_config = {}
    if not isinstance(raw_config, Mapping):
        raise ConfigError("configuration root must be a mapping")

    section_types = {
        "server": ServerConfig,
        "audio": AudioConfig,
        "auth": AuthConfig,
        "admin_api": AdminApiConfig,
        "vad": VadConfig,
        "asr": AsrConfig,
        "llm": LlmConfig,
        "tts": TtsConfig,
        "music": MusicConfig,
        "memory": MemoryConfig,
        "dialogue": DialogueConfig,
        "local_test": LocalTestConfig,
        "mcp": McpConfig,
        "vision": VisionConfig,
    }
    unknown_sections = set(raw_config) - set(section_types)
    if unknown_sections:
        raise ConfigError(f"unknown configuration section: {sorted(unknown_sections, key=str)[0]}")

    sections = {
        name: _load_section(name, section_type, raw_config.get(name, {}))
        for name, section_type in section_types.items()
    }
    for source in (local, inherited):
        for name, section in sections.items():
            values = {item.name: getattr(section, item.name) for item in fields(section)}
            for key, current in values.items():
                variable = f"VOICE_{name}_{key}".upper()
                raw = source.get(variable, source.get(_ENV_ALIASES.get((name, key), "")))
                if raw is None:
                    continue
                try:
                    value = raw if isinstance(current, str) else yaml.safe_load(raw)
                except yaml.YAMLError:
                    raise ConfigError(f"invalid environment value for {name}.{key}") from None
                values[key] = _coerce_value(name, key, current, value)
            sections[name] = type(section)(**values)

    config = AppConfig(**sections)
    _validate(config)
    return config


def _load_section(name: str, section_type: type[ConfigSection], raw: Any) -> ConfigSection:
    if not isinstance(raw, Mapping):
        raise ConfigError(f"{name} must be a mapping")

    defaults = section_type()
    valid_keys = {item.name for item in fields(defaults)}
    unknown_keys = set(raw) - valid_keys
    if unknown_keys:
        raise ConfigError(f"unknown configuration key: {name}.{sorted(unknown_keys, key=str)[0]}")

    values = {item.name: getattr(defaults, item.name) for item in fields(defaults)}
    for key, value in raw.items():
        if (name, key) in _SECRET_FIELDS:
            raise ConfigError(f"{name}.{key} must be supplied through environment")
        values[key] = _coerce_value(name, key, getattr(defaults, key), value)
    return section_type(**values)


def _coerce_value(section: str, key: str, default: Any, value: Any) -> Any:
    label = f"{section}.{key}"
    if isinstance(default, bool):
        if not isinstance(value, bool):
            raise ConfigError(f"{label} must be a boolean")
        return value
    if isinstance(default, int):
        if not isinstance(value, int) or isinstance(value, bool):
            raise ConfigError(f"{label} must be an integer")
        return value
    if isinstance(default, float):
        if not isinstance(value, (int, float)) or isinstance(value, bool):
            raise ConfigError(f"{label} must be a number")
        number = float(value)
        if not math.isfinite(number):
            raise ConfigError(f"{label} must be finite")
        return number
    if isinstance(default, str):
        if not isinstance(value, str):
            raise ConfigError(f"{label} must be a string")
        return value
    if isinstance(default, tuple):
        if not isinstance(value, (list, tuple)) or not all(isinstance(item, str) for item in value):
            raise ConfigError(f"{label} must be a list of strings")
        return tuple(value)
    raise ConfigError(f"unsupported configuration value: {label}")


def _validate(config: AppConfig) -> None:
    for name, value in (
        ("server.ws_port", config.server.ws_port),
        ("server.ota_port", config.server.ota_port),
        ("admin_api.port", config.admin_api.port),
        ("local_test.port", config.local_test.port),
    ):
        if not 1 <= value <= 65_535:
            raise ConfigError(f"{name} must be between 1 and 65535")

    expected_audio = {
        "input_sample_rate": 16_000,
        "output_sample_rate": 24_000,
        "channels": 1,
        "frame_duration_ms": 60,
    }
    for name, expected in expected_audio.items():
        if getattr(config.audio, name) != expected:
            raise ConfigError(f"audio.{name} must be {expected}")

    for name, value in (
        ("server.hello_timeout_s", config.server.hello_timeout_s),
        ("server.idle_timeout_s", config.server.idle_timeout_s),
        ("server.max_text_bytes", config.server.max_text_bytes),
        ("server.max_binary_bytes", config.server.max_binary_bytes),
        ("server.max_recording_bytes", config.server.max_recording_bytes),
        ("server.max_recording_seconds", config.server.max_recording_seconds),
        ("server.max_connections", config.server.max_connections),
        ("server.max_sessions_per_device", config.server.max_sessions_per_device),
        ("server.send_timeout_s", config.server.send_timeout_s),
        ("vad.min_silence_duration_ms", config.vad.min_silence_duration_ms),
        ("asr.max_concurrency", config.asr.max_concurrency),
        ("asr.timeout_s", config.asr.timeout_s),
        ("llm.max_tokens", config.llm.max_tokens),
        ("llm.summary_max_tokens", config.llm.summary_max_tokens),
        ("llm.timeout_s", config.llm.timeout_s),
        ("tts.timeout_s", config.tts.timeout_s),
        ("music.max_duration_s", config.music.max_duration_s),
        ("music.search_timeout_s", config.music.search_timeout_s),
        ("memory.recent_limit", config.memory.recent_limit),
        ("memory.summary_threshold", config.memory.summary_threshold),
        ("memory.context_limit", config.memory.context_limit),
        ("memory.max_messages_per_device", config.memory.max_messages_per_device),
        ("memory.context_max_chars", config.memory.context_max_chars),
        ("memory.facts_max_chars", config.memory.facts_max_chars),
        ("memory.facts_limit", config.memory.facts_limit),
        ("memory.idle_delay_s", config.memory.idle_delay_s),
        ("memory.consolidation_max_tokens", config.memory.consolidation_max_tokens),
        ("dialogue.sentence_max_chars", config.dialogue.sentence_max_chars),
        ("dialogue.sentence_queue_size", config.dialogue.sentence_queue_size),
        ("mcp.timeout_seconds", config.mcp.timeout_seconds),
        ("mcp.max_rounds", config.mcp.max_rounds),
        ("vision.timeout_seconds", config.vision.timeout_seconds),
    ):
        if value <= 0:
            raise ConfigError(f"{name} must be positive")

    if config.llm.max_retries < 0:
        raise ConfigError("llm.max_retries must not be negative")
    if config.tts.max_retries < 0:
        raise ConfigError("tts.max_retries must not be negative")
    if config.dialogue.first_clause_chars < 0:
        raise ConfigError("dialogue.first_clause_chars must not be negative")
    if config.memory.max_messages_per_device < 0:
        raise ConfigError("memory.max_messages_per_device must not be negative")

    if config.tts.provider not in {"edge", "command"}:
        raise ConfigError("tts.provider must be edge or command")
    if config.tts.provider == "command" and not config.tts.command.strip():
        raise ConfigError("tts.command is required when tts.provider is command")
    if (
        any(name.startswith("self.motion.") and name != "self.motion.stop" for name in config.mcp.allowed_device_tools)
        and "self.motion.stop" not in config.mcp.allowed_device_tools
    ):
        raise ConfigError("mcp.allowed_device_tools must include self.motion.stop with motion tools")

    if config.memory.context_limit < max(config.memory.recent_limit, config.memory.summary_threshold):
        raise ConfigError("memory.context_limit must cover recent_limit and summary_threshold")
    if config.memory.max_messages_per_device < config.memory.summary_threshold:
        raise ConfigError("memory.max_messages_per_device must cover summary_threshold")

    for name, value in (
        ("vad.speech_threshold", config.vad.speech_threshold),
        ("vad.silence_threshold", config.vad.silence_threshold),
    ):
        if not 0 <= value <= 1:
            raise ConfigError(f"{name} must be between 0 and 1")
    if config.vad.silence_threshold > config.vad.speech_threshold:
        raise ConfigError("vad.silence_threshold cannot exceed vad.speech_threshold")

    if config.auth.mode not in {"none", "allowlist", "bearer"}:
        raise ConfigError("auth.mode must be none, allowlist, or bearer")
    if config.auth.mode == "allowlist" and not config.auth.allowed_devices:
        raise ConfigError("auth.allowed_devices is required for allowlist mode")
    if config.auth.mode == "bearer" and not config.auth.token.strip():
        raise ConfigError("auth token is required for bearer mode")

    if not config.llm.base_url:
        raise ConfigError("llm.base_url is required")
    if not config.llm.model:
        raise ConfigError("llm.model is required")
    if config.mcp.enabled and not config.mcp.url:
        raise ConfigError("mcp.url is required when MCP is enabled")
    if config.vision.enabled and not config.vision.model:
        raise ConfigError("vision.model is required when vision is enabled")

    if not _is_loopback(config.local_test.host):
        raise ConfigError("local_test.host must be loopback because the tester proxies admin requests")
    if not _is_loopback(config.admin_api.host) and not config.admin_api.token.strip():
        raise ConfigError("memory admin token is required for a non-loopback admin host")


def _is_loopback(host: str) -> bool:
    if host.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False
