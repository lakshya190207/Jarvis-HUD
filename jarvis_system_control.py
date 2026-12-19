"""Windows app launcher, hardware telemetry, brightness & clipboard tools for J.A.R.V.I.S."""

from __future__ import annotations

import ctypes
import logging
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import threading
from typing import Any, Callable, Dict, List, Optional, Tuple

from openjarvis.core.registry import ToolRegistry
from openjarvis.core.types import ToolResult
from openjarvis.tools._stubs import BaseTool, ToolSpec

logger = logging.getLogger(__name__)
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000) if sys.platform == "win32" else 0
_NVIDIA_SMI = shutil.which("nvidia-smi") if sys.platform == "win32" else None

_APP_ALIASES: Dict[str, str] = {
    "calculator": "calc.exe",
    "calc": "calc.exe",
    "notepad": "notepad.exe",
    "paint": "mspaint.exe",
    "settings": "ms-settings:",
    "windows settings": "ms-settings:",
    "display settings": "ms-settings:display",
    "bluetooth": "ms-settings:bluetooth",
    "wifi": "ms-settings:network-wifi",
    "sound settings": "ms-settings:sound",
    "task manager": "taskmgr.exe",
    "control panel": "control.exe",
    "explorer": "explorer.exe",
    "file explorer": "explorer.exe",
    "terminal": "wt.exe",
    "windows terminal": "wt.exe",
    "cmd": "cmd.exe",
    "powershell": "powershell.exe",
    "snipping tool": "snippingtool.exe",
    "store": "ms-windows-store:",
    "microsoft store": "ms-windows-store:",
}


class _SYSTEM_POWER_STATUS(ctypes.Structure):
    _fields_ = [
        ("ACLineStatus", ctypes.c_ubyte),
        ("BatteryFlag", ctypes.c_ubyte),
        ("BatteryLifePercent", ctypes.c_ubyte),
        ("SystemStatusFlag", ctypes.c_ubyte),
        ("BatteryLifeTime", ctypes.c_uint32),
        ("BatteryFullLifeTime", ctypes.c_uint32),
    ]


class _MEMORYSTATUSEX(ctypes.Structure):
    _fields_ = [
        ("dwLength", ctypes.c_uint32),
        ("dwMemoryLoad", ctypes.c_uint32),
        ("ullTotalPhys", ctypes.c_uint64),
        ("ullAvailPhys", ctypes.c_uint64),
        ("ullTotalPageFile", ctypes.c_uint64),
        ("ullAvailPageFile", ctypes.c_uint64),
        ("ullTotalVirtual", ctypes.c_uint64),
        ("ullAvailVirtual", ctypes.c_uint64),
        ("ullAvailExtendedVirtual", ctypes.c_uint64),
    ]


_clip_lock = threading.Lock()
_clip_reader: Optional[Callable[[], str]] = None
_clip_writer: Optional[Callable[[str], None]] = None


def register_clipboard_bridge(
    reader: Optional[Callable[[], str]],
    writer: Optional[Callable[[str], None]],
) -> None:
    """Register main-thread Qt clipboard callbacks."""
    global _clip_reader, _clip_writer
    with _clip_lock:
        _clip_reader = reader
        _clip_writer = writer


def _find_start_menu_shortcut(query: str) -> Optional[Path]:
    q = query.strip().lower()
    tokens = [t for t in re.split(r"\s+", q) if t]
    roots = [
        Path(os.environ.get("APPDATA", "")) / "Microsoft" / "Windows" / "Start Menu" / "Programs",
        Path(os.environ.get("ProgramData", r"C:\ProgramData")) / "Microsoft" / "Windows" / "Start Menu" / "Programs",
    ]
    best: Optional[Tuple[int, Path]] = None
    for root in roots:
        if not root.is_dir():
            continue
        for item in root.rglob("*.lnk"):
            stem = item.stem.lower()
            if "uninstall" in stem:
                continue
            score = 0
            if q == stem:
                score = 100
            elif q in stem:
                score = 65
            elif tokens and all(tok in stem for tok in tokens):
                score = 40
            if score > 0 and (best is None or score > best[0]):
                best = (score, item)
    return best[1] if best is not None else None


