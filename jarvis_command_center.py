"""Architectural Obsidian J.A.R.V.I.S. Command Center UI (zero card bloat, native QPainter)."""

from __future__ import annotations

from datetime import datetime
import json
import math
from pathlib import Path
import threading
from typing import Any, Callable, Dict, List, Optional

from PySide6.QtCore import QPointF, QRectF, QThread, QTimer, Qt, Signal
from PySide6.QtGui import QColor, QFont, QPainter, QPen, QRadialGradient
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMainWindow,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from jarvis_hud import HoloOrbWidget, HudBridge
from jarvis_reminders import get_reminder_store
from jarvis_system_control import collect_system_telemetry

_CONVO_LOG = Path.home() / ".openjarvis" / "conversation_log.jsonl"

_CC_QSS = """
QMainWindow, QWidget#CommandRoot {
    background: #080C12;
    color: #E2E8F0;
    font-family: 'Segoe UI Variable Text', 'Segoe UI';
}
QFrame#Sidebar {
    background: #0A0F17;
    border-right: 1px solid rgba(226, 232, 240, 20);
}
QFrame#TopHairline {
    background: transparent;
    border-bottom: 1px solid rgba(226, 232, 240, 20);
}
QFrame#BottomDock {
    background: #090E16;
    border-top: 1px solid rgba(226, 232, 240, 20);
}
QFrame#TranscriptPane {
    background: transparent;
    border-left: 1px solid rgba(226, 232, 240, 18);
}
QFrame#TalkStrip {
    background: #0D1420;
    border: 1px solid rgba(226, 232, 240, 28);
    border-radius: 10px;
}
QFrame#ConfirmBanner {
    background: rgba(245, 158, 11, 22);
    border: 1px solid rgba(245, 158, 11, 125);
    border-radius: 8px;
}
QLabel#SectionEyebrow {
    color: #64748B;
    font-size: 11px;
    font-weight: 600;
}
QLabel#MutedText {
    color: #64748B;
    font-size: 12px;
}
QLabel#ClockLabel {
    color: #CBD5E1;
    font-family: 'Cascadia Mono', 'Consolas';
    font-size: 12.5px;
    font-weight: 500;
}
QPushButton#NavBtn {
    text-align: left;
    padding: 8px 11px;
    border-radius: 7px;
    border: none;
    background: transparent;
    color: #94A3B8;
    font-size: 13px;
    font-weight: 500;
}
QPushButton#NavBtn:hover {
    background: rgba(226, 232, 240, 12);
    color: #F1F5F9;
}
QPushButton#NavBtn[active="true"] {
    background: rgba(125, 211, 252, 22);
    color: #E0F2FE;
    font-weight: 600;
}
QPushButton#GhostBtn {
    background: transparent;
    border: 1px solid rgba(226, 232, 240, 26);
    border-radius: 7px;
    padding: 7px 12px;
    color: #CBD5E1;
    font-size: 12px;
    font-weight: 500;
}
QPushButton#GhostBtn:hover {
    background: rgba(226, 232, 240, 16);
    border-color: rgba(226, 232, 240, 48);
    color: #F8FAFC;
}
QPushButton#QuickPill {
    background: rgba(226, 232, 240, 10);
    border: 1px solid rgba(226, 232, 240, 22);
    border-radius: 7px;
    padding: 6px 11px;
    color: #CBD5E1;
    font-size: 12px;
    font-weight: 500;
}
QPushButton#QuickPill:hover {
    background: rgba(125, 211, 252, 24);
    border-color: rgba(125, 211, 252, 76);
    color: #F0F9FF;
}
QPushButton#VoicePrimaryBtn {
    background: rgba(125, 211, 252, 24);
    border: 1px solid rgba(125, 211, 252, 72);
    border-radius: 7px;
    padding: 7px 14px;
    color: #E0F2FE;
    font-size: 12.5px;
    font-weight: 600;
}
QPushButton#VoicePrimaryBtn:hover {
    background: rgba(125, 211, 252, 42);
}
QPushButton#PrimaryBtn {
    background: #0EA5E9;
    border: 1px solid rgba(125, 211, 252, 110);
    border-radius: 7px;
    padding: 7px 15px;
    color: #F8FAFC;
    font-size: 12.5px;
    font-weight: 600;
}
QPushButton#PrimaryBtn:hover {
    background: #38BDF8;
}
QPushButton#ConfirmAllow {
    background: rgba(245, 158, 11, 44);
    border: 1px solid rgba(251, 191, 36, 145);
    border-radius: 6px;
    padding: 5px 13px;
    color: #FEF3C7;
    font-weight: 600;
}
QPushButton#ConfirmDeny {
    background: rgba(148, 163, 184, 22);
    border: 1px solid rgba(148, 163, 184, 50);
    border-radius: 6px;
    padding: 5px 13px;
    color: #E2E8F0;
    font-weight: 600;
}
QLineEdit#TalkInput {
    background: transparent;
    border: none;
    padding: 6px 8px;
    color: #F8FAFC;
    font-size: 13px;
}
QScrollArea {
    background: transparent;
    border: none;
}
QScrollBar:vertical {
    background: transparent;
    width: 5px;
    margin: 4px 0;
}
QScrollBar::handle:vertical {
    background: rgba(148, 163, 184, 55);
    border-radius: 2px;
    min-height: 24px;
}
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {
    height: 0;
}
QListWidget {
    background: transparent;
    border: none;
    color: #CBD5E1;
    font-size: 12.5px;
}
QListWidget::item {
    padding: 7px 4px;
    border-bottom: 1px solid rgba(226, 232, 240, 14);
}
"""


