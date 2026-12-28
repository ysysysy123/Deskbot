import asyncio
import os
import sys
from dataclasses import replace

import pytest

import voice_server.__main__ as cli
import voice_server.app as app_module
from voice_server.app import ServerApplication
from voice_server.config import AppConfig, ConfigError


class Recorder:
    def __init__(self):
        self.events = []


class FakeStore:
    def __init__(self, recorder, *, fail=False):
        self.recorder = recorder
        self.fail = fail

    async def initialize(self):
        self.recorder.events.append("store.initialize")
        if self.fail:
            raise RuntimeError("database unavailable")


class FakeResource:
    def __init__(self, recorder, name, *, fail=False):
        self.recorder = recorder
        self.name = name
        self.fail = fail

    async def close(self):
        self.recorder.events.append(f"{self.name}.close")
        if self.fail:
            raise RuntimeError(self.name)


class FakeVoiceServer(FakeResource):
    async def close_active_sessions(self):
        self.recorder.events.append("voice.sessions.close")


def _factory(recorder, name, resource):
    async def start():
        recorder.events.append(f"{name}.start")
        return resource

    return start


async def test_start_initializes_store_before_listeners_and_stop_reverses_lifecycle():
    recorder = Recorder()
    voice = FakeResource(recorder, "voice")
    ota = FakeResource(recorder, "ota")
    admin = FakeResource(recorder, "admin")
    app = ServerApplication(
        config=AppConfig(),
        memory_store=FakeStore(recorder),
        memory_service=FakeResource(recorder, "memory"),
        websocket_server=FakeVoiceServer(recorder, "voice_server"),
        voice_listener_factory=_factory(recorder, "voice", voice),
        ota_listener_factory=_factory(recorder, "ota", ota),
        admin_listener_factory=_factory(recorder, "admin", admin),
        provider_resources=(FakeResource(recorder, "asr"), FakeResource(recorder, "tts")),
    )

    await app.start()
    assert recorder.events == ["store.initialize", "voice.start", "ota.start", "admin.start"]

    await app.stop()
    assert recorder.events == [
        "store.initialize",
        "voice.start",
        "ota.start",
        "admin.start",
        "admin.close",
        "ota.close",
        "voice.close",
        "voice.sessions.close",
        "memory.close",
        "tts.close",
        "asr.close",
    ]


async def test_start_failure_rolls_back_started_resources_and_memory_service():
    recorder = Recorder()
    voice = FakeResource(recorder, "voice")

    async def broken_ota():
        recorder.events.append("ota.start")
        raise RuntimeError("cannot bind")

    app = ServerApplication(
        config=AppConfig(),
        memory_store=FakeStore(recorder),
        memory_service=FakeResource(recorder, "memory"),
        websocket_server=FakeVoiceServer(recorder, "voice_server"),
        voice_listener_factory=_factory(recorder, "voice", voice),
        ota_listener_factory=broken_ota,
        admin_listener_factory=_factory(recorder, "admin", FakeResource(recorder, "admin")),
    )

    with pytest.raises(RuntimeError, match="cannot bind"):
        await app.start()
    assert recorder.events == [
        "store.initialize",
        "voice.start",
        "ota.start",
        "voice.close",
        "voice.sessions.close",
        "memory.close",
    ]


async def test_initialize_failure_still_closes_memory_service_and_providers():
    recorder = Recorder()
    app = ServerApplication(
        config=AppConfig(),
        memory_store=FakeStore(recorder, fail=True),
        memory_service=FakeResource(recorder, "memory"),
        websocket_server=FakeVoiceServer(recorder, "voice_server"),
        voice_listener_factory=_factory(recorder, "voice", FakeResource(recorder, "voice")),
        ota_listener_factory=_factory(recorder, "ota", FakeResource(recorder, "ota")),
        admin_listener_factory=_factory(recorder, "admin", FakeResource(recorder, "admin")),
        provider_resources=(FakeResource(recorder, "llm"),),
    )

    with pytest.raises(RuntimeError, match="database unavailable"):
        await app.start()
    assert recorder.events == [
        "store.initialize",
        "voice.sessions.close",
        "memory.close",
        "llm.close",
    ]