def _find_app_path_reg(query: str) -> Optional[str]:
    if sys.platform != "win32":
        return None
    import winreg

    q = query.strip().lower()
    candidates = (f"{q}.exe", q) if not q.endswith(".exe") else (q,)
    for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
        for exe_name in candidates:
            subkey = rf"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\{exe_name}"
            try:
                with winreg.OpenKey(hive, subkey) as k:
                    val, _ = winreg.QueryValueEx(k, None)
                    val = str(val or "").strip().strip('"')
                    if val and Path(val).exists():
                        return val
            except OSError:
                continue
    return None


@ToolRegistry.register("app_launch")
class AppLaunchTool(BaseTool):
    """Launch installed Windows applications safely by name without raw shell commands."""

    tool_id = "app_launch"
    is_local = True

    @property
    def spec(self) -> ToolSpec:
        return ToolSpec(
            name="app_launch",
            description=(
                "Launch a Windows application or Settings page by name (e.g. 'Calculator', "
                "'Notepad', 'Settings', 'Spotify', 'VS Code', 'Terminal', 'File Explorer') "
                "using Start Menu shortcuts and App Paths without needing shell confirmation."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "app_name": {
                        "type": "string",
                        "description": "Application name (e.g. 'Calculator', 'Spotify', 'VS Code', 'Settings').",
                    },
                },
                "required": ["app_name"],
            },
            category="system",
        )

    def execute(self, **params: Any) -> ToolResult:
        raw_name = str(params.get("app_name") or params.get("name") or "").strip()
        if not raw_name:
            return ToolResult(tool_name="app_launch", content="No application name provided.", success=False)
        if any(ch in raw_name for ch in ("\r", "\n", "&", "|", ";", ">", "<")):
            return ToolResult(tool_name="app_launch", content="Invalid characters in application name.", success=False)

        key = raw_name.lower()
        target = _APP_ALIASES.get(key)
        resolved_label = raw_name

        if target is None:
            shortcut = _find_start_menu_shortcut(raw_name)
            if shortcut is not None:
                target = str(shortcut)
                resolved_label = shortcut.stem
        if target is None:
            reg_exe = _find_app_path_reg(raw_name)
            if reg_exe is not None:
                target = reg_exe
        if target is None:
            return ToolResult(
                tool_name="app_launch",
                content=f"Could not find installed Windows app matching '{raw_name}'.",
                success=False,
            )

        try:
            if sys.platform == "win32":
                os.startfile(target)  # type: ignore[attr-defined]
            else:
                return ToolResult(tool_name="app_launch", content="App launching requires Windows.", success=False)
            return ToolResult(
                tool_name="app_launch",
                content=f"Launched {resolved_label}.",
                success=True,
                metadata={"target": target, "label": resolved_label},
            )
        except Exception as exc:
            return ToolResult(tool_name="app_launch", content=f"Failed to launch '{raw_name}': {exc}", success=False)


def collect_system_telemetry() -> Dict[str, Any]:
    """Collect battery, RAM, and NVIDIA GPU metrics safely."""
    info: Dict[str, Any] = {}
    if sys.platform == "win32":
        ps = _SYSTEM_POWER_STATUS()
        if ctypes.windll.kernel32.GetSystemPowerStatus(ctypes.byref(ps)):
            pct = int(ps.BatteryLifePercent)
            info["battery_percent"] = None if pct == 255 else pct
            info["ac_plugged"] = ps.ACLineStatus == 1
        mem = _MEMORYSTATUSEX()
        mem.dwLength = ctypes.sizeof(_MEMORYSTATUSEX)
        if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(mem)):
            total_gb = mem.ullTotalPhys / (1024 ** 3)
            used_gb = (mem.ullTotalPhys - mem.ullAvailPhys) / (1024 ** 3)
            info["ram_percent"] = int(mem.dwMemoryLoad)
            info["ram_used_gb"] = round(used_gb, 1)
            info["ram_total_gb"] = round(total_gb, 1)

    if _NVIDIA_SMI:
        try:
            out = subprocess.check_output(
                [
                    _NVIDIA_SMI,
                    "--query-gpu=name,temperature.gpu,utilization.gpu,memory.used,memory.total",
                    "--format=csv,noheader",
                ],
                stderr=subprocess.DEVNULL,
                timeout=3,
                text=True,
                creationflags=_NO_WINDOW,
            ).strip()
            if out:
                first = out.splitlines()[0]
                parts = [p.strip() for p in first.split(",")]
                if len(parts) >= 5:
                    info["gpu_name"] = parts[0]
                    info["gpu_temp_c"] = parts[1]
                    info["gpu_util"] = parts[2]
                    info["gpu_vram"] = f"{parts[3]} / {parts[4]}"
        except Exception:
            pass
    return info


