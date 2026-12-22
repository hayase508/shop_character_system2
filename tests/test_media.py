import hashlib
import json

from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app
from app.media import delivery_urls


def test_replacements_and_missing_copies(tmp_path):
    folder = tmp_path / "optimized"
    folder.mkdir()
    source = tmp_path / "original.png"
    source.write_bytes(b"first")
    copy = folder / ("test-" + hashlib.sha256(b"compressed").hexdigest()[:16] + ".webp")
    copy.write_bytes(b"compressed")
    index = folder / "manifest.json"
    index.write_text(json.dumps({source.name: [hashlib.sha256(b"first").hexdigest(), copy.name]}))
    assert delivery_urls(tmp_path)["/static/original.png"].endswith(copy.name)
    source.write_bytes(b"second")
    assert not delivery_urls(tmp_path)
    source.write_bytes(b"first")
    copy.write_bytes(b"broken")
    assert not delivery_urls(tmp_path)
    copy.unlink()
    assert not delivery_urls(tmp_path)


def test_delivery_cache_and_range(tmp_path):
    app = create_app(Settings(database_path=tmp_path / "test.db", camera_enabled=False))
    with TestClient(app, base_url="http://localhost") as client:
        config = client.get("/api/config").json()
        urls = config["media"]
        for source in (config["audio"]["new"], "/static/images/usage-guide.png",
                       "/static/audio/faq/payment-method.wav"):
            response = client.get(urls[source])
            assert response.status_code == 200
            if source.endswith(".png"):
                assert response.headers["content-type"] == "image/webp"
            assert "private" in response.headers["cache-control"]
            assert len(response.content) < len(client.get(source).content)
        video = client.get(urls[config["videos"]["idle"]], headers={"Range": "bytes=0-99"})
        assert urls[config["videos"]["idle"]].lstrip("/") in client.get("/").text
        assert video.status_code == 206
        assert len(video.content) == 100
        assert "private" in video.headers["cache-control"]
