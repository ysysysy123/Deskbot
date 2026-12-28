"""A bounded MCP tool loop behind the existing voice/Agent dialogue boundary."""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
import uuid
from collections.abc import AsyncIterator
from contextlib import aclosing
from typing import Any

import aiohttp

from voice_server.device_mcp import MOTION_COMMANDS, motion_acknowledged
from voice_server.dialogue import TurnRequest
from voice_server.providers.openai_compatible import OpenAICompatibleLLMProvider, ToolCall
from voice_server.providers.openai_vision import OpenAICompatibleVisionProvider


_CAMERA_TOOLS = {
    "self_camera_start", "self_camera_take_photo", "self_camera_stop", "self_camera_status",
}
_LOGGER = logging.getLogger(__name__)


def _model_tool_name(name: str) -> str:
    # Function calling endpoints may only accept letters, digits, '_' and '-'.
    # Keep firmware names intact on the wire and separate browser/device tools.
    return "device_" + name.replace(".", "_")


def _wire_name(name: str, device_names: set[str]) -> str:
    return next((item for item in device_names if _model_tool_name(item) == name), name)


_CAMERA_SWITCH_COMMANDS = (
    re.compile(r"(?:(?:请(?:帮我)?|帮我|麻烦(?:你)?|可以)\s*)?(打开|开启|关闭|关掉)\s*(?:摄像头|相机)(?:一下|吗)?[。.!！?？]?"),
    re.compile(r"(?:请)?(?:帮我)?把\s*(?:摄像头|相机)\s*(打开|开启|关闭|关掉)(?:一下)?[。.!！]?"),
)
_TOOL_INSTRUCTIONS = (
    "你可以通过工具操作当前对话浏览器的摄像头。用户要求打开、关闭、拍照或观察当前画面时，"
    "调用相应工具；观察画面直接调用拍照工具即可，无需先查询状态。"
    "工具返回结果之前，不能说操作已经成功。只根据工具结果说明成功或失败；"
    "不能编造画面。拍照成功后，用 vision_description 中的视觉分析回答用户的问题，"
    "不要复述拍照参数 question 或把浏览器的状态消息当作画面描述。"
    "拍照结果没有视觉描述时，说明已拍照但尚不能解读图像。"
)
_DEVICE_TOOL_INSTRUCTIONS = (
    "你还可以通过工具控制当前语音连接的实机。只有用户明确要求时才执行运动；"
    "运动必须使用短时长 duration_ms，范围不超过 5000 毫秒，不要编造执行结果。"
    "device_self_motion_stop 用于停止；device_self_sensor_get_imu 用于查询姿态。"
    "这些工具操作的都是当前说话的实机，不是电脑浏览器。只使用实际列出的工具。"
    "实机相机通常只支持拍照分析，不支持常驻预览；用户说打开摄像头时调用拍照分析即可。"
    "工具返回 success=false 时说明失败原因；success=true 时根据真实结果简短回答。"
    "运动工具返回布尔成功表示指令已接收；只有结果明确报告动作完成时才说明已经完成移动或转向。"
    "用户要求前进、后退、转向时，必须实际调用对应的 drive 或 turn 工具，不能只口头答应。"
    "历史对话中的执行描述不代表本轮已经执行；本轮没有工具结果就不能声称已收到指令或正在移动。"
)


def _discussion_or_denial(text: str) -> bool:
    return bool(re.search(r"不要|不用|不需要|无需|不许|禁止|不拍|不准|没让|没有让|为什么|怎么拍|(?<!特)别(?:再|给|帮|去|用|打|开|拍|看|动|走|向|往|前|后|左|右|转|关|停)|不想", text)
                or re.match(r"^(?:请问)?(?:如何|怎样|怎么)", text.strip()))


