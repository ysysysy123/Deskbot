import asyncio

import pytest

from tests.fakes import FakeASR, FakeCodec, FakeLLM, FakeMemory, FakeTTS, FakeTransport, FakeVAD
from voice_server.memory.models import MemoryMessage
from voice_server.protocol.messages import ListenMessage
from voice_server.session import VoiceSession
from voice_server.dialogue import DEFAULT_SYSTEM_PROMPT


def make_session(**overrides):
    defaults = {
        "device_id": "device-a",
        "session_id": "s1",
        "transport": FakeTransport(),
        "codec": FakeCodec(),
        "asr": FakeASR(),
        "llm": FakeLLM(),
        "tts": FakeTTS(),
        "memory": FakeMemory(),
        "vad": FakeVAD(),
        "min_silence_duration_ms": 120,
        "recent_limit": 5,
        "asr_timeout_s": 0.1,
        "llm_timeout_s": 0.1,
        "tts_timeout_s": 0.1,
        "max_binary_bytes": 64,
        "max_recording_bytes": 256,
        "max_recording_seconds": 1.0,
        "error_text": "抱歉，请再说一遍。",
    }
    defaults.update(overrides)
    return VoiceSession(**defaults)


@pytest.mark.parametrize("first_clause_chars", [0, 18])
async def test_short_first_clause_can_start_tts_before_model_finishes(first_clause_chars):
    prefix, tail = "我会先把整个问题拆成几个清楚的步骤，", "再逐项说明。"

    class PausedDialogue:
        def __init__(self):
            self.waiting = asyncio.Event()
            self.resume = asyncio.Event()

        async def stream(self, request):
            yield prefix
            self.waiting.set()
            await self.resume.wait()
            yield tail

    backend = PausedDialogue()
    tts = FakeTTS({prefix: [b"pcm"], tail: [b"pcm"], prefix + tail: [b"pcm"]})
    session = make_session(dialogue_backend=backend, tts=tts, first_clause_chars=first_clause_chars,
                           codec=FakeCodec(encoded={b"pcm": [b"opus"]}), llm_timeout_s=1)
    await session.handle_text("请解释")
    await backend.waiting.wait()
    if first_clause_chars:
        await asyncio.wait_for(tts.started.wait(), .5)
        assert tts.texts[0] == prefix
    else:
        assert tts.texts == []
    backend.resume.set()
    await session.wait_until_idle()
    assert session.last_turn["status"] == "success"
    assert tts.texts == ([prefix, tail] if first_clause_chars else [prefix + tail])


async def test_manual_turn_runs_asr_memory_llm_tts_in_order():
    transport = FakeTransport()
    memory = FakeMemory(summary="likes tea", recent=[])
    session = make_session(
        transport=transport,
        asr=FakeASR("你好"),
        llm=FakeLLM(["你好。", "很高兴见到你！"]),
        tts=FakeTTS({"你好。": [b"pcm-a"], "很高兴见到你！": [b"pcm-b"]}),
        memory=memory,
        codec=FakeCodec(decoded=b"pcm-in", encoded={b"pcm-a": [b"opus-a"], b"pcm-b": [b"opus-b"]}),
    )

    await session.handle_message(ListenMessage("start", "manual", None))
    await session.handle_audio(b"input-opus")
    await session.handle_message(ListenMessage("stop", "manual", None))
    await session.wait_until_idle()

    assert transport.events == [
        ("json", {"session_id": "s1", "type": "stt", "text": "你好"}),
        ("json", {"session_id": "s1", "type": "llm", "text": "🙂", "emotion": "happy"}),
        ("json", {"session_id": "s1", "type": "tts", "state": "start", "turn_id": "s1:1"}),
        ("json", {"session_id": "s1", "type": "tts", "state": "sentence_start", "text": "你好。"}),
        ("bytes", b"opus-a"),
        ("json", {"session_id": "s1", "type": "tts", "state": "sentence_start", "text": "很高兴见到你！"}),
        ("bytes", b"opus-b"),
        ("json", {"session_id": "s1", "type": "tts", "state": "stop"}),
    ]
    assert memory.saved == [
        ("device-a", "s1", "user", "你好"),
        ("device-a", "s1", "assistant", "你好。很高兴见到你！"),
    ]
    assert memory.summary_devices == ["device-a"]
    metrics = session.last_turn
    assert metrics["status"] == "success"
    assert 0 <= metrics["asr_ms"] <= metrics["first_text_ms"] <= metrics["first_audio_ms"] <= metrics["total_ms"]
    assert metrics["first_text_ms"] <= metrics["first_sentence_ms"] <= metrics["first_tts_request_ms"] <= metrics["first_pcm_ms"] <= metrics["first_audio_ms"]
    assert metrics["tts_requests"] == 2
    assert metrics["audio_packets"] == 2