async def test_stop_attempts_every_close_when_one_resource_fails_and_is_idempotent():
    recorder = Recorder()
    voice = FakeResource(recorder, "voice")
    ota = FakeResource(recorder, "ota", fail=True)
    admin = FakeResource(recorder, "admin")
    app = ServerApplication(
        config=AppConfig(),
        memory_store=FakeStore(recorder),
        memory_service=FakeResource(recorder, "memory"),
        websocket_server=FakeVoiceServer(recorder, "voice_server"),
        voice_listener_factory=_factory(recorder, "voice", voice),
        ota_listener_factory=_factory(recorder, "ota", ota),
        admin_listener_factory=_factory(recorder, "admin", admin),
        provider_resources=(FakeResource(recorder, "llm"),),
    )
    await app.start()

    with pytest.raises(RuntimeError, match="ota"):
        await app.stop()
    await app.stop()

    assert recorder.events.count("admin.close") == 1
    assert recorder.events.count("ota.close") == 1
    assert recorder.events.count("voice.close") == 1
    assert recorder.events.count("voice.sessions.close") == 1
    assert recorder.events.count("memory.close") == 1
    assert recorder.events.count("llm.close") == 1


async def test_duplicate_start_is_idempotent():
    recorder = Recorder()
    app = ServerApplication(
        config=AppConfig(),
        memory_store=FakeStore(recorder),
        memory_service=FakeResource(recorder, "memory"),
        websocket_server=FakeVoiceServer(recorder, "voice_server"),
        voice_listener_factory=_factory(recorder, "voice", FakeResource(recorder, "voice")),
        ota_listener_factory=_factory(recorder, "ota", FakeResource(recorder, "ota")),
        admin_listener_factory=_factory(recorder, "admin", FakeResource(recorder, "admin")),
    )

    await app.start()
    await app.start()

    assert recorder.events.count("store.initialize") == 1
    assert recorder.events.count("voice.start") == 1
    assert recorder.events.count("ota.start") == 1
    assert recorder.events.count("admin.start") == 1
    await app.stop()


async def test_stop_racing_start_waits_and_closes_every_started_listener():
    recorder = Recorder()
    initialize_started = asyncio.Event()
    allow_initialize = asyncio.Event()

    class GatedStore(FakeStore):
        async def initialize(self):
            self.recorder.events.append("store.initialize")
            initialize_started.set()
            await allow_initialize.wait()

    app = ServerApplication(
        config=AppConfig(),
        memory_store=GatedStore(recorder),
        memory_service=FakeResource(recorder, "memory"),
        websocket_server=FakeVoiceServer(recorder, "voice_server"),
        voice_listener_factory=_factory(recorder, "voice", FakeResource(recorder, "voice")),
        ota_listener_factory=_factory(recorder, "ota", FakeResource(recorder, "ota")),
        admin_listener_factory=_factory(recorder, "admin", FakeResource(recorder, "admin")),
    )

    start_task = asyncio.create_task(app.start())
    await initialize_started.wait()
    stop_task = asyncio.create_task(app.stop())
    await asyncio.sleep(0)
    allow_initialize.set()
    await start_task
    await stop_task

    assert recorder.events.count("voice.close") == 1
    assert recorder.events.count("ota.close") == 1
    assert recorder.events.count("admin.close") == 1
    with pytest.raises(RuntimeError, match="stopped"):
        await app.start()


async def test_cancelled_start_rolls_back_and_cannot_be_restarted():
    recorder = Recorder()
    listener_gate_entered = asyncio.Event()
    release_listener = asyncio.Event()
    voice = FakeResource(recorder, "voice")

    async def gated_ota_start():
        recorder.events.append("ota.start")
        listener_gate_entered.set()
        await release_listener.wait()
        return FakeResource(recorder, "ota")

    app = ServerApplication(
        config=AppConfig(),
        memory_store=FakeStore(recorder),
        memory_service=FakeResource(recorder, "memory"),
        websocket_server=FakeVoiceServer(recorder, "voice_server"),
        voice_listener_factory=_factory(recorder, "voice", voice),
        ota_listener_factory=gated_ota_start,
        admin_listener_factory=_factory(recorder, "admin", FakeResource(recorder, "admin")),
        provider_resources=(FakeResource(recorder, "llm"),),
    )

    start_task = asyncio.create_task(app.start())
    await listener_gate_entered.wait()
    start_task.cancel()
    try:
        with pytest.raises(asyncio.CancelledError):
            await start_task
        assert recorder.events.count("voice.close") == 1
        assert recorder.events.count("voice.sessions.close") == 1
        assert recorder.events.count("memory.close") == 1
        assert recorder.events.count("llm.close") == 1
        with pytest.raises(RuntimeError, match="stopped"):
            await app.start()
    finally:
        release_listener.set()
        await app.stop()


