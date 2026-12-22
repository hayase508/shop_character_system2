from fastapi.testclient import TestClient

from app.main import create_app
from app.standby import standby_settings


def test_standby_is_independent(tmp_path):
    settings = standby_settings(tmp_path)
    assert not settings.gemini_enabled and not settings.voicevox_enabled
    assert settings.database_path == tmp_path / "private" / "standby.db"
    with TestClient(create_app(settings), base_url="http://localhost") as client:
        assert client.get("/api/config").json()["camera_enabled"] is False
        assert client.get("/debug").status_code == 404
        assert client.get("/health").json()["camera"]["status"] == "disabled"
        assert client.get("/api/touch/questions").json()["enabled"]
        with client.websocket_connect("ws://localhost/ws") as ws:
            assert ws.receive_json()["state"] == "IDLE"
            ws.send_json({"type": "display_ready", "camera": "browser"})
            assert ws.receive_json() == {"type": "display_role", "active": True}
