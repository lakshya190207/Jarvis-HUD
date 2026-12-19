"""Minimalist precision 3D-projected holographic orb overlay for J.A.R.V.I.S."""

from __future__ import annotations

import ctypes
from ctypes import wintypes
import math
import sys
from typing import Callable, List, Optional

import numpy as np
from PySide6.QtCore import (
    QAbstractNativeEventFilter,
    QObject,
    QPoint,
    QPointF,
    QRectF,
    Qt,
    QTimer,
    Signal,
)
from PySide6.QtGui import (
    QAction,
    QColor,
    QIcon,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
    QRadialGradient,
    QLinearGradient,
)
from PySide6.QtWidgets import (
    QApplication,
    QFrame,
    QHBoxLayout,
    QLabel,
    QMenu,
    QPushButton,
    QSizePolicy,
    QSystemTrayIcon,
    QVBoxLayout,
    QWidget,
)

# Win32 global hotkey constants (Ctrl + Shift + Space)
_WM_HOTKEY = 0x0312
_MOD_CONTROL = 0x0002
_MOD_SHIFT = 0x0004
_MOD_NOREPEAT = 0x4000
_VK_SPACE = 0x20
_HOTKEY_ID = 0x4A56  # "JV"

# Calibrated /taste-design palette: Charcoal Obsidian + one restrained primary Ice-Sky accent (<80% sat)
# Amber reserved strictly for thinking / confirmation gates.
_STATE_THEMES = {
    "standby": {
        "rgb": (125, 211, 252),   # Soft Ice-Sky (#7DD3FC)
        "dot": "#7DD3FC",
        "label": "Standby",
        "speed": 0.42,
        "energy": 0.18,
    },
    "listening": {
        "rgb": (103, 232, 249),   # Bright Pale Cyan (#67E8F9)
        "dot": "#67E8F9",
        "label": "Listening",
        "speed": 1.05,
        "energy": 0.72,
    },
    "thinking": {
        "rgb": (245, 158, 11),    # Calibrated Amber (#F59E0B)
        "dot": "#F59E0B",
        "label": "Thinking",
        "speed": 1.65,
        "energy": 0.85,
    },
    "speaking": {
        "rgb": (147, 197, 253),   # Luminous Platinum-Blue (#93C5FD)
        "dot": "#93C5FD",
        "label": "Speaking",
        "speed": 1.20,
        "energy": 0.90,
    },
    "confirm": {
        "rgb": (217, 119, 6),     # Amber Caution (#D97706)
        "dot": "#D97706",
        "label": "Confirm Action",
        "speed": 0.95,
        "energy": 0.80,
    },
    "muted": {
        "rgb": (100, 116, 139),   # Dormant Slate (#64748B)
        "dot": "#64748B",
        "label": "Mic Muted",
        "speed": 0.08,
        "energy": 0.06,
    },
}

_WAVE_POINTS = 32
_FIB_COUNT = 120


def register_hud_web_scheme() -> None:
    """Kept for caller compatibility; native HiDPI QPainter core needs no Chromium scheme."""
    return


def _build_fibonacci_lattice(n: int = _FIB_COUNT) -> np.ndarray:
    """Generate *n* evenly distributed unit-sphere coordinates using the golden angle."""
    idx = np.arange(n, dtype=np.float32) + 0.5
    phi = np.arccos(1.0 - 2.0 * idx / n)
    theta = math.pi * (1.0 + math.sqrt(5.0)) * idx
    x = np.sin(phi) * np.cos(theta)
    y = np.cos(phi)
    z = np.sin(phi) * np.sin(theta)
    return np.stack([x, y, z], axis=1)


def _build_constellation_edges(pts: np.ndarray, max_dist: float = 0.43) -> np.ndarray:
    """Precompute nearest-neighbor wireframe edges on unit sphere once at startup."""
    diff = pts[:, None, :] - pts[None, :, :]
    dist = np.linalg.norm(diff, axis=-1)
    ii, jj = np.where((dist < max_dist) & (np.arange(len(pts))[:, None] < np.arange(len(pts))[None, :]))
    return np.stack([ii, jj], axis=1).astype(np.int32)


def _smooth_closed_path(points: List[QPointF]) -> QPainterPath:
    """Build a silky smooth closed quadratic Bezier loop through *points*."""
    n = len(points)
    path = QPainterPath()
    if n < 3:
        return path
    mids = [
        QPointF(
            (points[i].x() + points[(i + 1) % n].x()) * 0.5,
            (points[i].y() + points[(i + 1) % n].y()) * 0.5,
        )
        for i in range(n)
    ]
    path.moveTo(mids[-1])
    for i in range(n):
        path.quadTo(points[i], mids[i])
    path.closeSubpath()
    return path