async def test_cancelled_stop_can_be_awaited_again_to_finish_cleanup():
    recorder = Recorder()
    close_entered = asyncio.Event()
    release_close = asyncio.Event()

    class GatedListener(FakeResource):
        async def close(self):
            self.recorder.events.append(f"{self.name}.close")
            close_entered.set()
            await release_close.wait()

    app = ServerApplication(
        config=AppConfig(),
        memory_store=FakeStore(recorder),
        memory_service=FakeResource(recorder, "memory"),
        websocket_server=FakeVoiceServer(recorder, "voice_server"),
        voice_listener_factory=_factory(recorder, "voice", GatedListener(recorder, "voice")),
        ota_listener_factory=_factory(recorder, "ota", FakeResource(recorder, "ota")),
        admin_listener_factory=_factory(recorder, "admin", FakeResource(recorder, "admin")),
        provider_resources=(FakeResource(recorder, "llm"),),
    )
    await app.start()

    stop_task = asyncio.create_task(app.stop())
    await close_entered.wait()
    stop_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await stop_task
    release_close.set()
    await app.stop()
    await app.stop()

    assert recorder.events.count("voice.close") == 1
    assert recorder.events.count("voice.sessions.close") == 1
    assert recorder.events.count("memory.close") == 1
    assert recorder.events.count("llm.close") == 1


async def test_cancelled_stop_does_not_consume_later_cleanup_error():
    recorder = Recorder()
    close_entered = asyncio.Event()
    release_close = asyncio.Event()
    cleanup_finished = asyncio.Event()

    class GatedFailingAdmin(FakeResource):
        async def close(self):
            self.recorder.events.append("admin.close")
            close_entered.set()
            await release_close.wait()
            raise RuntimeError("admin")

    class CompletionResource(FakeResource):
        async def close(self):
            self.recorder.events.append(f"{self.name}.close")
            cleanup_finished.set()

    app = ServerApplication(
        config=AppConfig(),
        memory_store=FakeStore(recorder),
        memory_service=FakeResource(recorder, "memory"),
        websocket_server=FakeVoiceServer(recorder, "voice_server"),
        voice_listener_factory=_factory(recorder, "voice", FakeResource(recorder, "voice")),
        ota_listener_factory=_factory(recorder, "ota", FakeResource(recorder, "ota")),
        admin_listener_factory=_factory(recorder, "admin", GatedFailingAdmin(recorder, "admin")),
        provider_resources=(CompletionResource(recorder, "llm"),),
    )
    await app.start()

    cancelled_stop = asyncio.create_task(app.stop())
    await close_entered.wait()
    cancelled_stop.cancel()
    with pytest.raises(asyncio.CancelledError):
        await cancelled_stop
    release_close.set()
    await cleanup_finished.wait()

    with pytest.raises(RuntimeError) as cleanup_error:
        await app.stop()
    assert cleanup_error.value.args == ("admin",)
    await app.stop()


async def test_only_one_concurrent_stop_reports_cleanup_error():
    recorder = Recorder()
    close_entered = asyncio.Event()
    release_close = asyncio.Event()

    class GatedFailingAdmin(FakeResource):
        async def close(self):
            self.recorder.events.append("admin.close")
            close_entered.set()
            await release_close.wait()
            raise RuntimeError("admin")

    app = ServerApplication(
        config=AppConfig(),
        memory_store=FakeStore(recorder),
        memory_service=FakeResource(recorder, "memory"),
        websocket_server=FakeVoiceServer(recorder, "voice_server"),
        voice_listener_factory=_factory(recorder, "voice", FakeResource(recorder, "voice")),
        ota_listener_factory=_factory(recorder, "ota", FakeResource(recorder, "ota")),
        admin_listener_factory=_factory(recorder, "admin", GatedFailingAdmin(recorder, "admin")),
    )
    await app.start()

    first_stop = asyncio.create_task(app.stop())
    await close_entered.wait()
    second_stop = asyncio.create_task(app.stop())
    release_close.set()
    results = await asyncio.gather(first_stop, second_stop, return_exceptions=True)

    assert sum(isinstance(result, RuntimeError) for result in results) == 1
    assert sum(result is None for result in results) == 1


