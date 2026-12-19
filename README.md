# J.A.R.V.I.S. Desktop HUD (Windows 10/11)

Native PySide6 floating holographic orb and maximized **Command Center** powered by **Gemini Live**, bilingual **English/Hindi** voice wake (`openwakeword` + Silero VAD + AGC), **Kokoro** offline TTS (`bm_george`), live Windows screen vision/clicking, and real signed-in **Google Chrome** control.

## Requirements
- **Windows 10 or 11** (uses Win32 `SendInput`, WMI brightness, and Chrome window controls)
- **Python 3.11, 3.12, or 3.13** (`numpy 2.2` does not yet ship Windows cp314 wheels)
- **Git for Windows**
- **Google Chrome** (optional: for `open_chrome` and `play_music`)
- **Gemini API key** from Google AI Studio

## Quick Start (One Command)
```powershell
powershell -ExecutionPolicy Bypass -File .\setup.ps1
```
`setup.ps1` creates a local `.venv`, installs OpenJarvis (with the Windows shell-safety patch) + all dependencies including **Kokoro TTS**, seeds `%USERPROFILE%\.openjarvis\config.toml` and `SOUL.md` if missing, pre-downloads speech models visibly, and creates a Desktop shortcut.

Then launch:
- **Floating Orb:** `.\launch.bat`
- **Maximized Command Center:** `.\launch.bat --command-center`
- **CLI Options:** `.\launch.bat --help` (`--background`, `--headphones`, `--active`, `--no-chimes`, `--model`, `--voice`)

On first run without `GEMINI_API_KEY`, J.A.R.V.I.S. opens a secure password prompt and saves your key to `%USERPROFILE%\.openjarvis\.env` (never committed). You can also copy `.env.example` to `.env`.

## Modules
| File | Purpose |
|---|---|
| `jarvis_hud.py` | Kinetic 3D floating orb (`HoloOrbWidget`), transient captions/confirm card, click-ring ripple, `Ctrl+Shift+Space` hotkey, system tray. |
| `jarvis_command_center.py` | Maximized architectural Command Center (`VOICE + TEXT`, dynamic GPU/RAM/Battery arc gauges, spectrum equalizers, reminders, tools). |
| `jarvis_live_hud.py` | Gemini Live audio/text loop, `.env` + first-run setup UI, config seeding, screen-watch streaming, reminder scheduling. |
| `jarvis_audio_wake.py` | Streaming `openwakeword` + Silero VAD + speech AGC wake detector. |
| `jarvis_screen_control.py` | Gemini Vision grounding + Win32 `SendInput` click/type/scroll/hotkey/focus tools with self-confirm protection. |
| `jarvis_web_media.py` | Real signed-in Google Chrome same-tab navigation, YouTube/YouTube Music/Spotify playback, hardware media keys. |
| `jarvis_system_control.py` | Safe Windows app launcher, Battery/RAM/NVIDIA GPU telemetry, brightness, clipboard bridge. |
| `jarvis_reminders.py` | SQLite timers & reminders with cached **Kokoro (`bm_george`)** offline speech (Windows SAPI fallback). |
| `jarvis_voice_loop.py` | Bilingual English/Hindi wake, sleep, and exit phrase helpers. |
| `jarvis_memory_rules.py` | Persistent `SOUL.md` / `MEMORY.md` / `USER.md` / SQLite memory integration. |
| `openjarvis_windows_safety.patch` | Optional `shell_exec` & confirmation safety hardening patch for upstream OpenJarvis. |

## Troubleshooting
- Logs are written to `%USERPROFILE%\.openjarvis\jarvis_hud.log`.
- Non-NVIDIA laptops display `N/A` (`No NVIDIA GPU`) gracefully on the GPU gauge without spawning missing subprocesses.
- Pass `-SkipModelWarmup` to `setup.ps1` if you prefer lazy model download on first use.
