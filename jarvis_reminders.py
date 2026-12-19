"""Persistent local timers & reminders with offline spoken alerts for J.A.R.V.I.S."""

from __future__ import annotations

from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timedelta
import io
import logging
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import threading
import time
from typing import Any, Callable, List, Optional

from openjarvis.core.registry import ToolRegistry
from openjarvis.core.types import ToolResult
from openjarvis.tools._stubs import BaseTool, ToolSpec

logger = logging.getLogger(__name__)
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000) if sys.platform == "win32" else 0

_DEFAULT_DB = Path.home() / ".openjarvis" / "reminders.db"


@dataclass(frozen=True)
class ReminderItem:
    id: int
    message: str
    due_epoch: float
    fired: bool


class ReminderStore:
    """Thread-safe SQLite store for timers and reminders."""

    def __init__(self, db_path: Path = _DEFAULT_DB) -> None:
        self._db_path = db_path
        self._lock = threading.Lock()
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        with closing(self._connect()) as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS reminders (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    message TEXT NOT NULL,
                    due_epoch REAL NOT NULL,
                    fired INTEGER NOT NULL DEFAULT 0,
                    created_epoch REAL NOT NULL
                )
                """
            )
            conn.commit()

    def _connect(self) -> sqlite3.Connection:
        return sqlite3.connect(str(self._db_path), timeout=5.0)

    def add(self, message: str, due_epoch: float) -> ReminderItem:
        now = time.time()
        with self._lock, closing(self._connect()) as conn:
            cur = conn.execute(
                "INSERT INTO reminders (message, due_epoch, fired, created_epoch) VALUES (?, ?, 0, ?)",
                (message.strip(), float(due_epoch), now),
            )
            conn.commit()
            rid = int(cur.lastrowid or 0)
        return ReminderItem(id=rid, message=message.strip(), due_epoch=float(due_epoch), fired=False)

    def list_pending(self) -> List[ReminderItem]:
        with self._lock, closing(self._connect()) as conn:
            rows = conn.execute(
                "SELECT id, message, due_epoch, fired FROM reminders WHERE fired = 0 ORDER BY due_epoch ASC"
            ).fetchall()
        return [ReminderItem(id=int(r[0]), message=str(r[1]), due_epoch=float(r[2]), fired=bool(r[3])) for r in rows]

    def cancel(self, identifier: str) -> int:
        ident = identifier.strip()
        with self._lock, closing(self._connect()) as conn:
            if ident.lower() == "all":
                cur = conn.execute("UPDATE reminders SET fired = 1 WHERE fired = 0")
                conn.commit()
                return int(cur.rowcount)
            if ident.isdigit():
                cur = conn.execute("UPDATE reminders SET fired = 1 WHERE id = ? AND fired = 0", (int(ident),))
                conn.commit()
                return int(cur.rowcount)
            cur = conn.execute(
                "UPDATE reminders SET fired = 1 WHERE fired = 0 AND LOWER(message) LIKE ?",
                (f"%{ident.lower()}%",),
            )
            conn.commit()
            return int(cur.rowcount)

    def pop_due(self, now_epoch: Optional[float] = None) -> List[ReminderItem]:
        now = time.time() if now_epoch is None else float(now_epoch)
        with self._lock, closing(self._connect()) as conn:
            rows = conn.execute(
                "SELECT id, message, due_epoch FROM reminders WHERE fired = 0 AND due_epoch <= ? ORDER BY due_epoch ASC",
                (now,),
            ).fetchall()
            if rows:
                ids = [(int(r[0]),) for r in rows]
                conn.executemany("UPDATE reminders SET fired = 1 WHERE id = ?", ids)
                conn.commit()
        return [ReminderItem(id=int(r[0]), message=str(r[1]), due_epoch=float(r[2]), fired=True) for r in rows]


_store_lock = threading.Lock()
_default_store: Optional[ReminderStore] = None


def get_reminder_store() -> ReminderStore:
    global _default_store
    with _store_lock:
        if _default_store is None:
            _default_store = ReminderStore()
        return _default_store


def parse_at_time(at_time: str) -> float:
    """Parse 'HH:MM' or 'H:MM AM/PM' into next matching epoch timestamp."""
    raw = at_time.strip().upper()
    m = re.match(r"^(\d{1,2})(?::(\d{2}))?\s*(AM|PM)?$", raw)
    if not m:
        raise ValueError(f"Unrecognized time '{at_time}'. Use e.g. '14:30' or '2:30 PM'.")
    hour = int(m.group(1))
    minute = int(m.group(2) or "0")
    ampm = m.group(3)
    if ampm == "PM" and hour < 12:
        hour += 12
    elif ampm == "AM" and hour == 12:
        hour = 0
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise ValueError(f"Time out of range: '{at_time}'.")
    now = datetime.now()
    target = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if target <= now:
        target += timedelta(days=1)
    return target.timestamp()


def _format_due(due_epoch: float) -> str:
    return datetime.fromtimestamp(due_epoch).strftime("%I:%M %p").lstrip("0")


_tts_lock = threading.Lock()
_kokoro_backend: Any = None


def _get_kokoro_backend() -> Any:
    """Lazily initialize and cache the local Kokoro TTS backend."""
    global _kokoro_backend
    with _tts_lock:
        if _kokoro_backend is None:
            from openjarvis.speech._tts_discovery import get_tts_backend

            _kokoro_backend = get_tts_backend("kokoro")
        return _kokoro_backend


def _resolve_tts_voice_and_speed() -> tuple[str, float]:
    """Read configured Kokoro voice ID and speed from OpenJarvis config."""
    try:
        from openjarvis.core.config import load_config

        speech = load_config().speech
        voice = (getattr(speech, "voice_id", "") or "bm_george").strip() or "bm_george"
        speed = float(getattr(speech, "voice_speed", 1.05) or 1.05)
        return voice, max(0.5, min(2.0, speed))
    except Exception:
        return "bm_george", 1.05


def speak_offline_alert(text: str, *, voice_id: str = "", speed: float = 0.0) -> str:
    """Speak a due reminder offline via local Kokoro TTS (WAV decode) or Windows SpeechSynthesizer.

    Returns the backend name used (``'kokoro'``, ``'sapi'``, or ``''``).
    """
    clean = re.sub(r"[\r\n]+", " ", text).strip()
    if not clean:
        return ""
    try:
        import sounddevice as sd
        import soundfile as sf

        backend = _get_kokoro_backend()
        if backend is not None and hasattr(backend, "synthesize"):
            cfg_voice, cfg_speed = _resolve_tts_voice_and_speed()
            use_voice = voice_id.strip() or cfg_voice
            use_speed = speed if speed > 0.0 else cfg_speed
            res = backend.synthesize(clean, voice_id=use_voice, speed=use_speed)
            audio = getattr(res, "audio", None)
            if isinstance(audio, (bytes, bytearray)) and len(audio) > 0:
                samples, sr = sf.read(io.BytesIO(audio), dtype="float32")
                if len(samples) > 0:
                    sd.play(samples, int(sr), blocking=True)
                    return "kokoro"
            elif audio is not None and len(audio) > 0:
                sr = int(getattr(res, "sample_rate", 24000) or 24000)
                sd.play(audio, sr, blocking=True)
                return "kokoro"
    except Exception:
        logger.debug("Kokoro offline TTS failed; falling back to Windows SpeechSynthesizer", exc_info=True)

    if sys.platform == "win32":
        try:
            subprocess.run(
                [
                    "powershell",
                    "-NoProfile",
                    "-Command",
                    "Add-Type -AssemblyName System.Speech; $s = New-Object System.Speech.Synthesis.SpeechSynthesizer; $s.Speak($env:JARVIS_SPEAK_TEXT)",
                ],
                env={**os.environ, "JARVIS_SPEAK_TEXT": clean},
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=15,
                creationflags=_NO_WINDOW,
            )
            return "sapi"
        except Exception:
            logger.debug("Offline reminder TTS failed", exc_info=True)
    return ""


class ReminderScheduler:
    """Background 1s polling scheduler invoking *on_due* when reminders expire."""

    def __init__(self, store: ReminderStore, on_due: Callable[[ReminderItem], None]) -> None:
        self._store = store
        self._on_due = on_due
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="jarvis-reminders", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=2.0)

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                for item in self._store.pop_due():
                    try:
                        self._on_due(item)
                    except Exception:
                        logger.exception("Reminder callback failed for id=%s", item.id)
            except Exception:
                logger.debug("Reminder poll failed", exc_info=True)
            self._stop.wait(1.0)


@ToolRegistry.register("reminder_set")
class ReminderSetTool(BaseTool):
    """Set a countdown timer or scheduled reminder with spoken alert."""

    tool_id = "reminder_set"
    is_local = True

    @property
    def spec(self) -> ToolSpec:
        return ToolSpec(
            name="reminder_set",
            description=(
                "Set a spoken timer or reminder (e.g. delay_seconds=300 for 5 minutes, "
                "or at_time='6:30 PM'). Alerts with a chime, HUD caption, and voice even in standby."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "message": {
                        "type": "string",
                        "description": "What to remind the user about (e.g. 'Check the oven', 'Timer finished').",
                    },
                    "delay_seconds": {
                        "type": "integer",
                        "description": "Seconds from now until the alert fires (e.g. 60 for 1 minute).",
                    },
                    "at_time": {
                        "type": "string",
                        "description": "Optional clock time such as '14:30' or '6:30 PM'.",
                    },
                },
                "required": ["message"],
            },
            category="system",
        )

    def execute(self, **params: Any) -> ToolResult:
        msg = str(params.get("message") or "Reminder").strip()
        raw_delay = params.get("delay_seconds")
        at_time = str(params.get("at_time") or "").strip()
        try:
            if raw_delay is not None:
                sec = max(1, int(raw_delay))
                due = time.time() + sec
            elif at_time:
                due = parse_at_time(at_time)
            else:
                return ToolResult(
                    tool_name="reminder_set",
                    content="Provide either 'delay_seconds' or 'at_time'.",
                    success=False,
                )
            item = get_reminder_store().add(msg, due)
            return ToolResult(
                tool_name="reminder_set",
                content=f"Scheduled reminder #{item.id}: '{item.message}' for {_format_due(item.due_epoch)}.",
                success=True,
                metadata={"id": item.id, "due_epoch": item.due_epoch},
            )
        except Exception as exc:
            return ToolResult(tool_name="reminder_set", content=f"Reminder error: {exc}", success=False)


@ToolRegistry.register("reminder_list")
class ReminderListTool(BaseTool):
    """List pending timers and reminders."""

    tool_id = "reminder_list"
    is_local = True

    @property
    def spec(self) -> ToolSpec:
        return ToolSpec(
            name="reminder_list",
            description="List all active upcoming timers and reminders.",
            parameters={"type": "object", "properties": {}},
            category="system",
        )

    def execute(self, **params: Any) -> ToolResult:
        items = get_reminder_store().list_pending()
        if not items:
            return ToolResult(tool_name="reminder_list", content="No active reminders or timers.", success=True)
        lines = [f"#{it.id}: {it.message} at {_format_due(it.due_epoch)}" for it in items]
        return ToolResult(tool_name="reminder_list", content="; ".join(lines), success=True)


@ToolRegistry.register("reminder_cancel")
class ReminderCancelTool(BaseTool):
    """Cancel a pending timer or reminder by ID, keyword, or 'all'."""

    tool_id = "reminder_cancel"
    is_local = True

    @property
    def spec(self) -> ToolSpec:
        return ToolSpec(
            name="reminder_cancel",
            description="Cancel an active reminder/timer by ID, matching message keyword, or 'all'.",
            parameters={
                "type": "object",
                "properties": {
                    "target": {
                        "type": "string",
                        "description": "Reminder ID (e.g. '2'), keyword, or 'all'.",
                    },
                },
                "required": ["target"],
            },
            category="system",
        )

    def execute(self, **params: Any) -> ToolResult:
        target = str(params.get("target") or "").strip()
        if not target:
            return ToolResult(tool_name="reminder_cancel", content="Specify an ID, keyword, or 'all'.", success=False)
        count = get_reminder_store().cancel(target)
        return ToolResult(
            tool_name="reminder_cancel",
            content=f"Cancelled {count} reminder(s)." if count else f"No pending reminders matched '{target}'.",
            success=count > 0,
        )


__all__ = [
    "ReminderCancelTool",
    "ReminderItem",
    "ReminderListTool",
    "ReminderScheduler",
    "ReminderSetTool",
    "ReminderStore",
    "get_reminder_store",
    "parse_at_time",
    "speak_offline_alert",
]