def _direct_camera_tool(text: str) -> str | None:
    """Execute clear device requests even if the chat model omits its tool call."""
    text = text.strip()
    # Questions about using the camera and negative instructions are discussion,
    # not permission to capture a new image.
    if _discussion_or_denial(text):
        return None
    for pattern in _CAMERA_SWITCH_COMMANDS:
        command = pattern.fullmatch(text)
        if command is not None:
            return "self_camera_start" if command[1] in {"打开", "开启"} else "self_camera_stop"
    # An observation verb anywhere in a story isn't a request for a new frame.
    phrase = re.sub(
        r"^(?:(?:小智|小志|请|帮我|麻烦你|给我|你|现在|可以|能不能|先|用相机|用摄像头|打开摄像头|然后)[，,、\s]*)+",
        "", text,
    )
    photo_request = re.fullmatch(
        r"(?:拍(?:一张|张|个)?照(?:片)?|拍摄(?:像头)?)(?:一下|吧|吗)?"
        r"(?:[，,、\s]*(?:接着|然后)?(?:看看|识别|描述|告诉我).*)?[。.!！?？]?", phrase,
    )
    observation = re.match(
        r"看看|看一下|看一眼|看(?=(?:前面|面前|眼前|桌上|手里|手中|镜头|画面|相机|摄像头))|观察|识别|描述",
        phrase,
    )
    visible_subject = re.search(r"摄像头|相机|画面|镜头|手[里中]|桌上|面前|眼前|前面", text)
    current_view_question = re.fullmatch(
        r"(?:(?:能)?(?:看到|看见)了?(?:什么|啥)(?:东西)?|(?:前面|面前|眼前|桌上|手里)(?:有|是)(?:什么|啥))[。.!！?？]?", phrase,
    )
    if photo_request or current_view_question or (observation and visible_subject):
        return "self_camera_take_photo"
    return None


def _device_tool_name(tool_name: str, available_names: set[str]) -> str | None:
    if tool_name in available_names:
        return tool_name
    if tool_name == "self_camera_take_photo" and "self.camera.take_photo" in available_names:
        return "self.camera.take_photo"
    if tool_name == "self_camera_start" and "self.camera.start" in available_names:
        return "self.camera.start"
    if tool_name == "self_camera_stop" and "self.camera.stop" in available_names:
        return "self.camera.stop"
    return None


def _tool_summary(result: dict[str, Any], *, device: bool, camera: bool) -> dict[str, Any]:
    """Firmware sends boolean/JSON values as text content, browser sends structuredContent."""
    structured = result.get("structuredContent") or {}
    summary = {key: value for key, value in structured.items() if key != "photo_data"}
    text_parts = [item["text"] for item in result.get("content", []) if item.get("type") == "text"]
    if text_parts:
        summary["tool_message"] = "\n".join(text_parts)
    if device and len(text_parts) == 1:
        try:
            payload = json.loads(text_parts[0])
        except (ValueError, TypeError):
            payload = text_parts[0]
        if isinstance(payload, dict):
            summary.update({key: value for key, value in payload.items() if key != "photo_data"})
        elif isinstance(payload, bool):
            summary["success"] = payload
        elif camera and isinstance(payload, str) and payload.strip() and not result.get("isError"):
            summary["vision_description"] = payload
    if result.get("isError") or summary.get("success") is False:
        summary["success"] = False
        summary.setdefault("error", summary.get("tool_message") or "设备未确认操作成功")
    elif device:
        summary.setdefault("success", True)
        if camera and summary.get("vision_description"):
            summary["photo_captured"] = True
            summary["vision_available"] = True
    return summary


def _motion_phrase(text: str) -> str:
    return re.sub(
        r"^(?:(?:你好|小智|小志|请|帮我|麻烦你|能不能|可以|你)[，,、\s]*)+", "", text.strip(),
    )


def _stop_requested(text: str) -> bool:
    return bool(re.match(
        r"^(?:先|马上|立即|赶紧)?(?:停下来?|停止(?:移动|前进|后退|转向)?|停住|刹车|停)(?:一下)?"
        r"(?:[。.!！?？]?$|[，,、]|然后|再)", _motion_phrase(text),
    ))