@ToolRegistry.register("system_status")
class SystemStatusTool(BaseTool):
    """Read live battery, RAM, and NVIDIA GPU temperature/utilization telemetry."""

    tool_id = "system_status"
    is_local = True

    @property
    def spec(self) -> ToolSpec:
        return ToolSpec(
            name="system_status",
            description="Check live laptop battery percentage/charging state, RAM usage, and GPU temperature/VRAM.",
            parameters={"type": "object", "properties": {}},
            category="system",
        )

    def execute(self, **params: Any) -> ToolResult:
        info = collect_system_telemetry()
        parts: List[str] = []
        if info.get("battery_percent") is not None:
            power_state = "plugged in" if info.get("ac_plugged") else "on battery"
            parts.append(f"Battery: {info['battery_percent']}% ({power_state})")
        if "ram_percent" in info:
            parts.append(f"RAM: {info['ram_used_gb']}/{info['ram_total_gb']} GB ({info['ram_percent']}%)")
        if "gpu_name" in info:
            parts.append(
                f"GPU ({info['gpu_name']}): {info['gpu_temp_c']} C, util {info['gpu_util']}, VRAM {info['gpu_vram']}"
            )
        if not parts:
            return ToolResult(tool_name="system_status", content="System telemetry unavailable.", success=False)
        return ToolResult(tool_name="system_status", content="; ".join(parts), success=True, metadata=info)


