"""Small touch-only instance for the web host. No shop PC or production database."""
from pathlib import Path

import uvicorn

from .config import Settings
from .main import create_app


def standby_settings(root: Path) -> Settings:
    return Settings(
        base_dir=root,
        static_dir=root / "static",
        database_path=root / "private" / "standby.db",
        camera_enabled=False,
        debug_mode=False,
        question_enabled=True,
        question_input_mode="touch",
        question_unknown_policy="staff",
        assistance_voice_enabled=True,
        gemini_enabled=False,
        voicevox_enabled=False,
        public_origin="https://www.48v.me",
    )


if __name__ == "__main__":
    settings = standby_settings(Path(__file__).resolve().parents[1])
    uvicorn.run(create_app(settings), host="127.0.0.1", port=18766,
                access_log=False, log_level="warning", ws_max_size=16384,
                ws_max_queue=4, ws_ping_interval=20, ws_ping_timeout=20)