def _direct_motion_request(text: str) -> tuple[str, dict[str, int], str] | None:
    """Handle short, unambiguous movement requests without relying on LLM tool choice."""
    value = _motion_phrase(text)
    duration_pattern = (
        r"(一小步|一点|一下|(?:一|两|二|三|四|五|六|七|八|九|十|\d+)步|"
        r"(?:半|一|两|二|三|四|五|六|七|八|九|十|\d+(?:\.\d+)?)秒)?"
    )
    match = re.fullmatch(
        r"(前走|向前|往前|前进|向后|往后|后退)(?:再)?(?:走|移动|挪)?\s*"
        + duration_pattern + r"(?:吧|吗)?[。.!！?？]?", value,
    )
    drive = match is not None
    if match is None:
        match = re.fullmatch(r"(向左|往左|左转|向右|往右|右转)(?:再)?(?:转)?\s*" + duration_pattern + r"(?:吧|吗)?[。.!！?？]?", value)
    if match is None:
        return None
    direction, amount = match.group(1), match.group(2) or "一下"
    duration = 500
    if amount.endswith(("秒", "步")) and amount != "一小步":
        number = amount[:-1]
        numbers = {"半": 0.5, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5,
                   "六": 6, "七": 7, "八": 8, "九": 9, "十": 10}
        # Steps are short timed nudges; the chassis does not measure step distance.
        duration = round((numbers[number] if number in numbers else float(number)) * (1000 if amount.endswith("秒") else 500))
    # _execute validates the same 1..5000 ms limit for direct and model calls.
    if drive:
        linear = 40 if direction in {"前走", "向前", "往前", "前进"} else -40
        return "self.motion.drive", {"linear": linear, "angular": 0, "duration_ms": duration}, "移动"
    angular = -30 if direction in {"向左", "往左", "左转"} else 30
    return "self.motion.turn", {"angular": angular, "duration_ms": duration}, "转向"


