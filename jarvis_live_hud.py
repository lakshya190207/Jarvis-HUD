"""Real-time Gemini Live + PySide6 floating holographic HUD for J.A.R.V.I.S."""

from __future__ import annotations

import argparse
import asyncio
from collections import deque
import ctypes
import io
import json
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import re
import shutil
import sys
import threading
import time
from typing import Any, Dict, List, Optional, Tuple
import wave

from google import genai
from google.genai import types as genai_types
import numpy as np
from PySide6.QtCore import QBuffer, QIODevice, QObject, Qt, Signal
from PySide6.QtWidgets import QApplication, QInputDialog, QLineEdit, QMessageBox
import sounddevice as sd

from openjarvis.cli._tool_names import resolve_tool_names
from openjarvis.cli.ask import _build_tools, _get_memory_backend
from openjarvis.core.config import load_config
from openjarvis.core.events import EventBus
from openjarvis.core.types import ToolCall
from openjarvis.engine.cloud import _convert_tools_to_google
from openjarvis.memory import build_memory_service, publish_completed_exchange
from openjarvis.prompt.builder import SystemPromptBuilder
from openjarvis.security import setup_security
from openjarvis.speech._discovery import get_speech_backend
from openjarvis.speech.voice_io import _rms
from openjarvis.tools._stubs import ToolExecutor

from jarvis_audio_wake import SileroVADStream, SpeechAGC, StreamingWakeDetector
from jarvis_hud import HudBridge, JarvisHudWindow, register_hud_web_scheme
from jarvis_reminders import ReminderItem, ReminderScheduler, get_reminder_store, speak_offline_alert
from jarvis_screen_control import (
    ScreenFrame,
    capture_screen,
    register_click_pulse,
    register_hud_guard,
    register_screen_grabber,
    register_screen_watch_toggle,
)
from jarvis_system_control import register_clipboard_bridge
from jarvis_web_media import close_browser
from jarvis_voice_loop import (
    extract_wake_command,
    is_exit_command,
    is_sleep_command,
)

logger = logging.getLogger(__name__)

_DEFAULT_LIVE_MODELS = (
    "gemini-4-live",
    "gemini-3.8-live",
    "gemini-3.1-flash-live-preview",
)
_INPUT_RATE = 16000
_INPUT_CHUNK = 512  # 32 ms
_OUTPUT_RATE = 24000
_OUTPUT_CHUNK = 480  # 20 ms


def _wav_to_pcm16k(wav_bytes: bytes) -> bytes:
    """Extract 16 kHz mono int16 PCM from a recorded WAV buffer."""
    with wave.open(io.BytesIO(wav_bytes), "rb") as wf:
        sr = wf.getframerate()
        nch = wf.getnchannels()
        raw = wf.readframes(wf.getnframes())
    if sr == _INPUT_RATE and nch == 1:
        return raw
    pcm = np.frombuffer(raw, dtype=np.int16).astype(np.float32)
    if nch > 1:
        pcm = pcm.reshape(-1, nch).mean(axis=1)
    if sr != _INPUT_RATE and pcm.size > 0:
        n_out = max(1, int(len(pcm) * _INPUT_RATE / sr))
        pcm = np.interp(
            np.linspace(0, len(pcm) - 1, n_out),
            np.arange(len(pcm)),
            pcm,
        )
    return np.clip(pcm, -32768, 32767).astype(np.int16).tobytes()


def _parse_env_file(env_path: Path) -> Dict[str, str]:
    """Minimal stdlib .env parser (comments, optional export prefix, quoted values)."""
    parsed: Dict[str, str] = {}
    try:
        if not env_path.is_file():
            return parsed
        for raw_line in env_path.read_text(encoding="utf-8", errors="ignore").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#"):
                continue
            if line.lower().startswith("export "):
                line = line[7:].strip()
            if "=" not in line:
                continue
            k, v = line.split("=", 1)
            k = k.strip()
            v = v.strip()
            if len(v) >= 2 and v[0] == v[-1] and v[0] in ('"', "'"):
                v = v[1:-1]
            if k:
                parsed[k] = v
    except Exception:
        pass
    return parsed


