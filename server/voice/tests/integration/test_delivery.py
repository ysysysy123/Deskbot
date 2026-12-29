"""Loopback regression. DESKBOT_SOAK_TURNS controls rounds per device."""

import asyncio
import json
import math
import os
import time

import pytest

from tests.integration.test_voice_flow import (
    FixedASR, RecordingLLM, GatedPCM, LISTEN_START, LISTEN_STOP,
    _application, _config, _connect, _input_packet, _turn,
)


def _app(tmp_path, port, asr, llm, tts):
    config = _config(tmp_path / "memory.db", port(), port(), port())
    return config, _application(config, asr, llm, tts)


async def _measure(client):
    await client.send(LISTEN_START)
    await client.send(_input_packet())
    start = time.perf_counter()
    await client.send(LISTEN_STOP)
    latency = None
    states = []
    transcribed = False
    while True:
        raw = await client.recv()
        if isinstance(raw, bytes):
            assert raw and latency is None
            latency = 1000 * (time.perf_counter() - start)
            continue
        msg = json.loads(raw)
        if msg["type"] == "stt":
            transcribed = True
        if msg["type"] == "tts":
            states.append(msg["state"])
            if msg["state"] == "stop":
                assert states == ["start", "sentence_start", "stop"]
                assert transcribed and latency is not None
                return latency
            if msg["state"] == "sentence_start":
                assert msg["text"] == "offline answer。"


async def test_concurrent_reconnects(tmp_path, unused_tcp_port_factory):
    rounds = int(os.getenv("DESKBOT_SOAK_TURNS", "8"))
    assert rounds >= 2
    devices = 4
    before = asyncio.all_tasks()
    config, app = _app(tmp_path, unused_tcp_port_factory, FixedASR(), RecordingLLM(), GatedPCM())
    samples = []

    async def exercise(device):
        for count in (rounds // 2, rounds - rounds // 2):
            client = await _connect(config, device)
            try:
                for _ in range(count):
                    samples.append(await asyncio.wait_for(_measure(client), timeout=5))
            finally:
                await client.close()

    start = time.perf_counter()
    await app.start()
    try:
        await asyncio.gather(*(exercise(f"soak-{n}") for n in range(devices)))
    finally:
        await app.stop()
    await asyncio.sleep(0)
    assert app._websocket_server.active_session_count == 0
    assert not asyncio.all_tasks().difference(before)
    assert len(samples) == rounds * devices
    samples.sort()
    print(json.dumps({
        "devices": devices, "reconnects": devices, "completed": len(samples),
        "elapsed_s": round(time.perf_counter() - start, 2),
        "first_packet_ms": {f"p{p}": round(samples[math.ceil(p * len(samples) / 100) - 1], 2)
                            for p in (50, 95, 99)},
    }))


@pytest.mark.parametrize("stage", ["asr", "dialogue", "tts"])
async def test_failure_then_same_connection_recovers(stage, tmp_path, unused_tcp_port_factory, monkeypatch):
    asr, llm, tts = FixedASR(), RecordingLLM(), GatedPCM()

    async def failed_asr(*args):
        raise RuntimeError("offline")

    async def failed_stream(*args, **kwargs):
        if stage == "tts":
            yield bytes(2880)
        raise RuntimeError("stream interrupted")

    config, app = _app(tmp_path, unused_tcp_port_factory, asr, llm, tts)
    await app.start()
    try:
        client = await _connect(config, "recovery")
        try:
            session, = app._websocket_server._active_sessions.values()
            with monkeypatch.context() as patch:
                if stage == "asr":
                    patch.setattr(asr, "transcribe", failed_asr)
                elif stage == "dialogue":
                    patch.setattr(llm, "stream", failed_stream)
                else:
                    patch.setattr(tts, "synthesize", failed_stream)
                for _ in range(2):
                    await asyncio.wait_for(_turn(client), 3)
                    await session.wait_until_idle()
                    assert session.last_turn["status"] == "error"
                    assert session.last_turn["error_stage"] == stage
            events = await asyncio.wait_for(_turn(client), 3)
            await session.wait_until_idle()
            assert session.last_turn["status"] == "success"
            assert any(isinstance(event, bytes) and event for event in events)
        finally:
            await client.close()
    finally:
        await app.stop()


async def test_transport_loss_during_speech(tmp_path, unused_tcp_port_factory):
    tts = GatedPCM()
    tts.gate = asyncio.Event()
    config, app = _app(tmp_path, unused_tcp_port_factory, FixedASR(), RecordingLLM(), tts)
    await app.start()
    try:
        client = await _connect(config, "drop")
        await client.send(LISTEN_START)
        await client.send(_input_packet())
        await client.send(LISTEN_STOP)
        await asyncio.wait_for(tts.started.wait(), 2)
        client.transport.abort()
        await asyncio.wait_for(tts.cancelled.wait(), 2)
        tts.gate.set()
        client = await _connect(config, "drop")
        try:
            events = await asyncio.wait_for(_turn(client), 3)
            assert any(isinstance(event, bytes) and event for event in events)
        finally:
            await client.close()
    finally:
        await app.stop()