class CameraMcpDialogueBackend:
    def __init__(
        self, llm: OpenAICompatibleLLMProvider, *, mcp_url: str,
        mcp_timeout_s: float = 20.0, max_tool_rounds: int = 3,
        vision: OpenAICompatibleVisionProvider | None = None,
    ) -> None:
        self._llm = llm
        self._mcp_url = mcp_url
        self._timeout = aiohttp.ClientTimeout(total=mcp_timeout_s)
        self._max_tool_rounds = max_tool_rounds
        self._vision = vision

    async def close(self) -> None:
        if self._vision is not None:
            await self._vision.close()

    async def _rpc(
        self, client: aiohttp.ClientSession, session_id: str, method: str,
        params: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        payload = dict(params or {})
        payload["_meta"] = {"deskbot/session_id": session_id}
        async with client.post(self._mcp_url, json={
            "jsonrpc": "2.0", "id": uuid.uuid4().hex, "method": method, "params": payload,
        }) as response:
            response.raise_for_status()
            body = await response.json()
        if "error" in body:
            raise ValueError(str(body["error"].get("message", "MCP 请求失败")))
        return body["result"]

    async def stream(self, request: TurnRequest) -> AsyncIterator[str]:
        messages: list[dict[str, Any]] = [dict(message) for message in request.messages]
        stop_requested = _stop_requested(request.text)
        direct_camera = _direct_camera_tool(request.text)
        denied = _discussion_or_denial(request.text)
        camera_requested = direct_camera in {"self_camera_start", "self_camera_take_photo"} or (
            not denied and bool(re.fullmatch(
                r"(?:请)?(?:帮我|给我)?(?:用相机|用摄像头)?(?:留个?影|自拍|照相)(?:吧|吗)?[。.!！?？]?",
                request.text.strip(),
            ))
        )
        motions = re.findall(
            r"前进|后退|[往向][前后左右](?:移动|转|再走)?|左转|右转|前走|移动|转向|(?:再|继续)走", request.text,
        )
        motion_requested = not denied and bool(motions)
        camera_mentioned = camera_requested or direct_camera or re.search(
            r"拍照|拍摄|拍张|相机|摄像头|自拍|照相|留个?影|看看|看一下|看一眼|看(?:前面|面前|眼前|桌上|手里|手中)",
            request.text,
        )
        if not stop_requested and motion_requested and (camera_mentioned or len(motions) > 1):
            yield "请把多个设备动作分开说，每次执行一个。"
            return

        direct_motion = _direct_motion_request(request.text) if request.device_mcp is not None else None
        if request.device_mcp is not None and re.fullmatch(
            r"(?:请)?(?:再|继续)走(?:一步|一小步|一下)[。.!！]?", request.text.strip(),
        ):
            # Only the immediately preceding user command supplies direction.
            previous = next((m["content"] for m in reversed(request.messages[:-1]) if m["role"] == "user"), "")
            prior_motion = _direct_motion_request(previous)
            if not prior_motion or prior_motion[0] != "self.motion.drive":
                yield "请重新说明移动方向。"
                return
            name, arguments, label = prior_motion
            direct_motion = (name, {**arguments, "duration_ms": 500}, label)

        def permitted(name: str) -> bool:
            if name in {"self_camera_take_photo", "self.camera.take_photo", "self_camera_start", "self.camera.start"}:
                return camera_requested
            if name == "self.motion.stop":
                return stop_requested
            if name in {"self.camera.stop", "self_camera_stop"}:
                return not denied
            if name in {"self.motion.drive", "self.motion.turn"}:
                return direct_motion is not None and name == direct_motion[0]
            return True

        metrics = request.diagnostics
        discovery_start = time.monotonic()
        async with aiohttp.ClientSession(timeout=self._timeout) as client:
            browser_tools: list[dict[str, Any]] = []
            if request.device_mcp is None:
                try:
                    listed = await self._rpc(client, request.session_id, "tools/list")
                    browser_tools = [{"type": "function", "function": {
                        "name": tool["name"], "description": tool.get("description", ""),
                        "parameters": tool.get("inputSchema", {"type": "object", "properties": {}}),
                    }} for tool in listed.get("tools", []) if tool.get("name") in _CAMERA_TOOLS and permitted(tool["name"])]
                except (aiohttp.ClientError, asyncio.TimeoutError, ValueError, KeyError):
                    browser_tools = []
            device_tools: list[dict[str, Any]] = []
            device_tool_names: set[str] = set()
            if request.device_mcp is not None:
                try:
                    device_list = await request.device_mcp.list_tools()
                    declared = [tool for tool in device_list.get("tools", [])
                        if isinstance(tool, dict) and isinstance(tool.get("name"), str)
                        and tool["name"].startswith("self.") and permitted(tool["name"])
                        and tool.get("annotations", {}).get("audience") != ["user"]]
                    device_tool_names = {tool["name"] for tool in declared}
                    device_tools = [{"type": "function", "function": {
                        "name": _model_tool_name(tool["name"]), "description": tool.get("description", ""),
                        "parameters": tool.get("inputSchema", {"type": "object", "properties": {}}),
                    }} for tool in declared]
                except (asyncio.TimeoutError, ConnectionError, ValueError, KeyError, AttributeError) as error:
                    _LOGGER.warning("Device tools unavailable: session=%s error=%s", request.session_id, type(error).__name__)
                    device_tools = []
            tools = browser_tools + device_tools
            if metrics is not None:
                metrics["tool_discovery_ms"] = round((time.monotonic() - discovery_start) * 1000, 1)
                metrics["available_tools"] = len(tools)
            if browser_tools and device_tools:
                instructions = _TOOL_INSTRUCTIONS + " " + _DEVICE_TOOL_INSTRUCTIONS
            elif browser_tools:
                instructions = _TOOL_INSTRUCTIONS
            elif device_tools:
                instructions = _DEVICE_TOOL_INSTRUCTIONS
            else:
                instructions = (
                    "当前对话没有可用的设备工具。不要声称已操作摄像头、底盘或传感器；"
                    "用户要求操作设备时，请说明设备 MCP 尚未连接。"
                )
            # GLM can ignore earlier system messages. Keep the dialogue prompt,
            # memory summary and current tool instructions in one system message.
            system_parts = []
            while messages and messages[0]["role"] == "system":
                system_parts.append(messages.pop(0)["content"])
            system_parts.append(instructions)
            messages.insert(0, {"role": "system", "content": "\n\n".join(system_parts)})
            available_names = {tool["function"]["name"] for tool in browser_tools} | device_tool_names
            if stop_requested:
                direct_stop = "self.motion.stop"
                if direct_stop not in available_names:
                    yield "设备停止工具不可用，请检查设备状态。"
                    return
                result = json.loads(await self._execute(
                    client, request, ToolCall(uuid.uuid4().hex, direct_stop, "{}"),
                    available_names, device_tool_names,
                ))
                if result.get("unconfirmed"):
                    yield "设备未确认停止，请检查设备状态。"
                elif result.get("success") is True:
                    yield "设备已确认停止指令。"
                else:
                    reason = result.get("error") or result.get("tool_message") or "设备没有确认停止"
                    yield f"设备停止失败：{reason}"
                return
            if direct_motion is not None:
                motion_name, motion_args, motion_label = direct_motion
                result = json.loads(await self._execute(
                    client, request, ToolCall(uuid.uuid4().hex, motion_name, self._text(motion_args)),
                    available_names, device_tool_names,
                ))
                if result.get("unconfirmed"):
                    yield f"设备未确认{motion_label}指令，请检查设备状态。"
                elif result.get("success") is True:
                    yield f"设备已收到{motion_label}指令。"
                else:
                    reason = result.get("error") or result.get("tool_message") or "设备没有确认执行"
                    yield f"设备{motion_label}失败：{reason}"
                return
            if request.device_mcp is not None and direct_camera == "self_camera_start" and "self.camera.start" not in device_tool_names:
                direct_camera = "self_camera_take_photo"
            if request.device_mcp is not None and direct_camera == "self_camera_stop" and "self.camera.stop" not in device_tool_names:
                yield "实机摄像头按次拍照，没有常驻预览；当前没有关闭摄像头的工具。"
                return
            tool_name = (_device_tool_name(direct_camera, available_names) or direct_camera) if direct_camera else None
            if request.device_mcp is not None and direct_camera == "self_camera_take_photo":
                tool_name = "self.camera.take_photo"
            if tool_name is not None:
                arguments = {"question": request.text} if direct_camera == "self_camera_take_photo" else {}
                result = json.loads(await self._execute(
                    client, request, ToolCall(uuid.uuid4().hex, tool_name, self._text(arguments)),
                    available_names, device_tool_names,
                ))
                if direct_camera == "self_camera_take_photo":
                    # This is the actual image analysis; another text-model
                    # round can replace it with an ungrounded confirmation.
                    if result.get("photo_captured") and result.get("vision_description"):
                        yield result["vision_description"]
                    else:
                        reason = result.get("error") or result.get("tool_message") or "工具没有返回可分析的照片"
                        yield f"无法查看摄像头画面：{reason}"
                else:
                    action = "打开" if direct_camera == "self_camera_start" else "关闭"
                    if result.get("success") is True:
                        yield f"摄像头已{action}。"
                    else:
                        reason = result.get("error") or result.get("tool_message") or "工具未确认操作成功"
                        yield f"摄像头{action}失败：{reason}"
                return
            performed: set[str] = set()
            for round_index in range(self._max_tool_rounds + 1):
                calls: list[ToolCall] = []
                spoken: list[str] = []
                allowed_tools = tools if round_index < self._max_tool_rounds else []
                model_start = time.monotonic()
                first_delta = None
                async with aclosing(self._llm.stream_with_tools(messages, allowed_tools)) as stream:
                    async for item in stream:
                        if isinstance(item, ToolCall):
                            calls.append(item)
                        else:
                            if first_delta is None:
                                first_delta = time.monotonic()
                                if metrics is not None:
                                    metrics.setdefault("model_first_delta_ms", round((first_delta - model_start) * 1000, 1))
                            spoken.append(item)
                            # Complete tool calls arrive after text deltas. Hold
                            # this round's text until we know whether it acts.
                            if not allowed_tools:
                                yield item
                if not calls:
                    if metrics is not None and first_delta is not None:
                        # Only measure the text actually released for speech, not discarded tool proposals.
                        metrics["speech_hold_ms"] = round((time.monotonic() - first_delta) * 1000, 1) if allowed_tools else 0.0
                    if allowed_tools:
                        for item in spoken:
                            yield item
                    return
                if not allowed_tools:
                    yield "本轮设备操作已达到次数上限，请再试一次。"
                    return
                # One call per model round also bounds total calls by max_tool_rounds.
                if len(calls) > 1:
                    yield "请把多个设备操作分开说，每次执行一个。"
                    return
                call = calls[0]
                name = _wire_name(call.name, device_tool_names)
                if name in MOTION_COMMANDS or name in {
                    "self.camera.take_photo", "self_camera_take_photo", "self.camera.start", "self_camera_start",
                }:
                    effect = "motion" if name in {"self.motion.drive", "self.motion.turn"} else name
                    if effect in performed:
                        yield "本轮已执行过该操作，未重复执行。"
                        return
                    performed.add(effect)
                messages.append({
                    "role": "assistant", "content": None,
                    "tool_calls": [{"id": call.id, "type": "function", "function": {
                        "name": call.name, "arguments": call.arguments,
                    }}],
                })
                result = await self._execute(client, request, call, available_names, device_tool_names)
                summary = json.loads(result)
                if summary.get("success") is False:
                    reason = summary.get("error") or summary.get("tool_message") or "设备未确认操作成功"
                    yield reason if summary.get("unconfirmed") else f"设备操作失败：{reason}"
                    return
                messages.append({"role": "tool", "tool_call_id": call.id, "content": result})

    async def _execute(
        self, client: aiohttp.ClientSession, request: TurnRequest, call: ToolCall,
        available_names: set[str], device_tool_names: set[str],
    ) -> str:
        started = time.monotonic()
        result = await self._execute_impl(client, request, call, available_names, device_tool_names)
        summary = json.loads(result)
        name = _wire_name(call.name, device_tool_names)
        outcome = {"name": name, "status": "error" if summary.get("success") is False else "success",
                   "duration_ms": round((time.monotonic() - started) * 1000, 1)}
        if summary.get("success") is False:
            outcome["error"] = summary.get("error") or "设备工具执行失败"
        if request.diagnostics is not None:
            request.diagnostics.setdefault("tool_calls", []).append(outcome)
        _LOGGER.info("Tool outcome: session=%s turn=%s status=%s", request.session_id, request.turn_id, outcome["status"])
        return result

    async def _execute_impl(
        self, client: aiohttp.ClientSession, request: TurnRequest, call: ToolCall,
        available_names: set[str], device_tool_names: set[str],
    ) -> str:
        original_name = _wire_name(call.name, device_tool_names)
        call = ToolCall(call.id, original_name, call.arguments)
        try:
            if call.name not in available_names:
                if call.name == "self.camera.take_photo":
                    return self._text({"success": False, "error": "设备没有上报拍照工具，请检查固件中的相机初始化和工具注册"})
                error = "当前会话没有此摄像头工具" if call.name.startswith("self_camera_") else "当前会话没有此设备工具"
                return self._text({"success": False, "error": error})
            arguments = json.loads(call.arguments or "{}")
            if not isinstance(arguments, dict):
                return self._text({"success": False, "error": "工具参数必须是对象"})
            if call.name in device_tool_names:
                if call.name.startswith("self.motion.") and call.name not in {"self.motion.stop", "self.motion.get_status"}:
                    duration = arguments.get("duration_ms")
                    if isinstance(duration, bool) or not isinstance(duration, int) or not 1 <= duration <= 5000:
                        return self._text({"success": False, "error": "运动工具必须使用 1 到 5000 毫秒的 duration_ms"})
                if request.device_mcp is None:
                    return self._text({"success": False, "error": "实机 MCP 未连接"})
                result = await request.device_mcp.call_tool(call.name, arguments)
            else:
                result = await self._rpc(client, request.session_id, "tools/call", {
                    "name": call.name, "arguments": arguments,
                })
        except (aiohttp.ClientError, asyncio.TimeoutError, ConnectionError):
            if call.name in MOTION_COMMANDS:
                return self._text({"success": False, "unconfirmed": True, "error": "设备连接中断或超时，未确认执行"})
            return self._text({"success": False, "error": "设备工具连接失败或响应超时"})
        except (ValueError, KeyError) as error:
            return self._text({"success": False, "error": str(error)})
        contents = result.get("content", [])
        structured = result.get("structuredContent") or {}
        summary = _tool_summary(result, device=call.name in device_tool_names, camera=call.name == "self.camera.take_photo")
        if call.name in MOTION_COMMANDS:
            acknowledgement = motion_acknowledged(result)
            if acknowledgement is None:
                return self._text({"success": False, "unconfirmed": True, "error": "设备未确认执行"})
            if not acknowledgement:
                summary["success"] = False
                if summary.get("error") in (None, "false", "true"):
                    summary["error"] = "设备返回执行失败"
        if summary.get("success") is False:
            return self._text(summary)
        image = next((item for item in contents if item.get("type") == "image"), None)
        if image is None and structured.get("photo_data"):
            data = structured["photo_data"]
            image = {"data": data.split(",", 1)[-1], "mimeType": structured.get("mime_type", "image/jpeg")}
        if image:
            # Older browser clients echoed the question as their status message.
            # Only the visual model's description represents photo contents.
            for key in ("question", "message", "tool_message"):
                summary.pop(key, None)
            summary["photo_captured"] = True
            if self._vision is None:
                summary["vision_available"] = False
                summary["vision_description"] = "已拍照；没有配置视觉模型，不能解读照片内容。"
            else:
                try:
                    summary["vision_description"] = await self._vision.describe(
                        image["data"], image.get("mimeType", "image/jpeg"),
                        arguments.get("question") or request.text,
                    )
                    summary["vision_available"] = True
                except Exception as error:
                    summary["vision_available"] = False
                    summary["vision_description"] = f"已拍照，但视觉分析失败（{type(error).__name__}），不能判断照片内容。"
        return self._text(summary)

    @staticmethod
    def _text(value: dict[str, Any]) -> str:
        return json.dumps(value, ensure_ascii=False)