def test_cli_config_error_is_nonzero_and_never_logs_environment_secret(monkeypatch, caplog):
    monkeypatch.setattr(cli, "load_config", lambda path: (_ for _ in ()).throw(ConfigError("secret-from-env")))

    assert cli.main(["--config", "bad.yaml"]) != 0
    assert "secret-from-env" not in caplog.text


async def test_run_application_stops_when_cancelled_during_start():
    start_entered = asyncio.Event()

    class Application:
        def __init__(self):
            self.stop_calls = 0

        async def start(self):
            start_entered.set()
            await asyncio.Future()

        async def stop(self):
            self.stop_calls += 1

    application = Application()
    task = asyncio.create_task(cli.run_application(application))
    await start_entered.wait()
    task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await task
    assert application.stop_calls == 1


def test_from_config_constructs_dependencies_without_loading_real_models(monkeypatch):
    constructed = []
    monkeypatch.setattr(app_module.SileroVADProvider, "create_session", staticmethod(lambda path: object()))

    class Store:
        def __init__(self, path, *, context_limit, max_messages_per_device, context_max_chars, facts_max_chars, facts_limit):
            constructed.append(("store", path))

    class ASR:
        @classmethod
        def from_model_path(cls, path, *, max_concurrency, language="auto"):
            instance = cls()
            constructed.append(("asr", path, max_concurrency, language))
            return instance

    class LLM:
        def __init__(self, **kwargs):
            constructed.append(("llm", kwargs["model"]))

    class TTS:
        def __init__(self, **kwargs):
            constructed.append(("tts", kwargs["voice"]))

    monkeypatch.setattr(app_module, "SQLiteMemoryProvider", Store)
    monkeypatch.setattr(app_module, "SenseVoiceASRProvider", ASR)
    monkeypatch.setattr(app_module, "OpenAICompatibleLLMProvider", LLM)
    monkeypatch.setattr(app_module, "EdgeTTSProvider", TTS)

    backend = object()
    application = ServerApplication.from_config(AppConfig(), dialogue_backend=backend)

    assert [item[0] for item in constructed] == ["store", "asr", "llm", "tts"]
    assert application.config == AppConfig()
    assert application._websocket_server._dialogue_backend is backend
    assert backend in application._provider_resources


@pytest.fixture
def configured_provider_fakes(monkeypatch):
    monkeypatch.setattr(app_module.SileroVADProvider, "create_session", staticmethod(lambda path: object()))
    created = {}

    def constructor(name):
        class Provider:
            def __init__(self, *args, **kwargs):
                self.options = kwargs
                self.close_calls = 0
                created[name] = self

            @classmethod
            def from_model_path(cls, path, **kwargs):
                return cls(path, **kwargs)

            async def close(self):
                self.close_calls += 1

        return Provider

    for attribute, name in (
        ("SQLiteMemoryProvider", "store"), ("SenseVoiceASRProvider", "asr"),
        ("OpenAICompatibleLLMProvider", "llm"), ("OpenAICompatibleVisionProvider", "vision"),
        ("EdgeTTSProvider", "tts"),
    ):
        monkeypatch.setattr(app_module, attribute, constructor(name))
    return created


@pytest.mark.parametrize("separate_vision_credentials", [False, True])
async def test_from_config_wires_camera_and_closes_shared_clients_once(configured_provider_fakes, separate_vision_credentials):
    base = AppConfig()
    config = replace(
        base,
        music=replace(base.music, enabled=False),
        llm=replace(base.llm, base_url="http://chat/v1", api_key="test-chat-key"),
        mcp=replace(base.mcp, enabled=True, url="http://camera/mcp", timeout_seconds=8.0, max_rounds=2),
        vision=replace(
            base.vision, enabled=True, model="visual-model", timeout_seconds=12.0,
            base_url="http://vision/v1" if separate_vision_credentials else "",
            api_key="test-vision-key" if separate_vision_credentials else "",
        ),
    )
    application = ServerApplication.from_config(config)
    backend = application._websocket_server._dialogue_backend
    resources = configured_provider_fakes
    assert isinstance(backend, app_module.CameraMcpDialogueBackend)
    assert backend._llm is resources["llm"]
    assert backend._vision is resources["vision"]
    assert backend._mcp_url == "http://camera/mcp"
    assert backend._timeout.total == 8.0
    assert backend._max_tool_rounds == 2
    assert resources["vision"].options == {
        "base_url": "http://vision/v1" if separate_vision_credentials else "http://chat/v1",
        "api_key": "test-vision-key" if separate_vision_credentials else "test-chat-key",
        "model": "visual-model", "timeout_s": 12.0,
    }
    await application.stop()
    await application.stop()
    assert all(resource.close_calls == 1 for resource in resources.values())


