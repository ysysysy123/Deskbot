from __future__ import annotations

import asyncio
import shlex
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any

from voice_server.audio.transcoder import kill_and_reap


class LocalTTSError(RuntimeError):
    pass


class LocalCommandTTSProvider:
    """Run a local TTS command that streams raw PCM on stdout.

    The command receives UTF-8 text on stdin and must write 24 kHz, mono,
    little-endian signed 16-bit PCM to stdout.  No shell is involved, so a
    command is parsed once with :func:`shlex.split`.
    """

    def __init__(
        self,
        command: str,
        *,
        chunk_size: int = 2880,
        subprocess_factory: Callable[..., Awaitable[Any]] = asyncio.create_subprocess_exec,
    ) -> None:
        if not command.strip():
            raise ValueError("local TTS command must not be blank")
        if chunk_size <= 0 or chunk_size % 2:
            raise ValueError("chunk_size must be a positive even number of bytes")
        self._argv = tuple(shlex.split(command))
        if not self._argv:
            raise ValueError("local TTS command must contain an executable")
        self._chunk_size = chunk_size
        self._subprocess_factory = subprocess_factory

    async def synthesize(self, text: str) -> AsyncIterator[bytes]:
        process = await self._subprocess_factory(
            *self._argv,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        try:
            process.stdin.write(text.encode("utf-8"))
            await process.stdin.drain()
            process.stdin.close()
            wait_closed = getattr(process.stdin, "wait_closed", None)
            if wait_closed is not None:
                try:
                    await wait_closed()
                except (BrokenPipeError, ConnectionResetError):
                    pass

            received = False
            pending = b""
            while True:
                chunk = await process.stdout.read(self._chunk_size)
                if not chunk:
                    break
                pending += chunk
                # A short pipe read is not a frame boundary. Opus pads each input.
                while len(pending) >= self._chunk_size:
                    received = True
                    yield pending[:self._chunk_size]
                    pending = pending[self._chunk_size:]
            if len(pending) % 2:
                raise LocalTTSError("local TTS returned an odd number of PCM bytes")
            if pending:
                received = True
                yield pending
            return_code = await process.wait()
            if return_code:
                raise LocalTTSError(f"local TTS exited with code {return_code}")
            if not received:
                raise LocalTTSError("local TTS returned no audio")
        finally:
            if process.returncode is None:
                await kill_and_reap(process)