class _RadialArcGauge(QWidget):
    """Fine 2.2px precision instrument arc gauge with spring-smoothed needle settle."""

    def __init__(
        self,
        label: str,
        *,
        warn_low: bool = False,
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self._label = label
        self._warn_low = warn_low
        self._target = 0.0
        self._current = 0.0
        self._display_value = "--"
        self._subtext = "--"
        self.setMinimumSize(108, 108)
        self._timer = QTimer(self)
        self._timer.setInterval(26)
        self._timer.timeout.connect(self._tick)

    def set_reading(self, ratio_0_100: float, display_value: str, subtext: str, *, label: Optional[str] = None) -> None:
        if label is not None:
            self._label = label
        self._target = max(0.0, min(100.0, float(ratio_0_100)))
        self._display_value = display_value
        self._subtext = subtext
        if abs(self._target - self._current) > 0.25 and self.isVisible() and not self._timer.isActive():
            self._timer.start()
        self.update()

    def showEvent(self, event) -> None:
        if abs(self._target - self._current) > 0.2 and not self._timer.isActive():
            self._timer.start()
        super().showEvent(event)

    def hideEvent(self, event) -> None:
        self._timer.stop()
        super().hideEvent(event)

    def _tick(self) -> None:
        diff = self._target - self._current
        if abs(diff) > 0.2:
            self._current += diff * 0.16
            self.update()
        else:
            self._current = self._target
            self._timer.stop()
            self.update()

    def paintEvent(self, _event) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        w, h = self.width(), self.height()
        cx = w * 0.5
        cy = min(h * 0.43, w * 0.44)
        r = min(w * 0.31, h * 0.30)
        rect = QRectF(cx - r, cy - r, r * 2, r * 2)

        # Quiet slate track
        p.setPen(QPen(QColor(148, 163, 184, 34), 2.3, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
        p.drawArc(rect, 225 * 16, -270 * 16)

        # Calibrated Ice-Sky arc (amber strictly for low battery or high thermal/mem load)
        span = -(self._current / 100.0) * 270.0
        is_warn = (self._current <= 20.0 and self._current > 0.0) if self._warn_low else (self._current >= 82.0)
        arc_col = QColor(245, 158, 11, 220) if is_warn else QColor(125, 211, 252, 215)
        p.setPen(QPen(arc_col, 2.5, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
        if abs(span) > 0.5:
            p.drawArc(rect, 225 * 16, int(span * 16))

        p.setPen(QColor(241, 245, 249))
        p.setFont(QFont("Cascadia Mono", 11, QFont.Weight.DemiBold))
        p.drawText(QRectF(cx - r, cy - 10, r * 2, 20), Qt.AlignmentFlag.AlignCenter, self._display_value)

        p.setPen(QColor(148, 163, 184))
        p.setFont(QFont("Segoe UI Variable Text", 8, QFont.Weight.DemiBold))
        p.drawText(QRectF(0, cy + r - 4, w, 15), Qt.AlignmentFlag.AlignCenter, self._label)

        p.setPen(QColor(100, 116, 139))
        p.setFont(QFont("Segoe UI Variable Text", 8))
        p.drawText(QRectF(2, cy + r + 11, w - 4, 16), Qt.AlignmentFlag.AlignCenter, self._subtext)


class _WaveformStrip(QWidget):
    """Quiet fluid 18-bar spectrum filament reactive to voice bands."""

    def __init__(self, bars: int = 18, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self._bars = bars
        self._vals = [0.10] * bars
        self._targets = [0.10] * bars
        self._phase = 0.0
        self._active = False
        self.setMinimumSize(96, 24)
        self._timer = QTimer(self)
        self._timer.setInterval(24)
        self._timer.timeout.connect(self._tick)

    def set_spectrum(self, bands: list) -> None:
        if not bands:
            return
        n = len(bands)
        peak = 0.0
        for i in range(self._bars):
            v = max(0.05, min(1.0, float(bands[(i * n) // self._bars])))
            self._targets[i] = v
            if v > peak:
                peak = v
        self._active = peak > 0.14

    def set_state(self, state: str) -> None:
        self._active = state in ("listening", "speaking", "thinking")

    def showEvent(self, event) -> None:
        if not self._timer.isActive():
            self._timer.start()
        super().showEvent(event)

    def hideEvent(self, event) -> None:
        self._timer.stop()
        super().hideEvent(event)

    def _tick(self) -> None:
        self._phase += 0.12 if self._active else 0.045
        for i in range(self._bars):
            idle = 0.10 + 0.06 * math.sin(self._phase + i * 0.42)
            tgt = max(idle, self._targets[i])
            self._vals[i] = self._vals[i] * 0.74 + tgt * 0.26
            self._targets[i] *= 0.85
        self.update()

    def paintEvent(self, _event) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        w, h = self.width(), self.height()
        gap = 3.0
        bar_w = max(1.8, (w - (self._bars - 1) * gap) / self._bars)
        cy = h * 0.5
        p.setPen(Qt.PenStyle.NoPen)
        for i, val in enumerate(self._vals):
            bar_h = max(2.5, val * (h - 4.0))
            x = i * (bar_w + gap)
            alpha = int(75 + val * 155)
            p.setBrush(QColor(125, 211, 252, alpha))
            p.drawRoundedRect(QRectF(x, cy - bar_h * 0.5, bar_w, bar_h), 1.2, 1.2)


class _OrbStageFrame(QFrame):
    """Open breathing obsidian stage with subtle ambient bloom (no radar-pie clichés)."""

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self._energy = 0.16
        self._phase = 0.0
        self._timer = QTimer(self)
        self._timer.setInterval(32)
        self._timer.timeout.connect(self._tick)

    def set_level(self, lvl: float) -> None:
        self._energy = max(0.10, min(1.0, float(lvl)))

    def showEvent(self, event) -> None:
        if not self._timer.isActive():
            self._timer.start()
        super().showEvent(event)

    def hideEvent(self, event) -> None:
        self._timer.stop()
        super().hideEvent(event)

    def _tick(self) -> None:
        self._phase = (self._phase + 0.03) % (2.0 * math.pi)
        self.update()

    def paintEvent(self, event) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        w, h = self.width(), self.height()
        cx, cy = w * 0.5, h * 0.45
        breath = 0.5 + 0.5 * math.sin(self._phase)
        bloom_r = min(w, h) * (0.46 + self._energy * 0.05 + breath * 0.015)

        aura = QRadialGradient(cx, cy, bloom_r)
        aura.setColorAt(0.0, QColor(125, 211, 252, int(20 + self._energy * 26)))
        aura.setColorAt(0.60, QColor(14, 116, 144, int(10 + self._energy * 12)))
        aura.setColorAt(1.0, QColor(8, 12, 18, 0))
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(aura)
        p.drawEllipse(QRectF(cx - bloom_r, cy - bloom_r, bloom_r * 2, bloom_r * 2))
        super().paintEvent(event)


class _TelemetryWorker(QThread):
    """Background poller collecting live hardware telemetry & reminders off the GUI thread."""

    updated = Signal(dict, list)

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self._stop = threading.Event()

    def stop_worker(self) -> None:
        self._stop.set()
        self.wait(1500)

    def run(self) -> None:
        while not self._stop.is_set():
            info: Dict[str, Any] = {}
            rems: List[Dict[str, Any]] = []
            try:
                info = collect_system_telemetry()
            except Exception:
                pass
            try:
                for it in get_reminder_store().list_pending():
                    due_str = datetime.fromtimestamp(it.due_epoch).strftime("%I:%M %p").lstrip("0")
                    rems.append({"id": it.id, "message": it.message, "due": due_str})
            except Exception:
                pass
            if not self._stop.is_set():
                self.updated.emit(info, rems)
            self._stop.wait(5.0)


def _eyebrow(title: str) -> QLabel:
    lbl = QLabel(title)
    lbl.setObjectName("SectionEyebrow")
    return lbl


class JarvisCommandCenter(QMainWindow):
    """Maximized architectural J.A.R.V.I.S. workspace synced with HudBridge."""

    def __init__(
        self,
        bridge: HudBridge,
        *,
        model_label: str = "",
        voice_label: str = "",
        tool_names: Optional[List[str]] = None,
        on_orb_click: Optional[Callable[[], None]] = None,
        on_toggle_mute: Optional[Callable[[], None]] = None,
        on_send_text: Optional[Callable[[str], None]] = None,
        on_confirm_decision: Optional[Callable[[bool], None]] = None,
        on_minimize_to_orb: Optional[Callable[[], None]] = None,
        on_exit_app: Optional[Callable[[], None]] = None,
    ) -> None:
        super().__init__()
        self.bridge = bridge
        self._on_orb_click = on_orb_click
        self._on_toggle_mute = on_toggle_mute
        self._on_send_text = on_send_text
        self._on_confirm_decision = on_confirm_decision
        self._on_minimize_to_orb = on_minimize_to_orb
        self._on_exit_app = on_exit_app
        self._force_quit = False
        self._tool_names = list(tool_names or [])
        self._feed_widgets: List[QWidget] = []

        self.setWindowTitle("J.A.R.V.I.S.")
        self.resize(1360, 820)
        self.setStyleSheet(_CC_QSS)

        root = QWidget()
        root.setObjectName("CommandRoot")
        self.setCentralWidget(root)
        outer = QHBoxLayout(root)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        # Clean matte left navigation rail
        sidebar = QFrame()
        sidebar.setObjectName("Sidebar")
        sidebar.setFixedWidth(214)
        sb = QVBoxLayout(sidebar)
        sb.setContentsMargins(16, 18, 16, 16)
        sb.setSpacing(6)

        brand = QLabel("J.A.R.V.I.S.")
        brand.setStyleSheet("color: #F8FAFC; font-family: 'Segoe UI Variable Display', 'Segoe UI'; font-size: 17px; font-weight: 600;")
        sb.addWidget(brand)
        sub_brand = QLabel(f"{voice_label or 'Charon'} · {len(self._tool_names)} tools")
        sub_brand.setObjectName("MutedText")
        sb.addWidget(sub_brand)
        sb.addSpacing(14)

        self._nav_buttons: List[QPushButton] = []
        for idx, label in enumerate(("Overview", "Conversations", "Reminders", "Tools")):
            btn = QPushButton(label)
            btn.setObjectName("NavBtn")
            btn.setProperty("active", "true" if idx == 0 else "false")
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.clicked.connect(lambda _=False, i=idx: self._switch_page(i))
            sb.addWidget(btn)
            self._nav_buttons.append(btn)

        sb.addStretch(1)

        # Hairline-separated Voice controls in rail (no extra nested card box)
        sb.addWidget(_eyebrow("Audio link"))
        self.side_state_lbl = QLabel("Standby")
        self.side_state_lbl.setStyleSheet("color: #7DD3FC; font-size: 13px; font-weight: 600;")
        sb.addWidget(self.side_state_lbl)
        self.side_wave = _WaveformStrip(bars=18)
        sb.addWidget(self.side_wave)
        sb.addSpacing(4)

        self.btn_talk = QPushButton("Tap to Speak")
        self.btn_talk.setObjectName("VoicePrimaryBtn")
        self.btn_talk.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_talk.clicked.connect(lambda: self._on_orb_click() if self._on_orb_click else None)
        sb.addWidget(self.btn_talk)

        self.btn_mute = QPushButton("Mute Mic")
        self.btn_mute.setObjectName("GhostBtn")
        self.btn_mute.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_mute.clicked.connect(lambda: self._on_toggle_mute() if self._on_toggle_mute else None)
        sb.addWidget(self.btn_mute)

        btn_orb = QPushButton("Floating Orb")
        btn_orb.setObjectName("GhostBtn")
        btn_orb.setCursor(Qt.CursorShape.PointingHandCursor)
        btn_orb.clicked.connect(self._minimize_to_orb)
        sb.addWidget(btn_orb)

        btn_exit = QPushButton("Quit")
        btn_exit.setObjectName("GhostBtn")
        btn_exit.setCursor(Qt.CursorShape.PointingHandCursor)
        btn_exit.clicked.connect(lambda: self._on_exit_app() if self._on_exit_app else self.quit_app())
        sb.addWidget(btn_exit)

        outer.addWidget(sidebar)

        # Main flat architectural column
        main_col = QVBoxLayout()
        main_col.setContentsMargins(0, 0, 0, 0)
        main_col.setSpacing(0)

        # Top hairline header strip (not a boxed card!)
        topbar = QFrame()
        topbar.setObjectName("TopHairline")
        tb = QHBoxLayout(topbar)
        tb.setContentsMargins(20, 11, 20, 11)
        self.top_status_lbl = QLabel("Standby")
        self.top_status_lbl.setStyleSheet("color: #7DD3FC; font-size: 12.5px; font-weight: 600;")
        tb.addWidget(self.top_status_lbl)
        tb.addSpacing(12)
        self.lbl_core_meta = QLabel(model_label or "gemini-live")
        self.lbl_core_meta.setObjectName("MutedText")
        tb.addWidget(self.lbl_core_meta)
        tb.addStretch(1)
        self.clock_lbl = QLabel("")
        self.clock_lbl.setObjectName("ClockLabel")
        tb.addWidget(self.clock_lbl)
        tb.addStretch(1)
        self.lbl_latency = QLabel("-- ms")
        self.lbl_latency.setObjectName("ClockLabel")
        tb.addWidget(self.lbl_latency)
        tb.addSpacing(12)
        self.tool_badge = QLabel("Idle")
        self.tool_badge.setObjectName("MutedText")
        tb.addWidget(self.tool_badge)
        tb.addSpacing(12)
        btn_min = QPushButton("Orb Mode")
        btn_min.setObjectName("GhostBtn")
        btn_min.setCursor(Qt.CursorShape.PointingHandCursor)
        btn_min.clicked.connect(self._minimize_to_orb)
        tb.addWidget(btn_min)
        main_col.addWidget(topbar)

        self.stack = QStackedWidget()
        main_col.addWidget(self.stack, 1)

        # Page 0: Architectural Overview (open stage + open transcript stream)
        ov_page = QWidget()
        ov_lay = QVBoxLayout(ov_page)
        ov_lay.setContentsMargins(0, 0, 0, 0)
        ov_lay.setSpacing(0)

        top_row = QHBoxLayout()
        top_row.setContentsMargins(0, 0, 0, 0)
        top_row.setSpacing(0)

        # Open center orb stage (zero border box!)
        self.radar_stage = _OrbStageFrame()
        oc = QVBoxLayout(self.radar_stage)
        oc.setContentsMargins(24, 16, 24, 16)
        oc.setSpacing(10)
        oc.addStretch(1)
        self.orb = HoloOrbWidget(self.radar_stage, size=258)
        self.orb.clicked.connect(lambda: self._on_orb_click() if self._on_orb_click else None)
        oc.addWidget(self.orb, 0, Qt.AlignmentFlag.AlignCenter)
        self.hero_caption = QLabel("Listening when you say 'Hey Jarvis', or type below.")
        self.hero_caption.setWordWrap(True)
        self.hero_caption.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.hero_caption.setStyleSheet("color: #CBD5E1; font-size: 13.5px; padding: 2px 32px;")
        oc.addWidget(self.hero_caption)
        oc.addStretch(1)
        top_row.addWidget(self.radar_stage, 3)

        # Hairline-divided right Transcript stream (no heavy card wrappers!)
        feed_pane = QFrame()
        feed_pane.setObjectName("TranscriptPane")
        feed_pane.setMinimumWidth(380)
        feed_lay = QVBoxLayout(feed_pane)
        feed_lay.setContentsMargins(18, 14, 18, 10)
        feed_lay.setSpacing(8)
        feed_lay.addWidget(_eyebrow("Conversation"))
        self.feed_scroll = QScrollArea()
        self.feed_scroll.setWidgetResizable(True)
        self.feed_container = QWidget()
        self.feed_container.setStyleSheet("background: transparent;")
        self.feed_vbox = QVBoxLayout(self.feed_container)
        self.feed_vbox.setContentsMargins(0, 4, 8, 6)
        self.feed_vbox.setSpacing(10)
        self.feed_vbox.addStretch(1)
        self.feed_scroll.setWidget(self.feed_container)
        feed_lay.addWidget(self.feed_scroll, 1)
        top_row.addWidget(feed_pane, 2)
        ov_lay.addLayout(top_row, 5)

        # Unified lower hairline dock (telemetry + reminders + inline quick actions)
        bottom_dock = QFrame()
        bottom_dock.setObjectName("BottomDock")
        bd_lay = QVBoxLayout(bottom_dock)
        bd_lay.setContentsMargins(20, 12, 20, 12)
        bd_lay.setSpacing(10)

        bot_row = QHBoxLayout()
        bot_row.setSpacing(24)

        # Telemetry zone
        sys_zone = QVBoxLayout()
        sys_zone.setSpacing(4)
        sys_zone.addWidget(_eyebrow("Workstation"))
        gauges_row = QHBoxLayout()
        gauges_row.setSpacing(12)
        self.gauge_battery = _RadialArcGauge("Battery", warn_low=True)
        self.gauge_ram = _RadialArcGauge("Memory")
        self.gauge_gpu = _RadialArcGauge("GPU")
        for g in (self.gauge_battery, self.gauge_ram, self.gauge_gpu):
            gauges_row.addWidget(g)
        sys_zone.addLayout(gauges_row, 1)
        bot_row.addLayout(sys_zone, 4)

        # Vertical hairline spacer
        vsep1 = QFrame()
        vsep1.setFixedWidth(1)
        vsep1.setStyleSheet("background: rgba(226, 232, 240, 18);")
        bot_row.addWidget(vsep1)

        # Reminders zone
        rem_zone = QVBoxLayout()
        rem_zone.setSpacing(4)
        rem_zone.addWidget(_eyebrow("Timers & Reminders"))
        self.rem_overview_list = QListWidget()
        rem_zone.addWidget(self.rem_overview_list, 1)
        bot_row.addLayout(rem_zone, 3)

        vsep2 = QFrame()
        vsep2.setFixedWidth(1)
        vsep2.setStyleSheet("background: rgba(226, 232, 240, 18);")
        bot_row.addWidget(vsep2)

        # Quick actions zone
        act_zone = QVBoxLayout()
        act_zone.setSpacing(6)
        act_zone.addWidget(_eyebrow("Quick Actions"))
        cmd_row = QHBoxLayout()
        cmd_row.setSpacing(6)
        col1, col2 = QVBoxLayout(), QVBoxLayout()
        col1.setSpacing(6)
        col2.setSpacing(6)
        for idx, (cmd_label, prompt_text) in enumerate((
            ("Open Chrome", "Open Chrome"),
            ("Watch Screen", "Watch my screen"),
            ("Standby", "Go on standby"),
            ("Play Music", "Play Blinding Lights on YouTube"),
            ("System Status", "Check my battery, RAM, and GPU temperature"),
            ("List Timers", "List my reminders"),
        )):
            b = QPushButton(cmd_label)
            b.setObjectName("QuickPill")
            b.setCursor(Qt.CursorShape.PointingHandCursor)
            b.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
            b.clicked.connect(lambda _=False, p=prompt_text: self._dispatch_text(p))
            (col1 if idx < 3 else col2).addWidget(b)
        cmd_row.addLayout(col1)
        cmd_row.addLayout(col2)
        act_zone.addLayout(cmd_row)
        act_zone.addStretch(1)
        bot_row.addLayout(act_zone, 3)

        bd_lay.addLayout(bot_row)

        # Inline Confirm Banner (hidden until confirm_requested)
        self.confirm_banner = QFrame()
        self.confirm_banner.setObjectName("ConfirmBanner")
        self.confirm_banner.setVisible(False)
        cb = QHBoxLayout(self.confirm_banner)
        cb.setContentsMargins(12, 7, 12, 7)
        self.confirm_lbl = QLabel("")
        self.confirm_lbl.setWordWrap(True)
        self.confirm_lbl.setStyleSheet("color: #FEF3C7; font-family: 'Cascadia Mono', 'Consolas'; font-size: 12px;")
        cb.addWidget(self.confirm_lbl, 1)
        btn_allow = QPushButton("Allow")
        btn_allow.setObjectName("ConfirmAllow")
        btn_allow.clicked.connect(lambda: self._resolve_confirm(True))
        btn_deny = QPushButton("Cancel")
        btn_deny.setObjectName("ConfirmDeny")
        btn_deny.clicked.connect(lambda: self._resolve_confirm(False))
        cb.addWidget(btn_allow)
        cb.addWidget(btn_deny)
        bd_lay.addWidget(self.confirm_banner)

        # Single sleek bottom input strip
        talkbar = QFrame()
        talkbar.setObjectName("TalkStrip")
        tl = QHBoxLayout(talkbar)
        tl.setContentsMargins(12, 6, 8, 6)
        tl.setSpacing(10)
        self.talk_wave = _WaveformStrip(bars=14)
        self.talk_wave.setFixedWidth(96)
        tl.addWidget(self.talk_wave)
        self.talk_input = QLineEdit()
        self.talk_input.setObjectName("TalkInput")
        self.talk_input.setPlaceholderText("Message J.A.R.V.I.S. or speak anytime...")
        self.talk_input.returnPressed.connect(self._submit_input)
        tl.addWidget(self.talk_input, 1)
        btn_send = QPushButton("Send")
        btn_send.setObjectName("PrimaryBtn")
        btn_send.setCursor(Qt.CursorShape.PointingHandCursor)
        btn_send.clicked.connect(self._submit_input)
        tl.addWidget(btn_send)
        bd_lay.addWidget(talkbar)

        ov_lay.addWidget(bottom_dock, 3)
        self.stack.addWidget(ov_page)

        # Page 1: Full Conversations
        conv_page = QWidget()
        conv_lay = QVBoxLayout(conv_page)
        conv_lay.setContentsMargins(20, 16, 20, 16)
        conv_lay.addWidget(_eyebrow("Conversation History"))
        self.full_conv_list = QListWidget()
        self.full_conv_list.setWordWrap(True)
        conv_lay.addWidget(self.full_conv_list, 1)
        self.stack.addWidget(conv_page)

        # Page 2: Reminders Manager
        rem_page = QWidget()
        rem_page_lay = QVBoxLayout(rem_page)
        rem_page_lay.setContentsMargins(20, 16, 20, 16)
        rem_page_lay.addWidget(_eyebrow("Active Timers & Reminders"))
        self.full_rem_list = QListWidget()
        rem_page_lay.addWidget(self.full_rem_list, 1)
        btn_cancel_rem = QPushButton("Cancel Selected")
        btn_cancel_rem.setObjectName("GhostBtn")
        btn_cancel_rem.clicked.connect(self._cancel_selected_reminder)
        rem_page_lay.addWidget(btn_cancel_rem, 0, Qt.AlignmentFlag.AlignLeft)
        self.stack.addWidget(rem_page)

        # Page 3: Enabled Tools
        tools_page = QWidget()
        tools_lay = QVBoxLayout(tools_page)
        tools_lay.setContentsMargins(20, 16, 20, 16)
        tools_lay.addWidget(_eyebrow(f"Enabled Tools ({len(self._tool_names)})"))
        tools_list = QListWidget()
        for tname in sorted(self._tool_names):
            tools_list.addItem(tname)
        tools_lay.addWidget(tools_list, 1)
        self.stack.addWidget(tools_page)

        outer.addLayout(main_col, 1)

        # Wire HudBridge signals
        bridge.state_changed.connect(self._apply_state)
        bridge.caption_changed.connect(self._append_caption)
        bridge.level_changed.connect(self._on_level)
        bridge.spectrum_changed.connect(self._on_spectrum)
        bridge.tool_changed.connect(self._apply_tool)
        bridge.latency_changed.connect(lambda ms: self.lbl_latency.setText(f"{ms} ms"))
        bridge.confirm_requested.connect(self._show_confirm)
        bridge.confirm_cleared.connect(self._hide_confirm)

        self._clock_timer = QTimer(self)
        self._clock_timer.setInterval(1000)
        self._clock_timer.timeout.connect(self._update_clock)
        self._update_clock()

        self._telemetry_worker = _TelemetryWorker(self)
        self._telemetry_worker.updated.connect(self._apply_telemetry)
        self._telemetry_worker.start()

        self._hydrate_history()

    def showEvent(self, event) -> None:
        if not self._clock_timer.isActive():
            self._clock_timer.start()
        super().showEvent(event)

    def hideEvent(self, event) -> None:
        self._clock_timer.stop()
        super().hideEvent(event)

    def _on_level(self, lvl: float) -> None:
        self.orb.set_level(lvl)
        self.radar_stage.set_level(lvl)

    def _on_spectrum(self, bands: list) -> None:
        self.orb.set_spectrum(bands)
        self.side_wave.set_spectrum(bands)
        self.talk_wave.set_spectrum(bands)

    def _switch_page(self, idx: int) -> None:
        self.stack.setCurrentIndex(idx)
        for i, btn in enumerate(self._nav_buttons):
            btn.setProperty("active", "true" if i == idx else "false")
            btn.style().unpolish(btn)
            btn.style().polish(btn)

    def _update_clock(self) -> None:
        self.clock_lbl.setText(datetime.now().strftime("%a %d %b · %I:%M %p"))

    def _hydrate_history(self) -> None:
        if not _CONVO_LOG.is_file():
            return
        try:
            lines = _CONVO_LOG.read_text(encoding="utf-8", errors="ignore").splitlines()[-8:]
            for raw in lines:
                rec = json.loads(raw)
                u = str(rec.get("user") or "").strip()
                a = str(rec.get("assistant") or "").strip()
                if u:
                    self._add_feed_entry("You", u)
                if a:
                    self._add_feed_entry("J.A.R.V.I.S.", a)
        except Exception:
            pass

    def _add_feed_entry(self, role: str, text: str) -> None:
        row = QFrame()
        is_user = role == "You"
        is_sys = role == "System"
        bg = "rgba(125, 211, 252, 16)" if is_user else "transparent"
        row.setStyleSheet(
            f"QFrame {{ background: {bg}; border-radius: 8px; border: none; }}"
        )
        cl = QVBoxLayout(row)
        cl.setContentsMargins(10 if is_user else 2, 6, 10 if is_user else 2, 8)
        cl.setSpacing(2)
        tag = QLabel(role)
        tag_col = "#7DD3FC" if is_user else ("#64748B" if is_sys else "#94A3B8")
        tag.setStyleSheet(f"color: {tag_col}; font-size: 11px; font-weight: 600; background: transparent;")
        cl.addWidget(tag)
        body = QLabel(text)
        body.setWordWrap(True)
        body.setTextFormat(Qt.TextFormat.PlainText)
        body.setStyleSheet("color: #E2E8F0; font-size: 13px; background: transparent;")
        cl.addWidget(body)

        insert_pos = max(0, self.feed_vbox.count() - 1)
        self.feed_vbox.insertWidget(insert_pos, row)
        self._feed_widgets.append(row)
        while len(self._feed_widgets) > 40:
            old = self._feed_widgets.pop(0)
            self.feed_vbox.removeWidget(old)
            old.deleteLater()

        QTimer.singleShot(
            20,
            lambda: self.feed_scroll.verticalScrollBar().setValue(
                self.feed_scroll.verticalScrollBar().maximum()
            ),
        )

        self.full_conv_list.addItem(QListWidgetItem(f"{role}: {text}"))
        while self.full_conv_list.count() > 100:
            self.full_conv_list.takeItem(0)
        self.full_conv_list.scrollToBottom()

    def _apply_state(self, state: str) -> None:
        self.orb.set_state(state)
        self.side_wave.set_state(state)
        self.talk_wave.set_state(state)
        label = state.capitalize()
        self.top_status_lbl.setText(label)
        self.side_state_lbl.setText(label)
        self.btn_mute.setText("Unmute Mic" if state == "muted" else "Mute Mic")
        self.btn_talk.setText(
            "Interrupt" if state == "speaking" else ("Go Standby" if state in ("listening", "thinking") else "Tap to Speak")
        )

    def _apply_tool(self, tool_name: str) -> None:
        self.orb.set_tool(tool_name)
        self.tool_badge.setText(tool_name if tool_name else "Idle")

    def _append_caption(self, role: str, text: str) -> None:
        clean = text.strip()
        if not clean:
            return
        self.hero_caption.setText(f"{role}: {clean}" if role != "J.A.R.V.I.S." else clean)
        self._add_feed_entry(role, clean)

    def _apply_telemetry(self, info: Dict[str, Any], rems: List[Dict[str, Any]]) -> None:
        bat = info.get("battery_percent")
        if bat is not None:
            self.gauge_battery.set_reading(float(bat), f"{bat}%", "Plugged in" if info.get("ac_plugged") else "On battery")
        if "ram_percent" in info:
            self.gauge_ram.set_reading(
                float(info["ram_percent"]),
                f"{info['ram_percent']}%",
                f"{info['ram_used_gb']}/{info['ram_total_gb']} GB",
            )
        if "gpu_name" in info:
            try:
                temp_num = float(info.get("gpu_temp_c") or 0.0)
            except Exception:
                temp_num = 0.0
            raw_gpu = str(info.get("gpu_name") or "GPU").strip()
            short_gpu = (
                raw_gpu.replace("NVIDIA GeForce ", "")
                .replace(" Laptop GPU", "")
                .replace("NVIDIA ", "")
                .strip()
                or "GPU"
            )
            if len(short_gpu) > 14:
                short_gpu = short_gpu[:14].rstrip()
            self.gauge_gpu.set_reading(
                min(100.0, temp_num),
                f"{int(round(temp_num))} C",
                f"{info.get('gpu_util', '0 %')}",
                label=short_gpu,
            )
        elif info:
            self.gauge_gpu.set_reading(0.0, "N/A", "No NVIDIA GPU", label="GPU")

        for lw in (self.rem_overview_list, self.full_rem_list):
            lw.clear()
            if not rems:
                lw.addItem("No active timers or reminders.")
            else:
                for r in rems:
                    it = QListWidgetItem(f"#{r['id']}  {r['message']} · {r['due']}")
                    it.setData(Qt.ItemDataRole.UserRole, str(r["id"]))
                    lw.addItem(it)

    def _cancel_selected_reminder(self) -> None:
        cur = self.full_rem_list.currentItem()
        if cur is None:
            return
        rid = cur.data(Qt.ItemDataRole.UserRole)
        if rid:
            get_reminder_store().cancel(str(rid))
            rems = []
            for it in get_reminder_store().list_pending():
                due_str = datetime.fromtimestamp(it.due_epoch).strftime("%I:%M %p").lstrip("0")
                rems.append({"id": it.id, "message": it.message, "due": due_str})
            self._apply_telemetry({}, rems)

    def _submit_input(self) -> None:
        txt = self.talk_input.text().strip()
        if not txt:
            return
        self.talk_input.clear()
        self._dispatch_text(txt)

    def _dispatch_text(self, text: str) -> None:
        if self._on_send_text is not None:
            self._on_send_text(text)

    def _show_confirm(self, prompt: str) -> None:
        self.confirm_lbl.setText(f"Confirm: {prompt}")
        self.confirm_banner.setVisible(True)

    def _hide_confirm(self) -> None:
        self.confirm_banner.setVisible(False)

    def _resolve_confirm(self, approved: bool) -> None:
        self._hide_confirm()
        if self._on_confirm_decision is not None:
            self._on_confirm_decision(approved)

    def _minimize_to_orb(self) -> None:
        self.hide()
        if self._on_minimize_to_orb is not None:
            self._on_minimize_to_orb()

    def stop_background(self) -> None:
        self._clock_timer.stop()
        self._telemetry_worker.stop_worker()

    def quit_app(self) -> None:
        self._force_quit = True
        self.stop_background()
        self.close()

    def closeEvent(self, event) -> None:
        if not self._force_quit:
            event.ignore()
            self._minimize_to_orb()
            return
        self.stop_background()
        super().closeEvent(event)


__all__ = ["JarvisCommandCenter"]
