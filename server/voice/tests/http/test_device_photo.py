import pytest

from voice_server.config import AppConfig
from voice_server.device_photo import DevicePhotoCapture
from voice_server.ota import create_ota_app


@pytest.mark.asyncio
async def test_device_preview_uses_authenticated_upload_without_vision(aiohttp_client):
    capture = DevicePhotoCapture()
    client = await aiohttp_client(create_ota_app(AppConfig(), capture=capture))
    image = b"\xff\xd8\xff\xe0test\xff\xd9"

    async def take_photo(question):
        from aiohttp import FormData

        async def upload(device_id):
            form = FormData()
            form.add_field("question", question)
            form.add_field("file", image, filename="photo.jpg", content_type="image/jpeg")
            return await client.post("/mcp/vision/explain", data=form, headers={"Device-Id": device_id})

        assert (await upload("other-device")).status == 409
        response = await upload("esp32")
        assert response.status == 200
        assert (await upload("esp32")).status == 409
        return {"content": []}

    assert await capture.take("esp32", take_photo) == image