async def test_empty_dialogue_response_falls_back_to_error_audio():
    transport = FakeTransport()
    session = make_session(
        transport=transport,
        asr=FakeASR("你好"),
        llm=FakeLLM([]),
        tts=FakeTTS({"抱歉，请再说一遍。": [b"pcm-error"]}),
        codec=FakeCodec(decoded=b"pcm-in", encoded={b"pcm-error": [b"opus-error"]}),
        error_text="抱歉，请再说一遍。",
    )
    await session.handle_message(ListenMessage("start", "manual", None))
    await session.handle_audio(b"input-opus")
    await session.handle_message(ListenMessage("stop", "manual", None))
    await session.wait_until_idle()

    assert transport.events[-2:] == [
        ("bytes", b"opus-error"),
        ("json", {"session_id": "s1", "type": "tts", "state": "stop"}),
    ]
    assert session.last_turn["status"] == "error"


async def test_memory_command_uses_real_store_and_reconnected_dialogue_reads_fact(tmp_path):
    import json
    from voice_server.memory.service import MemoryService
    from voice_server.memory.sqlite import SQLiteMemoryProvider

    store = SQLiteMemoryProvider(tmp_path / "memory.db")
    await store.initialize()
    update = {"fact_key": "preference.coffee", "content": "咖啡偏好：喜欢拿铁", "importance": 2,
              "source_message_id": 1, "keywords": ["咖啡", "拿铁"], "action": "upsert"}
    consolidation_llm = FakeLLM([json.dumps({"summary": "", "fact_updates": [update]}, ensure_ascii=False)])
    memory = MemoryService(store, store, consolidation_llm, 12)
    reply = "已更新长期记忆。"
    session = make_session(memory=memory, tts=FakeTTS({reply: [b"pcm"]}),
                           codec=FakeCodec(encoded={b"pcm": [b"opus"]}))
    await session.handle_text("记住我的咖啡偏好：喜欢拿铁")
    await session.wait_until_idle()
    assert session.last_turn["status"] == "success"
    assert len(consolidation_llm.messages) == 1
    assert memory._idle_handles
    await session.close()
    dialogue_llm = FakeLLM(["你喜欢拿铁。"])
    next_session = make_session(session_id="reconnected", memory=memory, llm=dialogue_llm,
                                tts=FakeTTS({"你喜欢拿铁。": [b"pcm"]}), codec=FakeCodec(encoded={b"pcm": [b"opus"]}))
    await next_session.handle_text("我喜欢什么咖啡？")
    await next_session.wait_until_idle()
    assert next_session.last_turn["status"] == "success"
    assert any("咖啡偏好：喜欢拿铁" in message["content"] for message in dialogue_llm.messages[0])
    assert len(consolidation_llm.messages) == 1  # Ordinary question does no extra memory-model call.
    await next_session.close()
    await memory.close()


async def test_memory_prompt_removes_only_the_recalled_current_user_row():
    current = "same text"
    memory = FakeMemory(
        summary="remember preferences",
        recent=[
            MemoryMessage(1, "device-a", "old", "user", current, "t1"),
            MemoryMessage(2, "device-a", "s1", "user", current, "t2"),
        ],
    )
    llm = FakeLLM([])
    session = make_session(
        asr=FakeASR(current),
        llm=llm,
        memory=memory,
        codec=FakeCodec(decoded=b"pcm-in"),
    )

    await session.handle_message(ListenMessage("start", "manual", None))
    await session.handle_audio(b"input-opus")
    await session.handle_message(ListenMessage("stop", "manual", None))
    await session.wait_until_idle()

    assert llm.messages == [[
        {"role": "system", "content": DEFAULT_SYSTEM_PROMPT + "\n\n以下是此前对话的记忆摘要，供回答参考：\nremember preferences"},
        {"role": "user", "content": current},
        {"role": "user", "content": current},
    ]]


