"""Hands-free 'Hey Jarvis' wake-word and voice conversation loop for OpenJarvis."""

from __future__ import annotations

import argparse
from collections import deque
import logging
import re
import sys
import threading
import time
from typing import Any, Callable, List, Optional, Tuple

from rich.console import Console
from rich.markdown import Markdown
from rich.panel import Panel

from openjarvis.agents._stubs import AgentContext
from openjarvis.cli._tool_names import resolve_tool_names
from openjarvis.cli._voice_chat import VoiceSession, speak
from openjarvis.cli.ask import _build_tools, _get_memory_backend, _get_memory_facts
from openjarvis.core.config import load_config
from openjarvis.core.events import EventBus
from openjarvis.core.registry import AgentRegistry
from openjarvis.core.types import Message, Role
from openjarvis.engine._discovery import get_engine
from openjarvis.memory import build_memory_service, publish_completed_exchange
from openjarvis.prompt.builder import SystemPromptBuilder
from openjarvis.security import setup_security
from openjarvis.security.runtime import agent_security_kwargs, wire_agent_security
from openjarvis.speech.voice_io import _CHUNK, _SAMPLE_RATE, _frames_to_wav, _rms
from openjarvis.tools.storage.context import ContextConfig, inject_context

logger = logging.getLogger(__name__)

_WAKE_RE = re.compile(
    r"(?:^|[\s,.;:!?।]+)"
    r"(?:(?:hey|hi|ok(?:ay)?|hello|yo|are|arre|oye|namaste|suno|अरे|हे|ओये|ओए|नमस्ते|नमसती|सुनो|हैलो|हाँ|हां)[\s,]+)?+"
    r"(?:(?:jarvis|j\.?a\.?r\.?v\.?i\.?s|jarvas|jarves|jervis|charvis|garvis|javis|wake\s*-?\s*up[\s,]+buddy)\b"
    r"|(?:जार्विस|जर्विस|जरविस|जाविस|यारविस|चर्विस|चार्विस|जरविश|वेक[\s-]*अप[\s,]+बडी)(?=$|[\s,.:;!?।-]+))"
    r"[\s,.:;!?।-]*(.*)$",
    re.IGNORECASE | re.DOTALL,
)
_SLEEP_STANDALONE_RE = re.compile(
    r"^(?:(?:hey|hi|ok(?:ay)?|alright|please|jarvis)[\s,]+)*"
    r"(?:thank you|thanks(?:\s+jarvis)?|that(?:'s| is)\s+all|dismissed|goodbye|bye(?:\s+jarvis)?|never\s*mind"
    r"|धन्यवाद|शुक्रिया|थैंक यू|बस|बस इतना ही|अलविदा|ठीक है जाओ|बाय)"
    r"(?:[\s,]+(?:jarvis|please|now|sir))*[.!?\s।]*$",
    re.IGNORECASE,
)
_SLEEP_CLAUSE_RE = re.compile(
    r"(?:^|[\s,.;:!?।]+)(?:(?:hey|hi|ok(?:ay)?|alright|please|jarvis|अरे|हे|ओये|ठीक है|अब)[\s,]+)*"
    r"(?:(?:go\s+(?:on|to|into)|enter|put\s+(?:yourself\s+)?(?:on|into)|back\s+to|switch\s+to)\s+(?:stand\s*-?\s*by(?:\s+mode)?|sleep(?:\s+mode)?)"
    r"|stand\s*-?\s*by(?:\s+mode|\s+now)?"
    r"|go\s+to\s+sleep"
    r"|stop\s+listening"
    r"|(?:स्टैंड\s*-?\s*बाय|स्टैंडबाय)(?:\s*(?:पर|में)\s*जाओ|\s*हो\s*जाओ|\s*मोड)?"
    r"|सो\s+जाओ|रुक\s+जाओ|बस\s+करो|बंद\s+करो)"
    r"(?:[\s,]+(?:jarvis|जार्विस|please|now|sir))*[.!?\s।]*$",
    re.IGNORECASE,
)
_NEGATE_SLEEP_RE = re.compile(
    r"\b(?:don'?t|do not|never|not|why|when|if|should|would|whether|what)\b|(?:मत|नहीं|क्यों)(?=$|[\s,.:;!?।]+)",
    re.IGNORECASE,
)
_EXIT_RE = re.compile(
    r"^(?:quit|exit|shut\s*down|terminate voice mode|बंद हो जाओ|पूरी तरह बंद करो)[.!?\s।]*$",
    re.IGNORECASE,
)
_APPROVE_RE = re.compile(
    r"\b(?:yes|yeah|yep|sure|confirm|approved?|proceed|go ahead|do it)\b|(?:हाँ|हां|जी|ठीक है)(?=$|[\s,.:;!?।]+)",
    re.IGNORECASE,
)
_CODE_BLOCK_RE = re.compile(r"```[\s\S]*?```")
_MD_LINK_RE = re.compile(r"\[([^\]]+)\]\([^)]+\)")


