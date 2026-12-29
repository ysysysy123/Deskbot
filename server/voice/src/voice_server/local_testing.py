"""Local browser test bridge: PCM in the browser, native v1 Opus on the wire."""

import asyncio
import importlib.util
import json
import math
import os
import shutil
from collections.abc import Callable
from pathlib import Path
from urllib.parse import quote, urlsplit

from aiohttp import ClientError, ClientSession, ClientTimeout, WSMsgType, web

from voice_server.config import AppConfig, _is_loopback
from voice_server.compat import wait_for
from voice_server.camera_mcp import CameraMCPBridge
from voice_server.expressions import browser_action
from voice_server.local_eyes import send_eye_command
from voice_server.protocol.messages import AbortMessage, ListenMessage, parse_client_message
from voice_server.providers.silero import SileroVADProvider


HELLO = {
    "type": "hello", "version": 1, "transport": "websocket",
    "audio_params": {"format": "opus", "sample_rate": 16000, "channels": 1, "frame_duration": 60},
}


def _local_host(host: str) -> str:
    if host in {"0.0.0.0", "::", ""}:
        return "127.0.0.1"
    return f"[{host}]" if ":" in host else host


async def probe_voice(config: AppConfig) -> dict[str, object]:
    """Check application-level acceptance. A rejected device can still upgrade to WS."""
    url = f"ws://{_local_host(config.server.host)}:{config.server.ws_port}/xiaozhi/v1/"
    headers = {"Device-Id": "deskbot-health-probe", "Client-Id": "deskbot-local-test"}
    try:
        async with ClientSession(timeout=ClientTimeout(total=3)) as client:
            if config.auth.mode == "bearer":
                # A stale process with auth disabled would accept the positive check too.
                async with client.ws_connect(url, headers=headers, max_msg_size=65536) as anonymous:
                    await anonymous.send_json(HELLO)
                    rejection = await anonymous.receive(timeout=3)
                    if rejection.type != WSMsgType.CLOSE or rejection.data != 1008:
                        return {"ok": False, "detail": "未确认语音服务拒绝匿名连接，请检查运行中的鉴权配置"}
                headers["Authorization"] = f"Bearer {config.auth.token}"
            async with client.ws_connect(url, headers=headers, max_msg_size=65536) as ws:
                await ws.send_json(HELLO)
                message = await ws.receive(timeout=3)
                if message.type == WSMsgType.TEXT:
                    reply = json.loads(message.data)
                    if (isinstance(reply, dict) and reply.get("type") == "hello"
                            and reply.get("version") == 1 and reply.get("session_id")
                            and reply.get("audio_params") == {**HELLO["audio_params"], "sample_rate": 24000}):
                        return {"ok": True, "detail": "语音握手通过，模型效果需发起对话验证"}
    except (ClientError, OSError, asyncio.TimeoutError, ValueError):
        return {"ok": False, "detail": "语音服务不可达或握手超时"}
    return {"ok": False, "detail": "语音握手未通过，请检查设备认证、连接上限和音频配置"}


async def probe_ota(ota_url: str, *, require_private_token: bool = False) -> dict[str, object]:
    try:
        async with ClientSession(timeout=ClientTimeout(total=2)) as client:
            async with client.get(ota_url + "/health") as response:
                ok = response.status == 200 and (await response.json()).get("status") == "ok"
            async with client.get(ota_url + "/readyz") as response:
                ready = response.status == 200 and (await response.json()).get("status") == "ready"
                ok = ok and ready
            if not ok:
                return {"ok": False, "detail": "OTA 进程存在但尚未就绪"}
            if require_private_token:
                async with client.get(ota_url + "/xiaozhi/ota/", allow_redirects=False) as response:
                    websocket = (await response.json()).get("websocket")
                    if response.status != 200 or not isinstance(websocket, dict) or "token" in websocket:
                        return {"ok": False, "detail": "请检查 OTA 配置是否返回设备凭据"}
            return {"ok": True, "detail": "OTA 已就绪"}
    except Exception:
        return {"ok": False, "detail": "OTA 服务未启动或不可达"}