@pytest.mark.parametrize("text", ["", "。！？"])
async def test_unintelligible_audio_is_not_a_successful_turn(text):
    transport = FakeTransport()
    session = make_session(asr=FakeASR(text), transport=transport, codec=FakeCodec(decoded=b"pcm"))
    await session.handle_message(ListenMessage("start", "manual", None))
    await session.handle_audio(b"input-opus")
    await session.handle_message(ListenMessage("stop", "manual", None))
    await session.wait_until_idle()
    assert session.last_turn["status"] == "no_input"
    assert not transport.events
    await session.close()


async def test_paced_audio_prebuffers_initial_packets_and_avoids_cumulative_drift(monkeypatch):
    """Would fail if every packet slept the full interval after send with zero prebuffer."""
    import voice_server.session as session_module

    now = 100.0
    sleeps = []

    def fake_monotonic():
        return now

    async def fake_sleep(delay):
        nonlocal now
        sleeps.append(round(delay, 4))
        now += delay

    class SlowSendTransport(FakeTransport):
        async def send_bytes(self, packet: bytes) -> None:
            nonlocal now
            now += 0.01  # Simulate 10 ms encode + socket write overhead per packet.
            await super().send_bytes(packet)

    monkeypatch.setattr(session_module.time, "monotonic", fake_monotonic)
    monkeypatch.setattr(session_module.asyncio, "sleep", fake_sleep)

    transport = SlowSendTransport()
    codec = FakeCodec(decoded=b"pcm", encoded={b"pcm": [b"p"] * 15})
    session = make_session(
        asr=FakeASR("你好"),
        llm=FakeLLM(["好的。"]),
        tts=FakeTTS({"好的。": [b"pcm"]}),
        transport=transport,
        codec=codec,
        audio_packet_interval_s=0.06,
    )
    await session.handle_message(ListenMessage("start", "manual", None))
    await session.handle_audio(b"input-opus")
    await session.handle_message(ListenMessage("stop", "manual", None))
    await session.wait_until_idle()

    # First 12 packets ramp up gently at 20 ms deadlines (building a 480 ms cushion above
    # Wi-Fi TCP RTO while staying single-packet-in-flight); packets 13..15 pace at 60 ms.
    assert len(sleeps) == 15
    assert sleeps[0] == 0.02
    assert all(0.008 <= delay <= 0.012 for delay in sleeps[1:12])
    assert all(0.045 <= delay <= 0.055 for delay in sleeps[12:])
    await session.close()


async def test_paced_audio_refills_gently_after_upstream_stall_without_bursting(monkeypatch):
    """After a mid-stream stall, pacing must re-anchor and ramp gently rather than 0 ms bursting."""
    import voice_server.session as session_module
    from voice_server.session import _AudioPacer

    now = 200.0
    sleeps: list[float] = []

    def fake_monotonic():
        return now

    async def fake_sleep(delay):
        nonlocal now
        sleeps.append(round(delay, 4))
        now += delay

    monkeypatch.setattr(session_module.time, "monotonic", fake_monotonic)
    monkeypatch.setattr(session_module.asyncio, "sleep", fake_sleep)

    pacer = _AudioPacer(0.06)
    for _ in range(13):
        await pacer.pace_after_send()
    assert sleeps[:12] == [0.02] * 12
    assert sleeps[12] == 0.06

    # Simulate a 240 ms upstream TTS pause (4 frames of cushion consumed, 6 ramp packets to refill).
    now += 0.24
    sleeps.clear()
    for _ in range(8):
        await pacer.pace_after_send()

    assert sleeps[:6] == [0.02] * 6
    assert sleeps[6:] == [0.06, 0.06]
