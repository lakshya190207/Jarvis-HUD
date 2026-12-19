"""Real signed-in Google Chrome session reuse & media control for J.A.R.V.I.S."""

from __future__ import annotations

import ctypes
import json
import logging
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time
from typing import Any, Optional, Tuple
from urllib.parse import quote, quote_plus
import urllib.request

from openjarvis.core.registry import ToolRegistry
from openjarvis.core.types import ToolResult
from openjarvis.security.ssrf import check_ssrf
from openjarvis.tools._stubs import BaseTool, ToolSpec

from jarvis_screen_control import (
    ScreenClickTool,
    ScreenHotkeyTool,
    ScreenInspectTool,
    ScreenScrollTool,
    ScreenTypeTool,
    WindowEntry,
    find_windows_by_process,
    focus_hwnd_strict,
    win32_hotkey,
    win32_type_unicode,
)

logger = logging.getLogger(__name__)

# Win32 hardware media / volume key codes
_VK_MAP = {
    "mute": 0xAD,
    "unmute": 0xAD,
    "volume_down": 0xAE,
    "volume_up": 0xAF,
    "next": 0xB0,
    "skip": 0xB0,
    "previous": 0xB1,
    "prev": 0xB1,
    "back": 0xB1,
    "stop": 0xB2,
    "play_pause": 0xB3,
    "play": 0xB3,
    "pause": 0xB3,
    "resume": 0xB3,
    "toggle": 0xB3,
}
_KEYEVENTF_KEYUP = 0x0002
_CHROME_PROCESS_NAMES = ("chrome.exe", "msedge.exe")


def _find_chrome_executable() -> Optional[str]:
    """Locate the user's installed Google Chrome executable."""
    candidates = [
        shutil.which("chrome"),
        shutil.which("chrome.exe"),
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
        str(Path.home() / "AppData" / "Local" / "Google" / "Chrome" / "Application" / "chrome.exe"),
    ]
    for path in candidates:
        if path and Path(path).is_file():
            return str(path)
    return None


def _default_chrome_profile_dir() -> str:
    """Resolve the user's active real Chrome profile directory name (usually 'Default')."""
    local_app = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local"))
    local_state = local_app / "Google" / "Chrome" / "User Data" / "Local State"
    if local_state.is_file():
        try:
            data = json.loads(local_state.read_text(encoding="utf-8", errors="ignore"))
            profile = data.get("profile", {})
            last_used = str(profile.get("last_used") or "").strip()
            if last_used:
                return last_used
            info_cache = profile.get("info_cache", {})
            if isinstance(info_cache, dict) and info_cache:
                if "Default" in info_cache:
                    return "Default"
                return str(next(iter(info_cache.keys())))
        except Exception:
            pass
    return "Default"


def _find_existing_chrome_window() -> Optional[WindowEntry]:
    """Find an already-open Google Chrome window (prefers chrome.exe over msedge.exe)."""
    wins = find_windows_by_process(*_CHROME_PROCESS_NAMES)
    if not wins:
        return None
    for win in wins:
        if win.process_name.lower() == "chrome.exe" and not win.minimized:
            return win
    for win in wins:
        if win.process_name.lower() == "chrome.exe":
            return win
    return wins[0]


def _get_window_title(hwnd: int) -> str:
    if sys.platform != "win32" or not hwnd:
        return ""
    user32 = ctypes.windll.user32
    length = user32.GetWindowTextLengthW(hwnd)
    if length <= 0:
        return ""
    buf = ctypes.create_unicode_buffer(length + 1)
    user32.GetWindowTextW(hwnd, buf, length + 1)
    return buf.value.strip()


def _normalize_http_url(raw_url: str) -> str:
    url = raw_url.strip()
    if any(ord(ch) < 32 for ch in url):
        raise ValueError("URL contains invalid control characters.")
    if "://" not in url:
        url = f"https://{url}"
    scheme = url.split("://", 1)[0].lower()
    if scheme not in ("http", "https"):
        raise ValueError(f"Unsupported URL scheme '{scheme}'. Only http and https are allowed.")
    ssrf_err = check_ssrf(url)
    if ssrf_err:
        raise ValueError(f"URL blocked: {ssrf_err}")
    return url


