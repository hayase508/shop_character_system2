import time

import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app


@pytest.fixture
def client(tmp_path):
    app = create_app(Settings(database_path=tmp_path / "test.db", camera_enabled=False,
                              cup_delay_seconds=0.08, vad_resume_delay_ms=1))
    with TestClient(app, base_url="http://localhost") as c:
        yield c


def display(ws):
    assert ws.receive_json()["state"] == "IDLE"
    ws.send_json({"type": "display_ready"})
    assert ws.receive_json()["active"]


def test_quick_pickup_and_duplicates(client):
    with client.websocket_connect("ws://localhost/ws") as ws:
        display(ws)
        assert client.get("/api/cup/present").status_code == 405
        assert client.post("/api/cup/present").json()["changed"]
        assert not client.post("/api/cup/present").json()["changed"]
        assert client.post("/api/cup/absent").json()["changed"]
        time.sleep(0.16)
        ws.send_json({"type": "ping"})
        assert ws.receive_json()["type"] == "pong"


def test_cup_announces_once_and_cancels(client):
    with client.websocket_connect("ws://localhost/ws") as ws:
        display(ws)
        for _ in range(2):
            assert client.post("/api/cup/present").json()["display_ready"]
            time.sleep(0.25)
            assert client.get("/api/state").json()["state"] == "SPEAKING"
            assert ws.receive_json()["type"] == "touch_question_started"
            answer = ws.receive_json()
            assert answer["answer"] == "カップをお取りください。"
            assert client.get(answer["audio_url"]).content.startswith(b"RIFF")
            assert not client.post("/api/cup/present").json()["changed"]
            client.post("/api/cup/absent")
            assert ws.receive_json()["state"] == "IDLE"


def test_pickup_during_another_answer(client):
    with client.websocket_connect("ws://localhost/ws") as ws:
        display(ws)
        assert client.post("/api/touch/questions/payment-method").status_code == 200
        ws.receive_json()
        current = ws.receive_json()
        client.post("/api/cup/present")
        time.sleep(0.15)
        client.post("/api/cup/absent")
        assert client.get("/api/state").json()["question_id"] == current["question_id"]