def _create_tray_icon(dot_hex: str = "#7DD3FC") -> QIcon:
    """Paint a crisp obsidian lens icon for the Windows system tray."""
    pix = QPixmap(64, 64)
    pix.fill(Qt.GlobalColor.transparent)
    p = QPainter(pix)
    p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    c = QColor(dot_hex)

    p.setPen(QPen(QColor(226, 232, 240, 140), 2.5))
    p.setBrush(QColor(15, 19, 26, 248))
    p.drawEllipse(QRectF(5, 5, 54, 54))

    glow = QRadialGradient(32, 32, 20)
    glow.setColorAt(0.0, QColor(248, 250, 252, 255))
    glow.setColorAt(0.42, QColor(c.red(), c.green(), c.blue(), 220))
    glow.setColorAt(1.0, QColor(c.red(), c.green(), c.blue(), 0))
    p.setPen(Qt.PenStyle.NoPen)
    p.setBrush(glow)
    p.drawEllipse(QRectF(12, 12, 40, 40))
    p.end()
    return QIcon(pix)


class HudBridge(QObject):
    """Thread-safe signal bridge from asyncio voice workers to the Qt HUD."""

    state_changed = Signal(str)
    caption_changed = Signal(str, str)
    level_changed = Signal(float)
    spectrum_changed = Signal(list)
    latency_changed = Signal(int)
    tool_changed = Signal(str)
    confirm_requested = Signal(str)
    confirm_cleared = Signal()
    shutdown_requested = Signal()
    click_pulse_requested = Signal(int, int)


class _ClickRippleOverlay(QWidget):
    """Brief non-interactive halo showing where screen_click tapped on screen."""

    def __init__(self) -> None:
        super().__init__()
        self.setFixedSize(56, 56)
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
            | Qt.WindowType.WindowDoesNotAcceptFocus
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        self._step = 0
        self._timer = QTimer(self)
        self._timer.setInterval(16)
        self._timer.timeout.connect(self._tick)

    def pulse_at(self, phys_x: int, phys_y: int) -> None:
        dpr = 1.0
        scr = QApplication.screenAt(QPoint(phys_x, phys_y)) or QApplication.primaryScreen()
        if scr is not None:
            dpr = float(scr.devicePixelRatio() or 1.0)
        lx = int(round(phys_x / dpr)) - self.width() // 2
        ly = int(round(phys_y / dpr)) - self.height() // 2
        self._step = 0
        self.move(lx, ly)
        self.show()
        self.raise_()
        self._timer.start()
        self.update()

    def _tick(self) -> None:
        self._step += 1
        if self._step >= 12:
            self._timer.stop()
            self.hide()
            return
        self.update()

    def paintEvent(self, _event) -> None:
        t = self._step / 12.0
        alpha = int(max(0, (1.0 - t) * 220))
        rad = 6.0 + t * 18.0
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        cx, cy = self.width() * 0.5, self.height() * 0.5
        p.setPen(QPen(QColor(125, 211, 252, alpha), 2.0))
        p.setBrush(QColor(125, 211, 252, int(alpha * 0.18)))
        p.drawEllipse(QPointF(cx, cy), rad, rad)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QColor(240, 249, 255, alpha))
        p.drawEllipse(QPointF(cx, cy), 2.6, 2.6)


class _WinHotkeyFilter(QAbstractNativeEventFilter):
    """Listen for Win32 WM_HOTKEY events to toggle HUD visibility."""

    def __init__(self, callback: Callable[[], None]) -> None:
        super().__init__()
        self._callback = callback

    def nativeEventFilter(self, event_type, message):  # type: ignore[override]
        if sys.platform == "win32" and event_type == b"windows_generic_MSG":
            msg = wintypes.MSG.from_address(int(message))
            if msg.message == _WM_HOTKEY and msg.wParam == _HOTKEY_ID:
                self._callback()
                return True, 0
        return False, 0


