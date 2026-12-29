"""Linux runtime acceptance: real CLI, local weights, loopback-only provider fixtures."""

import argparse
import asyncio
import json
import os
from pathlib import Path
import secrets
import shlex
import sys
import tempfile
import time

from aiohttp import web
from aiohttp.test_utils import TestServer, unused_port
import websockets
import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from voice_server.config import load_config
from voice_server.local_testing import HELLO
from voice_server.performance import read_audio


def dialogue_stub():
    # Keep the fixture alive across both CLI processes to check what the model actually sees.
    history = []

    async def reply(request):
        body = await request.json()
        messages = body["messages"]
        current = messages[-1]
        if not body.get("stream") or current["role"] != "user" or not current["content"]:
            raise web.HTTPBadRequest()
        if messages[1:-1] != history:
            raise web.HTTPBadRequest(text="missing or reordered dialogue history")
        answer = "测试通过。"
        history.extend([current, {"role": "assistant", "content": answer}])
        data = {"choices": [{"index": 0, "delta": {"content": answer}}]}
        return web.Response(content_type="text/event-stream", text=f"data: {json.dumps(data)}\n\ndata: [DONE]\n\n")

    api = web.Application()
    api.router.add_post("/v1/chat/completions", reply)
    return api


async def turns(port, token, pcm, count):
    import opuslib_next

    headers = {"Device-Id": "runtime-test", "Authorization": f"Bearer {token}"}
    async with websockets.connect(f"ws://127.0.0.1:{port}/xiaozhi/v1/", additional_headers=headers) as ws:
        await ws.send(json.dumps(HELLO))
        if json.loads(await ws.recv()).get("type") != "hello":
            raise RuntimeError("hello")
        for _ in range(count):
            encoder = opuslib_next.Encoder(16000, 1, opuslib_next.APPLICATION_VOIP)
            await ws.send('{"type":"listen","state":"start","mode":"manual"}')
            for i in range(0, len(pcm), 1920):
                await ws.send(encoder.encode(pcm[i:i + 1920].ljust(1920, b"\0"), 960))
            await ws.send('{"type":"listen","state":"stop"}')
            speech = audio = answer = False
            while True:
                raw = await asyncio.wait_for(ws.recv(), 15)
                if isinstance(raw, bytes):
                    audio = bool(raw)
                    continue
                event = json.loads(raw)
                if event["type"] == "stt":
                    speech = bool(event.get("text"))
                if event["type"] == "tts" and event["state"] == "sentence_start":
                    answer = event.get("text") == "测试通过。"
                if event["type"] == "tts" and event["state"] == "stop":
                    break
            if not (speech and audio and answer):
                raise RuntimeError("turn")


async def run(args):
    config = load_config(args.config)
    if not (Path(config.asr.model_path) / "model.pt").is_file():
        raise ValueError("missing local ASR")
    pcm = await read_audio(args.audio)
    async with TestServer(dialogue_stub(), host="127.0.0.1") as stub:
        with tempfile.TemporaryDirectory() as root:
            ports = set()
            while len(ports) < 3:
                ports.add(unused_port())
            ws, ota, admin = ports
            env = {k: os.environ[k] for k in ("PATH", "HOME", "LD_LIBRARY_PATH") if k in os.environ}
            token = secrets.token_urlsafe()
            env.update(VOICE_AUTH_TOKEN=token, NO_PROXY="*", HF_HUB_OFFLINE="1", MODELSCOPE_OFFLINE="1",
                       CUDA_VISIBLE_DEVICES="", OMP_NUM_THREADS="2", MKL_NUM_THREADS="2", OPENBLAS_NUM_THREADS="1")
            command = shlex.join([sys.executable, "-c",
                                  "import sys; sys.stdin.buffer.read(); sys.stdout.buffer.write(bytes(2880))"])
            path = Path(root) / "config.yaml"
            path.write_text(yaml.safe_dump({
                "server": {"host": "127.0.0.1", "ota_host": "127.0.0.1", "ws_port": ws, "ota_port": ota},
                "admin_api": {"port": admin}, "auth": {"mode": "bearer"},
                "vad": {"model_path": str(Path(config.vad.model_path).resolve())},
                "asr": {"model_path": str(Path(config.asr.model_path).resolve())},
                "llm": {"base_url": str(stub.make_url("/v1")), "model": "fixture"},
                "tts": {"provider": "command", "command": command}, "music": {"enabled": False},
                "memory": {"database_path": str(Path(root) / "runtime.db"), "summary_threshold": 50},
            }))

            async def launch(*flags):
                return await asyncio.create_subprocess_exec(
                    sys.executable, str(ROOT / "run.py"), "--config", str(path), *flags, env=env, cwd=root,
                    stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)

            if await (await launch("--check", "--release")).wait():
                raise RuntimeError("preflight")
            for phase, count in (("initial", 10), ("restart", 1)):
                started = time.monotonic()
                server = await launch()
                try:
                    for _ in range(90):
                        if server.returncode is not None:
                            raise RuntimeError(f"{phase} startup")
                        try:
                            _, writer = await asyncio.open_connection("127.0.0.1", ota)
                        except OSError:
                            await asyncio.sleep(1)
                            continue
                        writer.close()
                        await writer.wait_closed()
                        break
                    if await (await launch("--probe")).wait():
                        raise RuntimeError(f"{phase} probe")
                    print(f"PASS {phase} launch to probe {time.monotonic() - started:.2f} s")
                    await turns(ws, token, pcm, count)
                finally:
                    if server.returncode is None:
                        server.terminate()
                        try:
                            await asyncio.wait_for(server.wait(), 20)
                        except asyncio.TimeoutError:
                            server.kill()
                            await server.wait()
                if server.returncode:
                    raise RuntimeError(f"{phase} shutdown")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("audio", type=Path, help="short synthetic speech file")
    parser.add_argument("--config", type=Path, default=Path("config.yaml"))
    asyncio.run(run(parser.parse_args()))
    print("PASS release preflight, 10/10 manual turns, restart, history, 1/1 follow-up, SIGTERM")