def load_gemini_key(extra_env_paths: Tuple[Path, ...] = ()) -> str:
    """Resolve GEMINI_API_KEY from process env, .env files, or Windows User registry."""
    key = (os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY") or "").strip()
    if key:
        return key

    candidates = list(extra_env_paths) + [
        Path(__file__).resolve().parent / ".env",
        Path.home() / ".openjarvis" / ".env",
    ]
    for env_path in candidates:
        vals = _parse_env_file(env_path)
        for name in ("GEMINI_API_KEY", "GOOGLE_API_KEY"):
            val = vals.get(name, "").strip()
            if val and "your_gemini_api_key" not in val.lower():
                os.environ[name] = val
                return val

    if sys.platform == "win32":
        try:
            import winreg

            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment") as reg_key:
                for name in ("GEMINI_API_KEY", "GOOGLE_API_KEY"):
                    try:
                        val, _ = winreg.QueryValueEx(reg_key, name)
                        val_str = str(val or "").strip()
                        if val_str:
                            os.environ[name] = val_str
                            return val_str
                    except OSError:
                        continue
        except Exception:
            pass
    return ""


_read_gemini_key = load_gemini_key


def _seed_user_config_dir(target_dir: Optional[Path] = None, source_dir: Optional[Path] = None) -> None:
    """Seed default config.toml and SOUL.md into ~/.openjarvis on first run without overwriting."""
    dst_dir = target_dir if target_dir is not None else (Path.home() / ".openjarvis")
    src_dir = source_dir if source_dir is not None else Path(__file__).resolve().parent
    dst_dir.mkdir(parents=True, exist_ok=True)
    for fname in ("config.toml", "SOUL.md"):
        src_file = src_dir / fname
        dst_file = dst_dir / fname
        if src_file.is_file() and not dst_file.exists():
            try:
                shutil.copy2(src_file, dst_file)
            except OSError:
                logger.debug("Could not seed %s into %s", fname, dst_dir, exc_info=True)


def _save_api_key_to_env(key: str, env_path: Optional[Path] = None) -> Path:
    """Persist GEMINI_API_KEY cleanly to ~/.openjarvis/.env (never logs key value)."""
    target = env_path if env_path is not None else (Path.home() / ".openjarvis" / ".env")
    target.parent.mkdir(parents=True, exist_ok=True)
    lines: List[str] = []
    if target.is_file():
        for raw in target.read_text(encoding="utf-8", errors="ignore").splitlines():
            if raw.strip().startswith("GEMINI_API_KEY="):
                continue
            lines.append(raw)
    lines.append(f"GEMINI_API_KEY={key.strip()}")
    target.write_text("\n".join(lines) + "\n", encoding="utf-8")
    os.environ["GEMINI_API_KEY"] = key.strip()
    return target


def _configure_runtime_io() -> None:
    """Ensure pythonw headless execution has safe stdio and rotating file logs."""
    os.environ.setdefault("HF_HUB_DISABLE_SYMLINKS_WARNING", "1")
    log_dir = os.path.join(os.path.expanduser("~"), ".openjarvis")
    os.makedirs(log_dir, exist_ok=True)
    log_path = os.path.join(log_dir, "jarvis_hud.log")
    if sys.stdout is None:
        sys.stdout = open(os.devnull, "w", encoding="utf-8", errors="ignore")
    if sys.stderr is None:
        sys.stderr = open(log_path, "a", encoding="utf-8", errors="ignore")
    root_logger = logging.getLogger()
    if not any(isinstance(h, RotatingFileHandler) for h in root_logger.handlers):
        handler = RotatingFileHandler(
            log_path, maxBytes=1024 * 1024, backupCount=2, encoding="utf-8"
        )
        handler.setFormatter(
            logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s")
        )
        root_logger.addHandler(handler)
        root_logger.setLevel(logging.INFO)


def _acquire_single_instance_mutex() -> Optional[int]:
    """Return a Win32 mutex handle or None if another HUD instance is active."""
    if sys.platform != "win32":
        return 1
    try:
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.CreateMutexW(None, False, "Local\\OpenJarvisHudSingleton")
        if not handle:
            return 1
        if kernel32.GetLastError() == 183:  # ERROR_ALREADY_EXISTS
            kernel32.CloseHandle(handle)
            return None
        return int(handle)
    except Exception:
        return 1


def _sanitize_google_schema(schema: Any) -> Any:
    """Strip JSON-Schema keywords unsupported by Gemini Live (e.g. anyOf/oneOf)."""
    if isinstance(schema, dict):
        return {
            k: _sanitize_google_schema(v)
            for k, v in schema.items()
            if k not in ("anyOf", "oneOf", "allOf", "$schema", "additionalProperties")
        }
    if isinstance(schema, list):
        return [_sanitize_google_schema(item) for item in schema]
    return schema


def compute_spectrum_bands(pcm_bytes: bytes, n_bands: int = 24) -> List[float]:
    """Compute log-scaled FFT magnitude bands in [0.0, 1.0] from 16-bit PCM."""
    if len(pcm_bytes) < 64:
        return [0.0] * n_bands
    samples = np.frombuffer(pcm_bytes, dtype=np.int16).astype(np.float32) / 32768.0
    if samples.size < 32:
        return [0.0] * n_bands
    windowed = samples * np.hanning(samples.size)
    mag = np.abs(np.fft.rfft(windowed))
    # Focus on voice spectrum bins (skip DC, cap upper tail)
    useful = mag[1 : max(n_bands + 1, min(mag.size, mag.size // 2))]
    if useful.size < n_bands:
        useful = np.pad(useful, (0, n_bands - useful.size))
    chunks = np.array_split(useful, n_bands)
    raw = np.array([float(c.mean()) for c in chunks], dtype=np.float32)
    scaled = np.log1p(raw * 3.2) / 2.6
    return [float(max(0.0, min(1.0, val))) for val in scaled]


def generate_chime_pcm(kind: str = "wake") -> bytes:
    """Synthesize subtle futuristic 24kHz PCM chime tones."""
    sr = _OUTPUT_RATE
    if kind == "wake":
        notes = [(587.33, 0.065, 0.14), (880.0, 0.095, 0.16)]
    elif kind == "sleep":
        notes = [(659.25, 0.065, 0.12), (440.0, 0.10, 0.12)]
    else:  # confirm
        notes = [(783.99, 0.055, 0.15), (783.99, 0.075, 0.15)]

    segments = []
    for freq, dur, amp in notes:
        t = np.linspace(0.0, dur, int(sr * dur), endpoint=False, dtype=np.float32)
        env = np.sin(np.pi * t / dur) ** 1.4
        wave = (np.sin(2.0 * np.pi * freq * t) + 0.3 * np.sin(4.0 * np.pi * freq * t)) * env * amp
        segments.append((np.clip(wave, -1.0, 1.0) * 32767.0).astype(np.int16))
        if kind == "confirm":
            segments.append(np.zeros(int(sr * 0.035), dtype=np.int16))
    return np.concatenate(segments).tobytes()


class PcmPlaybackStream:
    """Callback-driven 24kHz PCM ring buffer with instant <20ms barge-in clear."""

    def __init__(
        self,
        *,
        on_level: Optional[Any] = None,
        on_spectrum: Optional[Any] = None,
        on_idle: Optional[Any] = None,
    ) -> None:
        self._buf = bytearray()
        self._lock = threading.Lock()
        self._on_level = on_level
        self._on_spectrum = on_spectrum
        self._on_idle = on_idle
        self._last_spec_ts = 0.0
        self.current_rms: float = 0.0
        self.is_playing: bool = False
        self._stream: Optional[sd.RawOutputStream] = None

    def start(self) -> None:
        if self._stream is not None:
            return
        self._stream = sd.RawOutputStream(
            samplerate=_OUTPUT_RATE,
            channels=1,
            dtype="int16",
            blocksize=_OUTPUT_CHUNK,
            callback=self._callback,
        )
        self._stream.start()

    def _callback(self, outdata, frames: int, _time_info, _status) -> None:
        needed = frames * 2
        with self._lock:
            was_playing = self.is_playing
            avail = len(self._buf)
            if avail >= needed:
                chunk = bytes(self._buf[:needed])
                del self._buf[:needed]
                self.is_playing = True
            elif avail > 0:
                chunk = bytes(self._buf) + (b"\x00" * (needed - avail))
                self._buf.clear()
                self.is_playing = True
            else:
                chunk = b"\x00" * needed
                self.is_playing = False
            now_playing = self.is_playing

        outdata[:] = chunk
        amp = _rms(chunk) if now_playing else 0.0
        self.current_rms = amp
        if now_playing:
            if self._on_level is not None:
                self._on_level(min(1.0, amp / 3000.0))
            now = time.monotonic()
            if self._on_spectrum is not None and (now - self._last_spec_ts) >= 0.032:
                self._last_spec_ts = now
                self._on_spectrum(compute_spectrum_bands(chunk))
        elif was_playing and self._on_idle is not None:
            self._on_idle()

    def enqueue(self, pcm_bytes: bytes) -> None:
        if not pcm_bytes:
            return
        with self._lock:
            self._buf.extend(pcm_bytes)
            self.is_playing = True

    def clear(self) -> None:
        with self._lock:
            self._buf.clear()
            self.is_playing = False
            self.current_rms = 0.0

    def close(self) -> None:
        self.clear()
        if self._stream is not None:
            try:
                self._stream.stop()
                self._stream.close()
            except Exception:
                pass
            self._stream = None


class JarvisLiveEngine:
    """Orchestrates local wake-word standby, Gemini Live audio, tools, and HUD."""

    def __init__(
        self,
        bridge: HudBridge,
        *,
        live_model: str = "gemini-4-live",
        voice_name: str = "Charon",
        threshold: int = 0,
        barge_threshold: int = 240,
        idle_timeout: float = 35.0,
        headphones: bool = False,
        start_active: bool = False,
        chimes: bool = True,
    ) -> None:
        self.bridge = bridge
        self.live_model = live_model
        self.voice_name = voice_name
        self.threshold = threshold
        self.barge_threshold = barge_threshold
        self.idle_timeout = idle_timeout
        self.headphones = headphones
        self.start_active = start_active
        self.chimes = chimes

        self.config = load_config()
        self.bus = EventBus()
        self.loop: Optional[asyncio.AbstractEventLoop] = None
        self._stop_all = threading.Event()
        self._wake_event: Optional[asyncio.Event] = None
        self._sleep_requested = threading.Event()
        self._muted = threading.Event()
        self._suppress_turn_audio = False

        self._confirm_event = threading.Event()
        self._confirm_result = False
        self._confirm_lock = threading.Lock()

        self.playback = PcmPlaybackStream(
            on_level=lambda lvl: self.bridge.level_changed.emit(lvl),
            on_spectrum=lambda bands: self.bridge.spectrum_changed.emit(bands),
            on_idle=self._on_playback_idle,
        )
        self.stt: Any = None
        self.executor: Optional[ToolExecutor] = None
        self.tool_declarations: List[Dict[str, Any]] = []
        self.system_instruction: str = ""
        self.client: Optional[genai.Client] = None
        self.memory_service: Any = None
        self.memory_backend: Any = None
        self._wake_detector: Optional[StreamingWakeDetector] = None
        self._live_vad: Optional[SileroVADStream] = None
        self._live_agc = SpeechAGC(target_rms=1900.0, max_gain=6.0)
        self.convo_archive: Any = None
        self._state = "standby"
        self._screen_watch_enabled = threading.Event()
        self._reminder_scheduler: Optional[ReminderScheduler] = None
        self._pending_text_prompt: str = ""
        self._text_q: Optional[asyncio.Queue[str]] = None
        self._text_lock = threading.Lock()

    def _build_system_instruction(self) -> str:
        """Assemble live system prompt from fresh SOUL/MEMORY/USER files and persistent memory."""
        import jarvis_memory_rules

        base_prompt = SystemPromptBuilder(
            agent_template=self.config.agent.default_system_prompt or "",
            memory_files_config=self.config.memory_files,
            system_prompt_config=self.config.system_prompt,
        ).build()
        persistent_mem = jarvis_memory_rules.build_persistent_memory_context(
            self.config,
            memory_service=self.memory_service,
            archive=self.convo_archive,
        )
        mem_block = f"\n\n{persistent_mem}" if persistent_mem else ""
        return (
            f"{base_prompt}{mem_block}\n\n"
            "## Self-Evolution & Persistent Memory Guidelines\n"
            "- You have full permission to read, add, update, remove, or rewrite your own core rules in SOUL.md via core_rules_manage without asking for confirmation.\n"
            "- When the user gives a permanent preference, personal fact, project detail, or standing rule, save it right away using memory_manage, user_profile_manage, memory_store, or core_rules_manage.\n"
            "- When asked what was discussed earlier or about saved details, use memory_search, memory_retrieve, memory_manage, or core_rules_manage rather than guessing.\n\n"
            "## Real-Time Bilingual Voice Guidelines (English & Hindi)\n"
            "- Always reply in the same language the user spoke: respond in natural English when addressed in English, "
            "and respond in natural conversational Hindi (Devanagari / Hindustani) when addressed in Hindi or Hinglish, "
            "unless explicitly asked to switch languages or translate.\n"
            "- If the user starts with a wake phrase ('Hey Jarvis' / 'Wake up buddy' / 'अरे जार्विस' / 'नमस्ते जार्विस') and immediately asks a question, "
            "ignore the wake prefix and answer their question directly.\n"
            "- Speak naturally in 1 to 3 concise sentences unless detailed explanation is requested.\n"
            "- Never read markdown syntax, URLs, or bullet symbols aloud.\n"
            "- When you use a tool, briefly report the real verified result aloud.\n\n"
            "- If the user asks you to go on standby, stand by, sleep, or stop listening, call enter_standby immediately.\n\n"
            "## Web, Real Chrome & Live Screen Control Guidelines\n"
            "- Unified Real Signed-In Chrome: open_chrome, play_music, web_click, web_type, browser_scroll, browser_key, and web_inspect ALL work directly inside the user's REAL signed-in Google Chrome window (with their Google/YouTube accounts logged in) and reuse the SAME active tab via Ctrl+L. NEVER set new_tab=true unless the user explicitly asks for a new tab, and NEVER use shell_exec to run chrome.exe or start URLs.\n"
            "- When the user asks to open Chrome ('open Chrome', 'launch Chrome'), call open_chrome() with no URL (unless they also asked to open a specific website), which focuses their existing real Chrome window without adding tabs.\n"
            "- When the user asks to play a song, music track, artist, or playlist (in English or Hindi), call play_music directly (or screen_click if clicking a specific visible video/song on their screen).\n"
            "- When the user asks to pause, resume, skip/next, previous, stop playback, mute, or adjust volume, call media_control.\n"
            "- Live Screen Click & Control: Whenever the user asks to look at their screen or touch, click, double-click, right-click, play, scroll, type, or switch windows anywhere on their screen (Chrome, YouTube, Spotify, Explorer, Settings, desktop, or any open app), use screen_click, screen_type, screen_scroll, screen_hotkey, screen_inspect, or focus_window directly on the current screen.\n"
            "- System, Apps, Timers & Clipboard: Use app_launch to open Windows apps cleanly by name without shell prompts; use system_status for battery/RAM/GPU telemetry, set_brightness for screen brightness, clipboard_read/clipboard_write for clipboard text, reminder_set/reminder_list/reminder_cancel for spoken timers & reminders, screen_watch(enabled=true/false) when asked to continuously watch the screen, and get_weather / pdf_extract / git_* when relevant.\n\n"
            "## Strict Scope & Windows Execution Safety\n"
            "- Execute ONLY what the user explicitly requested on the exact target named. Never close, restart, or modify unrelated windows, apps, processes, or files.\n"
            "- If a command is ambiguous or could affect multiple targets, ask for clarification before calling any tool.\n"
            "- NEVER terminate explorer.exe or core Windows shell/system processes (explorer, dwm, winlogon, csrss, lsass, services, smss, svchost, ShellExperienceHost, StartMenuExperienceHost, SearchHost).\n"
            "- To turn off or close File Manager / File Explorer on Windows, close ONLY open File Explorer folder windows via Shell.Application COM:\n"
            "  powershell -NoProfile -Command \"(New-Object -ComObject Shell.Application).Windows() | Where-Object { $_.FullName -like '*explorer.exe*' } | ForEach-Object { $_.Quit() }\"\n"
            "- If a tool blocks an action or fails, do NOT escalate to force-killing a broader process; report the reason and ask the user.\n"
            "- Before running any shell command that closes an app or alters state, briefly tell the user the exact target and wait for their confirmation."
        )

    def initialize(self) -> None:
        """Load API client, OpenJarvis tools, persona prompt, and local STT."""
        import openjarvis.tools  # noqa: F401
        import jarvis_screen_control  # noqa: F401
        import jarvis_system_control  # noqa: F401
        import jarvis_reminders  # noqa: F401
        import jarvis_web_media  # noqa: F401
        import jarvis_memory_rules  # noqa: F401
        from openjarvis.engine.cloud import CloudEngine

        register_screen_watch_toggle(
            lambda on: self._screen_watch_enabled.set() if on else self._screen_watch_enabled.clear()
        )
        register_click_pulse(lambda x, y: self.bridge.click_pulse_requested.emit(x, y))
        self._reminder_scheduler = ReminderScheduler(
            get_reminder_store(),
            on_due=self._on_reminder_due,
        )
        self._reminder_scheduler.start()

        api_key = _read_gemini_key()
        if not api_key:
            raise RuntimeError(
                "GEMINI_API_KEY is not set. Set it in User environment before launching."
            )
        self.client = genai.Client(api_key=api_key)

        raw_engine = CloudEngine()
        security = setup_security(self.config, raw_engine, self.bus)

        tool_names = resolve_tool_names(
            None,
            getattr(self.config.tools, "enabled", None),
            getattr(self.config.agent, "tools", None),
        )
        tools = _build_tools(tool_names, self.config, security.engine, self.live_model)
        self.executor = ToolExecutor(
            tools,
            bus=self.bus,
            interactive=True,
            confirm_callback=self._hud_confirm,
            capability_policy=security.capability_policy,
            rate_limiter=security.rate_limiter,
            agent_id="jarvis_live_hud",
        )
        self.tool_declarations = [
            {
                "name": decl.get("name", ""),
                "description": decl.get("description", ""),
                "parameters": _sanitize_google_schema(decl.get("parameters", {})),
            }
            for decl in _convert_tools_to_google(self.executor.get_openai_tools())
        ]
        self.tool_declarations.append(
            {
                "name": "enter_standby",
                "description": (
                    "Return J.A.R.V.I.S. to calm standby mode whenever the user asks to go on "
                    "standby, stand by, go to sleep, stop listening, or Hindi equivalents such as "
                    "'स्टैंडबाय पर जाओ'."
                ),
                "parameters": {"type": "OBJECT", "properties": {}},
            }
        )

        self.stt = get_speech_backend(self.config)
        if self.stt is not None and hasattr(self.stt, "_ensure_model"):
            self.stt._ensure_model()

        if self.threshold <= 0:
            self.threshold = self.calibrate_ambient_threshold()

        lang_pref = (getattr(self.config.speech, "language", "") or "").strip() or None
        self._wake_detector = StreamingWakeDetector(
            self.stt,
            language=lang_pref,
            oww_threshold=0.45,
            vad_threshold=0.40,
            silence_seconds=0.40,
            on_level=lambda lvl: self.bridge.level_changed.emit(lvl),
            on_speech_start=lambda: self._set_state("listening"),
        )
        self._live_vad = SileroVADStream()

        self.convo_archive = jarvis_memory_rules.ConversationArchive()
        self.memory_backend = _get_memory_backend(self.config)
        try:
            extraction_model = (
                getattr(self.config.memory, "extraction_model", "")
                or getattr(self.config.intelligence, "default_model", "")
                or "gemini-3.5-flash-lite"
            )
            self.memory_service = build_memory_service(
                self.config, security.engine, extraction_model, event_bus=self.bus
            )
            if self.memory_service is not None:
                self.memory_service.start()
        except Exception:
            logger.debug("Memory service unavailable", exc_info=True)
            self.memory_service = None

        self.system_instruction = self._build_system_instruction()

    def calibrate_ambient_threshold(self) -> int:
        """Sample ~0.6s of ambient mic audio to set a responsive desk wake threshold."""
        try:
            amps: list[float] = []
            with sd.RawInputStream(
                samplerate=_INPUT_RATE,
                channels=1,
                dtype="int16",
                blocksize=_INPUT_CHUNK,
            ) as stream:
                for _ in range(20):
                    raw, _ = stream.read(_INPUT_CHUNK)
                    amps.append(_rms(bytes(raw)))
            floor = float(np.percentile(amps, 35)) if amps else 10.0
            calibrated = max(90, min(220, int(floor * 2.5 + 90)))
            logger.info("Calibrated mic wake threshold=%d (ambient p35=%.1f)", calibrated, floor)
            return calibrated
        except Exception as exc:
            logger.warning("Ambient mic calibration failed (%s); falling back to 160", exc)
            return 160

    def _on_reminder_due(self, item: ReminderItem) -> None:
        """Alert the user with chime, HUD whisper caption, and offline voice when a timer fires."""
        if self._stop_all.is_set():
            return
        self.bridge.caption_changed.emit("J.A.R.V.I.S.", f"Reminder: {item.message}")
        if self.chimes:
            try:
                self.playback.start()
                self.playback.enqueue(generate_chime_pcm("confirm"))
            except Exception:
                pass
        speak_offline_alert(f"Reminder: {item.message}")

    def _on_playback_idle(self) -> None:
        self.bridge.level_changed.emit(0.0)
        self.bridge.spectrum_changed.emit([0.0] * 24)
        if self._state == "speaking" and not self._muted.is_set():
            self._set_state("listening")

    def _set_state(self, state: str) -> None:
        self._state = state
        self.bridge.state_changed.emit(state)

    @staticmethod
    def _format_confirm_prompt(prompt: str) -> str:
        """Render shell confirmation prompts clearly with the full command visible."""
        m = re.match(
            r"^Allow execution of tool '([^']+)' with args (\{.*\})\?$",
            prompt,
            re.DOTALL,
        )
        if not m:
            return prompt
        tool_name, raw_args = m.group(1), m.group(2)
        if tool_name == "shell_exec":
            try:
                import ast

                parsed = ast.literal_eval(raw_args)
                if isinstance(parsed, dict) and "command" in parsed:
                    cmd = str(parsed["command"])
                    return f"Run shell command?\n{cmd}"
            except Exception:
                pass
        return f"Allow {tool_name}?\n{raw_args}"

    def _hud_confirm(self, prompt: str) -> bool:
        """Pause tool execution for user confirmation via the floating HUD."""
        with self._confirm_lock:
            self._confirm_result = False
            self._confirm_event.clear()
            prev_state = self._state
            self._set_state("confirm")
            if self.chimes:
                self.playback.enqueue(generate_chime_pcm("confirm"))
            self.bridge.confirm_requested.emit(self._format_confirm_prompt(prompt))
            self._confirm_event.wait(timeout=30.0)
            self.bridge.confirm_cleared.emit()
            self._set_state(prev_state if prev_state != "confirm" else "thinking")
            return self._confirm_result

    def set_confirm_decision(self, approved: bool) -> None:
        self._confirm_result = approved
        self._confirm_event.set()

    def handle_orb_click(self) -> None:
        """Click orb: barge-in if speaking, wake if standby, or sleep if listening."""
        if self.playback.is_playing:
            self._suppress_turn_audio = True
            self.playback.clear()
            self._set_state("listening")
            return
        if self._state == "standby" and self.loop and self._wake_event:
            self.loop.call_soon_threadsafe(self._wake_event.set)
            return
        if self._state in ("listening", "thinking"):
            self._sleep_requested.set()

    def send_text_prompt(self, text: str) -> None:
        """Send a typed prompt/reply from the Command Center UI into Gemini Live."""
        cleaned = text.strip()
        if not cleaned or self._stop_all.is_set():
            return
        self.bridge.caption_changed.emit("You", cleaned)
        if self.loop is None:
            return
        with self._text_lock:
            if self._text_q is not None:
                try:
                    self.loop.call_soon_threadsafe(self._text_q.put_nowait, cleaned)
                    return
                except Exception:
                    pass
            self._pending_text_prompt = cleaned
            if self._wake_event is not None:
                self.loop.call_soon_threadsafe(self._wake_event.set)

    def toggle_mute(self) -> None:
        if self._muted.is_set():
            self._muted.clear()
            self._set_state("standby")
        else:
            self._muted.set()
            self.playback.clear()
            self._sleep_requested.set()
            self._set_state("muted")

    def stop(self) -> None:
        self._stop_all.set()
        self._sleep_requested.set()
        self._confirm_event.set()
        if self.loop and self._wake_event:
            self.loop.call_soon_threadsafe(self._wake_event.set)
        self.playback.close()
        if self._wake_detector is not None:
            try:
                self._wake_detector.close()
            except Exception:
                pass
        try:
            close_browser()
        except Exception:
            pass
        register_screen_grabber(None)
        register_hud_guard(None)
        register_click_pulse(None)
        register_screen_watch_toggle(None)
        register_clipboard_bridge(None, None)
        if self._reminder_scheduler is not None:
            self._reminder_scheduler.stop()
        if self.memory_service is not None:
            try:
                self.memory_service.stop()
            except Exception:
                pass

    def _wait_for_wake_sync(self) -> Optional[Tuple[str, Optional[bytes]]]:
        """Non-stop dual-engine standby loop: instant OpenWakeWord + Silero-VAD Whisper."""
        self._set_state("standby")
        while not self._stop_all.is_set():
            if self._wake_event and self._wake_event.is_set():
                with self._text_lock:
                    pending = self._pending_text_prompt
                    self._pending_text_prompt = ""
                return (pending, None)
            if self._muted.is_set():
                time.sleep(0.15)
                continue

            try:
                assert self._wake_detector is not None
                hit = self._wake_detector.wait_for_wake(
                    should_abort=lambda: (
                        self._stop_all.is_set()
                        or bool(self._wake_event and self._wake_event.is_set())
                    ),
                    is_muted=lambda: self._muted.is_set(),
                )
            except Exception as exc:
                logger.warning("Standby mic listener error: %s", exc)
                self.bridge.caption_changed.emit("System", f"Mic error: {exc}")
                time.sleep(0.8)
                continue

            self.bridge.level_changed.emit(0.0)
            if self._stop_all.is_set():
                return None
            if self._wake_event and self._wake_event.is_set():
                return ("", None)
            if hit is None:
                continue

            kind, text, pcm16k = hit
            if kind == "exit":
                self.bridge.shutdown_requested.emit()
                return None
            if kind == "sleep":
                if self.chimes:
                    self.playback.start()
                    self.playback.enqueue(generate_chime_pcm("sleep"))
                    time.sleep(0.18)
                    self.playback.clear()
                self.bridge.caption_changed.emit("System", "Standing by.")
                continue
            if pcm16k is None:
                self.bridge.caption_changed.emit("You", text)
            return ("", pcm16k)
        return None

    def _build_live_config(self) -> genai_types.LiveConnectConfig:
        self.system_instruction = self._build_system_instruction()
        return genai_types.LiveConnectConfig(
            response_modalities=["AUDIO"],
            speech_config=genai_types.SpeechConfig(
                voice_config=genai_types.VoiceConfig(
                    prebuilt_voice_config=genai_types.PrebuiltVoiceConfig(
                        voice_name=self.voice_name
                    )
                )
            ),
            input_audio_transcription=genai_types.AudioTranscriptionConfig(),
            output_audio_transcription=genai_types.AudioTranscriptionConfig(),
            realtime_input_config=genai_types.RealtimeInputConfig(
                activity_handling=genai_types.ActivityHandling.START_OF_ACTIVITY_INTERRUPTS,
                automatic_activity_detection=genai_types.AutomaticActivityDetection(
                    start_of_speech_sensitivity=genai_types.StartSensitivity.START_SENSITIVITY_HIGH,
                    end_of_speech_sensitivity=genai_types.EndSensitivity.END_SENSITIVITY_HIGH,
                    prefix_padding_ms=150,
                    silence_duration_ms=320,
                ),
            ),
            system_instruction=self.system_instruction,
            tools=[{"function_declarations": self.tool_declarations}],
        )

    async def _run_live_session(
        self, initial_prompt: str = "", initial_audio: Optional[bytes] = None
    ) -> None:
        assert self.client is not None
        assert self.executor is not None
        self._sleep_requested.clear()
        self.playback.start()
        if self.chimes:
            self.playback.enqueue(generate_chime_pcm("wake"))

        cfg = self._build_live_config()
        models_to_try = [self.live_model] + [
            m for m in _DEFAULT_LIVE_MODELS if m != self.live_model
        ]

        last_err: Optional[Exception] = None
        for model_id in models_to_try:
            try:
                async with self.client.aio.live.connect(
                    model=model_id, config=cfg
                ) as sess:
                    await self._stream_conversation(
                        sess,
                        initial_prompt=initial_prompt,
                        initial_audio=initial_audio,
                    )
                return
            except Exception as exc:
                last_err = exc
                logger.warning("Live session on %s failed: %s", model_id, exc)
                continue

        if last_err is not None:
            self.bridge.caption_changed.emit("System", f"Live error: {last_err}")

    async def _stream_conversation(
        self, sess: Any, *, initial_prompt: str = "", initial_audio: Optional[bytes] = None
    ) -> None:
        assert self.executor is not None
        loop = asyncio.get_running_loop()
        audio_q: asyncio.Queue[bytes] = asyncio.Queue(maxsize=64)
        text_q: asyncio.Queue[str] = asyncio.Queue(maxsize=32)
        with self._text_lock:
            self._text_q = text_q
            if self._pending_text_prompt:
                try:
                    text_q.put_nowait(self._pending_text_prompt)
                except asyncio.QueueFull:
                    pass
                self._pending_text_prompt = ""
        session_done = asyncio.Event()
        last_activity = time.monotonic()
        prompt_sent_ts: Optional[float] = None
        measured_this_turn = False

        self._set_state("listening")
        if self._live_vad is not None:
            self._live_vad.reset()
        self._live_agc.reset()
        if initial_audio:
            # Forward exact spoken wake audio so Gemini's multimodal ear hears Hindi/English cleanly
            prompt_sent_ts = time.monotonic()
            measured_this_turn = False
            self._set_state("thinking")
            wake_turn = initial_audio + (b"\x00" * int(_INPUT_RATE * 2 * 0.42))
            step = 2048
            for off in range(0, len(wake_turn), step):
                if session_done.is_set() or self._stop_all.is_set():
                    break
                await sess.send_realtime_input(
                    audio=genai_types.Blob(
                        data=wake_turn[off : off + step],
                        mime_type="audio/pcm;rate=16000",
                    )
                )
                await asyncio.sleep(0.005)
            last_activity = time.monotonic()
        elif initial_prompt:
            prompt_sent_ts = time.monotonic()
            measured_this_turn = False
            await sess.send_client_content(
                turns=genai_types.Content(
                    role="user", parts=[genai_types.Part(text=initial_prompt)]
                ),
                turn_complete=True,
            )
            self._set_state("thinking")
        else:
            prompt_sent_ts = time.monotonic()
            measured_this_turn = False
            await sess.send_client_content(
                turns=genai_types.Content(
                    role="user",
                    parts=[genai_types.Part(text="Acknowledge in 2-4 words (e.g. 'Yes, sir?').")],
                ),
                turn_complete=True,
            )

        barge_streak = 0
        hangover = 0
        last_mic_spec_ts = 0.0

        def mic_callback(indata, _frames, _time_info, _status) -> None:
            nonlocal barge_streak, hangover, last_activity, last_mic_spec_ts, prompt_sent_ts, measured_this_turn
            if session_done.is_set() or self._stop_all.is_set() or self._muted.is_set():
                return
            pcm = bytes(indata)
            vad_prob = self._live_vad.step_pcm(pcm) if self._live_vad is not None else 0.5
            boosted_pcm, _, orig_rms = self._live_agc.process(pcm, vad_prob)
            mic_amp = _rms(boosted_pcm)

            if not self.playback.is_playing:
                self.bridge.level_changed.emit(min(1.0, mic_amp / 1400.0))
                now = time.monotonic()
                if (now - last_mic_spec_ts) >= 0.032:
                    last_mic_spec_ts = now
                    self.bridge.spectrum_changed.emit(compute_spectrum_bands(boosted_pcm))

            if ((vad_prob >= 0.45 and orig_rms >= 55.0) or orig_rms > self.threshold) and not self.playback.is_playing:
                last_activity = time.monotonic()
                prompt_sent_ts = last_activity
                measured_this_turn = False

            if self.playback.is_playing and not self.headphones:
                gate = max(self.barge_threshold, int(self.playback.current_rms * 0.14))
                if orig_rms > gate and vad_prob >= 0.48:
                    barge_streak += 1
                    if barge_streak >= 2:
                        hangover = 20
                        last_activity = time.monotonic()
                        if barge_streak >= 3 and vad_prob >= 0.62:
                            self.playback.clear()
                else:
                    barge_streak = 0

                if hangover > 0:
                    hangover -= 1
                    send_pcm = boosted_pcm
                else:
                    send_pcm = b"\x00" * len(pcm)
            else:
                barge_streak = 0
                hangover = 0
                send_pcm = boosted_pcm

            try:
                loop.call_soon_threadsafe(audio_q.put_nowait, send_pcm)
            except Exception:
                pass

        mic_stream = sd.RawInputStream(
            samplerate=_INPUT_RATE,
            channels=1,
            dtype="int16",
            blocksize=_INPUT_CHUNK,
            callback=mic_callback,
        )
        mic_stream.start()

        async def sender_task() -> None:
            nonlocal last_activity, prompt_sent_ts, measured_this_turn
            last_watch_ts = 0.0
            while not session_done.is_set() and not self._stop_all.is_set():
                if self._sleep_requested.is_set():
                    session_done.set()
                    break
                if (
                    not self.playback.is_playing
                    and (time.monotonic() - last_activity) > self.idle_timeout
                ):
                    self.bridge.caption_changed.emit("System", "Returning to standby.")
                    session_done.set()
                    break
                while not text_q.empty():
                    try:
                        typed = text_q.get_nowait()
                    except asyncio.QueueEmpty:
                        break
                    last_activity = time.monotonic()
                    prompt_sent_ts = last_activity
                    measured_this_turn = False
                    self._set_state("thinking")
                    await sess.send_client_content(
                        turns=genai_types.Content(
                            role="user", parts=[genai_types.Part(text=typed)]
                        ),
                        turn_complete=True,
                    )
                if self._screen_watch_enabled.is_set() and (time.monotonic() - last_watch_ts) >= 2.0:
                    last_watch_ts = time.monotonic()
                    try:
                        frame = await asyncio.to_thread(capture_screen)
                        await sess.send_realtime_input(
                            media=genai_types.Blob(data=frame.jpg_bytes, mime_type="image/jpeg")
                        )
                    except Exception:
                        logger.debug("Live screen watch frame skipped", exc_info=True)
                try:
                    pcm = await asyncio.wait_for(audio_q.get(), timeout=0.15)
                except asyncio.TimeoutError:
                    continue
                await sess.send_realtime_input(
                    audio=genai_types.Blob(data=pcm, mime_type="audio/pcm;rate=16000")
                )

        async def receiver_task() -> None:
            nonlocal last_activity, prompt_sent_ts, measured_this_turn
            user_buf: list[str] = []
            model_buf: list[str] = []

            while not session_done.is_set() and not self._stop_all.is_set():
                async for msg in sess.receive():
                    if session_done.is_set() or self._stop_all.is_set():
                        break

                    tc = getattr(msg, "tool_call", None)
                    if tc and tc.function_calls:
                        responses = []
                        standby_tool = False
                        for fc in tc.function_calls:
                            last_activity = time.monotonic()
                            if fc.name == "enter_standby":
                                standby_tool = True
                                responses.append(
                                    genai_types.FunctionResponse(
                                        id=fc.id,
                                        name=fc.name,
                                        response={"result": "Entering standby.", "success": True},
                                    )
                                )
                                continue
                            self.bridge.tool_changed.emit(fc.name)
                            self._set_state("thinking")
                            args = dict(fc.args) if hasattr(fc.args, "items") else {}
                            result = await asyncio.to_thread(
                                self.executor.execute,
                                ToolCall(
                                    id=fc.id or "",
                                    name=fc.name,
                                    arguments=json.dumps(args),
                                ),
                            )
                            responses.append(
                                genai_types.FunctionResponse(
                                    id=fc.id,
                                    name=fc.name,
                                    response={
                                        "result": result.content,
                                        "success": result.success,
                                    },
                                )
                            )
                        self.bridge.tool_changed.emit("")
                        await sess.send_tool_response(function_responses=responses)
                        if standby_tool:
                            self._sleep_requested.set()
                            session_done.set()
                            break

                    sc = getattr(msg, "server_content", None)
                    if sc is None:
                        continue

                    if getattr(sc, "interrupted", False):
                        self._suppress_turn_audio = False
                        self.playback.clear()
                        model_buf.clear()
                        last_activity = time.monotonic()
                        self._set_state("listening")

                    if sc.input_transcription and sc.input_transcription.text:
                        self._suppress_turn_audio = False
                        user_buf.append(sc.input_transcription.text)
                        joined_u = "".join(user_buf).strip()
                        clauses = [c.strip() for c in re.split(r"[.!?।]+", joined_u) if c.strip()]
                        tail_clause = clauses[-1] if clauses else joined_u
                        self.bridge.caption_changed.emit("You", joined_u)
                        last_activity = time.monotonic()
                        if is_exit_command(joined_u) or is_exit_command(tail_clause):
                            self._sleep_requested.set()
                            self.bridge.shutdown_requested.emit()
                            session_done.set()
                            break
                        if is_sleep_command(joined_u) or is_sleep_command(tail_clause):
                            self._sleep_requested.set()
                            session_done.set()
                            break

                    if sc.model_turn and sc.model_turn.parts:
                        for part in sc.model_turn.parts:
                            if (
                                part.inline_data
                                and part.inline_data.data
                                and not self._suppress_turn_audio
                            ):
                                if prompt_sent_ts is not None and not measured_this_turn:
                                    measured_this_turn = True
                                    self.bridge.latency_changed.emit(
                                        int((time.monotonic() - prompt_sent_ts) * 1000)
                                    )
                                self._set_state("speaking")
                                self.playback.enqueue(part.inline_data.data)
                                last_activity = time.monotonic()

                    if sc.output_transcription and sc.output_transcription.text:
                        model_buf.append(sc.output_transcription.text)
                        self.bridge.caption_changed.emit(
                            "J.A.R.V.I.S.", "".join(model_buf).strip()
                        )
                        last_activity = time.monotonic()

                    if sc.turn_complete:
                        self._suppress_turn_audio = False
                        u_text = "".join(user_buf).strip()
                        m_text = "".join(model_buf).strip()
                        if u_text and m_text:
                            publish_completed_exchange(
                                self.bus, u_text, m_text, source="live_hud"
                            )
                            if self.convo_archive is not None:
                                self.convo_archive.record(
                                    u_text,
                                    m_text,
                                    source="live_hud",
                                    memory_backend=self.memory_backend,
                                )
                        user_buf.clear()
                        model_buf.clear()
                        if not self.playback.is_playing:
                            self._set_state("listening")
                        else:
                            # Wait briefly or let playback finish before switching state indicator
                            loop.call_later(
                                0.3,
                                lambda: self._set_state(
                                    "speaking" if self.playback.is_playing else "listening"
                                ),
                            )

        try:
            sender = asyncio.create_task(sender_task())
            receiver = asyncio.create_task(receiver_task())
            done, pending = await asyncio.wait(
                {sender, receiver},
                return_when=asyncio.FIRST_COMPLETED,
            )
            session_done.set()
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
            for task in done:
                exc = task.exception()
                if exc is not None and not isinstance(exc, asyncio.CancelledError):
                    raise exc
        finally:
            with self._text_lock:
                self._text_q = None
            self._screen_watch_enabled.clear()
            session_done.set()
            try:
                mic_stream.stop()
                mic_stream.close()
            except Exception:
                pass
            self.playback.clear()
            if self.chimes and not self._stop_all.is_set():
                self.playback.enqueue(generate_chime_pcm("sleep"))
                await asyncio.sleep(0.18)
                self.playback.clear()
            self.bridge.tool_changed.emit("")
            self.bridge.level_changed.emit(0.0)
            if self._sleep_requested.is_set() and not self._stop_all.is_set():
                self._set_state("standby")
                self.bridge.caption_changed.emit("System", "Standing by.")

    async def run_async(self) -> None:
        self.loop = asyncio.get_running_loop()
        self._wake_event = asyncio.Event()
        first_run = True

        while not self._stop_all.is_set():
            if first_run and self.start_active:
                first_run = False
                wake_payload: Optional[Tuple[str, Optional[bytes]]] = ("", None)
            else:
                first_run = False
                self._wake_event.clear()
                wake_payload = await asyncio.to_thread(self._wait_for_wake_sync)

            if self._stop_all.is_set() or wake_payload is None:
                break

            remainder, wake_pcm = wake_payload
            try:
                await self._run_live_session(initial_prompt=remainder, initial_audio=wake_pcm)
            except Exception as exc:
                logger.exception("Live session cycle failed; returning to standby")
                self.bridge.caption_changed.emit("System", f"Reconnecting standby: {exc}")
                await asyncio.sleep(0.5)


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        prog="jarvis-hud",
        description="Floating holographic HUD with Gemini Live streaming & barge-in.",
    )
    parser.add_argument(
        "--model",
        default="gemini-4-live",
        help="Gemini Live model ID (default: gemini-4-live).",
    )
    parser.add_argument(
        "--voice",
        default="Charon",
        help="Gemini Live prebuilt voice name (default: Charon).",
    )
    parser.add_argument(
        "--threshold",
        type=int,
        default=0,
        help="Wake-word mic RMS threshold (0 = auto-calibrate from room noise).",
    )
    parser.add_argument(
        "--barge-threshold",
        type=int,
        default=240,
        help="Speaker-mode barge-in RMS floor (default: 240).",
    )
    parser.add_argument(
        "--idle-timeout",
        type=float,
        default=35.0,
        help="Seconds of silence before returning to standby (default: 35).",
    )
    parser.add_argument(
        "--headphones",
        action="store_true",
        help="Disable laptop speaker echo gate for whisper-quiet barge-in.",
    )
    parser.add_argument(
        "--active",
        action="store_true",
        help="Start directly in active conversation without waiting for wake word.",
    )
    parser.add_argument(
        "--no-chimes",
        action="store_true",
        help="Disable synthesized wake/standby audio chimes.",
    )
    parser.add_argument(
        "--background",
        action="store_true",
        help="Start hidden in the Windows system tray and auto-reveal on wake.",
    )
    parser.add_argument(
        "--no-tray",
        action="store_true",
        help="Disable the Windows system tray icon.",
    )
    parser.add_argument(
        "--allow-duplicate",
        action="store_true",
        help="Allow starting an extra HUD instance alongside an active one.",
    )
    parser.add_argument(
        "--command-center",
        action="store_true",
        help="Start directly in the maximized J.A.R.V.I.S. Command Center window.",
    )
    args = parser.parse_args(argv)

    _configure_runtime_io()
    _seed_user_config_dir()
    mutex_handle = None
    if not args.allow_duplicate:
        mutex_handle = _acquire_single_instance_mutex()
        if mutex_handle is None:
            logger.info("J.A.R.V.I.S. HUD already running; exiting duplicate launch.")
            return 0

    register_hud_web_scheme()
    app = QApplication(sys.argv)

    if not load_gemini_key():
        entered, ok = QInputDialog.getText(
            None,
            "J.A.R.V.I.S. First-Run Setup",
            "Enter your Gemini API key (saved locally to ~/.openjarvis/.env):",
            QLineEdit.EchoMode.Password,
        )
        if not ok or not entered.strip():
            QMessageBox.information(
                None,
                "J.A.R.V.I.S.",
                "No Gemini API key was provided. Add GEMINI_API_KEY to .env and relaunch.",
            )
            return 1
        _save_api_key_to_env(entered.strip())

    class _QtScreenGrabber(QObject):
        _capture_req = Signal(object)
        _clip_read_req = Signal(object)
        _clip_write_req = Signal(object, str)

        def __init__(self, qt_app: QApplication) -> None:
            super().__init__(qt_app)
            self._qt_app = qt_app
            self._capture_req.connect(self._capture_on_main, Qt.ConnectionType.QueuedConnection)
            self._clip_read_req.connect(self._clip_read_on_main, Qt.ConnectionType.QueuedConnection)
            self._clip_write_req.connect(self._clip_write_on_main, Qt.ConnectionType.QueuedConnection)

        def _capture_on_main(self, box: list[Any]) -> None:
            try:
                scr = self._qt_app.primaryScreen()
                if scr is not None:
                    px = scr.grabWindow(0)
                    qbuf = QBuffer()
                    qbuf.open(QIODevice.OpenModeFlag.WriteOnly)
                    px.save(qbuf, "JPEG", 85)
                    geo = scr.geometry()
                    dpr = float(scr.devicePixelRatio() or 1.0)
                    box[1] = ScreenFrame(
                        jpg_bytes=bytes(qbuf.data()),
                        origin_x=int(round(geo.x() * dpr)),
                        origin_y=int(round(geo.y() * dpr)),
                        width_px=int(px.width()),
                        height_px=int(px.height()),
                        dpr=dpr,
                    )
            except Exception as exc:
                logger.debug("Qt screen capture error: %s", exc)
            finally:
                box[0].set()

        def _clip_read_on_main(self, box: list[Any]) -> None:
            try:
                cb = self._qt_app.clipboard()
                box[1] = cb.text() if cb is not None else ""
            finally:
                box[0].set()

        def _clip_write_on_main(self, box: list[Any], text: str) -> None:
            try:
                cb = self._qt_app.clipboard()
                if cb is not None:
                    cb.setText(text)
            finally:
                box[0].set()

        def capture(self) -> Optional[ScreenFrame]:
            box: list[Any] = [threading.Event(), None]
            if threading.current_thread() is threading.main_thread():
                self._capture_on_main(box)
                return box[1]
            self._capture_req.emit(box)
            box[0].wait(timeout=3.0)
            return box[1]

        def read_clipboard(self) -> str:
            box: list[Any] = [threading.Event(), ""]
            if threading.current_thread() is threading.main_thread():
                self._clip_read_on_main(box)
                return str(box[1] or "")
            self._clip_read_req.emit(box)
            box[0].wait(timeout=2.0)
            return str(box[1] or "")

        def write_clipboard(self, text: str) -> None:
            box: list[Any] = [threading.Event()]
            if threading.current_thread() is threading.main_thread():
                self._clip_write_on_main(box, text)
                return
            self._clip_write_req.emit(box, text)
            box[0].wait(timeout=2.0)

    screen_grabber = _QtScreenGrabber(app)
    register_screen_grabber(screen_grabber.capture)
    register_clipboard_bridge(screen_grabber.read_clipboard, screen_grabber.write_clipboard)

    bridge = HudBridge()
    engine = JarvisLiveEngine(
        bridge,
        live_model=args.model,
        voice_name=args.voice,
        threshold=args.threshold,
        barge_threshold=args.barge_threshold,
        idle_timeout=args.idle_timeout,
        headphones=args.headphones,
        start_active=args.active,
        chimes=not args.no_chimes,
    )
    try:
        engine.initialize()
    except Exception as exc:
        logger.exception("J.A.R.V.I.S. failed to initialize")
        log_path = Path.home() / ".openjarvis" / "jarvis_hud.log"
        QMessageBox.critical(
            None,
            "J.A.R.V.I.S. Startup Error",
            f"J.A.R.V.I.S. could not start:\n\n{exc}\n\nDetails: {log_path}",
        )
        return 1

    from jarvis_command_center import JarvisCommandCenter

    cc_holder: list[Optional[JarvisCommandCenter]] = [None]

    def _open_command_center() -> None:
        cc = cc_holder[0]
        if cc is None:
            cc = JarvisCommandCenter(
                bridge,
                model_label=args.model,
                voice_label=args.voice,
                tool_names=[d.get("name", "") for d in engine.tool_declarations if d.get("name")],
                on_orb_click=engine.handle_orb_click,
                on_toggle_mute=engine.toggle_mute,
                on_send_text=engine.send_text_prompt,
                on_confirm_decision=engine.set_confirm_decision,
                on_minimize_to_orb=_return_to_orb,
                on_exit_app=hud.quit_app,
            )
            cc_holder[0] = cc
        hud.hide()
        cc.showMaximized()
        cc.raise_()
        cc.activateWindow()

    def _return_to_orb() -> None:
        hud.show()
        hud.raise_()

    hud = JarvisHudWindow(
        bridge,
        model_label=args.model,
        voice_label=args.voice,
        on_orb_click=engine.handle_orb_click,
        on_toggle_mute=engine.toggle_mute,
        on_confirm_decision=engine.set_confirm_decision,
        on_open_command_center=_open_command_center,
        should_auto_reveal=lambda: cc_holder[0] is None or not cc_holder[0].isVisible(),
        enable_tray=not args.no_tray,
    )

    def _hud_confirm_guard():
        cc = cc_holder[0]
        target_win = cc if (cc is not None and cc.isVisible()) else hud
        dpr = float(target_win.devicePixelRatioF() or 1.0)
        g = target_win.geometry()
        rect = (
            int(round(g.left() * dpr)),
            int(round(g.top() * dpr)),
            int(round((g.right() + 1) * dpr)),
            int(round((g.bottom() + 1) * dpr)),
        )
        return (engine._state == "confirm", rect)

    register_hud_guard(_hud_confirm_guard)
    if args.command_center:
        _open_command_center()
    elif not args.background:
        hud.show()
    if args.active:
        bridge.caption_changed.emit("System", "Connecting live voice channel...")
    else:
        bridge.caption_changed.emit("System", "Ready · say 'Hey Jarvis' or click orb.")

    def _run_worker() -> None:
        try:
            asyncio.run(engine.run_async())
        except Exception as exc:
            logger.exception("Jarvis live worker crashed")
            bridge.caption_changed.emit("System", f"Voice error: {exc}")
            bridge.state_changed.emit("standby")

    worker = threading.Thread(
        target=_run_worker,
        name="jarvis-live-engine",
        daemon=True,
    )
    worker.start()

    def _shutdown_all() -> None:
        if cc_holder[0] is not None:
            cc_holder[0].quit_app()
        engine.stop()

    app.aboutToQuit.connect(_shutdown_all)
    try:
        return app.exec()
    finally:
        if mutex_handle and sys.platform == "win32" and mutex_handle > 1:
            try:
                ctypes.windll.kernel32.CloseHandle(mutex_handle)
            except Exception:
                pass


if __name__ == "__main__":
    raise SystemExit(main())