def extract_wake_command(text: str) -> Tuple[bool, str]:
    """Detect the Jarvis wake phrase and return ``(triggered, remainder)``."""
    cleaned = text.strip()
    if not cleaned:
        return False, ""
    match = _WAKE_RE.search(cleaned)
    if not match:
        return False, ""
    return True, match.group(1).strip()


def is_sleep_command(text: str) -> bool:
    """Return True when the user asks J.A.R.V.I.S. to enter standby/sleep."""
    cleaned = text.strip()
    if not cleaned:
        return False
    clauses = [c.strip() for c in re.split(r"[.!?।]+", cleaned) if c.strip()]
    tail = clauses[-1] if clauses else cleaned
    if _NEGATE_SLEEP_RE.search(tail):
        return False
    return bool(_SLEEP_STANDALONE_RE.match(tail) or _SLEEP_CLAUSE_RE.search(tail))


def is_exit_command(text: str) -> bool:
    """Return True when the user asks to shut down the voice daemon."""
    return bool(_EXIT_RE.match(text.strip()))


def clean_for_speech(text: str) -> str:
    """Strip markdown syntax so Kokoro TTS reads replies naturally."""
    spoken = _CODE_BLOCK_RE.sub(" I have displayed the code on your screen. ", text)
    spoken = _MD_LINK_RE.sub(r"\1", spoken)
    spoken = re.sub(r"^#{1,6}\s+", "", spoken, flags=re.MULTILINE)
    spoken = re.sub(r"^\s*[-*+]\s+", "", spoken, flags=re.MULTILINE)
    spoken = re.sub(r"`([^`]+)`", r"\1", spoken)
    spoken = re.sub(r"[*_~]+", "", spoken)
    spoken = re.sub(r"\s+", " ", spoken).strip()
    return spoken


def listen_for_utterance(
    *,
    silence_threshold: int = 550,
    silence_seconds: float = 1.3,
    wait_timeout: Optional[float] = None,
    max_seconds: float = 25.0,
    should_abort: Optional[Callable[[], bool]] = None,
) -> Optional[bytes]:
    """Wait passively for speech above *silence_threshold*, then capture WAV."""
    import sounddevice as sd

    chunks_per_second = _SAMPLE_RATE / _CHUNK
    silence_chunks = max(1, int(silence_seconds * chunks_per_second))
    max_chunks = max(1, int(max_seconds * chunks_per_second))
    preroll: deque[bytes] = deque(maxlen=12)
    frames: list[bytes] = []
    has_speech = False
    silence_count = 0
    started = time.monotonic()

    with sd.RawInputStream(
        samplerate=_SAMPLE_RATE,
        channels=1,
        dtype="int16",
        blocksize=_CHUNK,
    ) as stream:
        while True:
            if should_abort is not None and should_abort():
                return None
            raw, _ = stream.read(_CHUNK)
            if should_abort is not None and should_abort():
                return None
            data = bytes(raw)
            amp = _rms(data)

            if not has_speech:
                preroll.append(data)
                if amp > silence_threshold:
                    has_speech = True
                    frames.extend(preroll)
                    silence_count = 0
                elif wait_timeout is not None and (time.monotonic() - started) >= wait_timeout:
                    return None
                continue

            frames.append(data)
            if amp > silence_threshold:
                silence_count = 0
            else:
                silence_count += 1
                if silence_count >= silence_chunks or len(frames) >= max_chunks:
                    break

    return _frames_to_wav(frames, _SAMPLE_RATE)