async def probe_service(config: AppConfig) -> dict[str, bool]:
    ota_url = f"http://{_local_host(config.server.ota_host)}:{config.server.ota_port}"
    private = config.auth.mode == "bearer" and not config.auth.ota_include_token
    voice, ota = await asyncio.gather(probe_voice(config), probe_ota(ota_url, require_private_token=private))
    return {"voice": bool(voice["ok"]), "ota": bool(ota["ok"])}


class BrowserCodec:
    def __init__(self) -> None:
        # Apply the existing Windows DLL setup, after load_config has read .env.
        from voice_server.audio.opus import opuslib_next

        self.encoder = opuslib_next.Encoder(16000, 1, opuslib_next.APPLICATION_AUDIO)
        self.decoder = opuslib_next.Decoder(24000, 1)
        self.pending = bytearray()

    def encode(self, pcm: bytes, *, flush: bool = False) -> list[bytes]:
        if len(pcm) % 2:
            raise ValueError("PCM must contain complete int16 samples")
        self.pending.extend(pcm)
        if flush and self.pending:
            self.pending.extend(b"\0" * ((-len(self.pending)) % 1920))
        packets = []
        while len(self.pending) >= 1920:
            packets.append(self.encoder.encode(bytes(self.pending[:1920]), 960))
            del self.pending[:1920]
        return packets

    def decode(self, packet: bytes) -> bytes:
        return self.decoder.decode(packet, 1440)

    def reset_input(self) -> None:
        self.pending.clear()


def readiness(config: AppConfig) -> dict[str, object]:
    asr = Path(config.asr.model_path)
    vad = Path(config.vad.model_path) / "src/silero_vad/data/silero_vad.onnx"
    return {
        "asr_model": (asr / "model.pt").is_file(),
        "vad_model": vad.is_file(),
        "ffmpeg": bool(shutil.which(os.environ.get("FFMPEG", "ffmpeg"))),
        "packages": {name: importlib.util.find_spec(name) is not None for name in (
            "funasr", "torch", "onnxruntime", "openai", "edge_tts", "opuslib_next"
        )},
    }


