import io
import time
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from PIL import Image
from starlette.websockets import WebSocketDisconnect

from app.camera import BrowserFeed, decode_browser_frame
from app.config import Settings
from app.main import create_app


def jpeg(size=(320, 180)):
    buffer = io.BytesIO()
    Image.new("RGB", size, "red").save(buffer, format="JPEG")
    return buffer.getvalue()


def test_jpeg_bounds_and_bgr():
    assert decode_browser_frame(jpeg())[0, 0, 2] > 240
    with pytest.raises(ValueError):
        decode_browser_frame(jpeg((641, 360)))
    with pytest.raises(OSError):
        decode_browser_frame(b"invalid")


def test_no_backlog():
    feed = BrowserFeed()
    feed.offer(b"first")
    feed.offer(b"second")
    assert feed.frames.get_nowait() == b"first"
    assert feed.frames.empty()


@pytest.fixture
def client(tmp_path):
    app = create_app(Settings(
        database_path=tmp_path / "test.db", question_enabled=False,
        voicevox_preload=False, assistance_voice_enabled=False,
    ))
    with patch("app.camera.CameraWorker._open_camera", return_value=None), \
            patch("app.camera.FaceService") as service, \
            TestClient(app, base_url="http://localhost") as c:
        service.return_value.extract_encodings.return_value = [(0.1,) * 128]
        yield c


def select(ws):
    ws.receive_json()
    ws.send_json({"type": "display_ready", "camera": "browser"})
    return ws.receive_json()


def test_browser_to_greeting_and_release(client):
    with client.websocket_connect("ws://localhost/ws") as ws:
        assert select(ws)["camera"] == "browser"
        assert client.get("/health").json()["camera"]["source"] == "browser"
        with client.websocket_connect("ws://localhost/ws") as other:
            assert select(other)["active"] is False
            other.send_bytes(jpeg())
            with pytest.raises(WebSocketDisconnect) as error:
                other.receive_json()
            assert error.value.code == 1008
        ws.send_bytes(jpeg())
        assert ws.receive_json()["type"] == "camera_ack"
        time.sleep(0.35)
        ws.send_bytes(jpeg())
        assert ws.receive_json()["type"] == "camera_ack"
        for _ in range(40):
            if client.get("/health").json()["reception"]["state"] == "GREETING":
                break
            time.sleep(0.05)
        else:
            pytest.fail("No greeting")
        assert ws.receive_json()["customer_type"] == "new"
    assert client.get("/health").json()["camera"]["source"] == "local"


def test_oversize(client):
    with client.websocket_connect("ws://localhost/ws") as ws:
        select(ws)
        ws.send_bytes(b"x" * (192 * 1024 + 1))
        with pytest.raises(WebSocketDisconnect) as error:
            ws.receive_json()
        assert error.value.code == 1009
