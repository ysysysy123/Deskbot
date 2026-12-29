from collections.abc import AsyncIterator, Callable
from contextlib import aclosing
import logging
from typing import Any

from voice_server.audio.transcoder import FFmpegTranscoder

_LOGGER = logging.getLogger(__name__)
_RETRYABLE_PRE_AUDIO_ERROR_NAMES = frozenset({
    "NoAudioReceived",
    "WebSocketError",
    "ClientConnectionError",
    "ServerDisconnectedError",
})


def _is_retryable_pre_audio_error(error: Exception) -> bool:
    return isinstance(error, (ConnectionError, TimeoutError)) or (
        type(error).__name__ in _RETRYABLE_PRE_AUDIO_ERROR_NAMES
    )


class EdgeTTSProvider:
    def __init__(
        self,
        *,
        voice: str,
        rate: str,
        volume: str,
        transcoder: Any | None = None,
        communicate_factory: Callable[..., Any] | None = None,
        chunk_size: int = 2880,
        max_retries: int = 3,
    ) -> None:
        if chunk_size <= 0 or chunk_size % 2:
            raise ValueError("chunk_size must be a positive even number of bytes")
        if max_retries < 0:
            raise ValueError("max_retries must not be negative")
        if communicate_factory is None:
            from edge_tts import Communicate

            communicate_factory = Communicate
        self._voice = voice
        self._rate = rate
        self._volume = volume
        self._transcoder = transcoder if transcoder is not None else FFmpegTranscoder()
        self._communicate_factory = communicate_factory
        self._chunk_size = chunk_size
        self._max_retries = max_retries

    async def synthesize(self, text: str) -> AsyncIterator[bytes]:
        async def audio_stream() -> AsyncIterator[bytes]:
            for attempt in range(self._max_retries + 1):
                received_audio = False
                communicator = self._communicate_factory(
                    text=text,
                    voice=self._voice,
                    rate=self._rate,
                    volume=self._volume,
                )
                try:
                    async with aclosing(communicator.stream()) as events:
                        async for event in events:
                            if event.get("type") == "audio" and event["data"]:
                                received_audio = True
                                yield event["data"]
                except Exception as error:
                    if (
                        received_audio
                        or attempt >= self._max_retries
                        or not _is_retryable_pre_audio_error(error)
                    ):
                        raise
                    _LOGGER.warning(
                        "Edge TTS failed before first audio byte (%s); retrying (%s/%s)",
                        type(error).__name__,
                        attempt + 1,
                        self._max_retries,
                    )
                    continue
                if received_audio:
                    return
                if attempt < self._max_retries:
                    _LOGGER.warning(
                        "Edge TTS returned no audio; retrying (%s/%s)",
                        attempt + 1,
                        self._max_retries,
                    )
                    continue
                raise ValueError("Edge TTS returned no audio")

        received_pcm = False
        async with aclosing(audio_stream()) as media:
            async with aclosing(self._transcoder.stream_mp3_to_pcm(media, chunk_size=self._chunk_size)) as pcm_stream:
                async for pcm in pcm_stream:
                    if len(pcm) % 2:
                        raise ValueError("Edge TTS PCM must contain an even number of bytes")
                    if pcm:
                        received_pcm = True
                        yield pcm
        if not received_pcm:
            raise ValueError("Edge TTS transcoder returned no PCM audio")
