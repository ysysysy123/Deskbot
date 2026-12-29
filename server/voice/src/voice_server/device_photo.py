from collections.abc import Awaitable, Callable
from uuid import uuid4


PREVIEW_PREFIX = "deskbot-preview:"


class DevicePhotoCapture:
    def __init__(self) -> None:
        self._pending: dict[str, tuple[str, bytes | None]] = {}

    async def take(self, device_id: str, call: Callable[[str], Awaitable[dict]]) -> bytes:
        if device_id in self._pending:
            raise ValueError("这台设备正在拍照")
        question = PREVIEW_PREFIX + uuid4().hex
        self._pending[device_id] = (question, None)
        try:
            result = await call(question)
            _, image = self._pending[device_id]
            if result.get("isError") or image is None:
                raise ValueError("没有收到板载摄像头的照片")
            return image
        finally:
            self._pending.pop(device_id, None)

    def receive(self, device_id: str, question: str, image: bytes) -> bool:
        if self._pending.get(device_id) != (question, None):
            return False
        self._pending[device_id] = (question, image)
        return True