def ensure_real_chrome(url: str = "", *, new_tab: bool = False) -> Tuple[WindowEntry, bool]:
    """Bring the user's real signed-in Chrome to front or navigate in the SAME active tab.

    Returns ``(chrome_window, launched_fresh)``.
    """
    existing = _find_existing_chrome_window()
    if existing is not None:
        focused = focus_hwnd_strict(existing.hwnd)
        if url:
            if not focused:
                raise RuntimeError(
                    "Found Chrome window but could not lock keyboard focus to navigate safely."
                )
            win32_hotkey("ctrl+t" if new_tab else "ctrl+l")
            time.sleep(0.12)
            if sys.platform == "win32" and ctypes.windll.user32.GetForegroundWindow() != existing.hwnd:
                raise RuntimeError("Chrome lost foreground focus before typing URL.")
            win32_type_unicode(url, clear=False, press_enter=True)
            time.sleep(0.45)
        refreshed_title = _get_window_title(existing.hwnd) or existing.title
        return (
            WindowEntry(
                hwnd=existing.hwnd,
                title=refreshed_title,
                process_name=existing.process_name,
                minimized=False,
                rect=existing.rect,
            ),
            False,
        )

    chrome_exe = _find_chrome_executable()
    if not chrome_exe:
        raise RuntimeError("Google Chrome executable was not found on this machine.")

    profile_dir = _default_chrome_profile_dir()
    cmd = [chrome_exe, f"--profile-directory={profile_dir}"]
    if url:
        cmd.append(url)

    creationflags = 0
    if sys.platform == "win32":
        creationflags = (
            getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
            | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
        )
    subprocess.Popen(
        cmd,
        creationflags=creationflags,
        close_fds=True,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )

    deadline = time.monotonic() + 5.0
    win: Optional[WindowEntry] = None
    while time.monotonic() < deadline:
        win = _find_existing_chrome_window()
        if win is not None:
            break
        time.sleep(0.15)
    if win is None:
        return (WindowEntry(hwnd=0, title="Google Chrome", process_name="chrome.exe", minimized=False, rect=(0, 0, 0, 0)), True)

    focus_hwnd_strict(win.hwnd)
    return win, True


def _resolve_youtube_watch(query: str) -> Optional[Tuple[str, str]]:
    """Fast server-side YouTube search parse returning ``(watch_url, video_title)``."""
    search_url = f"https://www.youtube.com/results?search_query={quote_plus(query)}"
    ssrf_err = check_ssrf(search_url)
    if ssrf_err:
        return None
    allow_shorts = "short" in query.lower()
    req = urllib.request.Request(
        search_url,
        headers={
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/134.0.0.0 Safari/537.36"
            ),
            "Accept-Language": "en-US,en;q=0.9",
            "Cookie": "SOCS=CAI",
        },
    )
    with urllib.request.urlopen(req, timeout=8) as resp:
        html = resp.read().decode("utf-8", errors="ignore")
    m = re.search(r"var ytInitialData\s*=\s*(\{.*?\});</script>", html, re.S)
    if not m:
        vid_m = re.search(r'"videoId":"([A-Za-z0-9_-]{11})"', html)
        return (f"https://www.youtube.com/watch?v={vid_m.group(1)}", query) if vid_m else None
    data = json.loads(m.group(1))

    def _walk(obj: Any) -> Optional[Tuple[str, str]]:
        if isinstance(obj, dict):
            for key in ("videoRenderer", "compactVideoRenderer", "gridVideoRenderer"):
                vr = obj.get(key)
                if isinstance(vr, dict):
                    vid = str(vr.get("videoId") or "").strip()
                    nav = str(
                        vr.get("navigationEndpoint", {})
                        .get("commandMetadata", {})
                        .get("webCommandMetadata", {})
                        .get("url", "")
                    )
                    runs = vr.get("title", {}).get("runs", [])
                    simple = str(vr.get("title", {}).get("simpleText", "") or "")
                    title = ("".join(str(r.get("text", "")) for r in runs) or simple).strip()
                    if vid and (allow_shorts or "/shorts/" not in nav):
                        return (f"https://www.youtube.com/watch?v={vid}", title or query)
            for v in obj.values():
                hit = _walk(v)
                if hit:
                    return hit
        elif isinstance(obj, list):
            for item in obj:
                hit = _walk(item)
                if hit:
                    return hit
        return None

    return _walk(data)