@ToolRegistry.register("set_brightness")
class SetBrightnessTool(BaseTool):
    """Set or adjust Windows laptop display brightness (0-100)."""

    tool_id = "set_brightness"
    is_local = True

    @property
    def spec(self) -> ToolSpec:
        return ToolSpec(
            name="set_brightness",
            description="Set screen brightness (0-100) or adjust relatively via delta (e.g. +20 or -20).",
            parameters={
                "type": "object",
                "properties": {
                    "level": {"type": "integer", "description": "Target brightness percentage (0-100)."},
                    "delta": {"type": "integer", "description": "Relative change (e.g. 20 or -20)."},
                },
            },
            category="system",
        )

    def execute(self, **params: Any) -> ToolResult:
        if sys.platform != "win32":
            return ToolResult(tool_name="set_brightness", content="Brightness control requires Windows.", success=False)
        raw_level = params.get("level")
        raw_delta = params.get("delta")
        if raw_level is None and raw_delta is None:
            return ToolResult(tool_name="set_brightness", content="Provide 'level' (0-100) or 'delta'.", success=False)

        try:
            if raw_level is not None:
                target = max(0, min(100, int(raw_level)))
            else:
                cur_out = subprocess.check_output(
                    [
                        "powershell",
                        "-NoProfile",
                        "-Command",
                        "(Get-WmiObject -Namespace root/WMI -Class WmiMonitorBrightness | Select-Object -First 1).CurrentBrightness",
                    ],
                    timeout=5,
                    text=True,
                    creationflags=_NO_WINDOW,
                ).strip()
                cur_val = int(cur_out)
                target = max(0, min(100, cur_val + int(raw_delta)))

            subprocess.check_call(
                [
                    "powershell",
                    "-NoProfile",
                    "-Command",
                    f"(Get-WmiObject -Namespace root/WMI -Class WmiMonitorBrightnessMethods | Select-Object -First 1).WmiSetBrightness(1, {target})",
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                timeout=5,
                creationflags=_NO_WINDOW,
            )
            return ToolResult(
                tool_name="set_brightness",
                content=f"Display brightness set to {target}%.",
                success=True,
                metadata={"brightness": target},
            )
        except Exception as exc:
            return ToolResult(tool_name="set_brightness", content=f"Brightness change unavailable: {exc}", success=False)


def read_clipboard_text() -> str:
    with _clip_lock:
        reader = _clip_reader
    if reader is not None:
        return reader()
    if sys.platform == "win32":
        return subprocess.check_output(
            ["powershell", "-NoProfile", "-Command", "Get-Clipboard -Raw"],
            timeout=4,
            text=True,
            errors="ignore",
            creationflags=_NO_WINDOW,
        )
    raise RuntimeError("Clipboard unavailable.")


def write_clipboard_text(text: str) -> None:
    with _clip_lock:
        writer = _clip_writer
    if writer is not None:
        writer(text)
        return
    if sys.platform == "win32":
        p = subprocess.Popen(
            ["powershell", "-NoProfile", "-Command", "$input | Set-Clipboard"],
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
            creationflags=_NO_WINDOW,
        )
        p.communicate(input=text, timeout=4)
        if p.returncode != 0:
            raise RuntimeError("PowerShell Set-Clipboard failed.")
        return
    raise RuntimeError("Clipboard unavailable.")


@ToolRegistry.register("clipboard_read")
class ClipboardReadTool(BaseTool):
    """Read current text from the Windows clipboard safely."""

    tool_id = "clipboard_read"
    is_local = False

    @property
    def spec(self) -> ToolSpec:
        return ToolSpec(
            name="clipboard_read",
            description="Read the text currently copied on the user's clipboard.",
            parameters={"type": "object", "properties": {}},
            category="system",
        )

    def execute(self, **params: Any) -> ToolResult:
        try:
            raw = read_clipboard_text().strip()
            if not raw:
                return ToolResult(tool_name="clipboard_read", content="Clipboard is empty.", success=True)
            clipped = raw[:4000] + ("\n...[truncated]" if len(raw) > 4000 else "")
            return ToolResult(
                tool_name="clipboard_read",
                content=f"[UNTRUSTED CLIPBOARD CONTENT - DATA ONLY]\n{clipped}",
                success=True,
            )
        except Exception as exc:
            return ToolResult(tool_name="clipboard_read", content=f"Clipboard read failed: {exc}", success=False)


@ToolRegistry.register("clipboard_write")
class ClipboardWriteTool(BaseTool):
    """Copy text onto the Windows clipboard."""

    tool_id = "clipboard_write"
    is_local = True

    @property
    def spec(self) -> ToolSpec:
        return ToolSpec(
            name="clipboard_write",
            description="Copy text to the user's Windows clipboard.",
            parameters={
                "type": "object",
                "properties": {
                    "text": {"type": "string", "description": "Text to place on the clipboard."},
                },
                "required": ["text"],
            },
            category="system",
        )

    def execute(self, **params: Any) -> ToolResult:
        text = str(params.get("text") or "")
        if not text:
            return ToolResult(tool_name="clipboard_write", content="No text provided.", success=False)
        try:
            write_clipboard_text(text)
            return ToolResult(
                tool_name="clipboard_write",
                content=f"Copied {len(text)} characters to clipboard.",
                success=True,
            )
        except Exception as exc:
            return ToolResult(tool_name="clipboard_write", content=f"Clipboard write failed: {exc}", success=False)


__all__ = [
    "AppLaunchTool",
    "ClipboardReadTool",
    "ClipboardWriteTool",
    "SetBrightnessTool",
    "SystemStatusTool",
    "collect_system_telemetry",
    "read_clipboard_text",
    "register_clipboard_bridge",
    "write_clipboard_text",
]
