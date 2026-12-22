"""Run one camera-owning process: python -m app."""
import uvicorn

from .config import load_settings

if __name__ == "__main__":
    settings = load_settings()
    uvicorn.run(
        "app.main:app",
        host=settings.host,
        port=settings.port,
        workers=1,
        ws_max_size=256 * 1024,
        ws_max_queue=4,
        log_level=settings.log_level.lower(),
        access_log=settings.access_log,
    )