def create_local_test_app(
    config: AppConfig,
    *,
    vad_factory: Callable[[], object] | None = None,
) -> web.Application:
    """Create the browser test app.

    The production default creates one streaming Silero provider per browser
    connection.  A factory is accepted for tests so they can use a small
    deterministic VAD without loading the ONNX model.
    """
    app = web.Application()
    assets = Path(__file__).resolve().parents[2] / "local_test"
    voice_url = f"ws://{_local_host(config.server.host)}:{config.server.ws_port}/xiaozhi/v1/"
    ota_url = f"http://{_local_host(config.server.ota_host)}:{config.server.ota_port}"
    admin_url = f"http://{_local_host(config.admin_api.host)}:{config.admin_api.port}"
    connections: set[web.WebSocketResponse] = set()
    camera_connections: set[web.WebSocketResponse] = set()
    camera_mcp = CameraMCPBridge()
    eye_lock = asyncio.Lock()

    async def index(request: web.Request) -> web.FileResponse:
        return web.FileResponse(assets / "index.html")

    async def info(request: web.Request) -> web.Response:
        public_ws = config.server.public_websocket_url or voice_url
        hostname = urlsplit(public_ws).hostname or "127.0.0.1"
        authority = f"[{hostname}]" if ":" in hostname else hostname
        return web.json_response({
            "websocket_url": public_ws,
            "bridge_target": voice_url,
            "ota_url": f"http://{authority}:{config.server.ota_port}/xiaozhi/ota/",
            "camera_mcp_url": f"http://{_local_host(config.local_test.host)}:{config.local_test.port}/mcp",
            "lan_ip": hostname,
            "input_sample_rate": 16000, "output_sample_rate": 24000, "frame_duration_ms": 60,
            "max_recording_seconds": config.server.max_recording_seconds,
            "vad_min_silence_duration_ms": config.vad.min_silence_duration_ms,
            "readiness": readiness(config),
            "llm_model": config.llm.model,
            "camera_tools_enabled": config.mcp.enabled,
            "device_photo_enabled": config.mcp.enabled and _is_loopback(config.admin_api.host)
            and "self.camera.take_photo" in config.mcp.allowed_device_tools,
            "vision_model": config.vision.model if config.vision.enabled else None,
        })

    async def health(request: web.Request) -> web.Response:
        async def probe_llm():
            headers = {"Authorization": f"Bearer {config.llm.api_key}"} if config.llm.api_key else {}
            try:
                async with ClientSession(timeout=ClientTimeout(total=3), trust_env=True) as client:
                    async with client.get(config.llm.base_url.rstrip("/") + "/models", headers=headers) as response:
                        if response.status != 200:
                            return {"ok": False, "detail": f"模型列表查询失败（HTTP {response.status}）；可运行 LLM 测速验证"}
                        models = [item["id"] for item in (await response.json()).get("data", [])]
                found = any(name == config.llm.model or name == config.llm.model + ":latest" for name in models)
                return {
                    "ok": True if found else None,
                    "detail": "已找到配置的 LLM 模型；生成能力需发起对话验证" if found else "模型服务可达；列表未列出配置模型，请以 LLM 实际测速为准",
                }
            except Exception:
                return {"ok": False, "detail": "LLM 模型列表不可达；可运行 LLM 测速验证"}

        voice, ota, llm = await asyncio.gather(probe_voice(config), probe_ota(ota_url), probe_llm())
        return web.json_response({"voice": voice, "ota": ota, "llm": llm})

    async def devices(request: web.Request) -> web.Response:
        headers = {}
        if config.admin_api.token:
            headers["Authorization"] = f"Bearer {config.admin_api.token}"
        try:
            async with ClientSession(timeout=ClientTimeout(total=2)) as client:
                async with client.get(admin_url + "/api/v1/sessions", headers=headers) as response:
                    if response.status != 200:
                        raise RuntimeError("设备状态接口不可用")
                    payload = await response.json()
            return web.json_response({
                "ok": True,
                "sessions": payload.get("sessions", []),
                "active_count": payload.get("active_count", 0),
            })
        except Exception:
            return web.json_response({
                "ok": False,
                "sessions": [],
                "active_count": 0,
                "detail": "语音服务未启动或设备状态暂不可用",
            })

    async def history(request: web.Request) -> web.Response:
        device_id = request.query.get("device_id", "").strip()
        if not device_id:
            return web.json_response({"ok": False, "detail": "缺少 device_id", "messages": []}, status=400)
        try:
            limit = max(1, min(100, int(request.query.get("limit", "50"))))
        except (TypeError, ValueError):
            return web.json_response({"ok": False, "detail": "limit 必须是 1 到 100 的整数", "messages": []}, status=400)
        headers = {}
        if config.admin_api.token:
            headers["Authorization"] = f"Bearer {config.admin_api.token}"
        try:
            async with ClientSession(timeout=ClientTimeout(total=2)) as client:
                async with client.get(
                    admin_url + f"/api/v1/memory/{device_id}",
                    params={"limit": str(limit)},
                    headers=headers,
                ) as response:
                    if response.status != 200:
                        raise RuntimeError("历史记录接口不可用")
                    payload = await response.json()
            return web.json_response({
                "ok": True,
                "device_id": payload.get("device_id", device_id),
                "summary": payload.get("summary", ""),
                "facts": payload.get("facts", []),
                "messages": payload.get("recent_messages", []),
            })
        except Exception:
            return web.json_response({
                "ok": False,
                "device_id": device_id,
                "summary": "",
                "messages": [],
                "detail": "语音服务未启动或历史记录暂不可用",
            })

    async def read_device_tool(request: web.Request) -> web.Response:
        # Match the existing local tester's same-origin API; only read-only
        # queries are allowed by the admin endpoint, never motion or capture.
        origin = request.headers.get("Origin")
        if origin and origin != f"{request.scheme}://{request.host}":
            return web.json_response({"ok": False, "detail": "请从本地测试页查询设备。"}, status=403)
        try:
            payload = await request.json()
        except (ValueError, UnicodeError):
            return web.json_response({"ok": False, "detail": "请求格式无效。"}, status=400)
        headers = {"Authorization": f"Bearer {config.admin_api.token}"} if config.admin_api.token else {}
        session_id = quote(request.match_info["session_id"], safe="")
        try:
            async with ClientSession(timeout=ClientTimeout(total=config.mcp.timeout_seconds + 5)) as client:
                async with client.post(admin_url + f"/api/v1/sessions/{session_id}/tools", json=payload, headers=headers) as response:
                    return web.json_response(await response.json(), status=response.status)
        except (OSError, TimeoutError):
            return web.json_response({"ok": False, "detail": "设备服务未连接或查询超时。"}, status=503)

    async def bridge(request: web.Request) -> web.WebSocketResponse:
        # A local test page may use the configured device token, so reject cross-origin use.
        origin = request.headers.get("Origin")
        if origin and origin != f"{request.scheme}://{request.host}":
            raise web.HTTPForbidden()
        browser = web.WebSocketResponse(max_msg_size=65536, heartbeat=30)
        await browser.prepare(request)
        connections.add(browser)
        try:
            setup = await browser.receive_json(timeout=10)
            if not isinstance(setup, dict) or setup.get("type") != "connect":
                raise ValueError("First message must be connect")
            device = setup.get("device_id", "browser-test")
            token = setup.get("token") or config.auth.token
            if not isinstance(device, str) or not device.strip() or not isinstance(token, str):
                raise ValueError("Invalid connection settings")
            headers = {"Device-Id": device, "Client-Id": "deskbot-local-test"}
            if token:
                headers["Authorization"] = f"Bearer {token}"
            async with ClientSession(timeout=ClientTimeout(total=None, sock_connect=5)) as client:
                async with client.ws_connect(voice_url, headers=headers, max_msg_size=65536) as upstream:
                    bridge_hello = dict(HELLO)
                    bridge_hello["features"] = {"local_test_turn_events": True}
                    await upstream.send_json(bridge_hello)
                    hello = await upstream.receive_json(timeout=config.server.hello_timeout_s)
                    if hello.get("type") != "hello" or hello.get("audio_params", {}).get("sample_rate") != 24000:
                        raise ValueError("Incompatible voice hello")
                    codec = BrowserCodec()
                    await browser.send_json(hello)
                    await browser.send_json({"type": "test.connected"})
                    recording = False
                    continuous = False
                    awaiting_reply = False
                    reply_ready = False
                    heard_speech = False
                    silence_ms = 0.0
                    interruption_speech_ms = 0.0
                    turn_samples = 0
                    silence_limit_ms = float(config.vad.min_silence_duration_ms)
                    max_turn_samples = int(min(30, config.server.max_recording_seconds) * 16000 // 960) * 960
                    pre_roll = bytearray()
                    # Keep the streaming inference state private to this
                    # browser connection.  It is created lazily so a text-only
                    # local test does not need to load the ONNX model.
                    make_vad = vad_factory or (lambda: SileroVADProvider(
                        config.vad.model_path,
                        speech_threshold=config.vad.speech_threshold,
                        silence_threshold=config.vad.silence_threshold,
                    ))
                    vad: object | None = None
                    barrier_number = 0
                    barrier_nonce: str | None = None
                    barrier_reached = asyncio.Event()

                    async def cancel_reply(*, interrupted: bool = False) -> None:
                        """Drain the cancelled turn before accepting new events.

                        The native server processes abort and ping in order.
                        Its matching pong therefore follows the cancelled
                        pipeline's final audio and TTS/session notifications.
                        """
                        nonlocal barrier_number, barrier_nonce
                        barrier_number += 1
                        barrier_nonce = f"continuous-{barrier_number}"
                        barrier_reached.clear()
                        if interrupted:
                            await browser.send_json({"type": "test.continuous", "state": "interrupted"})
                        await upstream.send_json({"type": "abort"})
                        await upstream.send_json({"type": "ping", "nonce": barrier_nonce})
                        await wait_for(barrier_reached.wait(), 5)
                        barrier_nonce = None

                    def reset_vad() -> None:
                        # Test VAD doubles may be stateless.
                        reset = getattr(vad, "reset", None)
                        if reset is not None:
                            reset()

                    async def stop_continuous_turn() -> None:
                        nonlocal recording, awaiting_reply, reply_ready, heard_speech, silence_ms, turn_samples
                        nonlocal interruption_speech_ms
                        if not recording:
                            return
                        for packet in codec.encode(b"", flush=True):
                            await upstream.send_bytes(packet)
                        recording = False
                        awaiting_reply = True
                        reply_ready = False
                        heard_speech = False
                        silence_ms = 0.0
                        interruption_speech_ms = 0.0
                        turn_samples = 0
                        pre_roll.clear()
                        reset_vad()
                        await browser.send_json({"type": "test.continuous", "state": "submitted"})
                        await upstream.send_json({"type": "listen", "state": "stop"})

                    async def to_voice():
                        nonlocal recording, continuous, awaiting_reply, reply_ready, heard_speech, silence_ms, turn_samples, vad
                        nonlocal silence_limit_ms, max_turn_samples, interruption_speech_ms
                        async for message in browser:
                            if message.type == WSMsgType.BINARY:
                                if continuous:
                                    pcm = message.data
                                    if len(pcm) % 2:
                                        raise ValueError("Incomplete PCM sample")
                                    if vad is None:
                                        vad = make_vad()
                                    is_speech = await vad.is_speech(pcm, 16_000)
                                    if not recording:
                                        pre_roll.extend(pcm)
                                        del pre_roll[:-5760]  # about 180 ms at 16 kHz
                                    if awaiting_reply:
                                        duration_ms = len(pcm) / (16_000 * 2) * 1_000
                                        interruption_speech_ms = (
                                            interruption_speech_ms + duration_ms if is_speech else 0.0
                                        )
                                        # Require sustained speech, rather than
                                        # interrupting on a single short noise.
                                        if interruption_speech_ms < 180:
                                            continue
                                        awaiting_reply = False
                                        reply_ready = False
                                        interruption_speech_ms = 0.0
                                        await cancel_reply(interrupted=True)
                                        # The normal recording path below sends
                                        # listen.start with the retained onset.
                                    if not recording:
                                        if not is_speech:
                                            continue
                                        recording = True
                                        heard_speech = True
                                        turn_samples = 0
                                        silence_ms = 0.0
                                        codec.reset_input()
                                        await upstream.send_json({"type": "listen", "state": "start", "mode": "manual"})
                                        await browser.send_json({"type": "test.continuous", "state": "listening"})
                                        pcm = bytes(pre_roll)
                                        pre_roll.clear()
                                    remaining = max_turn_samples - turn_samples
                                    pcm = pcm[:remaining * 2]
                                    if not pcm:
                                        await stop_continuous_turn()
                                        continue
                                    turn_samples += len(pcm) // 2
                                    duration_ms = len(pcm) / (16_000 * 2) * 1_000
                                    if is_speech:
                                        heard_speech = True
                                        silence_ms = 0.0
                                    elif heard_speech:
                                        silence_ms += duration_ms
                                    for packet in codec.encode(pcm):
                                        await upstream.send_bytes(packet)
                                    if (silence_ms >= silence_limit_ms or
                                            turn_samples >= max_turn_samples):
                                        await stop_continuous_turn()
                                    continue
                                if recording:
                                    for packet in codec.encode(message.data):
                                        await upstream.send_bytes(packet)
                            elif message.type == WSMsgType.TEXT:
                                # Segmentation belongs to the browser bridge, while
                                # each utterance uses native listen.start/stop.
                                local = json.loads(message.data)
                                if isinstance(local, dict) and local.get("type") == "continuous.start":
                                    if not hello.get("features", {}).get("local_test_turn_events"):
                                        await browser.send_json({"type": "test.error", "message": "语音服务需要重启后才能使用持续对话"})
                                        await browser.send_json({"type": "test.continuous", "state": "stopped"})
                                        continue
                                    requested = float(local.get("max_turn_seconds", 30))
                                    silence_limit_ms = float(
                                        local.get("silence_ms", config.vad.min_silence_duration_ms)
                                    )
                                    if not math.isfinite(requested) or not math.isfinite(silence_limit_ms):
                                        raise ValueError("Invalid continuous recording limit")
                                    max_turn_samples = int(min(30, config.server.max_recording_seconds, requested) * 16000 // 960) * 960
                                    if max_turn_samples < 960:
                                        raise ValueError("Recording limit must allow one Opus frame")
                                    silence_limit_ms = max(300.0, min(3000.0, silence_limit_ms))
                                    # Starting a mode also cancels an earlier normal reply.
                                    await cancel_reply()
                                    # A new continuous session starts with clean
                                    # Silero recurrent state.  The provider is
                                    # otherwise retained across turns so normal
                                    # multi-turn use does not reload ONNX.
                                    vad = make_vad()
                                    continuous = True
                                    heard_speech = False
                                    silence_ms = 0.0
                                    interruption_speech_ms = 0.0
                                    awaiting_reply = False
                                    reply_ready = False
                                    recording = False
                                    turn_samples = 0
                                    pre_roll.clear()
                                    codec.reset_input()
                                    await browser.send_json({"type": "test.continuous", "state": "started", "silence_ms": silence_limit_ms, "max_turn_seconds": max_turn_samples / 16000})
                                    continue
                                if isinstance(local, dict) and local.get("type") == "continuous.stop":
                                    continuous = False
                                    awaiting_reply = False
                                    reply_ready = False
                                    recording = False
                                    interruption_speech_ms = 0.0
                                    codec.reset_input()
                                    pre_roll.clear()
                                    await upstream.send_json({"type": "abort"})
                                    await browser.send_json({"type": "test.continuous", "state": "stopped"})
                                    continue
                                if isinstance(local, dict) and local.get("type") == "continuous.submit":
                                    if continuous:
                                        await stop_continuous_turn()
                                    continue
                                if isinstance(local, dict) and local.get("type") == "continuous.resume":
                                    if continuous and awaiting_reply and reply_ready:
                                        awaiting_reply = False
                                        reply_ready = False
                                        recording = False
                                        heard_speech = False
                                        silence_ms = 0.0
                                        interruption_speech_ms = 0.0
                                        pre_roll.clear()
                                        codec.reset_input()
                                        reset_vad()
                                        await browser.send_json({"type": "test.continuous", "state": "started"})
                                    continue
                                control = parse_client_message(message.data)
                                if isinstance(control, AbortMessage):
                                    recording = False
                                    continuous = False
                                    awaiting_reply = False
                                    reply_ready = False
                                    heard_speech = False
                                    silence_ms = 0.0
                                    interruption_speech_ms = 0.0
                                    pre_roll.clear()
                                    codec.reset_input()
                                elif isinstance(control, ListenMessage):
                                    continuous = False
                                    awaiting_reply = False
                                    reply_ready = False
                                    interruption_speech_ms = 0.0
                                    pre_roll.clear()
                                    if control.state == "start":
                                        recording = True
                                        codec.reset_input()
                                    elif control.state == "stop":
                                        if recording:
                                            for packet in codec.encode(b"", flush=True):
                                                await upstream.send_bytes(packet)
                                        recording = False
                                        continuous = False
                                    elif control.state == "detect":
                                        recording = False
                                        codec.reset_input()
                                else:
                                    raise ValueError("Unsupported browser message")
                                await upstream.send_str(message.data)
                            elif message.type == WSMsgType.ERROR:
                                break

                    async def show_eyes(action: str):
                        try:
                            async with eye_lock:
                                confirmed = await asyncio.to_thread(
                                    send_eye_command, config.local_test.dualeye_port, action,
                                )
                        except (ImportError, OSError, ValueError):
                            confirmed = False
                        if not browser.closed:
                            try:
                                await browser.send_json({"type": "test.eyes", "action": action, "confirmed": confirmed})
                            except ConnectionError:
                                pass

                    async def from_voice():
                        nonlocal reply_ready
                        async for message in upstream:
                            if barrier_nonce is not None:
                                if message.type == WSMsgType.TEXT:
                                    event = message.json()
                                    if event.get("type") == "pong" and event.get("nonce") == barrier_nonce:
                                        barrier_reached.set()
                                continue
                            if message.type == WSMsgType.BINARY:
                                await browser.send_bytes(codec.decode(message.data))
                            elif message.type == WSMsgType.TEXT:
                                event = message.json()
                                if event.get("type") == "pong":
                                    continue
                                emotion = event.get("emotion")
                                if (config.local_test.dualeye_port and event.get("type") == "llm"
                                        and isinstance(emotion, str) and (action := browser_action(emotion))):
                                    # Keep PCM forwarding independent of the USB acknowledgement.
                                    if not eye_tasks:
                                        task = asyncio.create_task(show_eyes(action))
                                        eye_tasks.add(task)
                                        task.add_done_callback(eye_tasks.discard)
                                    else:
                                        await browser.send_json({"type": "test.eyes", "action": action, "confirmed": False})
                                if event.get("type") == "session" and event.get("state") == "idle":
                                    if continuous and awaiting_reply:
                                        reply_ready = True
                                        await browser.send_json({"type": "test.continuous", "state": "reply_done"})
                                    continue
                                await browser.send_str(message.data)
                        if not browser.closed:
                            await browser.send_json({"type": "test.error", "message": f"语音连接已关闭（{upstream.close_code}）"})

                    async def keepalive():
                        while True:
                            await asyncio.sleep(min(30, config.server.idle_timeout_s / 2))
                            if hello.get("features", {}).get("local_test_turn_events"):
                                await upstream.send_json({"type": "ping"})

                    eye_tasks: set[asyncio.Task] = set()
                    tasks = [asyncio.create_task(to_voice()), asyncio.create_task(from_voice()), asyncio.create_task(keepalive())]
                    try:
                        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                        for task in done:
                            task.result()
                    finally:
                        tasks.extend(eye_tasks)
                        for task in tasks:
                            task.cancel()
                        await asyncio.gather(*tasks, return_exceptions=True)
        except Exception as error:
            if not browser.closed:
                # Avoid echoing addresses with credentials or raw auth headers.
                await browser.send_json({"type": "test.error", "message": f"连接或音频处理失败（{type(error).__name__}），请检查语音服务和配置。"})
        finally:
            connections.discard(browser)
            await browser.close()
        return browser

    async def camera_bridge(request: web.Request) -> web.WebSocketResponse:
        origin = request.headers.get("Origin")
        if origin and origin != f"{request.scheme}://{request.host}":
            raise web.HTTPForbidden()
        browser = web.WebSocketResponse(max_msg_size=8 * 1024 * 1024, heartbeat=30)
        await browser.prepare(request)
        camera_connections.add(browser)
        await camera_mcp.register(browser)
        try:
            await browser.send_json({"type": "camera.mcp.ready"})
            async for message in browser:
                if message.type == WSMsgType.TEXT:
                    try:
                        payload = json.loads(message.data)
                    except json.JSONDecodeError:
                        continue
                    if isinstance(payload, dict) and payload.get("type") == "camera.mcp.result":
                        await camera_mcp.resolve(payload, browser)
                    elif isinstance(payload, dict) and payload.get("type") == "camera.mcp.bind":
                        session_id = payload.get("session_id")
                        if session_id is None or isinstance(session_id, str):
                            await camera_mcp.bind(browser, session_id)
                            await browser.send_json({"type": "camera.mcp.bound", "session_id": session_id})
        finally:
            camera_connections.discard(browser)
            await camera_mcp.unregister(browser)
            await browser.close()
        return browser

    async def mcp(request: web.Request) -> web.Response:
        origin = request.headers.get("Origin")
        if origin and origin != f"{request.scheme}://{request.host}":
            raise web.HTTPForbidden()
        try:
            payload = await request.json()
            result = await camera_mcp.dispatch(payload)
            if isinstance(payload, dict) and payload.get("method") == "notifications/initialized" and "id" not in payload:
                return web.Response(status=202)
            return web.json_response(result)
        except (json.JSONDecodeError, ValueError):
            return web.json_response(CameraMCPBridge._error(None, -32700, "Parse error"), status=400)

    async def mcp_status(request: web.Request) -> web.Response:
        return web.json_response({"name": "deskbot-camera", "tools": True})

    async def shutdown(application):
        await asyncio.gather(
            *(ws.close(code=1001) for ws in tuple(connections) + tuple(camera_connections)),
            return_exceptions=True,
        )

    async def take_device_photo(request: web.Request) -> web.Response:
        if (not _is_loopback(urlsplit(f"//{request.host}").hostname or "")
                or request.headers.get("Origin") != f"{request.scheme}://{request.host}"):
            return web.json_response({"detail": "请从本机测试页拍照。"}, status=403)
        headers = {"Authorization": f"Bearer {config.admin_api.token}"} if config.admin_api.token else {}
        session_id = quote(request.match_info["session_id"], safe="")
        try:
            async with ClientSession(timeout=ClientTimeout(total=config.vision.timeout_seconds + 15)) as client:
                async with client.post(f"{admin_url}/api/v1/sessions/{session_id}/photo", json={}, headers=headers) as response:
                    if response.ok and response.content_type == "image/jpeg":
                        return web.Response(body=await response.read(), content_type="image/jpeg", headers={"Cache-Control": "no-store"})
                    return web.json_response(
                        {"detail": "板载拍照失败，请检查设备连接和摄像头工具状态。"},
                        status=502 if response.ok else response.status,
                    )
        except (OSError, TimeoutError):
            return web.json_response({"detail": "板载摄像头暂不可用。"}, status=502)

    app.router.add_get("/", index)
    app.router.add_get("/api/info", info)
    app.router.add_get("/api/health", health)
    app.router.add_get("/api/devices", devices)
    app.router.add_post("/api/devices/{session_id}/tools", read_device_tool)
    app.router.add_post("/api/devices/{session_id}/photo", take_device_photo)
    app.router.add_get("/api/history", history)
    app.router.add_get("/ws", bridge)
    app.router.add_get("/camera-mcp", camera_bridge)
    app.router.add_post("/mcp", mcp)
    app.router.add_get("/mcp", mcp_status)
    app.router.add_static("/", assets, show_index=False)
    app.on_shutdown.append(shutdown)
    return app
