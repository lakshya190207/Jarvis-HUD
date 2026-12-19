"""Low-latency streaming neural wake-word, Silero VAD, and gentle speech AGC."""

from __future__ import annotations

from collections import deque
from concurrent.futures import Future, ThreadPoolExecutor
import io
import logging
import threading
import time
from typing import Any, Callable, Optional, Tuple
import wave

from faster_whisper.vad import get_vad_model
import numpy as np
import sounddevice as sd

from openjarvis.speech.voice_io import _rms
from jarvis_voice_loop import extract_wake_command, is_exit_command, is_sleep_command

logger = logging.getLogger(__name__)

_RATE = 16000
_CHUNK = 512  # 32 ms @ 16 kHz (matches Silero VAD native window)
_OWW_STEP = 1280  # 80 ms @ 16 kHz (native OpenWakeWord frame)


class SileroVADStream:
    """Stateful streaming Silero VAD scorer (~0.04 ms per 32 ms chunk)."""

    def __init__(self) -> None:
        self._vad = get_vad_model()
        self._lock = threading.Lock()
        self.reset()

    def reset(self) -> None:
        with self._lock:
            self._h = np.zeros((1, 1, 128), dtype=np.float32)
            self._c = np.zeros((1, 1, 128), dtype=np.float32)
            self._ctx = np.zeros((1, 64), dtype=np.float32)

    def step_f32(self, chunk_f32: np.ndarray) -> float:
        """Score a 512-sample float32 frame in [-1, 1] and return speech probability."""
        if chunk_f32.size < _CHUNK:
            chunk_f32 = np.pad(chunk_f32, (0, _CHUNK - chunk_f32.size))
        elif chunk_f32.size > _CHUNK:
            chunk_f32 = chunk_f32[:_CHUNK]
        with self._lock:
            frame = np.concatenate([self._ctx, chunk_f32.reshape(1, _CHUNK)], axis=1)
            out, self._h, self._c = self._vad.session.run(
                None,
                {"input": frame, "h": self._h, "c": self._c},
            )
            self._ctx = chunk_f32[-64:].reshape(1, 64).astype(np.float32, copy=False)
            return float(np.asarray(out).reshape(-1)[0])

    def step_pcm(self, pcm_bytes: bytes) -> float:
        if len(pcm_bytes) < _CHUNK * 2:
            return 0.0
        f32 = np.frombuffer(pcm_bytes[: _CHUNK * 2], dtype=np.int16).astype(np.float32) / 32768.0
        return self.step_f32(f32)


class SpeechAGC:
    """Gentle automatic gain control that boosts quiet human speech without amplifying silence."""

    def __init__(self, target_rms: float = 1900.0, max_gain: float = 6.0) -> None:
        self.target_rms = target_rms
        self.max_gain = max_gain
        self._gain = 1.0

    def reset(self) -> None:
        self._gain = 1.0

    def process(self, pcm_bytes: bytes, speech_prob: float) -> Tuple[bytes, np.ndarray, float]:
        """Return ``(boosted_pcm16_bytes, boosted_float32, original_rms)``."""
        samples = np.frombuffer(pcm_bytes, dtype=np.int16).astype(np.float32)
        orig_rms = float(np.sqrt(np.mean(samples * samples))) if samples.size else 0.0

        if speech_prob >= 0.35 and orig_rms >= 40.0:
            desired = max(1.0, min(self.max_gain, self.target_rms / max(orig_rms, 75.0)))
            alpha = 0.32 if desired > self._gain else 0.14
            self._gain = self._gain * (1.0 - alpha) + desired * alpha
        else:
            self._gain = self._gain * 0.90 + 1.0 * 0.10

        if abs(self._gain - 1.0) <= 0.05:
            return pcm_bytes, samples / 32768.0, orig_rms

        boosted = np.clip(samples * self._gain, -32768.0, 32767.0).astype(np.int16)
        return boosted.tobytes(), boosted.astype(np.float32) / 32768.0, orig_rms


def _samples_to_wav(f32: np.ndarray) -> bytes:
    buf = io.BytesIO()
    pcm16 = np.clip(f32 * 32767.0, -32768, 32767).astype(np.int16)
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(_RATE)
        wf.writeframes(pcm16.tobytes())
    return buf.getvalue()


