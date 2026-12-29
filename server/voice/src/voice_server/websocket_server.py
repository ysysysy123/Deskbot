from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from collections.abc import Callable
from typing import Any
from urllib.parse import urlsplit

from websockets.exceptions import ConnectionClosed

from voice_server.config import AppConfig
from voice_server.dialogue import DialogueBackend
from voice_server.device_mcp import DeviceMcpBridge
from voice_server.device_photo import DevicePhotoCapture
from voice_server.compat import wait_for
from voice_server.protocol.messages import (
    HelloMessage,
    PingMessage,
    ProtocolError,
    make_server_hello,
    parse_client_message,
    parse_mcp_message,
)
from voice_server.session import SessionLimitError, VoiceSession


_LOGGER = logging.getLogger(__name__)
_VOICE_PATH = "/xiaozhi/v1/"


class WebSocketTransport:
    """The small transport surface used by a voice session."""

    def __init__(self, connection: Any, *, send_timeout_s: float = 15.0) -> None:
        self._connection = connection
        self._send_lock = asyncio.Lock()
        self._send_timeout_s = send_timeout_s

    async def send_json(self, message: dict[str, object]) -> None:
        async with self._send_lock:
            await wait_for(
                self._connection.send(json.dumps(message, ensure_ascii=False)),
                self._send_timeout_s,
            )

    async def send_bytes(self, packet: bytes) -> None:
        async with self._send_lock:
            await wait_for(self._connection.send(packet), self._send_timeout_s)

    async def close(self, code: int) -> None:
        await self._connection.close(code=code)


