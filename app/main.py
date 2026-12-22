from __future__ import annotations

import asyncio
import base64
import csv
import io
import html
import json
import logging
import threading
from contextlib import asynccontextmanager
from datetime import datetime, time as datetime_time, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from fastapi import FastAPI, HTTPException, Query, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, Response
from fastapi.staticfiles import StaticFiles
from starlette.middleware.trustedhost import TrustedHostMiddleware

from .camera import CameraWorker
from .config import Settings, load_settings
from .customer_service import CustomerService, build_greeting_message
from .cup import CupMonitor
from .database import Database
from .media import delivery_urls, versioned_video
from .question_service import (
    GeminiService,
    QuestionAnswerService,
    QuestionContext,
    get_touch_question,
    normalize_touch_language,
    touch_question_catalog,
)
from .reception import QuestionConflictError, ReceptionController
from .speech_service import SpeechRecognizer
from .voicevox_service import VoicevoxService
from .websocket_manager import WebSocketManager


logger = logging.getLogger(__name__)


def create_app(settings: Settings | None = None) -> FastAPI:
    app_settings = settings or load_settings()
    logging.basicConfig(
        level=getattr(logging, app_settings.log_level, logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )

    database = Database(app_settings.database_path)
    customer_service = CustomerService(database, app_settings)
    websocket_manager = WebSocketManager()
    speech_recognizer = SpeechRecognizer(app_settings)
    gemini = GeminiService(app_settings)
    question_answers = QuestionAnswerService(app_settings, gemini)
    voicevox = VoicevoxService(app_settings)
    display_language = {"value": "ja"}
    reception = ReceptionController(
        customer_service,
        websocket_manager,
        app_settings,
        speech_recognizer,
        question_answers,
        voicevox,
    )

    cup = CupMonitor(reception, lambda: display_language["value"], app_settings.cup_delay_seconds)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        app.state.db_ready = False
        try:
            database.initialize()
            app.state.db_ready = True
            logger.info("[DB] Database ready: %s", app_settings.database_path)
        except Exception:
            logger.exception("[DB] Server will continue without customer persistence")

        camera: CameraWorker | None = None
        if app_settings.camera_enabled:
            loop = asyncio.get_running_loop()
            pending = threading.Semaphore(1)

            def on_confirmed_face(encoding: tuple[float, ...]) -> None:
                if not pending.acquire(blocking=False):
                    return
                future = asyncio.run_coroutine_threadsafe(
                    reception.camera_observation(encoding),
                    loop,
                )

                def log_failure(completed: Any) -> None:
                    try:
                        completed.result()
                    except Exception:
                        logger.exception("[FACE] Failed to process confirmed face")
                    finally:
                        pending.release()

                future.add_done_callback(log_failure)

            camera = CameraWorker(
                app_settings,
                on_confirmed_face,
                reception.camera_processing_allowed,
            )
            camera.start()
        app.state.camera = camera
        logger.info("[STATE] IDLE")
        for url in {
            app_settings.idle_video_url,
            app_settings.welcome_video_url,
            app_settings.returning_video_url,
            app_settings.speaking_intro_video_url,
            app_settings.speaking_loop_video_url,
        }:
            if not (app_settings.static_dir / url.removeprefix("/static/")).is_file():
                logger.error("[VIDEO] File not found: %s; display will use fallback", url)
        for url in {
            app_settings.welcome_audio_url,
            app_settings.returning_audio_url,
            app_settings.returning_discount_audio_url,
        }:
            if not (app_settings.static_dir / url.removeprefix("/static/")).is_file():
                logger.warning(
                    "[AUDIO] File not found: %s; display will use SpeechSynthesis",
                    url,
                )

        async def recover_database() -> None:
            while True:
                await asyncio.sleep(5)
                if not app.state.db_ready:
                    try:
                        await asyncio.to_thread(database.initialize)
                        app.state.db_ready = True
                        logger.info("[DB] Database recovered")
                    except Exception:
                        logger.error("[DB] Still unavailable; retrying")

        recovery = asyncio.create_task(recover_database())
        whisper_preload: asyncio.Task[None] | None = None
        gemini_preload: asyncio.Task[None] | None = None
        voicevox_preload: asyncio.Task[None] | None = None
        microphone_questions = bool(
            app_settings.question_enabled
            and app_settings.question_input_mode in {"microphone", "both"}
        )
        if microphone_questions and app_settings.camera_enabled:
            async def preload_whisper() -> None:
                logger.info("[WHISPER] Preloading model in background")
                try:
                    await asyncio.to_thread(speech_recognizer.prepare)
                except Exception as exc:
                    logger.warning(
                        "[WHISPER] Background preload failed: %s",
                        type(exc).__name__,
                    )

            whisper_preload = asyncio.create_task(preload_whisper())
        if (
            microphone_questions
            and app_settings.camera_enabled
            and app_settings.question_unknown_policy == "gemini"
            and gemini.available
            and app_settings.gemini_preload
        ):
            async def preload_gemini() -> None:
                try:
                    await asyncio.to_thread(gemini.prepare)
                    if app_settings.gemini_warmup:
                        await gemini.warm_connection()
                except Exception as exc:
                    logger.warning(
                        "[GEMINI] Background preparation failed: %s",
                        type(exc).__name__,
                    )

            gemini_preload = asyncio.create_task(preload_gemini())
        if (
            microphone_questions
            and app_settings.camera_enabled
            and app_settings.voicevox_enabled
            and app_settings.voicevox_preload
        ):
            async def preload_voicevox() -> None:
                try:
                    await asyncio.to_thread(voicevox.prepare)
                    logger.info("[VOICEVOX] Shikoku Metan voice preloaded")
                except Exception as exc:
                    # Questions continue with browser SpeechSynthesis when the
                    # separately installed local engine is unavailable.
                    logger.warning(
                        "[VOICEVOX] Background preload failed: %s",
                        type(exc).__name__,
                    )

            voicevox_preload = asyncio.create_task(preload_voicevox())
        try:
            yield
        finally:
            recovery.cancel()
            try:
                await recovery
            except asyncio.CancelledError:
                pass
            if whisper_preload and not whisper_preload.done():
                whisper_preload.cancel()
            if whisper_preload:
                try:
                    await whisper_preload
                except asyncio.CancelledError:
                    pass
            for preload in (gemini_preload, voicevox_preload):
                if preload and not preload.done():
                    preload.cancel()
                if preload:
                    try:
                        await preload
                    except asyncio.CancelledError:
                        pass
            if camera:
                await asyncio.to_thread(camera.stop)
            await cup.close()
            await reception.close()

    app = FastAPI(
        title="鬼キャラクター顔認証接客システム",
        version="1.0.0",
        lifespan=lifespan,
        docs_url="/docs" if app_settings.debug_mode else None,
        redoc_url=None,
        openapi_url="/openapi.json" if app_settings.debug_mode else None,
    )
    allowed_hosts = ["localhost", "127.0.0.1", "[::1]"]
    if app_settings.public_origin:
        public_host = urlsplit(app_settings.public_origin).hostname
        if public_host and public_host not in allowed_hosts:
            allowed_hosts.append(public_host)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=allowed_hosts)
    app.state.settings = app_settings
    app.state.database = database
    app.state.reception = reception
    app.state.websocket_manager = websocket_manager
    app.state.speech_recognizer = speech_recognizer
    app.state.question_answers = question_answers
    app.state.voicevox = voicevox

    if not app_settings.static_dir.exists():
        app_settings.static_dir.mkdir(parents=True, exist_ok=True)
    app.mount("/static", StaticFiles(directory=app_settings.static_dir), name="static")

    @app.get("/", include_in_schema=False)
    async def index() -> Response:
        index_path = app_settings.static_dir / "index.html"
        if not index_path.exists():
            raise HTTPException(status_code=503, detail="Display page is not installed")
        # Start the idle clip as the browser parses HTML, before /api/config.
        page = await asyncio.to_thread(index_path.read_text, encoding="utf8")
        idle = versioned_video(app_settings.static_dir, app_settings.idle_video_url)
        page = page.replace("data-idle-source", f'src="{html.escape(idle.lstrip("/"))}"', 1)
        return Response(page, media_type="text/html", headers={"Cache-Control": "no-cache"})

    @app.get("/touch", include_in_schema=False)
    async def touch_panel() -> FileResponse:
        touch_path = app_settings.static_dir / "touch.html"
        if not touch_path.exists():
            raise HTTPException(status_code=503, detail="Touch panel is not installed")
        return FileResponse(touch_path)

    @app.get("/admin", include_in_schema=False)
    async def admin_panel() -> FileResponse:
        admin_path = app_settings.static_dir / "admin.html"
        if not admin_path.exists():
            raise HTTPException(status_code=503, detail="Admin page is not installed")
        return FileResponse(admin_path)

    async def build_visitor_report(days: int) -> dict[str, Any]:
        # Japan has no daylight-saving transition; a fixed UTC+9 offset also
        # works on Windows installations that do not include the tzdata wheel.
        local_timezone = timezone(timedelta(hours=9), name="Asia/Tokyo")
        now = datetime.now(timezone.utc)
        today = now.astimezone(local_timezone).date()
        first_date = today - timedelta(days=days - 1)
        start_at = datetime.combine(
            first_date,
            datetime_time.min,
            tzinfo=local_timezone,
        ).astimezone(timezone.utc)
        events = await asyncio.to_thread(
            database.list_visitor_events,
            start_at,
            now + timedelta(seconds=1),
        )
        daily = {
            (first_date + timedelta(days=offset)).isoformat(): {
                "date": (first_date + timedelta(days=offset)).isoformat(),
                "new": 0,
                "returning": 0,
                "total": 0,
            }
            for offset in range(days)
        }
        for event in events:
            date_key = event.detected_at.astimezone(local_timezone).date().isoformat()
            row = daily.get(date_key)
            if row is None:
                continue
            row[event.visitor_type] += 1
            row["total"] += 1
        rows = list(daily.values())
        new_count = sum(int(row["new"]) for row in rows)
        returning_count = sum(int(row["returning"]) for row in rows)
        return {
            "period": {
                "days": days,
                "start_date": first_date.isoformat(),
                "end_date": today.isoformat(),
                "timezone": "Asia/Tokyo",
            },
            "new": new_count,
            "returning": returning_count,
            "total": new_count + returning_count,
            "daily": rows,
        }

    @app.get("/api/admin/visitor-summary")
    async def visitor_summary(
        days: int = Query(default=30, ge=1, le=366),
    ) -> dict[str, Any]:
        try:
            return await build_visitor_report(days)
        except Exception as exc:
            logger.exception("[VISITOR_COUNT] Failed to build report")
            raise HTTPException(status_code=503, detail="集計データを取得できません") from exc

    @app.get("/api/admin/visitor-counts.csv")
    async def visitor_counts_csv(
        days: int = Query(default=30, ge=1, le=366),
    ) -> Response:
        try:
            report = await build_visitor_report(days)
        except Exception as exc:
            logger.exception("[VISITOR_COUNT] Failed to export CSV")
            raise HTTPException(status_code=503, detail="集計データを出力できません") from exc
        output = io.StringIO()
        writer = csv.writer(output, lineterminator="\r\n")
        writer.writerow(["日付", "初来店者数", "リピーター数", "合計"])
        for row in report["daily"]:
            writer.writerow([row["date"], row["new"], row["returning"], row["total"]])
        filename = f"visitor-counts-{report['period']['end_date'].replace('-', '')}.csv"
        return Response(
            content="\ufeff" + output.getvalue(),
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )

    @app.get("/health")
    async def health() -> dict[str, Any]:
        camera = app.state.camera
        camera_status = (
            camera.status()
            if camera is not None
            else {"status": "disabled", "last_error": None}
        )
        db_ok = await asyncio.to_thread(database.ping)
        app.state.db_ready = db_ok
        videos_ok = all(
            (app_settings.static_dir / url.removeprefix("/static/")).is_file()
            for url in {
                app_settings.idle_video_url,
                app_settings.welcome_video_url,
                app_settings.returning_video_url,
                app_settings.speaking_intro_video_url,
                app_settings.speaking_loop_video_url,
            }
        )
        audio_ok = all(
            (app_settings.static_dir / url.removeprefix("/static/")).is_file()
            for url in {
                app_settings.welcome_audio_url,
                app_settings.returning_audio_url,
                app_settings.returning_discount_audio_url,
            }
        )
        return {
            "status": "ok" if db_ok and videos_ok and camera_status["status"] in {"running", "disabled"} else "degraded",
            "database": "ok" if db_ok else "error",
            "videos": "ok" if videos_ok else "missing",
            "greeting_audio": "ok" if audio_ok else "speech_synthesis_fallback",
            "camera": camera_status,
            "websocket_clients": await websocket_manager.connection_count(),
            "display_ready": websocket_manager.display_ready(),
            "reception": await reception.snapshot(),
            "questions": {
                "enabled": app_settings.question_enabled,
                "microphone_available": websocket_manager.questions_available(),
                "whisper": speech_recognizer.status(),
                "gemini": (
                    "configured" if gemini.available
                    else "disabled_or_api_key_missing"
                ),
                "voicevox": voicevox.status(),
            },
        }

    @app.get("/api/config")
    async def public_config() -> dict[str, Any]:
        audio_urls = {
            "new": app_settings.welcome_audio_url,
            "returning": app_settings.returning_audio_url,
            "returning_discount": app_settings.returning_discount_audio_url,
        }
        subtitle_cues = {
            name: f"{url.rsplit('.', 1)[0]}.cues.json"
            for name, url in audio_urls.items()
        }
        audio_asset_timestamps: list[int] = []
        for url in (*audio_urls.values(), *subtitle_cues.values()):
            asset_path = app_settings.static_dir / url.removeprefix("/static/")
            try:
                audio_asset_timestamps.append(asset_path.stat().st_mtime_ns)
            except OSError:
                continue
        return {
            "media": await asyncio.to_thread(delivery_urls, app_settings.static_dir),
            "camera_enabled": app_settings.camera_enabled,
            "videos": {
                "idle": app_settings.idle_video_url,
                "new": app_settings.welcome_video_url,
                "returning": app_settings.returning_video_url,
                "speaking_intro": app_settings.speaking_intro_video_url,
                "speaking_loop": app_settings.speaking_loop_video_url,
            },
            "audio": audio_urls,
            "subtitle_cues": subtitle_cues,
            "audio_asset_version": (
                str(max(audio_asset_timestamps)) if audio_asset_timestamps else None
            ),
            "idle_title": "いらっしゃいませ",
            "idle_message": "カメラの前で少しお待ちください",
            "greeting_timeout_seconds": app_settings.browser_greeting_timeout_seconds,
            "debug_mode": app_settings.debug_mode,
            "questions": {
                "enabled": app_settings.question_enabled,
                "input_mode": app_settings.question_input_mode,
                "ready_timeout_seconds": app_settings.question_ready_timeout_seconds,
                "recording_max_seconds": app_settings.question_recording_max_seconds,
                "audio_bitrate": app_settings.question_audio_bitrate,
                "microphone_device_label": app_settings.microphone_device_label,
                "session_timeout_seconds": app_settings.question_session_timeout_seconds,
                "speaking_timeout_seconds": app_settings.question_speaking_timeout_seconds,
                "vad_enabled": app_settings.vad_enabled,
                "vad_start_threshold": app_settings.vad_start_threshold,
                "vad_start_duration_ms": app_settings.vad_start_duration_ms,
                "vad_end_silence_ms": app_settings.vad_end_silence_ms,
                "vad_min_speech_ms": app_settings.vad_min_speech_ms,
                "vad_resume_delay_ms": app_settings.vad_resume_delay_ms,
                "vad_preroll_ms": app_settings.vad_preroll_ms,
                "vad_calibration_ms": app_settings.vad_calibration_ms,
                "vad_noise_multiplier": app_settings.vad_noise_multiplier,
                "vad_noise_margin": app_settings.vad_noise_margin,
            },
            "assistance_voice": {
                "enabled": app_settings.assistance_voice_enabled,
                "cooldown_seconds": app_settings.assistance_voice_cooldown_seconds,
                "start_threshold": app_settings.assistance_voice_start_threshold,
                "start_duration_ms": app_settings.assistance_voice_start_duration_ms,
                "calibration_ms": app_settings.assistance_voice_calibration_ms,
                "noise_multiplier": app_settings.assistance_voice_noise_multiplier,
                "noise_margin": app_settings.assistance_voice_noise_margin,
                "speech_band_ratio": app_settings.assistance_voice_speech_band_ratio,
                "zcr_min": app_settings.assistance_voice_zcr_min,
                "zcr_max": app_settings.assistance_voice_zcr_max,
            },
        }

    @app.get("/api/state")
    async def state() -> dict[str, Any]:
        return await reception.snapshot()

    @app.post("/api/cup/present")
    async def cup_present():
        return await cup.update(True)

    @app.post("/api/cup/absent")
    async def cup_absent():
        return await cup.update(False)

    @app.get("/api/touch/questions")
    async def touch_questions(
        language: str = Query(default="ja", max_length=10),
    ) -> dict[str, Any]:
        enabled = bool(
            app_settings.question_enabled
            and app_settings.question_input_mode in {"touch", "both"}
        )
        return {
            "enabled": enabled,
            "questions": touch_question_catalog(language) if enabled else [],
        }

    @app.post("/api/touch/questions/{question_id}")
    async def submit_touch_question(
        question_id: str,
        language: str = Query(default="ja", max_length=10),
    ) -> dict[str, Any]:
        if not (
            app_settings.question_enabled
            and app_settings.question_input_mode in {"touch", "both"}
        ):
            raise HTTPException(status_code=404, detail="Touch questions are disabled")
        question = get_touch_question(question_id, language)
        if question is None:
            raise HTTPException(status_code=404, detail="Unknown touch question")
        if not websocket_manager.display_ready():
            raise HTTPException(status_code=409, detail="The main display is not ready")
        try:
            result = await reception.answer_touch_question(question)
        except QuestionConflictError as exc:
            raise HTTPException(status_code=409, detail="The receptionist is busy") from exc
        return {
            "accepted": True,
            "queued": result.get("queued", False),
            "question_id": result["question_id"],
            "question": result["question"],
            "answer": result["answer"],
        }

    @app.websocket("/ws")
    async def websocket_endpoint(websocket: WebSocket) -> None:
        origin = websocket.headers.get("origin")
        allowed_origins = {
            f"http://{websocket.headers.get('host')}",
            f"https://{websocket.headers.get('host')}",
        }
        if app_settings.public_origin:
            allowed_origins.add(app_settings.public_origin)
        if origin and origin.rstrip("/") not in allowed_origins:
            await websocket.close(code=1008)
            return
        await websocket_manager.connect(websocket)
        try:
            await websocket.send_json(await reception.snapshot())
            while True:
                message = await websocket.receive()
                if message["type"] == "websocket.disconnect":
                    break
                camera = app.state.camera
                if message.get("bytes") is not None:
                    data = message["bytes"]
                    if not (camera and camera.browser and websocket_manager.is_display(websocket)):
                        await websocket.close(code=1008)
                        break
                    if not 0 < len(data) <= 192 * 1024:
                        await websocket.close(code=1009)
                        break
                    if reception.camera_processing_allowed():
                        camera.browser.offer(data)
                    del data, message
                    await websocket.send_json({"type": "camera_ack", "status": camera.status()["status"]})
                    continue
                raw_payload = message["text"]
                if not raw_payload.strip():
                    logger.debug("[WEBSOCKET] Ignoring empty client message")
                    continue
                try:
                    payload = json.loads(raw_payload)
                except json.JSONDecodeError:
                    logger.warning("[WEBSOCKET] Ignoring invalid JSON from client")
                    continue
                if not isinstance(payload, dict):
                    continue
                message_type = payload.get("type")
                if message_type == "display_ready":
                    owner = await websocket_manager.claim_display(websocket)
                    role_payload: dict[str, Any] = {
                        "type": "display_role",
                        "active": owner,
                    }
                    if owner and camera:
                        camera.select_browser(payload.get("camera") == "browser")
                        if camera.browser:
                            role_payload["camera"] = "browser"
                    # Preserve the original protocol shape for the default
                    # language while restoring a non-Japanese selection after
                    # a main-display reconnect.
                    if display_language["value"] != "ja":
                        role_payload["language"] = display_language["value"]
                    await websocket.send_json(role_payload)
                elif message_type == "display_language_changed":
                    language = normalize_touch_language(payload.get("language"))
                    display_language["value"] = language
                    await websocket_manager.broadcast(
                        {"type": "display_language_changed", "language": language}
                    )
                elif message_type == "question_capability":
                    available = payload.get("available") is True
                    microphone_label = payload.get("microphone_label")
                    if isinstance(microphone_label, str):
                        microphone_label = " ".join(microphone_label.split())[:120]
                    else:
                        microphone_label = ""
                    updated = await websocket_manager.set_question_capability(
                        websocket, available
                    )
                    if updated:
                        logger.info(
                            "[MICROPHONE] Browser input: %s",
                            microphone_label or "default",
                        )
                        await reception.question_capability_changed(available)
                    await websocket.send_json(
                        {"type": "question_capability", "available": available and updated}
                    )
                elif message_type == "assistance_requested":
                    accepted = False
                    if websocket_manager.is_display(websocket):
                        accepted = await reception.start_assistance_prompt()
                    if not accepted:
                        await websocket.send_json({"type": "assistance_prompt_rejected"})
                elif message_type == "assistance_capability":
                    if websocket_manager.is_display(websocket):
                        microphone_label = payload.get("microphone_label")
                        if not isinstance(microphone_label, str):
                            microphone_label = ""
                        logger.info(
                            "[ASSISTANCE] Browser microphone: %s%s",
                            "available" if payload.get("available") is True else "unavailable",
                            f" ({' '.join(microphone_label.split())[:120]})"
                            if microphone_label else "",
                        )
                elif message_type == "assistance_metrics":
                    metrics = (
                        payload.get("level"),
                        payload.get("threshold"),
                        payload.get("speech_band_ratio"),
                        payload.get("zero_crossing_rate"),
                    )
                    if websocket_manager.is_display(websocket) and all(
                        isinstance(value, (int, float)) for value in metrics
                    ):
                        logger.info(
                            "[ASSISTANCE] level=%.4f threshold=%.4f band=%.3f zcr=%.3f calibrated=%s",
                            *metrics,
                            payload.get("calibrated") is True,
                        )
                elif message_type == "greeting_finished":
                    greeting_id = payload.get("greeting_id")
                    if websocket_manager.is_display(websocket) and isinstance(greeting_id, str) and greeting_id:
                        await reception.finish(greeting_id)
                elif message_type == "speech_started":
                    session_id = payload.get("question_session_id")
                    question_id = payload.get("question_id")
                    vad_metrics = (
                        payload.get("vad_level"),
                        payload.get("vad_threshold"),
                        payload.get("vad_noise_floor"),
                    )
                    if all(isinstance(value, (int, float)) for value in vad_metrics):
                        logger.info(
                            "[VAD] Speech candidate: level=%.4f threshold=%.4f noise_floor=%.4f",
                            *vad_metrics,
                        )
                    if (
                        websocket_manager.is_display(websocket)
                        and isinstance(session_id, str)
                        and isinstance(question_id, str)
                    ):
                        try:
                            await reception.start_question(session_id, question_id)
                        except QuestionConflictError:
                            logger.warning("[QUESTION] Ignoring stale speech_started")
                elif message_type == "speech_discarded":
                    session_id = payload.get("question_session_id")
                    question_id = payload.get("question_id")
                    if (
                        websocket_manager.is_display(websocket)
                        and isinstance(session_id, str)
                        and isinstance(question_id, str)
                    ):
                        await reception.discard_question(session_id, question_id)
                elif message_type == "answer_finished":
                    session_id = payload.get("question_session_id")
                    question_id = payload.get("question_id")
                    if (
                        websocket_manager.is_display(websocket)
                        and isinstance(session_id, str)
                        and isinstance(question_id, str)
                    ):
                        await reception.finish_answer(session_id, question_id)
                elif message_type == "question_error":
                    session_id = payload.get("question_session_id")
                    question_id = payload.get("question_id")
                    if (
                        websocket_manager.is_display(websocket)
                        and isinstance(session_id, str)
                        and isinstance(question_id, str)
                    ):
                        await reception.fail_question(session_id, question_id)
                elif message_type == "ping":
                    await websocket.send_json({"type": "pong"})
        except WebSocketDisconnect:
            pass
        except Exception:
            logger.exception("[WEBSOCKET] Connection handler failed")
        finally:
            was_display = websocket_manager.is_display(websocket)
            await websocket_manager.disconnect(websocket)
            if app.state.camera and not websocket_manager.display_ready():
                app.state.camera.select_browser(False)
            if was_display:
                await reception.abort_active()

    @app.post("/api/questions/{session_id}/{question_id}")
    async def submit_question(
        session_id: str,
        question_id: str,
        request: Request,
        duration_ms: int = Query(ge=0),
    ) -> dict[str, Any]:
        if not app_settings.question_enabled:
            raise HTTPException(status_code=404, detail="Not found")
        if not _valid_question_token(session_id) or not _valid_question_token(question_id):
            raise HTTPException(status_code=400, detail="Invalid question identifier")
        if duration_ms < app_settings.vad_min_speech_ms:
            await reception.discard_question(session_id, question_id)
            raise HTTPException(status_code=422, detail="Speech was too short")
        if duration_ms > int(app_settings.question_recording_max_seconds * 1000) + 1000:
            raise HTTPException(status_code=413, detail="Recording was too long")
        content_type = request.headers.get("content-type", "").split(";", 1)[0].lower()
        if not content_type.startswith("audio/"):
            raise HTTPException(status_code=415, detail="An audio content type is required")
        declared_length = request.headers.get("content-length")
        if declared_length:
            try:
                if int(declared_length) > app_settings.question_audio_max_bytes:
                    raise HTTPException(status_code=413, detail="Audio is too large")
            except ValueError as exc:
                raise HTTPException(status_code=400, detail="Invalid content length") from exc
        audio = await request.body()
        if not audio or len(audio) > app_settings.question_audio_max_bytes:
            raise HTTPException(status_code=413, detail="Audio is empty or too large")
        try:
            result = await reception.process_question_audio(session_id, question_id, audio)
        except QuestionConflictError as exc:
            raise HTTPException(status_code=409, detail="Question is no longer active") from exc
        audio_data = result.pop("audio")
        result["audio_base64"] = (
            base64.b64encode(audio_data).decode("ascii") if audio_data else None
        )
        return result

    def require_debug_mode() -> None:
        if not app_settings.debug_mode:
            raise HTTPException(status_code=404, detail="Not found")

    async def dispatch_debug_event(event: dict[str, Any]) -> dict[str, Any]:
        started = await reception.start_debug_event(event)
        if started is None:
            raise HTTPException(status_code=409, detail="接客中、または接客画面の「接客を開始」が押されていません")
        return {"accepted": True, "event": started}

    @app.post("/api/debug/new-customer")
    async def debug_new_customer() -> dict[str, Any]:
        require_debug_mode()
        return await dispatch_debug_event(
            {
                "type": "customer_detected",
                "customer_type": "new",
                "customer_id": "debug_customer_000001",
                "visit_count": 1,
                "days_since_last_visit": None,
                "discount_eligible": False,
                "message": build_greeting_message("new", None, False, app_settings.discount_valid_days),
            }
        )

    @app.post("/api/debug/returning-customer")
    async def debug_returning_customer(
        days_since_last_visit: int = Query(default=10, ge=0, le=36500),
        visit_count: int = Query(default=2, ge=2),
    ) -> dict[str, Any]:
        require_debug_mode()
        discount_eligible = days_since_last_visit <= app_settings.discount_valid_days
        return await dispatch_debug_event(
            {
                "type": "customer_detected",
                "customer_type": "returning",
                "customer_id": "debug_customer_000001",
                "visit_count": visit_count,
                "days_since_last_visit": days_since_last_visit,
                "discount_eligible": discount_eligible,
                "message": build_greeting_message(
                    "returning",
                    days_since_last_visit,
                    discount_eligible,
                    app_settings.discount_valid_days,
                ),
            }
        )

    @app.post("/api/debug/finish-greeting")
    async def debug_finish_greeting() -> dict[str, Any]:
        require_debug_mode()
        finished = await reception.finish()
        return {"finished": finished, "state": (await reception.snapshot())["state"]}

    @app.post("/api/debug/question-answer")
    async def debug_question_answer(
        text: str = Query(min_length=1, max_length=200),
        discount_eligible: bool = Query(default=False),
        allow_gemini: bool = Query(default=False),
    ) -> dict[str, Any]:
        require_debug_mode()
        result = await question_answers.answer(
            text,
            QuestionContext(discount_eligible, 10 if discount_eligible else 61),
            gemini_requests_used=(
                0 if allow_gemini else app_settings.gemini_max_requests_per_session
            ),
            force_gemini=allow_gemini,
        )
        return {
            "answer": result.text,
            "answer_source": result.source,
            "gemini_requested": result.gemini_attempted,
        }

    @app.get("/api/debug/ui.js", include_in_schema=False)
    async def debug_script() -> FileResponse:
        require_debug_mode()
        return FileResponse(app_settings.static_dir / "debug.js", media_type="text/javascript")

    @app.get("/api/debug/health", include_in_schema=False)
    async def debug_health() -> dict[str, Any]:
        require_debug_mode()
        return await health()

    @app.get("/debug", include_in_schema=False)
    async def debug_page() -> FileResponse:
        require_debug_mode()
        return FileResponse(Path(__file__).parent / "debug.html")

    @app.middleware("http")
    async def same_origin_mutations(request: Request, call_next):
        origin = request.headers.get("origin")
        allowed_origins = {str(request.base_url).rstrip("/")}
        if app_settings.public_origin:
            allowed_origins.add(app_settings.public_origin)
        if request.method == "POST" and origin and origin.rstrip("/") not in allowed_origins:
            from fastapi.responses import JSONResponse
            return JSONResponse({"detail": "Origin not allowed"}, status_code=403)
        response = await call_next(request)
        if (request.url.path.startswith("/static/optimized/")
                and request.url.path.endswith((".webp", ".mp3", ".mp4"))
                and response.status_code in (200, 206, 304)):
            if request.url.path.endswith(".webp"):
                response.headers["Content-Type"] = "image/webp"
            response.headers["Cache-Control"] = "private, max-age=31536000, immutable"
        elif (request.url.path.startswith("/static/videos/")
              and request.url.path.endswith(".mp4") and request.query_params.get("rev")
              and response.status_code in (200, 206, 304)):
            response.headers["Cache-Control"] = "private, max-age=86400"
        return response

    return app


def _valid_question_token(value: str) -> bool:
    return 1 <= len(value) <= 64 and all(
        character.isalnum() or character in {"-", "_"} for character in value
    )


app = create_app()