class StreamingWakeDetector:
    """Continuous dual-engine wake detector: instant OpenWakeWord (~80ms) + non-blocking Whisper."""

    def __init__(
        self,
        stt_backend: Any,
        *,
        language: Optional[str] = None,
        oww_threshold: float = 0.45,
        vad_threshold: float = 0.42,
        silence_seconds: float = 0.42,
        on_level: Optional[Callable[[float], None]] = None,
        on_speech_start: Optional[Callable[[], None]] = None,
    ) -> None:
        self.stt = stt_backend
        self.language = language
        self.oww_threshold = oww_threshold
        self.vad_threshold = vad_threshold
        self.silence_seconds = silence_seconds
        self.on_level = on_level
        self.on_speech_start = on_speech_start

        self.vad = SileroVADStream()
        self.agc = SpeechAGC()
        self._oww = self._load_openwakeword()
        self._stt_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="jarvis-wake-stt")

    @staticmethod
    def _load_openwakeword() -> Any:
        try:
            import openwakeword
            from openwakeword.model import Model

            try:
                return Model(wakeword_models=["hey_jarvis"], inference_framework="onnx")
            except Exception:
                openwakeword.utils.download_models(["hey_jarvis"])
                return Model(wakeword_models=["hey_jarvis"], inference_framework="onnx")
        except Exception as exc:
            logger.warning("OpenWakeWord unavailable (%s); using Silero-VAD Whisper wake only", exc)
            return None

    def _transcribe_segment(self, audio_f32: np.ndarray) -> str:
        if self.stt is None or audio_f32.size < int(_RATE * 0.35):
            return ""
        ensure = getattr(self.stt, "_ensure_model", None)
        if callable(ensure):
            try:
                model = ensure()
                segs, _ = model.transcribe(
                    audio_f32,
                    language=self.language,
                    beam_size=1,
                    vad_filter=False,
                    condition_on_previous_text=False,
                    initial_prompt="Hey Jarvis. जार्विस.",
                )
                return "".join(s.text for s in segs).strip()
            except Exception:
                logger.debug("Direct ndarray Whisper failed; falling back to WAV backend", exc_info=True)
        wav = _samples_to_wav(audio_f32)
        res = self.stt.transcribe(wav, format="wav", language=self.language, hotwords="Jarvis")
        return res.text.strip()

    def wait_for_wake(
        self,
        *,
        should_abort: Callable[[], bool],
        is_muted: Callable[[], bool],
    ) -> Optional[Tuple[str, str, Optional[bytes]]]:
        """Listen continuously without dropping frames and return ``(kind, text, pcm16k)``.

        ``kind`` is ``'oww'``, ``'whisper'``, ``'exit'``, or ``'sleep'``.
        Returns ``None`` when aborted.
        """
        self.vad.reset()
        self.agc.reset()
        if self._oww is not None:
            self._oww.reset()

        silence_chunks = max(4, int(self.silence_seconds * _RATE / _CHUNK))
        max_utterance_chunks = int(6.5 * _RATE / _CHUNK)
        pre_roll: deque[Tuple[np.ndarray, bytes]] = deque(maxlen=12)  # ~384 ms
        utt_f32: list[np.ndarray] = []
        in_speech = False
        quiet_chunks = 0
        recent_vad_peak = 0.0
        oww_pcm_buf = bytearray()
        cooldown_until = 0.0
        pending_stt: Optional[Future[str]] = None

        def _collect_stt_if_done() -> Optional[Tuple[str, str, Optional[bytes]]]:
            nonlocal pending_stt
            if pending_stt is None or not pending_stt.done():
                return None
            fut = pending_stt
            pending_stt = None
            audio_snapshot: np.ndarray = getattr(fut, "_audio_f32", np.empty(0, dtype=np.float32))
            try:
                heard = fut.result()
            except Exception as exc:
                logger.warning("Background wake STT error: %s", exc)
                return None
            if not heard:
                return None
            if is_exit_command(heard):
                return ("exit", heard, None)
            triggered, remainder = extract_wake_command(heard)
            if triggered:
                if remainder and is_sleep_command(remainder):
                    return ("sleep", remainder, None)
                pcm16 = np.clip(audio_snapshot * 32767.0, -32768, 32767).astype(np.int16).tobytes()
                return ("whisper", heard if not remainder else remainder, pcm16)
            return None

        while not should_abort():
            if is_muted():
                time.sleep(0.12)
                continue

            try:
                with sd.RawInputStream(
                    samplerate=_RATE,
                    channels=1,
                    dtype="int16",
                    blocksize=_CHUNK,
                ) as stream:
                    while not should_abort() and not is_muted():
                        hit = _collect_stt_if_done()
                        if hit is not None:
                            return hit

                        raw, _ = stream.read(_CHUNK)
                        if should_abort() or is_muted():
                            break

                        raw_bytes = bytes(raw)
                        raw_f32 = np.frombuffer(raw_bytes, dtype=np.int16).astype(np.float32) / 32768.0
                        prob = self.vad.step_f32(raw_f32)
                        recent_vad_peak = max(recent_vad_peak * 0.90, prob)

                        boosted_bytes, boosted_f32, _ = self.agc.process(raw_bytes, prob)
                        pre_roll.append((boosted_f32, boosted_bytes))

                        is_voice = prob >= self.vad_threshold
                        if is_voice and self.on_level is not None:
                            self.on_level(min(0.75, float(_rms(boosted_bytes)) / 1800.0))

                        # Path 1: Instant streaming OpenWakeWord (~80ms frames)
                        if self._oww is not None and time.monotonic() >= cooldown_until:
                            oww_pcm_buf.extend(boosted_bytes)
                            while len(oww_pcm_buf) >= _OWW_STEP * 2:
                                frame_bytes = bytes(oww_pcm_buf[: _OWW_STEP * 2])
                                del oww_pcm_buf[: _OWW_STEP * 2]
                                frame_i16 = np.frombuffer(frame_bytes, dtype=np.int16)
                                preds = self._oww.predict(frame_i16)
                                score = max(preds.values()) if preds else 0.0
                                if score >= self.oww_threshold and recent_vad_peak >= 0.30:
                                    self._oww.reset()
                                    oww_pcm_buf.clear()
                                    if self.on_speech_start is not None:
                                        self.on_speech_start()
                                    # Wait briefly (up to 0.30s) to see if user continues speaking right after "Hey Jarvis"
                                    tail_chunks = [b for _, b in list(pre_roll)[-10:]]
                                    post_speech = False
                                    quiet_after = 0
                                    wait_limit = int(0.30 * _RATE / _CHUNK)
                                    cont_limit = int(6.0 * _RATE / _CHUNK)
                                    for step_idx in range(cont_limit):
                                        if should_abort() or is_muted():
                                            return None
                                        r2, _ = stream.read(_CHUNK)
                                        r2_b = bytes(r2)
                                        p2 = self.vad.step_pcm(r2_b)
                                        b2_bytes, _, _ = self.agc.process(r2_b, p2)
                                        tail_chunks.append(b2_bytes)
                                        if p2 >= self.vad_threshold:
                                            post_speech = True
                                            quiet_after = 0
                                        else:
                                            quiet_after += 1
                                            if not post_speech and step_idx >= wait_limit:
                                                # Pure wake only ("Hey Jarvis") — connect immediately!
                                                return ("oww", "Hey Jarvis", None)
                                            if post_speech and quiet_after >= silence_chunks:
                                                break
                                    return ("oww", "", b"".join(tail_chunks))

                        # Path 2: Non-blocking Silero-VAD capture -> background Whisper fallback
                        if is_voice:
                            if not in_speech:
                                in_speech = True
                                quiet_chunks = 0
                                utt_f32 = [f for f, _ in pre_roll]
                            else:
                                utt_f32.append(boosted_f32)
                        elif in_speech:
                            utt_f32.append(boosted_f32)
                            quiet_chunks += 1
                            if quiet_chunks >= silence_chunks or len(utt_f32) >= max_utterance_chunks:
                                in_speech = False
                                quiet_chunks = 0
                                seg = np.concatenate(utt_f32) if utt_f32 else np.empty(0, dtype=np.float32)
                                utt_f32.clear()
                                if self.on_level is not None:
                                    self.on_level(0.0)
                                if pending_stt is None or pending_stt.done():
                                    fut = self._stt_pool.submit(self._transcribe_segment, seg)
                                    setattr(fut, "_audio_f32", seg)
                                    pending_stt = fut
                                    cooldown_until = time.monotonic() + 0.05
                        else:
                            if self.on_level is not None and recent_vad_peak < 0.25:
                                self.on_level(0.0)
            except sd.PortAudioError as exc:
                logger.warning("Audio input stream reset (%s); retrying in 0.6s", exc)
                time.sleep(0.6)

        return None

    def close(self) -> None:
        self._stt_pool.shutdown(wait=False, cancel_futures=True)