class VoiceWebSocketServer:
    def __init__(
        self,
        *,
        config: AppConfig,
        authenticator: Any,
        asr: Any,
        llm: Any,
        tts: Any,
        memory: Any,
        codec_factory: Callable[[], Any],
        vad_factory: Callable[[], Any],
        music: Any | None = None,
        dialogue_backend: DialogueBackend | None = None,
        photo_capture: DevicePhotoCapture | None = None,
        session_factory: Callable[..., Any] = VoiceSession,
        id_factory: Callable[[], str] | None = None,
    ) -> None:
        self.config = config
        self._authenticator = authenticator
        self._asr = asr
        self._llm = llm
        self._tts = tts
        self._memory = memory
        self._codec_factory = codec_factory
        self._vad_factory = vad_factory
        self._music = music
        self._dialogue_backend = dialogue_backend
        self._photo_capture = photo_capture
        self._session_factory = session_factory
        self._id_factory = id_factory or (lambda: str(uuid.uuid4()))
        self._active_sessions: dict[int, Any] = {}
        self._session_connected_at: dict[int, float] = {}
        self._session_mcp: dict[int, DeviceMcpBridge] = {}
        self._session_client_types: dict[int, str] = {}
        self._session_transports: dict[int, WebSocketTransport] = {}
        self._greeting_audio_cache: dict[str, tuple[bytes, ...]] = {}
        self._session_lock = asyncio.Lock()

    @property
    def active_session_count(self) -> int:
        return len(self._active_sessions)

    def session_snapshot(self) -> list[dict[str, object]]:
        """Return the local-only status view used by the test page."""
        now = time.time()
        result = []
        for key, session in self._active_sessions.items():
            connected_at = self._session_connected_at.get(key, now)
            state = getattr(session, "state", None)
            state_value = getattr(state, "value", str(state or "unknown"))
            result.append(
                {
                    "device_id": session.device_id,
                    "session_id": session.session_id,
                    "state": state_value,
                    "connected_at": connected_at,
                    "duration_s": max(0.0, round(now - connected_at, 1)),
                    "client_type": self._session_client_types.get(key, "device"),
                    "last_turn": getattr(session, "last_turn", None),
                    "mcp": self._session_mcp[key].snapshot() if key in self._session_mcp else {
                        "supported": False, "status": "unsupported", "tools": [], "error": None, "last_call": None,
                    },
                }
            )
        return sorted(result, key=lambda item: (str(item["device_id"]), str(item["session_id"])))

    async def call_device_tool(self, session_id: str, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        for key, session in self._active_sessions.items():
            if session.session_id == session_id:
                bridge = self._session_mcp.get(key)
                if bridge is None:
                    raise ValueError("此会话没有声明设备 MCP 支持")
                return await bridge.call_tool(name, arguments)
        raise ValueError("设备会话已断开，请刷新设备列表")

    async def take_device_photo(self, session_id: str) -> bytes:
        if self._photo_capture is None:
            raise ValueError("板载拍照未启用")
        for key, session in self._active_sessions.items():
            if session.session_id != session_id or self._session_client_types.get(key) != "device":
                continue
            bridge = self._session_mcp.get(key)
            if bridge is None:
                raise ValueError("这台设备没有就绪的摄像头工具")
            return await self._photo_capture.take(
                session.device_id,
                lambda question: bridge.call_tool("self.camera.take_photo", {"question": question}),
            )
        raise ValueError("实机语音会话已断开，请唤醒设备")

    def _device_vision_capability(self, connection: Any) -> dict[str, str] | None:
        if not self.config.vision.enabled and self._photo_capture is None:
            return None
        public_url = urlsplit(self.config.server.public_websocket_url)
        hostname = public_url.hostname
        if not hostname:
            hostname = connection.local_address[0]
        host = f"[{hostname}]" if ":" in hostname else hostname
        if public_url.scheme == "wss":
            # TLS terminates at the public proxy, not the private OTA listener.
            port = f":{public_url.port}" if public_url.port else ""
            origin = f"https://{host}{port}"
        else:
            origin = f"http://{host}:{self.config.server.ota_port}"
        capability = {"url": f"{origin}/mcp/vision/explain"}
        if self.config.auth.mode == "bearer":
            capability["token"] = self.config.auth.token
        return capability

    async def handle_connection(self, connection: Any) -> None:
        if connection.request.path != _VOICE_PATH:
            await connection.close(code=1008)
            return

        headers = connection.request.headers
        device_ids = headers.get_all("Device-Id")
        authorizations = headers.get_all("Authorization")
        if len(device_ids) != 1 or len(authorizations) > 1:
            await connection.close(code=1008)
            return
        device_id = device_ids[0]
        if not device_id.strip():
            await connection.close(code=1008)
            return
        authorization = authorizations[0] if authorizations else None
        try:
            authenticated = self._authenticator.authenticate(device_id, authorization)
        except Exception:
            authenticated = False
        if not authenticated:
            await connection.close(code=1008)
            return

        try:
            hello = await self._receive_hello(connection)
        except _CloseConnection as error:
            await connection.close(code=error.code)
            return
        except ConnectionClosed:
            return

        session: Any | None = None
        mcp_bridge: DeviceMcpBridge | None = None
        try:
            # Keep this feature opt-in.  It is used by the local browser bridge and
            # is ignored by normal device clients.
            local_test_turn_events = hello.local_test_turn_events
            transport = WebSocketTransport(connection, send_timeout_s=self.config.server.send_timeout_s)
            session_id = self._id_factory()
            if hello.mcp and self.config.mcp.enabled:
                mcp_bridge = DeviceMcpBridge(
                    transport,
                    session_id,
                    self.config.mcp.timeout_seconds,
                    vision=self._device_vision_capability(connection),
                    photo_timeout_s=self.config.vision.timeout_seconds + 10,
                    allowed_tools=frozenset(self.config.mcp.allowed_device_tools),
                )
            session = self._session_factory(
                device_id=device_id,
                session_id=session_id,
                transport=transport,
                codec=self._codec_factory(),
                asr=self._asr,
                llm=self._llm,
                tts=self._tts,
                memory=self._memory,
                vad=self._vad_factory(),
                min_silence_duration_ms=self.config.vad.min_silence_duration_ms,
                recent_limit=self.config.memory.recent_limit,
                asr_timeout_s=self.config.asr.timeout_s,
                llm_timeout_s=self.config.llm.timeout_s,
                tts_timeout_s=self.config.tts.timeout_s,
                max_binary_bytes=self.config.server.max_binary_bytes,
                max_recording_bytes=self.config.server.max_recording_bytes,
                max_recording_seconds=self.config.server.max_recording_seconds,
                error_text=self.config.tts.error_text,
                music=self._music,
                music_search_timeout_s=self.config.music.search_timeout_s,
                dialogue_backend=self._dialogue_backend,
                system_prompt=self.config.dialogue.system_prompt,
                sentence_max_chars=self.config.dialogue.sentence_max_chars,
                sentence_queue_size=self.config.dialogue.sentence_queue_size,
                first_clause_chars=self.config.dialogue.first_clause_chars,
                local_test_turn_events=local_test_turn_events,
                device_mcp=mcp_bridge,
                # The browser bridge schedules PCM locally; physical devices
                # need paced packets so their small playback queue does not
                # overflow on long replies.
                audio_packet_interval_s=(
                    0.0 if local_test_turn_events else self.config.audio.frame_duration_ms / 1000.0
                ),
                connect_greeting=self.config.tts.connect_greeting,
                greeting_audio_cache=self._greeting_audio_cache,
            )
            session_key = id(session)
            async with self._session_lock:
                existing = [
                    (key, current)
                    for key, current in self._active_sessions.items()
                    if current.device_id == device_id
                ]
                # A reconnect can reuse its own slot before the old socket times out.
                replace_count = max(0, len(existing) + 1 - self.config.server.max_sessions_per_device)
                if len(self._active_sessions) - replace_count >= self.config.server.max_connections:
                    raise _CloseConnection(1013)
                for old_key, old_session in existing[:replace_count]:
                    await old_session.close()
                    old_transport = self._session_transports.get(old_key)
                    if old_transport is not None:
                        try:
                            await old_transport.close(code=1000)
                        except ConnectionClosed:
                            pass
                    self._forget_session(old_key)
                self._active_sessions[session_key] = session
                self._session_connected_at[session_key] = time.time()
                self._session_client_types[session_key] = "browser" if local_test_turn_events else "device"
                self._session_transports[session_key] = transport
                if mcp_bridge is not None:
                    self._session_mcp[session_key] = mcp_bridge
            await transport.send_json(make_server_hello(session_id, local_test_turn_events=local_test_turn_events))
            if mcp_bridge is not None:
                mcp_bridge.start()
            await self._serve_messages(connection, session, transport, mcp_bridge)
        except _CloseConnection as error:
            await connection.close(code=error.code)
        except ConnectionClosed:
            pass
        except Exception:
            _LOGGER.exception("Unhandled voice WebSocket connection failure")
            try:
                await connection.close(code=1011)
            except ConnectionClosed:
                pass
        finally:
            if session is not None:
                self._forget_session(id(session))
                try:
                    await session.close()
                except Exception:
                    _LOGGER.exception("Failed to close voice session")
            if mcp_bridge is not None:
                await mcp_bridge.close()

    def _forget_session(self, key: int) -> None:
        self._active_sessions.pop(key, None)
        self._session_connected_at.pop(key, None)
        self._session_mcp.pop(key, None)
        self._session_client_types.pop(key, None)
        self._session_transports.pop(key, None)

    async def close_active_sessions(self) -> None:
        sessions = tuple(self._active_sessions.values())
        self._active_sessions.clear()
        self._session_connected_at.clear()
        bridges = tuple(self._session_mcp.values())
        self._session_mcp.clear()
        self._session_client_types.clear()
        transports = tuple(self._session_transports.values())
        self._session_transports.clear()
        results = await asyncio.gather(*(session.close() for session in sessions), return_exceptions=True)
        await asyncio.gather(*(bridge.close() for bridge in bridges))
        await asyncio.gather(*(transport.close(code=1001) for transport in transports), return_exceptions=True)
        for result in results:
            if isinstance(result, Exception):
                _LOGGER.exception("Failed to close voice session", exc_info=result)

    async def close(self) -> None:
        await self.close_active_sessions()

    async def _receive_hello(self, connection: Any) -> HelloMessage:
        try:
            raw = await wait_for(
                connection.recv(), self.config.server.hello_timeout_s
            )
        except TimeoutError as error:
            raise _CloseConnection(1002) from error
        message = self._parse_text(raw)
        if not isinstance(message, HelloMessage):
            raise _CloseConnection(1002)
        return message

    async def _serve_messages(
        self,
        connection: Any,
        session: Any,
        transport: WebSocketTransport | None = None,
        mcp_bridge: DeviceMcpBridge | None = None,
    ) -> None:
        transport = transport or WebSocketTransport(connection)
        while True:
            try:
                raw = await wait_for(
                    connection.recv(), self.config.server.idle_timeout_s
                )
            except TimeoutError as error:
                raise _CloseConnection(1000) from error
            if isinstance(raw, bytes):
                if len(raw) > self.config.server.max_binary_bytes:
                    raise _CloseConnection(1009)
                try:
                    await session.handle_audio(raw)
                except SessionLimitError as error:
                    raise _CloseConnection(1009) from error
                continue
            if isinstance(raw, str):
                try:
                    if len(raw.encode("utf-8")) > self.config.server.max_text_bytes:
                        raise _CloseConnection(1009)
                except UnicodeEncodeError as error:
                    raise _CloseConnection(1002) from error
                try:
                    mcp_payload = parse_mcp_message(raw)
                except ProtocolError as error:
                    raise _CloseConnection(error.close_code) from error
                if mcp_payload is not None:
                    if mcp_bridge is not None and not mcp_bridge.resolve(mcp_payload):
                        _LOGGER.warning("Ignoring unmatched device MCP response: session=%s", session.session_id)
                    continue
            message = self._parse_text(raw)
            if isinstance(message, HelloMessage):
                raise _CloseConnection(1002)
            if isinstance(message, PingMessage):
                pong = {"type": "pong"}
                if message.nonce is not None:
                    pong["nonce"] = message.nonce
                await transport.send_json(pong)
                continue
            try:
                await session.handle_message(message)
            except SessionLimitError as error:
                raise _CloseConnection(1009) from error

    def _parse_text(self, raw: object) -> object:
        if not isinstance(raw, str):
            raise _CloseConnection(1002)
        try:
            encoded = raw.encode("utf-8")
        except UnicodeEncodeError as error:
            raise _CloseConnection(1002) from error
        if len(encoded) > self.config.server.max_text_bytes:
            raise _CloseConnection(1009)
        try:
            return parse_client_message(raw)
        except ProtocolError as error:
            raise _CloseConnection(error.close_code) from error


class _CloseConnection(Exception):
    def __init__(self, code: int) -> None:
        self.code = code
