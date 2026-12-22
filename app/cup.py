"""One pickup sensor. State is transient and never linked to a visitor."""
import asyncio
import logging
import time
from contextlib import suppress

from .reception import QuestionConflictError

logger = logging.getLogger(__name__)


class CupMonitor:
    def __init__(self, reception, language, delay):
        self.reception = reception
        self.language = language
        self.delay = delay
        self.lock = asyncio.Lock()
        self.present = False
        self.task = None
        self.playing = None

    async def update(self, present: bool):
        async with self.lock:
            changed = present != self.present
            if changed:
                self.present = present
                if present:
                    self.task = asyncio.create_task(self._wait())
                else:
                    await self.close()
                    if self.playing:
                        await self.reception.fail_question(*self.playing, reason="cup_collected")
                        self.playing = None
            return {"present": present, "changed": changed,
                    "delay_seconds": self.delay,
                    "display_ready": self.reception.websocket_manager.display_ready()}

    async def close(self):
        if self.task:
            self.task.cancel()
            with suppress(asyncio.CancelledError):
                await self.task
            self.task = None

    async def _wait(self):
        await asyncio.sleep(self.delay)
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            async with self.lock:
                if not self.present:
                    return
                try:
                    result = await self.reception.announce_cup(self.language())
                    self.playing = (result["question_session_id"], result["question_id"])
                    logger.info("[CUP] Pickup reminder started")
                    return
                except QuestionConflictError:
                    pass  # Never interrupt a visitor or replace a queued question.
                except Exception:
                    logger.exception("[CUP] Could not start reminder")
                    return
            await asyncio.sleep(0.5)
        logger.info("[CUP] Reminder expired while busy or disconnected")
