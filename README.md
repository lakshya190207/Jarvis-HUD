# J.A.R.V.I.S. Desktop HUD (Windows 10/11)

Native PySide6 floating holographic orb and maximized **Command Center** powered by **Gemini Live**, bilingual **English/Hindi** voice wake (`openwakeword` + Silero VAD + AGC), **Kokoro** offline TTS (`bm_george`), live Windows screen vision/clicking, and real signed-in **Google Chrome** control.

## Requirements
- **Windows 10 or 11** (uses Win32 `SendInput`, WMI brightness, and Chrome window controls)
- **Python 3.11, 3.12, or 3.13** (`numpy 2.2` does not yet ship Windows cp314 wheels)
- **Git for Windows**
- **Google Chrome** (optional: for `open_chrome` and `play_music`)
- **Gemini API key** from [Google AI Studio](https://aistudio.google.com/apikey)
- **~4–5 GB free disk space** (for `.venv`, PyTorch, Whisper `base`, OpenWakeWord `hey_jarvis`, and Kokoro-82M)

## Quick Start

### 1. Clone the repository
```powershell
git clone https://github.com/lakshya190207/Jarvis-HUD.git
cd Jarvis-HUD
```

### 2. Run the one-click installer
```powershell
powershell -ExecutionPolicy Bypass -File .\setup.ps1
```
`setup.ps1` performs the following automatically:
- Verifies Python `3.11–3.13` and `git`, then creates a local `.venv`.
- Clones upstream [OpenJarvis](https://github.com/open-jarvis/OpenJarvis) into `.openjarvis_src/` and applies `openjarvis_windows_safety.patch`.
- Installs OpenJarvis and all dependencies from `requirements.txt` (including **Kokoro TTS**; uses `uv` if installed, otherwise `pip`).
- Seeds `%USERPROFILE%\.openjarvis\config.toml` and `SOUL.md` if missing (existing files are never overwritten).
- Creates `.env` from `.env.example` (git-ignored).
- Pre-downloads `openwakeword` (`hey_jarvis`), `faster-whisper` (`base`), and `Kokoro-82M` (`bm_george`) with console progress (first run takes several minutes).
- Creates a **J.A.R.V.I.S. Command Center** shortcut on your Desktop.

Optional installer flags:
- `-SkipModelWarmup` — skip model pre-download during setup (downloads lazily on first use).
- `-SkipShortcut` — skip creating the Desktop shortcut.
- `-OpenJarvisDir <path>` — reuse an existing local OpenJarvis checkout instead of cloning into `.openjarvis_src/`.

### 3. Add your API key & launch
- **Maximized Command Center:** `.\launch.bat --command-center` *(or use the Desktop shortcut)*
- **Floating Orb:** `.\launch.bat`
- **CLI Options:** `.\launch.bat --help` (`--background`, `--headphones`, `--active`, `--no-chimes`, `--model`, `--voice`)

On first run without a real `GEMINI_API_KEY` (placeholder values in `.env` are automatically ignored), J.A.R.V.I.S. opens a secure password prompt and saves your key to `%USERPROFILE%\.openjarvis\.env`. You can also paste it into `.env` directly (`GEMINI_API_KEY=...`).

## Security & `.env`
- `.env`, `.env.*`, `*.env`, logs, SQLite databases, `MEMORY.md`, `USER.md`, and `.openjarvis_src/` are git-ignored — only `.env.example` (with a placeholder) is tracked.
- Never commit your `.env` file or share `%USERPROFILE%\.openjarvis\.env`.

## Everyday Usage
- **Wake:** Say **"Hey Jarvis"** (English or Hindi), press **`Ctrl+Shift+Space`**, or type in the Command Center console.
- **Standby / Exit:** Say **"go on standby"** to pause listening, or use the orb right-click / system tray menu to switch between Orb Mode, Command Center, and Quit.
- **Config & Persona:** Customize `%USERPROFILE%\.openjarvis\config.toml` and `%USERPROFILE%\.openjarvis\SOUL.md`.

## Updating
```powershell
cd Jarvis-HUD
git pull
powershell -ExecutionPolicy Bypass -File .\setup.ps1 -SkipModelWarmup
```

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