class JarvisVoiceAssistant:
    """Orchestrates continuous wake-word listening, tools, and British TTS."""

    def __init__(
        self,
        *,
        threshold: int = 550,
        follow_up_window: float = 14.0,
        always_active: bool = False,
    ) -> None:
        self.console = Console()
        self.threshold = threshold
        self.follow_up_window = follow_up_window
        self.always_active = always_active
        self.config = load_config()
        self.bus = EventBus()
        self.voice_session = VoiceSession(self.config)
        self._confirm_lock = threading.Lock()
        self.history: List[Message] = []
        self.memory_service: Any = None
        self.memory_backend: Any = None
        self.convo_archive: Any = None
        self.agent: Any = None
        self.engine: Any = None
        self.model_name: str = ""

    def initialize(self) -> None:
        """Load engine, tools, persona, memory, STT, and Kokoro TTS."""
        import openjarvis.agents  # noqa: F401
        import openjarvis.tools  # noqa: F401
        import jarvis_web_media  # noqa: F401
        import jarvis_memory_rules  # noqa: F401

        self.convo_archive = jarvis_memory_rules.ConversationArchive()

        resolved = get_engine(self.config, self.config.engine.default or None)
        if resolved is None:
            raise RuntimeError(
                "No inference engine reachable. Start Ollama (ollama serve) first."
            )
        _, raw_engine = resolved
        security = setup_security(self.config, raw_engine, self.bus)
        self.engine = security.engine

        self.model_name = (
            self.config.intelligence.default_model
            or self.config.intelligence.fallback_model
            or "gemini-3.5-flash-lite"
        )

        agent_key = self.config.agent.default_agent or "orchestrator"
        if not AgentRegistry.contains(agent_key):
            agent_key = "orchestrator"
        agent_cls = AgentRegistry.get(agent_key)

        tool_names = resolve_tool_names(
            None,
            getattr(self.config.tools, "enabled", None),
            getattr(self.config.agent, "tools", None),
        )
        tool_objs = _build_tools(tool_names, self.config, self.engine, self.model_name)

        kwargs: dict[str, Any] = {
            "bus": self.bus,
            "tools": tool_objs,
            "max_turns": self.config.agent.max_turns,
            "interactive": True,
            "confirm_callback": self._voice_confirm,
            "prompt_builder": SystemPromptBuilder(
                agent_template=self.config.agent.default_system_prompt or "",
                memory_files_config=self.config.memory_files,
                system_prompt_config=self.config.system_prompt,
            ),
        }
        kwargs.update(
            agent_security_kwargs(
                agent_cls,
                capability_policy=security.capability_policy,
                rate_limiter=security.rate_limiter,
                agent_id=agent_key,
            )
        )
        self.agent = agent_cls(self.engine, self.model_name, **kwargs)
        wire_agent_security(
            self.agent,
            bus=self.bus,
            capability_policy=security.capability_policy,
            rate_limiter=security.rate_limiter,
            agent_id=agent_key,
        )

        try:
            self.memory_service = build_memory_service(
                self.config, self.engine, self.model_name, event_bus=self.bus
            )
            if self.memory_service is not None:
                self.memory_service.start()
        except Exception:
            logger.debug("Memory service unavailable", exc_info=True)
            self.memory_service = None

        if self.config.agent.context_from_memory:
            self.memory_backend = _get_memory_backend(self.config)

        # Warm STT and Kokoro TTS synchronously so first wake has zero delay.
        stt = self.voice_session.get_stt_backend()
        if stt is None:
            raise RuntimeError("No speech-to-text backend available.")
        if hasattr(stt, "_ensure_model"):
            stt._ensure_model()

        tts = self.voice_session.get_tts_backend()
        if tts is not None and getattr(tts, "backend_id", "") == "kokoro":
            self.voice_session._synthesize(
                tts, "Ok.", self.voice_session.synth_kwargs_for(tts)
            )

    def _voice_confirm(self, prompt: str) -> bool:
        """Confirm privileged tool execution via spoken yes/no."""
        with self._confirm_lock:
            self.console.print(f"[yellow]Confirm action:[/yellow] {prompt}")
            summary = prompt if len(prompt) <= 160 else f"{prompt[:157]}..."
            speak(
                f"Confirmation required, sir: {summary}. Say yes to approve, or no to cancel.",
                self.console,
                self.voice_session,
            )
            wav = listen_for_utterance(
                silence_threshold=self.threshold,
                silence_seconds=1.0,
                wait_timeout=8.0,
                max_seconds=6.0,
            )
            if not wav:
                self.console.print("[dim]No confirmation heard; cancelled.[/dim]")
                return False
            reply = self._transcribe(wav)
            self.console.print(f"[dim]Confirmation heard:[/dim] {reply}")
            return bool(_APPROVE_RE.search(reply))

    def _transcribe(self, wav_bytes: bytes) -> str:
        stt = self.voice_session.get_stt_backend()
        res = stt.transcribe(
            wav_bytes,
            format="wav",
            language=self.voice_session.get_stt_language(),
            hotwords="Jarvis, wake up buddy",
        )
        return res.text.strip()

    def _speak(self, text: str) -> None:
        spoken = clean_for_speech(text)
        if spoken:
            speak(spoken, self.console, self.voice_session)

    def _reply(self, query: str) -> str:
        self.history.append(Message(role=Role.USER, content=query))
        ctx = AgentContext()

        if self.config.agent.context_from_memory:
            try:
                facts = (
                    self.memory_service.list_facts()
                    if self.memory_service is not None
                    and hasattr(self.memory_service, "list_facts")
                    else _get_memory_facts(self.config)
                )
                ctx_cfg = ContextConfig(
                    top_k=self.config.memory.context_top_k,
                    min_score=self.config.memory.context_min_score,
                    max_context_tokens=self.config.memory.context_max_tokens,
                )
                context_msgs = inject_context(
                    query,
                    [],
                    self.memory_backend,
                    config=ctx_cfg,
                    facts=facts,
                )
                if context_msgs:
                    ctx.conversation.add(context_msgs[0])
            except Exception:
                logger.debug("Context injection failed", exc_info=True)

        for msg in self.history[:-1][-20:]:
            ctx.conversation.add(msg)

        result = self.agent.run(
            f"{query}\n\n[Voice reply: respond in 1 to 3 concise spoken sentences without markdown formatting.]",
            context=ctx,
        )
        content = result.content if hasattr(result, "content") else str(result)
        self.history.append(Message(role=Role.ASSISTANT, content=content))
        publish_completed_exchange(self.bus, query, content, source="voice_loop")
        if self.convo_archive is not None:
            self.convo_archive.record(
                query, content, source="voice_loop", memory_backend=self.memory_backend
            )
        return content

    def run(self, *, greet: bool = True, once: bool = False) -> None:
        """Main wake-word + follow-up conversation loop."""
        self.console.print(
            Panel.fit(
                f"[bold cyan]J.A.R.V.I.S. Voice Mode Active[/bold cyan]\n"
                f"Model: [green]{self.model_name}[/green]  |  "
                f"Voice: [green]{self.config.speech.voice_id}[/green]  |  "
                f"Threshold: [yellow]{self.threshold}[/yellow]\n"
                f"Say [bold]'Hey Jarvis'[/bold] to begin, [bold]'Stand by'[/bold] to pause, or press Ctrl+C to exit.",
                border_style="cyan",
            )
        )
        if greet:
            self._speak("At your service, sir. Systems are online.")

        active_until = time.monotonic() + self.follow_up_window if self.always_active else 0.0

        while True:
            is_active = self.always_active or time.monotonic() < active_until
            if is_active:
                self.console.print("[cyan]● Active — listening for follow-up…[/cyan]")
                wav = listen_for_utterance(
                    silence_threshold=self.threshold,
                    silence_seconds=1.3,
                    wait_timeout=None if self.always_active else max(1.0, active_until - time.monotonic()),
                )
                if wav is None:
                    self.console.print("[dim]Returning to standby.[/dim]")
                    active_until = 0.0
                    if once:
                        break
                    continue
            else:
                self.console.print("[dim]○ Standby — listening for 'Hey Jarvis'…[/dim]")
                wav = listen_for_utterance(
                    silence_threshold=self.threshold,
                    silence_seconds=1.1,
                    wait_timeout=None,
                )
                if wav is None:
                    continue

            heard = self._transcribe(wav)
            if not heard:
                continue

            if is_exit_command(heard):
                self.console.print(f"[bold]You:[/bold] {heard}")
                self._speak("Powering down voice interface, sir.")
                break

            if is_active:
                if is_sleep_command(heard):
                    self.console.print(f"[bold]You:[/bold] {heard}")
                    self._speak("Very well, sir.")
                    active_until = 0.0
                    if once:
                        break
                    continue
                _, remainder = extract_wake_command(heard)
                query = remainder if remainder else heard
            else:
                triggered, query = extract_wake_command(heard)
                if not triggered:
                    self.console.print(f"[dim](ignored: {heard})[/dim]")
                    continue
                if not query:
                    self.console.print(f"[bold]You:[/bold] {heard}")
                    self._speak("Yes, sir?")
                    active_until = time.monotonic() + self.follow_up_window
                    continue

            self.console.print(f"\n[bold green]You:[/bold green] {query}")
            reply = self._reply(query)
            self.console.print()
            self.console.print(Markdown(reply))
            self.console.print()
            self._speak(reply)
            active_until = time.monotonic() + self.follow_up_window
            if once:
                break

    def close(self) -> None:
        if self.memory_service is not None:
            try:
                self.memory_service.stop()
            except Exception:
                pass


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        prog="jarvis-voice",
        description="Hands-free 'Hey Jarvis' wake-word and voice assistant loop.",
    )
    parser.add_argument(
        "--threshold",
        type=int,
        default=550,
        help="Microphone RMS amplitude threshold for speech detection (default: 550).",
    )
    parser.add_argument(
        "--follow-up-seconds",
        type=float,
        default=14.0,
        help="Seconds to stay awake after a reply without repeating 'Hey Jarvis' (default: 14).",
    )
    parser.add_argument(
        "--always-active",
        action="store_true",
        help="Skip wake-word standby and respond to every spoken phrase.",
    )
    parser.add_argument(
        "--no-greeting",
        action="store_true",
        help="Skip the spoken startup greeting.",
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="Process a single wake command and exit.",
    )
    args = parser.parse_args(argv)

    assistant = JarvisVoiceAssistant(
        threshold=args.threshold,
        follow_up_window=args.follow_up_seconds,
        always_active=args.always_active,
    )
    try:
        assistant.initialize()
        assistant.run(greet=not args.no_greeting, once=args.once)
    except KeyboardInterrupt:
        assistant.console.print("\n[dim]Standing by, sir.[/dim]")
    finally:
        assistant.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