async def test_injected_dialogue_backend_takes_priority_over_camera_config(configured_provider_fakes):
    base = AppConfig()
    config = replace(
        base, music=replace(base.music, enabled=False),
        mcp=replace(base.mcp, enabled=True), vision=replace(base.vision, enabled=True),
    )
    recorder = Recorder()
    custom_backend = FakeResource(recorder, "custom_agent")
    application = ServerApplication.from_config(config, dialogue_backend=custom_backend)
    assert application._websocket_server._dialogue_backend is custom_backend
    assert "vision" not in configured_provider_fakes
    await application.stop()
    await application.stop()
    assert recorder.events == ["custom_agent.close"]
    assert all(resource.close_calls == 1 for resource in configured_provider_fakes.values())


async def test_camera_config_allows_capture_without_visual_model(configured_provider_fakes):
    base = AppConfig()
    config = replace(base, music=replace(base.music, enabled=False), mcp=replace(base.mcp, enabled=True))
    application = ServerApplication.from_config(config)
    backend = application._websocket_server._dialogue_backend
    assert isinstance(backend, app_module.CameraMcpDialogueBackend)
    assert backend._vision is None
    assert "vision" not in configured_provider_fakes
    await application.stop()


@pytest.mark.skipif(os.name != "posix", reason="POSIX service termination")
async def test_sigterm_runs_application_cleanup_in_child_process():
    code = """
import asyncio
from voice_server.__main__ import run_application

class Service:
    async def start(self):
        print('started', flush=True)

    async def stop(self):
        print('stopped', flush=True)

asyncio.run(run_application(Service()))
"""
    from pathlib import Path
    child = await asyncio.create_subprocess_exec(
        sys.executable, "-c", code, stdout=asyncio.subprocess.PIPE,
        env={**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src")},
    )
    try:
        assert await asyncio.wait_for(child.stdout.readline(), 5) == b"started\n"
        child.terminate()
        output, _ = await asyncio.wait_for(child.communicate(), 5)
        assert output == b"stopped\n"
        assert child.returncode == 0
    finally:
        if child.returncode is None:
            child.kill()
            await child.wait()


def test_vad_loaded_before_ready_with_independent_device_streams(configured_provider_fakes, monkeypatch):
    loads = []

    def load(path):
        loads.append(path)
        return object()

    monkeypatch.setattr(app_module.SileroVADProvider, "create_session", staticmethod(load))
    application = ServerApplication.from_config(AppConfig())
    assert loads == [AppConfig().vad.model_path]
    new_vad = application._websocket_server._vad_factory
    first, second = new_vad(), new_vad()
    assert first._session is second._session
    first._state.fill(1)
    first._context.fill(1)
    assert not second._state.any() and not second._context.any()
    assert len(loads) == 1


async def test_separate_vision_endpoint_never_inherits_text_key(configured_provider_fakes):
    base = AppConfig()
    config = replace(base, llm=replace(base.llm, api_key="text-only"),
                     mcp=replace(base.mcp, enabled=True),
                     vision=replace(base.vision, enabled=True, base_url="http://vision.invalid/v1"))
    application = ServerApplication.from_config(config)
    try:
        assert not configured_provider_fakes["vision"].options["api_key"]
    finally:
        await application.stop()


async def test_voice_websocket_listener_disables_permessage_compression(configured_provider_fakes, monkeypatch):
    serve_kwargs: dict[str, object] = {}

    async def fake_serve(*args, **kwargs):
        serve_kwargs.update(kwargs)
        return FakeResource(Recorder(), "voice")

    monkeypatch.setattr(app_module.websockets, "serve", fake_serve)
    application = ServerApplication.from_config(AppConfig())
    try:
        listener = await application._listener_factories[0]()
        await listener.close()
        assert serve_kwargs.get("compression") is None and "compression" in serve_kwargs
    finally:
        await application.stop()
