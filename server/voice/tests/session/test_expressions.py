import pytest

from tests.fakes import FakeASR, FakeCodec, FakeLLM, FakeTTS, FakeTransport
from tests.session.test_manual_turn import make_session
from voice_server.expressions import eye_command, reply_emotion
from voice_server.protocol.messages import ListenMessage


@pytest.mark.parametrize("spoken", [True, False])
async def test_blink_bypasses_model_camera_and_motion(spoken):
    text = "你好，眨一下眼睛。"
    transport, llm = FakeTransport(), FakeLLM()
    session = make_session(
        transport=transport, asr=FakeASR(text), llm=llm,
        tts=FakeTTS({"看我的眼睛。": [b"pcm"]}),
        codec=FakeCodec(decoded=b"input", encoded={b"pcm": [b"opus"]}),
    )
    if spoken:
        await session.handle_message(ListenMessage("start", "manual", None))
        await session.handle_audio(b"audio")
        await session.handle_message(ListenMessage("stop", "manual", None))
    else:
        await session.handle_text(text)
    await session.wait_until_idle()
    assert not llm.messages
    assert [msg["emotion"] for kind, msg in transport.events
            if kind == "json" and msg["type"] == "llm"] == ["eye_blink"]
    assert ("bytes", b"opus") in transport.events
    assert session.last_turn["status"] == "success"


@pytest.mark.parametrize(("text", "action"), [
    ("你好 眨一下眼睛", "blink"), ("小智，请眨眨眼。", "blink"),
    ("做个开心的表情", "happy"), ("来一个伤心的表情", "sad"),
    ("换成生气的表情", "angry"), ("请你做个惊讶的表情", "surprised"),
    ("闭上眼睛", "sleeping"), ("恢复正常", "idle"),
    ("切换到聆听模式", "listening"), ("露出思考的样子", "thinking"),
    ("显示说话状态", "speaking"),
])
def test_direct_command(text, action):
    assert eye_command(text) == f"eye_{action}"


@pytest.mark.parametrize("text", [
    "别眨眼", "不要做开心的表情", "我刚才说了眨一下眼睛", "你为什么眨眼",
    "眨眼是什么意思", "你好", "我很生气", "眨眼然后拍照", "停车，眨眼", "眨眼\nDUMP_FRAME",
])
def test_no_command_from_history_denial_or_compound_request(text):
    assert eye_command(text) is None


def test_spoken_reaction_is_not_always_happy():
    assert reply_emotion("我也很难过。")[1] == "sad"
    assert reply_emotion("我有点不开心。")[1] == "sad"
    assert reply_emotion("晚安。")[1] == "sleepy"
    assert reply_emotion("今天是星期一。")[1] == "neutral"