class HoloOrbWidget(QWidget):
    """Floating precision Charcoal Obsidian lens with 3D-projected constellation & optic rings."""

    clicked = Signal()
    drag_delta = Signal(QPoint)
    context_menu_requested = Signal(QPoint)

    def __init__(self, parent: Optional[QWidget] = None, *, size: int = 168) -> None:
        super().__init__(parent)
        self.setFixedSize(size, size)
        self.setCursor(Qt.CursorShape.PointingHandCursor)

        self._lattice = _build_fibonacci_lattice(_FIB_COUNT)
        self._edges = _build_constellation_edges(self._lattice)
        self._state = "standby"
        self._rgb = np.array([125.0, 211.0, 252.0], dtype=np.float32)
        self._level = 0.0
        self._smooth_level = 0.0
        self._phase = 0.0
        self._bands = np.zeros(_WAVE_POINTS, dtype=np.float32)
        self._smooth_bands = np.zeros(_WAVE_POINTS, dtype=np.float32)
        self._active_tool = ""
        self._hovered = False
        self._hover_offset = QPointF(0.0, 0.0)
        self._drag_origin: Optional[QPoint] = None
        self._drag_moved = False

        self._timer = QTimer(self)
        self._timer.setInterval(16)
        self._timer.timeout.connect(self._tick)
        self._timer.start()

    def set_state(self, state: str) -> None:
        if state in _STATE_THEMES:
            self._state = state

    def set_tool(self, tool_name: str) -> None:
        self._active_tool = tool_name.strip()

    def set_level(self, level: float) -> None:
        self._level = max(0.0, min(1.0, float(level)))

    def set_spectrum(self, bands: list) -> None:
        if not bands:
            return
        n = len(bands)
        for i in range(_WAVE_POINTS):
            src = (i * n) // _WAVE_POINTS
            self._bands[i] = max(0.0, min(1.0, float(bands[src])))

    def _tick(self) -> None:
        theme = _STATE_THEMES.get(self._state, _STATE_THEMES["standby"])
        target_rgb = np.array(theme["rgb"], dtype=np.float32)
        self._rgb = self._rgb * 0.88 + target_rgb * 0.12

        self._phase = (self._phase + 0.016 * theme["speed"] * 1.45) % (200.0 * math.pi)
        self._smooth_level = self._smooth_level * 0.74 + self._level * 0.26
        self._level *= 0.88

        idx = np.arange(_WAVE_POINTS, dtype=np.float32)
        if self._state == "standby":
            targets = 0.05 + 0.03 * np.sin(self._phase * 1.6 + idx * 0.38)
        elif self._state == "thinking":
            targets = 0.16 + 0.10 * np.sin(self._phase * 2.8 + idx * 0.55)
        else:
            targets = self._bands
        self._smooth_bands = self._smooth_bands * 0.74 + targets * 0.26
        self._bands *= 0.84
        self.update()

    def enterEvent(self, event) -> None:
        self._hovered = True
        super().enterEvent(event)

    def showEvent(self, event) -> None:
        if not self._timer.isActive():
            self._timer.start()
        super().showEvent(event)

    def hideEvent(self, event) -> None:
        self._timer.stop()
        super().hideEvent(event)

    def leaveEvent(self, event) -> None:
        self._hovered = False
        self._hover_offset = QPointF(0.0, 0.0)
        super().leaveEvent(event)

    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self._drag_origin = event.globalPosition().toPoint()
            self._drag_moved = False
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event) -> None:
        pos = event.position()
        self._hover_offset = QPointF(
            (pos.x() / max(1, self.width()) - 0.5) * 0.35,
            (pos.y() / max(1, self.height()) - 0.5) * 0.35,
        )
        if self._drag_origin is not None and event.buttons() & Qt.MouseButton.LeftButton:
            cur = event.globalPosition().toPoint()
            delta = cur - self._drag_origin
            if self._drag_moved or delta.manhattanLength() > 5:
                self._drag_moved = True
                self.setCursor(Qt.CursorShape.ClosedHandCursor)
                self.drag_delta.emit(delta)
                self._drag_origin = cur
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self.setCursor(Qt.CursorShape.PointingHandCursor)
            if not self._drag_moved:
                self.clicked.emit()
            self._drag_origin = None
        super().mouseReleaseEvent(event)

    def contextMenuEvent(self, event) -> None:
        self.context_menu_requested.emit(event.globalPos())

    def paintEvent(self, _event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)

        r_col, g_col, b_col = int(self._rgb[0]), int(self._rgb[1]), int(self._rgb[2])
        accent = QColor(r_col, g_col, b_col)
        cx = self.width() * 0.5
        cy = self.height() * 0.5
        energy = self._smooth_level
        theme = _STATE_THEMES.get(self._state, _STATE_THEMES["standby"])
        base_glow = theme["energy"]
        pulse = 0.5 + 0.5 * math.sin(self._phase * 1.9)

        # 1. Soft atmospheric elevation halo (physical depth over light & dark wallpapers)
        lens_r = min(self.width(), self.height()) * 0.375
        halo_r = lens_r + 16.0 + energy * 5.5
        halo = QRadialGradient(cx, cy + 2.5, halo_r)
        halo.setColorAt(0.0, QColor(10, 14, 22, 175))
        halo.setColorAt(0.76, QColor(r_col, g_col, b_col, int(24 + energy * 48)))
        halo.setColorAt(1.0, QColor(10, 14, 22, 0))
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(halo)
        painter.drawEllipse(QRectF(cx - halo_r, cy - halo_r, halo_r * 2, halo_r * 2))

        # 1b. Counter-rotating segmented outer gyroscope caliper hairlines (restrained precision)
        deg_phase = math.degrees(self._phase)
        caliper_alpha = int(70 + base_glow * 55 + energy * 68)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        outer_arc_r = lens_r + 4.5
        arc_rect = QRectF(cx - outer_arc_r, cy - outer_arc_r, outer_arc_r * 2, outer_arc_r * 2)
        painter.setPen(QPen(QColor(r_col, g_col, b_col, caliper_alpha), 1.0, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
        rot_cw = -(deg_phase * 0.65)
        for start_deg in (20.0, 200.0):
            painter.drawArc(arc_rect, int((rot_cw + start_deg) * 16), int((48.0 + energy * 22.0) * 16))

        inner_arc_r = lens_r + 7.5
        arc_rect2 = QRectF(cx - inner_arc_r, cy - inner_arc_r, inner_arc_r * 2, inner_arc_r * 2)
        painter.setPen(QPen(QColor(224, 242, 254, int(caliper_alpha * 0.45)), 0.7, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
        rot_ccw = deg_phase * 0.92
        for start_deg in (95.0, 275.0):
            painter.drawArc(arc_rect2, int((rot_ccw + start_deg) * 16), int((32.0 + energy * 16.0) * 16))

        # 2. Charcoal Obsidian sapphire lens (#0E131B -> #171D28, subtle 1px hairline chamfer)
        lens_grad = QRadialGradient(cx - lens_r * 0.24, cy - lens_r * 0.30, lens_r * 1.48)
        lens_grad.setColorAt(0.0, QColor(25, 32, 45, 246))
        lens_grad.setColorAt(0.65, QColor(15, 19, 27, 248))
        lens_grad.setColorAt(1.0, QColor(10, 14, 21, 252))
        painter.setBrush(lens_grad)

        bezel = QLinearGradient(cx, cy - lens_r, cx, cy + lens_r)
        top_rim_alpha = 130 if self._hovered else 85
        bezel.setColorAt(0.0, QColor(241, 245, 249, top_rim_alpha))
        bezel.setColorAt(0.45, QColor(r_col, g_col, b_col, int(48 + energy * 85)))
        bezel.setColorAt(1.0, QColor(15, 23, 42, 130))
        painter.setPen(QPen(bezel, 1.25))
        painter.drawEllipse(QRectF(cx - lens_r, cy - lens_r, lens_r * 2, lens_r * 2))

        # Subtle inner hairlines (12-hour precision watch chapter marks)
        inner_tick_r = lens_r - 5.5
        outer_tick_r = lens_r - 2.6
        for k in range(12):
            ang = k * (math.pi / 6.0)
            is_cardinal = (k % 3) == 0
            painter.setPen(QPen(QColor(226, 232, 240, 52 if is_cardinal else 20), 0.9 if is_cardinal else 0.7))
            r0 = inner_tick_r - (1.8 if is_cardinal else 0.0)
            painter.drawLine(
                QPointF(cx + math.cos(ang) * r0, cy + math.sin(ang) * r0),
                QPointF(cx + math.cos(ang) * outer_tick_r, cy + math.sin(ang) * outer_tick_r),
            )

        # Clip holographic light field inside the lens bezel cleanly
        clip = QPainterPath()
        clip.addEllipse(QRectF(cx - lens_r + 1.5, cy - lens_r + 1.5, (lens_r - 1.5) * 2, (lens_r - 1.5) * 2))
        painter.save()
        painter.setClipPath(clip)

        # 4. Dual layered acoustic harmonic contour (silky liquid filament + outer aura)
        wave_pts: List[QPointF] = []
        base_wave_r = lens_r * (0.48 + energy * 0.10)
        for i in range(_WAVE_POINTS):
            ang = (2.0 * math.pi * i / _WAVE_POINTS) + self._phase * 0.25
            band = float(self._smooth_bands[i])
            ripple = math.sin(ang * 3.0 + self._phase * 2.1) * (1.0 + energy * 2.6)
            rad = base_wave_r + band * (lens_r * 0.24) + ripple
            wave_pts.append(QPointF(cx + math.cos(ang) * rad, cy + math.sin(ang) * rad))

        wave_path = _smooth_closed_path(wave_pts)
        wave_fill = QRadialGradient(cx, cy, base_wave_r + lens_r * 0.26)
        wave_fill.setColorAt(0.0, QColor(r_col, g_col, b_col, int(74 + base_glow * 52 + energy * 72)))
        wave_fill.setColorAt(0.70, QColor(r_col, g_col, b_col, int(20 + energy * 38)))
        wave_fill.setColorAt(1.0, QColor(r_col, g_col, b_col, 0))
        painter.setPen(QPen(QColor(224, 242, 254, int(68 + energy * 135)), 1.15))
        painter.setBrush(wave_fill)
        painter.drawPath(wave_path)

        # 5. Three fine tilted optical conic ellipses + orbiting luminous tracer nodes
        painter.setBrush(Qt.BrushStyle.NoBrush)
        deg = math.degrees(self._phase)
        for idx_ring, (rx_s, ry_s, tilt_deg, speed_mul, alpha_base) in enumerate((
            (0.80, 0.34, 28.0 + deg * 0.42, 1.35, 165),
            (0.76, 0.30, -34.0 - deg * 0.35, -1.10, 130),
            (0.86, 0.86, 0.0, 0.65, 85),
        )):
            painter.save()
            painter.translate(cx, cy)
            painter.rotate(tilt_deg)
            rx = lens_r * rx_s
            ry = lens_r * ry_s
            ring_col = QLinearGradient(-rx, -ry, rx, ry)
            ring_col.setColorAt(0.0, QColor(248, 250, 252, min(235, int(alpha_base + energy * 60))))
            ring_col.setColorAt(0.45, QColor(r_col, g_col, b_col, int(alpha_base * 0.72)))
            ring_col.setColorAt(0.85, QColor(r_col, g_col, b_col, 16))
            ring_col.setColorAt(1.0, QColor(248, 250, 252, int(alpha_base * 0.40)))
            painter.setPen(QPen(ring_col, 1.1 if idx_ring < 2 else 0.85))
            painter.drawEllipse(QRectF(-rx, -ry, rx * 2, ry * 2))

            # Glowing tracer satellite moving smoothly along ellipse perimeter
            node_ang = self._phase * speed_mul + idx_ring * 2.1
            nx = rx * math.cos(node_ang)
            ny = ry * math.sin(node_ang)
            node_glow = QRadialGradient(nx, ny, 5.5 + energy * 2.5)
            node_glow.setColorAt(0.0, QColor(248, 250, 252, 235))
            node_glow.setColorAt(0.45, QColor(r_col, g_col, b_col, 150))
            node_glow.setColorAt(1.0, QColor(r_col, g_col, b_col, 0))
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(node_glow)
            painter.drawEllipse(QPointF(nx, ny), 5.5 + energy * 2.5, 5.5 + energy * 2.5)
            painter.setBrush(QColor(248, 250, 252, 240))
            painter.drawEllipse(QPointF(nx, ny), 1.8, 1.8)
            painter.restore()

        # 6. Delicate 3D-projected Fibonacci starfield wireframe + depth-sorted lattice
        yaw = self._phase * 0.56 + self._hover_offset.x()
        pitch = 0.28 + math.sin(self._phase * 0.35) * 0.14 + self._hover_offset.y()
        cy_sin, cy_cos = math.sin(yaw), math.cos(yaw)
        cp_sin, cp_cos = math.sin(pitch), math.cos(pitch)

        x0 = self._lattice[:, 0]
        y0 = self._lattice[:, 1]
        z0 = self._lattice[:, 2]

        xr = x0 * cy_cos + z0 * cy_sin
        zr1 = -x0 * cy_sin + z0 * cy_cos
        yr = y0 * cp_cos - zr1 * cp_sin
        zr = y0 * cp_sin + zr1 * cp_cos

        band_idx = np.clip(((y0 + 1.0) * 0.5 * (_WAVE_POINTS - 1)).astype(np.int32), 0, _WAVE_POINTS - 1)
        band_vals = self._smooth_bands[band_idx]
        disp = 1.0 + band_vals * (0.22 + energy * 0.28) + 0.025 * np.sin(x0 * 4.5 + self._phase * 2.2)

        globe_r = lens_r * 0.56
        persp = 3.2 / (3.2 - zr * 0.72)
        px = cx + xr * disp * globe_r * persp
        py = cy + yr * disp * globe_r * persp

        # Volumetric wireframe chords connecting front-hemisphere neighbors
        for i_idx, j_idx in self._edges:
            avg_z = float((zr[i_idx] + zr[j_idx]) * 0.5)
            if avg_z < -0.22:
                continue
            f_chord = max(0.0, min(1.0, (avg_z + 0.22) / 1.22))
            chord_alpha = int(14 + (f_chord ** 1.4) * (44 + energy * 38))
            painter.setPen(QPen(QColor(r_col, g_col, b_col, chord_alpha), 0.7))
            painter.drawLine(QPointF(float(px[i_idx]), float(py[i_idx])), QPointF(float(px[j_idx]), float(py[j_idx])))

        order = np.argsort(zr)
        painter.setPen(Qt.PenStyle.NoPen)
        for i in order:
            depth = float(zr[i])
            front = max(0.0, min(1.0, (depth + 1.0) * 0.5))
            alpha = int(22 + (front ** 1.75) * (175 + energy * 45))
            dot_r = (0.58 + front * 0.82) * (1.0 + float(band_vals[i]) * 0.45)
            tint = QColor(
                min(255, int(r_col + front * (248 - r_col) * 0.50)),
                min(255, int(g_col + front * (250 - g_col) * 0.50)),
                min(255, int(b_col + front * (252 - b_col) * 0.50)),
                min(255, alpha),
            )
            painter.setBrush(tint)
            painter.drawEllipse(QPointF(float(px[i]), float(py[i])), dot_r, dot_r)

        # 7. Crisp radiant core iris + subtle sapphire watch-crystal sheen
        nucl_r = lens_r * (0.20 + energy * 0.10 + pulse * 0.025)
        nucl = QRadialGradient(cx, cy, nucl_r)
        nucl.setColorAt(0.0, QColor(248, 250, 252, int(220 if self._state != "muted" else 90)))
        nucl.setColorAt(0.42, QColor(accent.red(), accent.green(), accent.blue(), int(125 + energy * 80)))
        nucl.setColorAt(1.0, QColor(accent.red(), accent.green(), accent.blue(), 0))
        painter.setBrush(nucl)
        painter.drawEllipse(QRectF(cx - nucl_r, cy - nucl_r, nucl_r * 2, nucl_r * 2))

        gloss = QRadialGradient(cx - lens_r * 0.25, cy - lens_r * 0.48, lens_r * 0.85)
        gloss.setColorAt(0.0, QColor(255, 255, 255, 24))
        gloss.setColorAt(0.6, QColor(255, 255, 255, 4))
        gloss.setColorAt(1.0, QColor(255, 255, 255, 0))
        painter.setBrush(gloss)
        painter.drawEllipse(QRectF(cx - lens_r, cy - lens_r, lens_r * 2, lens_r * 2))

        painter.restore()


class JarvisHudWindow(QWidget):
    """Floating sculptural holographic orb overlay with zero permanent chrome bar."""

    def __init__(
        self,
        bridge: HudBridge,
        *,
        model_label: str = "",
        voice_label: str = "",
        on_orb_click: Optional[Callable[[], None]] = None,
        on_toggle_mute: Optional[Callable[[], None]] = None,
        on_confirm_decision: Optional[Callable[[bool], None]] = None,
        on_open_command_center: Optional[Callable[[], None]] = None,
        should_auto_reveal: Optional[Callable[[], bool]] = None,
        enable_tray: bool = True,
    ) -> None:
        super().__init__()
        self.bridge = bridge
        self._on_orb_click = on_orb_click
        self._on_toggle_mute = on_toggle_mute
        self._on_confirm_decision = on_confirm_decision
        self._on_open_command_center = on_open_command_center
        self._should_auto_reveal = should_auto_reveal
        self._force_quit = False
        self._tray_notified = False
        self._tray: Optional[QSystemTrayIcon] = None
        self._current_state = "standby"

        self.setWindowTitle("J.A.R.V.I.S.")
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setFixedWidth(304)

        root = QVBoxLayout(self)
        root.setContentsMargins(8, 4, 8, 6)
        root.setSpacing(6)
        root.setAlignment(Qt.AlignmentFlag.AlignHCenter)

        self.orb = HoloOrbWidget(self, size=180)
        self.orb.setToolTip('J.A.R.V.I.S. — Click to wake · Drag to move · Right-click for menu')
        self.orb.clicked.connect(self._handle_orb_click)
        self.orb.drag_delta.connect(lambda d: self.move(self.pos() + d))
        self.orb.context_menu_requested.connect(self._show_context_menu_at)
        root.addWidget(self.orb, 0, Qt.AlignmentFlag.AlignHCenter)

        # Transient whisper bubble: hidden when idle (zero bottom bar!)
        self.caption_label = QLabel("")
        self.caption_label.setTextFormat(Qt.TextFormat.PlainText)
        self.caption_label.setWordWrap(True)
        self.caption_label.setMaximumWidth(284)
        self.caption_label.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Preferred)
        self.caption_label.setVisible(False)
        self.caption_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.caption_label.setStyleSheet(
            "background: rgba(15, 19, 26, 232);"
            "color: #F1F5F9;"
            "border: 1px solid rgba(125, 211, 252, 46);"
            "border-radius: 13px;"
            "padding: 8px 15px;"
            "font-family: 'Segoe UI Variable Text'; font-size: 12.5px; font-weight: 400;"
        )
        root.addWidget(self.caption_label, 0, Qt.AlignmentFlag.AlignHCenter)

        # Transient safety gate prompt (shown only when shell/file approval is needed)
        self.confirm_box = QFrame(self)
        self.confirm_box.setObjectName("ConfirmCard")
        self.confirm_box.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.confirm_box.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Preferred)
        self.confirm_box.setVisible(False)
        self.confirm_box.setFixedWidth(284)
        self.confirm_box.setStyleSheet(
            "#ConfirmCard {"
            "  background: rgba(15, 19, 26, 240);"
            "  border: 1px solid rgba(245, 158, 11, 130);"
            "  border-radius: 14px;"
            "}"
        )
        confirm_layout = QVBoxLayout(self.confirm_box)
        confirm_layout.setContentsMargins(14, 11, 14, 12)
        confirm_layout.setSpacing(8)

        self.confirm_header = QLabel("CONFIRM ACTION")
        self.confirm_header.setStyleSheet(
            "color: #F59E0B; font-family: 'Cascadia Mono'; font-size: 10px; font-weight: 700;"
            "border: none; background: transparent;"
        )
        confirm_layout.addWidget(self.confirm_header)

        self.confirm_text = QLabel("")
        self.confirm_text.setTextFormat(Qt.TextFormat.PlainText)
        self.confirm_text.setWordWrap(True)
        self.confirm_text.setStyleSheet(
            "color: #FDE68A; font-family: 'Cascadia Mono'; font-size: 11.5px;"
            "border: none; background: transparent;"
        )
        confirm_layout.addWidget(self.confirm_text)

        btn_row = QHBoxLayout()
        btn_row.setSpacing(8)
        self.approve_btn = QPushButton("Allow")
        self.approve_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.approve_btn.setStyleSheet(
            "QPushButton { background: rgba(245, 158, 11, 42); color: #FEF3C7; border: 1px solid rgba(251, 191, 36, 140); border-radius: 8px;"
            "  padding: 6px 14px; font-family: 'Segoe UI Variable Text'; font-size: 12px; font-weight: 600; }"
            "QPushButton:hover { background: rgba(245, 158, 11, 74); border-color: rgba(251, 191, 36, 200); }"
        )
        self.deny_btn = QPushButton("Cancel")
        self.deny_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.deny_btn.setStyleSheet(
            "QPushButton { background: rgba(148, 163, 184, 18); color: #CBD5E1; border: 1px solid rgba(148, 163, 184, 42); border-radius: 8px;"
            "  padding: 6px 14px; font-family: 'Segoe UI Variable Text'; font-size: 12px; font-weight: 600; }"
            "QPushButton:hover { background: rgba(148, 163, 184, 38); }"
        )
        self.approve_btn.clicked.connect(lambda: self._resolve_confirm(True))
        self.deny_btn.clicked.connect(lambda: self._resolve_confirm(False))
        btn_row.addWidget(self.approve_btn)
        btn_row.addWidget(self.deny_btn)
        confirm_layout.addLayout(btn_row)
        root.addWidget(self.confirm_box, 0, Qt.AlignmentFlag.AlignHCenter)

        self._caption_clear_timer = QTimer(self)
        self._caption_clear_timer.setSingleShot(True)
        self._caption_clear_timer.timeout.connect(self._fade_caption)

        bridge.state_changed.connect(self._apply_state)
        bridge.caption_changed.connect(self._apply_caption)
        bridge.level_changed.connect(self.orb.set_level)
        bridge.spectrum_changed.connect(self.orb.set_spectrum)
        bridge.tool_changed.connect(self.orb.set_tool)
        bridge.confirm_requested.connect(self._show_confirm)
        bridge.confirm_cleared.connect(self._hide_confirm)
        bridge.shutdown_requested.connect(self.quit_app)
        self._click_ripple = _ClickRippleOverlay()
        bridge.click_pulse_requested.connect(self._click_ripple.pulse_at)

        self._position_bottom_right()
        self._hotkey_filter: Optional[_WinHotkeyFilter] = None
        self._register_global_hotkey()
        if enable_tray:
            self._init_tray()

    def _position_bottom_right(self) -> None:
        screen = QApplication.primaryScreen()
        if screen is not None:
            geo = screen.availableGeometry()
            self.adjustSize()
            x = geo.right() - self.width() - 20
            y = geo.bottom() - self.height() - 56
            self.move(max(geo.left(), x), max(geo.top(), y))

    def _register_global_hotkey(self) -> None:
        if sys.platform != "win32":
            return
        try:
            user32 = ctypes.windll.user32
            hwnd = int(self.winId())
            ok = user32.RegisterHotKey(
                hwnd, _HOTKEY_ID, _MOD_CONTROL | _MOD_SHIFT | _MOD_NOREPEAT, _VK_SPACE
            )
            if ok:
                self._hotkey_filter = _WinHotkeyFilter(self.toggle_visibility)
                QApplication.instance().installNativeEventFilter(self._hotkey_filter)
        except Exception:
            pass

    def _init_tray(self) -> None:
        if not QSystemTrayIcon.isSystemTrayAvailable():
            return
        app = QApplication.instance()
        if app is not None:
            app.setQuitOnLastWindowClosed(False)
        tray = QSystemTrayIcon(_create_tray_icon("#7DD3FC"), self)
        tray.setToolTip('J.A.R.V.I.S. — Standby')
        menu = QMenu()
        act_vis = menu.addAction("Show / Hide Orb (Ctrl+Shift+Space)")
        act_vis.triggered.connect(self.toggle_visibility)
        if self._on_open_command_center is not None:
            act_cc = menu.addAction("Open Command Center")
            act_cc.triggered.connect(self._on_open_command_center)
        act_wake = menu.addAction("Wake / Interrupt")
        act_wake.triggered.connect(self._handle_orb_click)
        if self._on_toggle_mute is not None:
            act_mute = menu.addAction("Mute / Unmute Mic")
            act_mute.triggered.connect(self._on_toggle_mute)
        menu.addSeparator()
        act_exit = menu.addAction("Exit J.A.R.V.I.S.")
        act_exit.triggered.connect(self.quit_app)
        tray.setContextMenu(menu)
        tray.activated.connect(self._on_tray_activated)
        tray.show()
        self._tray = tray

    def _on_tray_activated(self, reason: QSystemTrayIcon.ActivationReason) -> None:
        if reason in (
            QSystemTrayIcon.ActivationReason.Trigger,
            QSystemTrayIcon.ActivationReason.DoubleClick,
        ):
            self.toggle_visibility()

    def toggle_visibility(self) -> None:
        if self.isVisible():
            self.hide()
            if self._tray is not None and not self._tray_notified:
                self._tray_notified = True
                self._tray.showMessage(
                    "J.A.R.V.I.S. Active in Background",
                    "Say 'Hey Jarvis' anytime or press Ctrl+Shift+Space.",
                    QSystemTrayIcon.MessageIcon.Information,
                    2500,
                )
        else:
            self.show()
            self.raise_()
            self.activateWindow()

    def quit_app(self) -> None:
        self._force_quit = True
        self.close()

    def _handle_orb_click(self) -> None:
        if self._on_orb_click is not None:
            self._on_orb_click()

    def _apply_state(self, state: str) -> None:
        self._current_state = state
        self.orb.set_state(state)
        theme = _STATE_THEMES.get(state, _STATE_THEMES["standby"])
        self.orb.setToolTip(f"J.A.R.V.I.S. — {theme['label']} · Click to wake · Drag to move")
        if self._tray is not None:
            self._tray.setIcon(_create_tray_icon(theme["dot"]))
            self._tray.setToolTip(f"J.A.R.V.I.S. — {theme['label']}")
        if state in ("listening", "thinking", "speaking", "confirm") and self.isHidden():
            if self._should_auto_reveal is None or self._should_auto_reveal():
                self.show()
                self.raise_()

    def _apply_caption(self, role_tag: str, text: str) -> None:
        # Keep idle/standby completely pure — suppress routine System cues when barless
        if role_tag == "System" and self._current_state == "standby" and "error" not in text.lower():
            return
        cleaned = text.strip()
        if not cleaned:
            return
        if len(cleaned) > 190:
            cleaned = "…" + cleaned[-189:]
        display = f"You: {cleaned}" if role_tag == "You" else cleaned
        self.caption_label.setText(display)
        self.caption_label.setVisible(True)
        self.caption_label.adjustSize()
        self.adjustSize()
        self._caption_clear_timer.start(5000)

    def _fade_caption(self) -> None:
        self.caption_label.setVisible(False)
        self.adjustSize()

    def _show_confirm(self, prompt: str) -> None:
        self.caption_label.setVisible(False)
        display = prompt if len(prompt) <= 800 else f"{prompt[:797]}..."
        self.confirm_text.setText(display)
        self.confirm_box.setVisible(True)
        self.adjustSize()
        if self._should_auto_reveal is None or self._should_auto_reveal():
            self.show()
            self.raise_()

    def _hide_confirm(self) -> None:
        self.confirm_box.setVisible(False)
        self.adjustSize()

    def _resolve_confirm(self, approved: bool) -> None:
        self._hide_confirm()
        if self._on_confirm_decision is not None:
            self._on_confirm_decision(approved)

    def _show_context_menu_at(self, global_pos: QPoint) -> None:
        menu = QMenu(self)
        act_toggle = QAction("Wake / Interrupt", self)
        act_toggle.triggered.connect(self._handle_orb_click)
        menu.addAction(act_toggle)

        if self._on_open_command_center is not None:
            act_cc = QAction("Open Command Center", self)
            act_cc.triggered.connect(self._on_open_command_center)
            menu.addAction(act_cc)

        if self._on_toggle_mute is not None:
            label = "Unmute Mic" if self._current_state == "muted" else "Mute Mic"
            act_mute = QAction(label, self)
            act_mute.triggered.connect(self._on_toggle_mute)
            menu.addAction(act_mute)

        act_hide = QAction("Hide to Tray (Ctrl+Shift+Space)", self)
        act_hide.triggered.connect(self.toggle_visibility)
        menu.addAction(act_hide)

        menu.addSeparator()
        act_quit = QAction("Exit J.A.R.V.I.S.", self)
        act_quit.triggered.connect(self.quit_app)
        menu.addAction(act_quit)
        menu.exec(global_pos)

    def contextMenuEvent(self, event) -> None:
        self._show_context_menu_at(event.globalPos())

    def closeEvent(self, event) -> None:
        if self._tray is not None and not self._force_quit:
            event.ignore()
            if self.isVisible():
                self.toggle_visibility()
            return
        if sys.platform == "win32":
            try:
                ctypes.windll.user32.UnregisterHotKey(int(self.winId()), _HOTKEY_ID)
            except Exception:
                pass
        if self._tray is not None:
            try:
                self._tray.hide()
            except Exception:
                pass
        try:
            self._click_ripple.close()
        except Exception:
            pass
        super().closeEvent(event)
        app = QApplication.instance()
        if app is not None:
            app.quit()