@ToolRegistry.register("open_chrome")
class OpenChromeTool(BaseTool):
    """Focus or navigate the user's real signed-in Google Chrome in the SAME tab."""

    tool_id = "open_chrome"
    is_local = True

    @property
    def spec(self) -> ToolSpec:
        return ToolSpec(
            name="open_chrome",
            description=(
                "Open or focus the user's REAL signed-in Google Chrome browser (Default profile "
                "with their logged-in accounts) and optionally open a URL in the SAME active tab "
                "without spawning duplicate windows or extra tabs unless new_tab=true."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "url": {
                        "type": "string",
                        "description": "Optional http(s) URL to open in the active tab.",
                    },
                    "new_tab": {
                        "type": "boolean",
                        "description": "Only set true when explicitly asked to open a new tab. Default: false.",
                    },
                },
            },
            category="browser",
        )

    def execute(self, **params: Any) -> ToolResult:
        raw_url = str(params.get("url") or "").strip()
        new_tab = bool(params.get("new_tab", False))
        target_url = ""
        if raw_url:
            try:
                target_url = _normalize_http_url(raw_url)
            except ValueError as exc:
                return ToolResult(tool_name="open_chrome", content=str(exc), success=False)

        try:
            win, launched_fresh = ensure_real_chrome(target_url, new_tab=new_tab)
        except Exception as exc:
            return ToolResult(tool_name="open_chrome", content=f"Chrome error: {exc}", success=False)

        profile = _default_chrome_profile_dir()
        if target_url:
            mode = (
                "in your real signed-in Chrome"
                if launched_fresh
                else ("in a new Chrome tab" if new_tab else "in the same active Chrome tab")
            )
            msg = f"Opened {target_url} {mode} (profile: {profile})."
        else:
            msg = (
                f"Launched your real signed-in Chrome ({profile} profile)."
                if launched_fresh
                else f"Brought your real signed-in Chrome ({win.title}) to the front."
            )
        return ToolResult(
            tool_name="open_chrome",
            content=msg,
            success=True,
            metadata={"url": target_url, "profile": profile, "launched_fresh": launched_fresh, "new_tab": new_tab},
        )


@ToolRegistry.register("play_music")
class PlayMusicTool(BaseTool):
    """Search and play music directly inside the user's real signed-in Chrome tab."""

    tool_id = "play_music"
    is_local = False

    @property
    def spec(self) -> ToolSpec:
        return ToolSpec(
            name="play_music",
            description=(
                "Play a requested song, artist, playlist, or music track inside the user's real "
                "signed-in Google Chrome window in the same active tab (supports English and Hindi songs "
                "on YouTube, YouTube Music, or Spotify)."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "Song name, artist, album, or music description (or empty to resume playback).",
                    },
                    "source": {
                        "type": "string",
                        "description": "Platform: 'youtube' (default), 'youtube_music', or 'spotify'.",
                    },
                },
                "required": ["query"],
            },
            category="browser",
        )

    def execute(self, **params: Any) -> ToolResult:
        query = str(params.get("query") or "").strip()
        source = str(params.get("source") or "youtube").strip().lower().replace(" ", "_")
        if source in ("yt", "yt_music", "youtubemusic"):
            source = "youtube_music" if "music" in source else "youtube"
        elif source not in ("youtube", "youtube_music", "spotify"):
            source = "youtube"

        if not query:
            MediaControlTool().execute(action="play_pause")
            return ToolResult(tool_name="play_music", content="Toggled media playback.", success=True)

        try:
            if source == "youtube":
                resolved = None
                try:
                    resolved = _resolve_youtube_watch(query)
                except Exception as exc:
                    logger.debug("Fast YouTube parse skipped (%s)", exc)

                if resolved is not None:
                    watch_url, title = resolved
                    ensure_real_chrome(watch_url, new_tab=False)
                    return ToolResult(
                        tool_name="play_music",
                        content=f"Now playing '{title}' on YouTube in your Chrome.",
                        success=True,
                        metadata={"source": "youtube", "title": title, "url": watch_url},
                    )

                search_url = f"https://www.youtube.com/results?search_query={quote_plus(query)}"
                win, _ = ensure_real_chrome(search_url, new_tab=False)
                time.sleep(2.0)
                click_res = ScreenClickTool().execute(
                    target="first main video title or thumbnail (not a Shorts item or Ad)",
                    window=win.process_name or "chrome.exe",
                )
                return ToolResult(
                    tool_name="play_music",
                    content=(
                        f"Opened YouTube search for '{query}' and started playback in your Chrome."
                        if click_res.success
                        else f"Opened YouTube search for '{query}' in your Chrome. {click_res.content}"
                    ),
                    success=click_res.success,
                    metadata={"source": "youtube", "url": search_url},
                )

            if source == "youtube_music":
                url = f"https://music.youtube.com/search?q={quote_plus(query)}"
            else:
                url = f"https://open.spotify.com/search/{quote(query)}"

            ssrf_err = check_ssrf(url)
            if ssrf_err:
                return ToolResult(tool_name="play_music", content=f"SSRF blocked: {ssrf_err}", success=False)

            win, _ = ensure_real_chrome(url, new_tab=False)
            time.sleep(2.0)
            click_res = ScreenClickTool().execute(
                target="the top Play button or top song result",
                window=win.process_name or "chrome.exe",
            )
            label = "YouTube Music" if source == "youtube_music" else "Spotify"
            return ToolResult(
                tool_name="play_music",
                content=(
                    f"Now playing '{query}' on {label} in your Chrome."
                    if click_res.success
                    else f"Opened '{query}' on {label} in your Chrome. {click_res.content}"
                ),
                success=click_res.success,
                metadata={"source": source, "url": url},
            )
        except Exception as exc:
            return ToolResult(tool_name="play_music", content=f"Music playback error: {exc}", success=False)


