import asyncio

import pytest

from voice_server.device_mcp import DeviceMcpBridge


async def test_cancelled_motion_can_be_stopped_after_request_is_cancelled():
    gate = asyncio.Event()
    stopped = asyncio.Event()

    class Bridge(DeviceMcpBridge):
        async def list_tools(self):
            self._tools = [{"name": "self.motion.drive"}, {"name": "self.motion.stop"}]
            return {"tools": self._tools}

        async def request(self, method, params=None, *, timeout_s=None, sent=None):
            if params and params.get("name") == "self.motion.stop":
                stopped.set()
                return {"content": [{"type": "text", "text": "true"}]}
            await gate.wait()
            return {"content": [{"type": "text", "text": "true"}]}

    bridge = Bridge(object(), "session", 1)
    task = asyncio.create_task(bridge.call_tool("self.motion.drive", {"duration_ms": 1000}))
    await asyncio.sleep(0)
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass

    await bridge.stop_active_motion()
    assert stopped.is_set()


async def test_stop_timeout_blocks_new_motion_until_explicit_stop_succeeds():
    class Bridge(DeviceMcpBridge):
        async def list_tools(self):
            return {"tools": self._tools}

        async def request(self, method, params=None, *, timeout_s=None, sent=None):
            if sent is not None:
                raise TimeoutError()
            return {"structuredContent": {"success": True}}

    bridge = Bridge(object(), "session", 1)
    bridge._tools = [{"name": "self.motion.stop"}, {"name": "self.motion.drive"}]
    bridge._motion_needs_stop = True
    await bridge.stop_active_motion()
    await bridge._stop_task
    assert "未确认" in bridge.snapshot()["error"]
    with pytest.raises(ValueError, match="停止"):
        await bridge.call_tool("self.motion.drive", {})
    await bridge.call_tool("self.motion.stop", {})
    assert not bridge._motion_needs_stop


class MotionDevice(DeviceMcpBridge):
    def __init__(self, response):
        super().__init__(None, "test", 1)
        self._tools = [{"name": "self.motion.stop"}, {"name": "self.motion.drive"}]
        self.response = response
        self.stop_response = {"content": [{"type": "text", "text": "false"}]}
        self.calls = []

    async def list_tools(self):
        return {"tools": self._tools}

    async def request(self, method, params=None, *, timeout_s=None, sent=None):
        self.calls.append(params["name"])
        response = self.stop_response if params["name"] == "self.motion.stop" else self.response
        if isinstance(response, Exception):
            raise response
        return response


@pytest.mark.parametrize("response", [{"isError": True}, {}, TimeoutError()])
async def test_explicit_stop_requires_confirmation_before_next_drive(response):
    success = {"structuredContent": {"success": True}}
    bridge = MotionDevice(success)
    bridge.stop_response = response
    if isinstance(response, TimeoutError):
        with pytest.raises(TimeoutError):
            await bridge.call_tool("self.motion.stop", {})
    else:
        await bridge.call_tool("self.motion.stop", {})
    with pytest.raises(ValueError, match="停止"):
        await bridge.call_tool("self.motion.drive", {"duration_ms": 200})
    assert bridge.calls == ["self.motion.stop"]
    bridge.stop_response = success
    await bridge.call_tool("self.motion.stop", {})
    await bridge.call_tool("self.motion.drive", {"duration_ms": 200})
    assert bridge.calls == ["self.motion.stop", "self.motion.stop", "self.motion.drive"]


@pytest.mark.parametrize("response", [{}, TimeoutError(), None])
async def test_uncertain_drive_requests_stop_and_blocks_followup(response):
    bridge = MotionDevice(response)
    args = {"linear": 10, "duration_ms": 500}
    try:
        await bridge.call_tool("self.motion.drive", args)
    except (TimeoutError, ValueError):
        assert response is None or isinstance(response, TimeoutError)
    assert bridge.calls == ["self.motion.drive", "self.motion.stop"]
    with pytest.raises(ValueError, match="停止"):
        await bridge.call_tool("self.motion.drive", args)
    await bridge.close()


@pytest.mark.parametrize("bad", [{"linear": 101}, {"angular": True}, {"duration_ms": 0}, {"extra": 1}])
async def test_invalid_drive_arguments_never_sent(bad):
    bridge = MotionDevice({})
    with pytest.raises(ValueError):
        await bridge.call_tool("self.motion.drive", {"duration_ms": 200, **bad})
    assert not bridge.calls