@ToolRegistry.register("media_control")
class MediaControlTool(BaseTool):
    """Control system-wide audio/media playback and volume via Windows media keys."""

    tool_id = "media_control"
    is_local = True

    @property
    def spec(self) -> ToolSpec:
        return ToolSpec(
            name="media_control",
            description=(
                "Control media playback or system volume globally (Chrome, YouTube, Spotify, VLC, "
                "Windows audio): 'play_pause', 'pause', 'resume', 'next', 'previous', 'stop', "
                "'volume_up', 'volume_down', 'mute'."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "description": "Action: play_pause, pause, resume, next, previous, stop, volume_up, volume_down, mute.",
                    },
                    "steps": {
                        "type": "integer",
                        "description": "Repeat count for volume_up/volume_down (default: 3).",
                    },
                },
                "required": ["action"],
            },
            category="system",
        )

    def execute(self, **params: Any) -> ToolResult:
        action = str(params.get("action") or "play_pause").strip().lower().replace("-", "_").replace(" ", "_")
        vk = _VK_MAP.get(action)
        if vk is None:
            return ToolResult(
                tool_name="media_control",
                content=f"Unknown media action '{action}'. Use play_pause, next, previous, stop, volume_up, volume_down, or mute.",
                success=False,
            )
        if sys.platform != "win32":
            return ToolResult(tool_name="media_control", content="Media keys require Windows.", success=False)

        raw_steps = params.get("steps")
        count = max(1, min(15, int(raw_steps))) if raw_steps is not None else (3 if "volume_" in action else 1)
        user32 = ctypes.windll.user32
        for _ in range(count):
            user32.keybd_event(vk, 0, 0, 0)
            user32.keybd_event(vk, 0, _KEYEVENTF_KEYUP, 0)
            if count > 1:
                time.sleep(0.03)
        return ToolResult(tool_name="media_control", content=f"Executed media action: {action}.", success=True)


def _chrome_proc_target() -> str:
    win = _find_existing_chrome_window()
    if win is None:
        win, _ = ensure_real_chrome()
    return win.process_name or "chrome.exe"


@ToolRegistry.register("web_click")
class WebClickTool(BaseTool):
    """Click/touch any visible element in the user's real Chrome window."""

    tool_id = "web_click"
    is_local = False

    @property
    def spec(self) -> ToolSpec:
        return ToolSpec(
            name="web_click",
            description="Click or touch a visible button, video, link, or UI element in Chrome.",
            parameters={
                "type": "object",
                "properties": {
                    "selector": {
                        "type": "string",
                        "description": "Visible text, button label, video title, or element description.",
                    },
                },
                "required": ["selector"],
            },
            category="browser",
        )

    def execute(self, **params: Any) -> ToolResult:
        selector = str(
            params.get("selector")
            or params.get("target")
            or params.get("text")
            or params.get("element")
            or ""
        ).strip()
        if not selector:
            return ToolResult(tool_name="web_click", content="No target selector provided.", success=False)
        res = ScreenClickTool().execute(target=selector, window=_chrome_proc_target())
        return ToolResult(tool_name="web_click", content=res.content, success=res.success, metadata=res.metadata)


@ToolRegistry.register("web_type")
class WebTypeTool(BaseTool):
    """Type into an input/search field in the user's real Chrome window."""

    tool_id = "web_type"
    is_local = False

    @property
    def spec(self) -> ToolSpec:
        return ToolSpec(
            name="web_type",
            description="Type text into a search bar or text input in Chrome and optionally press Enter.",
            parameters={
                "type": "object",
                "properties": {
                    "selector": {
                        "type": "string",
                        "description": "Visible input label/placeholder (e.g. 'Search bar', 'Address bar').",
                    },
                    "text": {"type": "string", "description": "Text to type."},
                    "clear": {"type": "boolean", "description": "Clear existing text first. Default: true."},
                    "press_enter": {"type": "boolean", "description": "Press Enter after typing. Default: false."},
                },
                "required": ["selector", "text"],
            },
            category="browser",
        )

    def execute(self, **params: Any) -> ToolResult:
        selector = str(params.get("selector") or "").strip()
        text = str(params.get("text") or "")
        clear = bool(params.get("clear", True))
        press_enter = bool(params.get("press_enter", False))
        res = ScreenTypeTool().execute(
            text=text,
            target=selector,
            clear=clear,
            press_enter=press_enter,
            window=_chrome_proc_target(),
        )
        return ToolResult(tool_name="web_type", content=res.content, success=res.success, metadata=res.metadata)


@ToolRegistry.register("browser_scroll")
class BrowserScrollTool(BaseTool):
    """Scroll the active real Chrome window."""

    tool_id = "browser_scroll"
    is_local = True

    @property
    def spec(self) -> ToolSpec:
        return ToolSpec(
            name="browser_scroll",
            description="Scroll the active Chrome window ('down', 'up', 'left', or 'right').",
            parameters={
                "type": "object",
                "properties": {
                    "direction": {"type": "string", "description": "Direction: 'down' (default), 'up', 'left', or 'right'."},
                    "clicks": {"type": "integer", "description": "Wheel notches to scroll. Default: 6."},
                },
            },
            category="browser",
        )

    def execute(self, **params: Any) -> ToolResult:
        direction = str(params.get("direction") or "down").strip().lower()
        clicks = int(params.get("clicks") or 6)
        res = ScreenScrollTool().execute(direction=direction, clicks=clicks, window=_chrome_proc_target())
        return ToolResult(tool_name="browser_scroll", content=res.content, success=res.success)


@ToolRegistry.register("browser_key")
class BrowserKeyTool(BaseTool):
    """Send a keyboard key or shortcut to the real Chrome window."""

    tool_id = "browser_key"
    is_local = True

    @property
    def spec(self) -> ToolSpec:
        return ToolSpec(
            name="browser_key",
            description="Press a keyboard key in Chrome (e.g. 'Enter', 'Space', 'Escape', 'PageDown', 'k', 'f').",
            parameters={
                "type": "object",
                "properties": {
                    "key": {"type": "string", "description": "Key name or chord."},
                },
                "required": ["key"],
            },
            category="browser",
        )

    def execute(self, **params: Any) -> ToolResult:
        key = str(params.get("key") or "").strip()
        res = ScreenHotkeyTool().execute(keys=key, window=_chrome_proc_target())
        return ToolResult(tool_name="browser_key", content=res.content, success=res.success)


@ToolRegistry.register("web_inspect")
class WebInspectTool(BaseTool):
    """Inspect what is currently open and clickable in the user's real Chrome window."""

    tool_id = "web_inspect"
    is_local = False

    @property
    def spec(self) -> ToolSpec:
        return ToolSpec(
            name="web_inspect",
            description="Inspect the current visible Chrome tab to see what buttons, videos, or inputs are on screen.",
            parameters={"type": "object", "properties": {}},
            category="browser",
        )

    def execute(self, **params: Any) -> ToolResult:
        ensure_real_chrome()
        res = ScreenInspectTool().execute(question="Describe the active Chrome webpage and list clickable elements.")
        return ToolResult(tool_name="web_inspect", content=res.content, success=res.success)


def install_headful_browser() -> None:
    """Backward-compatible shim: real Chrome integration requires no Playwright override."""
    return None


def close_browser() -> None:
    """Keep the user's real signed-in Chrome running untouched on HUD exit."""
    return None


__all__ = [
    "BrowserKeyTool",
    "BrowserScrollTool",
    "MediaControlTool",
    "OpenChromeTool",
    "PlayMusicTool",
    "WebClickTool",
    "WebInspectTool",
    "WebTypeTool",
    "close_browser",
    "ensure_real_chrome",
    "install_headful_browser",
]
