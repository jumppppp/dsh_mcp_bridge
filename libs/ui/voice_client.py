"""Floating voice-input client for DSH MCP Bridge — PySide6 modern UI.

Dark translucent rounded card, compact draggable frameless window, circular mic
button with level bars, segmented queue/steer control, collapsible options
(goal / plan / prompt), original + cleaned result editors, preview before send.
"""

from __future__ import annotations

import audioop
import base64
import collections
import datetime
import difflib
import html
import io
import json
import math
import os
import queue
import signal
import sys
import threading
import time
import urllib.request
import wave
import zlib

try:
    from ..core.voice import clear_draft, load_draft, save_draft
except Exception:  # noqa: BLE001
    clear_draft = load_draft = save_draft = lambda *a, **k: None
from urllib.error import HTTPError, URLError

from PySide6.QtCore import (QPoint, QRect, QRectF, QSize, Qt, QTimer, Signal, QObject,
                            QPropertyAnimation, QEasingCurve)
from PySide6.QtGui import QColor, QFont, QIcon, QLinearGradient, QPainter, QPen, QBrush, QPixmap, QPalette
from PySide6.QtWidgets import (QApplication, QCheckBox, QComboBox, QFrame,
                               QGraphicsDropShadowEffect, QHBoxLayout, QLabel,
                               QLineEdit, QMenu, QMessageBox, QPlainTextEdit, QProgressBar, QPushButton,
                               QSizeGrip, QSlider, QSizePolicy, QStyledItemDelegate, QStyle, QStyleOptionViewItem,
                               QTextBrowser, QVBoxLayout, QWidget)

BASE = "http://127.0.0.1:" + os.environ.get("DSH_PANEL_PORT", "8765")
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))

SAMPLE_RATE = 16000
CHUNK_BYTES = 3200
RMS_THRESHOLD = 320
SILENCE_CHUNKS = 12
MAX_SEGMENT_SECONDS = 100

CARD_BG = "17, 22, 31"
MUTED = "#8794A7"
TEXT = "#E7EDF6"

IDLE_STOP_SECONDS = 30.0
_ICON_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "icons")
_WS_PALETTE = ("#60A5FA", "#34D399", "#A78BFA", "#FBBF24", "#22D3EE",
               "#F472B6", "#A3E635", "#FB923C", "#2DD4BF", "#FB7185")


def _icon(name: str) -> QIcon:
    return QIcon(os.path.join(_ICON_DIR, name + ".svg"))


_REVEAL_EVENT_NAME = "dsh-mcp-voice-reveal-{}"


def _reveal_event_name() -> str:
    return _REVEAL_EVENT_NAME.format(os.getpid())


def _client_log(event: str, **fields) -> None:
    """Append a JSON line to state/voice.log (client source, same file as panel logs)."""
    try:
        from ..core.platform import locations
        path = locations().state / "voice.log"
        path.parent.mkdir(parents=True, exist_ok=True)
        record = {"ts": time.strftime("%Y-%m-%d %H:%M:%S"), "source": "client", "event": event}
        record.update(fields)
        with path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, ensure_ascii=False) + "\n")
    except Exception:  # noqa: BLE001
        pass


def api(path: str, method: str = "GET", body: dict | None = None, timeout: float = 30.0) -> dict:
    data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
    request = urllib.request.Request(BASE + path, data=data, method=method,
                                     headers={"Content-Type": "application/json"})
    try:
        with _OPENER.open(request, timeout=timeout) as response:
            raw = response.read()
        return json.loads(raw.decode("utf-8") or "{}")
    except HTTPError as error:
        detail = ""
        try:
            raw = error.read()
            parsed = json.loads(raw.decode("utf-8", "replace") or "{}")
            detail = str(parsed.get("error") or parsed.get("message") or raw.decode("utf-8", "replace"))
        except Exception:  # noqa: BLE001
            detail = str(getattr(error, "reason", error))
        raise RuntimeError("面板返回 HTTP {}：{}".format(error.code, detail[:300])) from None
    except URLError as error:
        reason = getattr(error, "reason", error)
        raise RuntimeError("面板未运行或不可达（{}）：{}".format(BASE, reason)) from None


def pcm_to_wav_b64(pcm: bytes) -> str:
    buff = io.BytesIO()
    with wave.open(buff, "wb") as writer:
        writer.setnchannels(1)
        writer.setsampwidth(2)
        writer.setframerate(SAMPLE_RATE)
        writer.writeframes(pcm)
    return base64.b64encode(buff.getvalue()).decode("ascii")


class Recorder:
    def __init__(self, on_event, device=None):
        self.on_event = on_event
        self.device = device
        self.stream = None
        self._buf = bytearray()
        self._preroll = collections.deque(maxlen=3)
        self._silence = 0
        self._speech = False
        self._running = False

    def start(self) -> None:
        import sounddevice as sd

        self._running = True
        self._buf = bytearray()
        self._preroll.clear()
        self._speech = False
        try:
            kwargs = dict(samplerate=SAMPLE_RATE, channels=1, dtype="int16",
                          blocksize=CHUNK_BYTES // 2, callback=self._callback)
            if self.device is not None:
                kwargs["device"] = self.device
            self.stream = sd.RawInputStream(**kwargs)
            self.stream.start()
        except Exception as error:  # noqa: BLE001
            self._running = False
            raise RuntimeError("无法打开麦克风：{}".format(error)) from None

    def _flush(self) -> None:
        if self._speech and len(self._buf) >= SAMPLE_RATE * 2 * 0.35:
            self.on_event("segment", pcm_to_wav_b64(bytes(self._buf)))
        self._buf = bytearray()
        self._speech = False
        self._silence = 0

    def _callback(self, indata, frames, time_info, status) -> None:
        if not self._running:
            return
        data = bytes(indata)
        try:
            rms = audioop.rms(data, 2)
        except Exception:  # noqa: BLE001
            rms = 0
        self.on_event("level", rms)
        if rms >= RMS_THRESHOLD:
            if not self._speech:
                self._speech = True
                self._buf = bytearray(b"".join(self._preroll))
            self._silence = 0
            self._buf.extend(data)
        elif self._speech:
            self._silence += 1
            self._buf.extend(data)
            if self._silence >= SILENCE_CHUNKS:
                self._flush()
        else:
            self._preroll.append(data)
        if self._speech and len(self._buf) >= SAMPLE_RATE * 2 * MAX_SEGMENT_SECONDS:
            self._flush()

    def stop(self) -> None:
        self._running = False
        try:
            if self.stream is not None:
                self.stream.stop()
                self.stream.close()
        except Exception:  # noqa: BLE001
            pass
        self.stream = None
        self._flush()


class ColorComboBox(QComboBox):
    """Combo whose popup never exceeds ~70% of the screen height, with comfortable rows."""

    ROW_HEIGHT = 36

    def showPopup(self) -> None:
        screen = self.screen() or QApplication.primaryScreen()
        limit_height = None
        try:
            if screen is not None and self.count() > 0:
                available = screen.availableGeometry().height()
                limit = max(6, int(available * 0.70 / self.ROW_HEIGHT))
                self.setMaxVisibleItems(min(limit, max(1, self.count())))
                limit_height = max(180, int(available * 0.70))
                try:
                    self.view().setVerticalScrollBarPolicy(
                        Qt.ScrollBarPolicy.ScrollBarAlwaysOn if self.count() > limit
                        else Qt.ScrollBarPolicy.ScrollBarAsNeeded)
                except Exception:  # noqa: BLE001
                    pass
        except Exception:  # noqa: BLE001
            pass
        super().showPopup()
        if limit_height is None:
            return
        try:
            # Windows/Fusion may size the popup to the screen instead of honoring
            # maxVisibleItems; clamp the real container and re-anchor it on screen.
            container = self.view().window()
            area = screen.availableGeometry()
            height = min(container.height(), limit_height)
            if container.height() > limit_height:
                container.setMaximumHeight(limit_height)
                container.resize(container.width(), height)
            geo = container.geometry()
            top = min(geo.y(), area.bottom() - height + 1)
            top = max(area.top(), top)
            if top != geo.y():
                container.move(geo.x(), top)
        except Exception:  # noqa: BLE001
            pass


class WorkspaceItemDelegate(QStyledItemDelegate):
    """Workspace rows: colored text; current/selected row = pale yellow background, normal text."""

    def sizeHint(self, option, index) -> QSize:
        size = super().sizeHint(option, index)
        return QSize(max(size.width(), 160), max(size.height(), 36))

    def paint(self, painter, option, index) -> None:
        opt = QStyleOptionViewItem(option)
        self.initStyleOption(opt, index)
        # No custom yellow: keep the original subtle selection highlight (theme blue)
        color = index.data(Qt.ItemDataRole.ForegroundRole)
        if isinstance(color, QColor) and color.isValid():
            if opt.state & QStyle.StateFlag.State_Selected:
                opt.palette.setColor(QPalette.ColorRole.HighlightedText, QColor("#FFFFFF"))
            else:
                opt.palette.setColor(QPalette.ColorRole.Text, color)
                opt.palette.setColor(QPalette.ColorRole.WindowText, color)
        super().paint(painter, opt, index)


class ResizableTextEdit(QPlainTextEdit):
    """Plain-text editor whose hint stays compact but grows when the window is enlarged."""

    def sizeHint(self) -> QSize:
        return QSize(300, 88)

    def minimumSizeHint(self) -> QSize:
        return QSize(180, 64)


def build_diff_html(original: str, optimized: str) -> str:
    """Inline diff of optimized vs original: deletions red strikethrough, insertions green."""
    original = str(original or "")
    optimized = str(optimized or "")
    if not optimized:
        return ""
    if original == optimized:
        return "（无改动）"
    matcher = difflib.SequenceMatcher(None, original, optimized, autojunk=False)
    parts = []
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            parts.append(html.escape(original[i1:i2]))
        elif tag == "delete":
            parts.append('<span style="color:#F87171; text-decoration:line-through;">'
                         + html.escape(original[i1:i2]) + "</span>")
        elif tag == "insert":
            parts.append('<span style="color:#4ADE80;">' + html.escape(optimized[j1:j2]) + "</span>")
        else:  # replace
            if original[i1:i2]:
                parts.append('<span style="color:#F87171; text-decoration:line-through;">'
                             + html.escape(original[i1:i2]) + "</span>")
            if optimized[j1:j2]:
                parts.append('<span style="color:#4ADE80;">' + html.escape(optimized[j1:j2]) + "</span>")
    body = "".join(parts).replace("\n", "<br>")
    return ('<span style="color:#CBD5E1; font-size:12px; font-family:Microsoft YaHei UI,Segoe UI;'
            ' font-weight:400;">' + body + "</span>")


class MicButton(QPushButton):
    """Circular mic button using SVG icons (Material Design mic/stop/hourglass)."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setFixedSize(84, 84)
        self.setCursor(Qt.PointingHandCursor)
        self.setFlat(True)
        self.setIconSize(QSize(36, 36))
        self.mode = "idle"
        self.set_mode("idle")

    def set_mode(self, mode: str) -> None:
        self.mode = mode
        if mode == "recording":
            color, hover, icon = "#DC2626", "#B91C1C", "stop"
        elif mode == "busy":
            color, hover, icon = "#475569", "#475569", "hourglass"
        else:
            color, hover, icon = "#2563EB", "#1D4ED8", "mic"
        self.setText("")
        self.setIcon(_icon(icon))
        self.setStyleSheet(
            "QPushButton {{ background-color: {}; color: white; border: none; border-radius: 42px;"
            " padding: 0px; }}"
            "QPushButton:hover {{ background-color: {}; }}".format(color, hover))


class LevelBars(QWidget):
    """Scrolling level history (default 50 samples = ~5 s at 10 Hz) or a compact bar set."""

    def __init__(self, parent=None, bars: int = 50, color_active=None, color_idle=None):
        super().__init__(parent)
        self.bars_count = max(4, int(bars))
        self.samples = collections.deque(maxlen=self.bars_count)
        self.active = False
        self.color_active = color_active or (248, 113, 113, 235)
        self.color_idle = color_idle or (96, 165, 250, 155)
        self.setMinimumHeight(24)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)

    def reset(self) -> None:
        self.samples.clear()
        self.update()

    def set_active(self, active: bool) -> None:
        self.active = bool(active)
        self.update()

    def set_level(self, rms: int, active: bool) -> None:
        raw = max(0.0, min(1.0, (max(0, int(rms)) - 80) / 1800.0))
        self.samples.append(math.sqrt(raw) if active else 0.0)
        self.active = bool(active)
        self.update()

    def paintEvent(self, event) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        count = self.bars_count
        height = float(self.height())
        step = float(self.width()) / count
        bar_w = max(1.5, step * 0.62)
        start = count - len(self.samples)
        color = QColor(*self.color_active) if self.active else QColor(*self.color_idle)
        now = time.time()
        for i in range(count):
            sample_index = i - start
            if 0 <= sample_index < len(self.samples):
                level = self.samples[sample_index]
                bar_h = 4.0 + (height - 6.0) * level
                if self.active and level < 0.10:
                    bar_h = 5.0 + 2.0 * math.sin(now * 5.0 + i * 0.7)
            else:
                bar_h = 4.0
            bar_h = max(4.0, min(height, bar_h))
            x = i * step + (step - bar_w) / 2.0
            y = (height - bar_h) / 2.0
            p.fillRect(QRectF(x, y, bar_w, bar_h), color)
        p.end()


class FloatingBall(QPushButton):
    """Round always-on-top mic button: stop icon while quiet, animated waveform while speaking."""

    SPEECH_RMS = 320

    def __init__(self, owner):
        super().__init__(None)
        self.setWindowFlags(Qt.WindowType.FramelessWindowHint | Qt.WindowType.Tool
                            | Qt.WindowType.WindowStaysOnTopHint
                            | Qt.WindowType.NoDropShadowWindowHint)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.owner = owner
        self.state = "idle"
        self._speaking = False
        self._press_global = None
        self._press_pos = None
        self._dragging = False
        self._suppress_release = False
        self._click_timer = QTimer(self)
        self._click_timer.setSingleShot(True)
        try:
            self._click_timer.setInterval(int(QApplication.doubleClickInterval()))
        except Exception:  # noqa: BLE001
            self._click_timer.setInterval(400)
        self._click_timer.timeout.connect(self._emit_click)
        self.setFixedSize(66, 66)
        self.setCursor(Qt.CursorShape.OpenHandCursor)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setIconSize(QSize(32, 32))
        self.setStyleSheet("QPushButton { border-radius: 33px; }")
        # white waveform overlay shown only while speech is detected during recording
        self.bars = LevelBars(self, bars=7, color_active=(255, 255, 255, 245),
                              color_idle=(255, 255, 255, 245))
        self.bars.setFixedSize(34, 20)
        self.bars.move((66 - 34) // 2, (66 - 20) // 2 + 1)
        self.bars.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.bars.setStyleSheet("background:transparent; border:none;")
        self.bars.set_active(True)
        self.bars.hide()
        self.set_state("idle")

    def set_state(self, mode: str) -> None:
        self.state = mode
        self._speaking = False
        self.bars.hide()
        self.bars.set_active(False)
        if mode == "recording":
            bg, border, icon = "#DC2626", "#FCA5A5", "stop"
            tip = "录音中 · 未检测到说话时显示停止按钮，说话时显示音频波形\n点击停止并整理 · 双击打开窗口"
        elif mode == "busy":
            bg, border, icon = "#475569", "#94A3B8", "hourglass"
            tip = "转写/整理中 · 完成后保持显示，双击打开窗口"
        elif mode == "done":
            bg, border, icon = "#16A34A", "#86EFAC", "mic"
            tip = "整理完成 · 双击打开查看 · 单击继续说话"
        else:
            bg, border, icon = "#2563EB", "#93C5FD", "mic"
            tip = "点击开始说话 · 拖动移动 · 双击打开窗口"
        self.setStyleSheet(
            "QPushButton {{ background-color: {}; border: 2px solid {}; border-radius: 33px; padding: 0px; }}"
            "QPushButton:hover {{ background-color: {}; }}".format(
                bg, border, "#B91C1C" if mode == "recording" else ("#1D4ED8" if mode == "idle" else bg)))
        self.setIcon(_icon(icon))
        self.setToolTip(tip)

    def set_level(self, rms: int, active: bool) -> None:
        if self.state != "recording":
            return
        speaking = bool(active) and int(rms) >= self.SPEECH_RMS
        if speaking:
            if not self._speaking:
                self._speaking = True
                self.setIcon(QIcon())
                self.bars.show()
                self.bars.raise_()
            self.bars.set_level(rms, True)
        elif self._speaking:
            self._speaking = False
            self.bars.hide()
            self.setIcon(_icon("stop"))

    def _emit_click(self) -> None:
        self.owner._ball_activated()

    def reset_levels(self) -> None:
        self.bars.reset()
        if self.state == "recording":
            self._speaking = False
            self.bars.hide()
            self.setIcon(_icon("stop"))

    def _menu(self, global_pos) -> None:
        menu = QMenu(self)
        open_action = menu.addAction("打开主窗口")
        clear_action = menu.addAction("清空结果")
        menu.addSeparator()
        quit_action = menu.addAction("退出语音输入")
        chosen = menu.exec(global_pos)
        if chosen is open_action:
            self.owner.restore_from_ball()
        elif chosen is clear_action:
            self.owner.clear_results()
            self.owner.restore_from_ball()
        elif chosen is quit_action:
            self.owner.close()

    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self._click_timer.stop()
            self._suppress_release = False
            self._press_global = event.globalPosition().toPoint()
            self._press_pos = self.frameGeometry().topLeft()
            self._dragging = False
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event) -> None:
        if self._press_global is not None and event.buttons() & Qt.MouseButton.LeftButton:
            delta = event.globalPosition().toPoint() - self._press_global
            if not self._dragging and delta.manhattanLength() > 5:
                self._dragging = True
                self.setCursor(Qt.CursorShape.ClosedHandCursor)
            if self._dragging:
                self.move(self._press_pos + delta)
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton and self._press_global is not None:
            was_drag = self._dragging
            self._press_global = None
            self._dragging = False
            self.setCursor(Qt.CursorShape.OpenHandCursor)
            if was_drag:
                self.owner._ball_moved()
            elif getattr(self, "_suppress_release", False):
                self._suppress_release = False
            else:
                # Wait for doubleClickInterval: a double-click restores the window
                # and must NOT start/stop recording by accident.
                self._click_timer.start()
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def mouseDoubleClickEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self._click_timer.stop()
            self._suppress_release = True
            self._press_global = None
            self._dragging = False
            self.owner.restore_from_ball()
            event.accept()
            return
        super().mouseDoubleClickEvent(event)

    def contextMenuEvent(self, event) -> None:
        self._menu(event.globalPos())


def _label(text: str, color: str = MUTED, size: int = 11, bold: bool = False) -> QLabel:
    widget = QLabel(text)
    widget.setStyleSheet("color:{}; font-size:{}px; font-weight:{}; background:transparent;".format(
        color, size, "600" if bold else "400"))
    return widget




class ToastNotification(QWidget):
    """A transient, closable notification bubble (auto fade-out)."""
    _active: list["ToastNotification"] = []

    def __init__(self, kind: str, title: str, body: str, seconds: int):
        super().__init__(None)
        self._kind = kind
        self._closing = False
        self.setWindowFlags(Qt.WindowType.FramelessWindowHint | Qt.WindowType.Tool
                            | Qt.WindowType.WindowStaysOnTopHint | Qt.WindowType.NoDropShadowWindowHint)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFixedWidth(340)
        root = QVBoxLayout(self)
        root.setContentsMargins(12, 10, 10, 10)
        root.setSpacing(4)
        card = QFrame(self)
        card.setObjectName("toastCard")
        accent = {"done": "#22C55E", "need": "#F59E0B",
                  "alert": "#EF4444", "info": "#3B82F6"}.get(kind, "#3B82F6")
        card.setStyleSheet(
            "#toastCard { background-color: rgba(17,22,31,244); border:1px solid " + accent + ";"
            " border-radius:12px; }"
            " QLabel { color:#E7EDF6; font-family:'Microsoft YaHei UI','Segoe UI',sans-serif; }")
        lay = QVBoxLayout(card)
        lay.setContentsMargins(10, 8, 10, 8)
        lay.setSpacing(3)
        head = QHBoxLayout()
        t = QLabel("🔔 " + title)
        t.setStyleSheet("color:" + accent + "; font-size:12px; font-weight:600;")
        head.addWidget(t, 1)
        x = QPushButton("✕")
        x.setFixedSize(18, 18)
        x.setCursor(Qt.CursorShape.PointingHandCursor)
        x.setStyleSheet("QPushButton { color:#8794A7; background:transparent; border:none; font-size:11px; }"
                        "QPushButton:hover { color:#F87171; }")
        x.clicked.connect(self.close_toast)
        head.addWidget(x)
        lay.addLayout(head)
        b = QLabel(body)
        b.setWordWrap(True)
        b.setStyleSheet("color:#CBD5E1; font-size:11px;")
        lay.addWidget(b)
        root.addWidget(card)
        self.setWindowOpacity(0.0)
        self._fade = QPropertyAnimation(self, b"windowOpacity", self)
        self._fade.setDuration(420)
        self._fade.setEasingCurve(QEasingCurve.Type.InOutQuad)
        self._fade.setStartValue(0.0)
        self._fade.setEndValue(0.96)
        self._fade.start()
        self._auto = QTimer(self)
        self._auto.setSingleShot(True)
        self._auto.setInterval(max(1, int(seconds)) * 1000)
        self._auto.timeout.connect(self.close_toast)
        self._auto.start()
        ToastNotification._active.append(self)
        self._reposition()

    def _reposition(self) -> None:
        screen = self.screen() or QApplication.primaryScreen()
        area = screen.availableGeometry() if screen is not None else QRect(0, 0, 1280, 800)
        h = self.sizeHint().height()
        y = area.bottom() - 18 - h
        idx = ToastNotification._active.index(self) if self in ToastNotification._active else 0
        for other in ToastNotification._active[:idx]:
            if other is not self and other.isVisible():
                y -= other.height() + 8
        self.setGeometry(area.right() - self.width() - 18, max(area.top() + 8, y),
                         self.width(), h)

    def mousePressEvent(self, event) -> None:
        self.close_toast()

    def close_toast(self) -> None:
        if self._closing:
            return
        self._closing = True
        try:
            self._auto.stop()
        except Exception:  # noqa: BLE001
            pass
        try:
            if self in ToastNotification._active:
                ToastNotification._active.remove(self)
        except Exception:  # noqa: BLE001
            pass
        self._fade.stop()
        self._fade.setStartValue(self.windowOpacity())
        self._fade.setEndValue(0.0)
        self._fade.setDuration(380)
        try:
            self._fade.finished.connect(self.deleteLater)
        except Exception:  # noqa: BLE001
            QTimer.singleShot(420, self.deleteLater)
        self._fade.start()


class NotificationMonitor(QObject):
    """Polls agent states and emits toast signals on meaningful transitions."""
    sig_notify = Signal(str, str, str, int)  # kind, title, body, seconds

    # DSH 任务状态 -> (kind, 标题, 持续秒数, 颜色说明)
    # 活跃: queued/starting/running/waiting_approval/waiting_input/interrupting
    # 结算: completed/interrupted/context_exhausted/error (settled_status)
    STATE_POLICY = {
        "completed": ("done", "运行完成", 5, "绿色"),
        "waiting_approval": ("need", "需要授权", 10, "橙色"),
        "waiting_input": ("need", "需要你回复", 10, "橙色"),
        "error": ("alert", "运行出错", 10, "红色"),
        "interrupted": ("alert", "运行中断", 10, "红色"),
        "context_exhausted": ("alert", "上下文已满", 10, "红色"),
    }

    def settings(self) -> dict:
        try:
            return api("/api/voice/settings", timeout=2.0) or {}
        except Exception:  # noqa: BLE001
            return {}

    def __init__(self, interval_ms: int = 3000):
        super().__init__()
        self._seen: dict[str, tuple] = {}
        self._primed = False
        self._busy = False
        self._timer = QTimer(self)
        self._timer.setInterval(max(1000, int(interval_ms)))
        self._timer.timeout.connect(self.poll)

    def start(self) -> None:
        self.poll()
        self._timer.start()

    def poll(self) -> None:
        if getattr(self, "_busy", False):
            return
        self._busy = True

        def work():
            try:
                rows = (api("/api/agents?limit=200", timeout=4) or {}).get("agents") or []
            except Exception:  # noqa: BLE001
                rows = []
            try:
                ns_all = {}
                try:
                    ns_all = self.settings().get("notifications") or {}
                except Exception:  # noqa: BLE001
                    pass
                if ns_all and ns_all.get("enabled") is False:
                    self._seen.clear()
                    return
                for row in rows:
                    if not isinstance(row, dict):
                        continue
                    sid = str(row.get("id") or "")
                    if not sid:
                        continue
                    status = str(row.get("status") or "")
                    pending = row.get("pending_interactions") or []
                    name = str(row.get("name") or sid[:14])[:28]
                    needs = status in ("waiting_approval", "waiting_input") or bool(pending)
                    ns = {}
                    try:
                        ns = self.settings().get("notifications") or {}
                    except Exception:  # noqa: BLE001
                        pass
                    if needs:
                        # pending_interactions 非空也按需要处理；授权优先于提问
                        effective = "waiting_approval" if status == "waiting_approval" or any(
                            (i or {}).get("kind") == "approval" for i in pending) else "waiting_input"
                        kind, title, seconds, _color = self.STATE_POLICY.get(
                            effective, ("need", "需要你处理", 10, "橙色"))
                        seconds = max(1, min(60, int(ns.get("need_seconds", seconds) or seconds)))
                        sig = (status, len(pending),
                               tuple(str((i or {}).get("id") or (i or {}).get("interaction_id") or "") for i in pending))
                        what = "授权" if effective == "waiting_approval" else "回复"
                        body = "会话「{}」正在等待{}".format(name, what)
                    elif status in ("completed", "error", "interrupted", "context_exhausted"):
                        kind, title, seconds, _color = self.STATE_POLICY.get(
                            status, ("done", "运行结束", 5, "绿色"))
                        if kind == "done":
                            seconds = max(1, min(60, int(ns.get("done_seconds", seconds) or seconds)))
                        else:
                            seconds = max(1, min(60, int(ns.get("alert_seconds", seconds) or seconds)))
                        sig = (status, str(row.get("settled_at") or ""))
                        body = "会话「{}」{}".format(name, title)
                    else:
                        continue
                    old = self._seen.get(sid)
                    changed = old is None or old[0] != kind or old[1] != sig
                    self._seen[sid] = (kind, sig)
                    # 首次轮询只建立基线，不回放历史状态；之后状态变化才弹
                    if self._primed and changed:
                        self.sig_notify.emit(kind, title, body, seconds)
                self._primed = True
            finally:
                self._busy = False

        threading.Thread(target=work, daemon=True).start()

class VoiceWindow(QWidget):
    _events = Signal(str, object)

    def __init__(self):
        super().__init__()
        self.settings = self._load_settings()
        win = self.settings.get("window") or {}
        self.top_var = bool(win.get("topmost", True))
        self.sessions: list[dict] = []
        self._session_rows: list[dict] = []
        self.current_session: dict | None = None
        self.recorder = None
        self.recording = False
        self.stopping = False
        self.transcript_parts: list[str] = []
        self.seg_queue: queue.Queue = queue.Queue()
        self.provider_id = ""
        self.language = "auto"
        self._drag_pos = None
        self._started_at = 0.0
        self._last_loud = 0.0
        self._busy_start = 0.0
        self._busy_stage = ""
        self._seg_total = 0
        self._seg_done = 0
        self.transcribe_errors: list[str] = []
        self._orig_base = ""
        self._opt_base = ""
        self._auto_note = False
        self._global_prompt_dirty = False
        self._maximized = False
        self._pre_max_geometry = None
        self.task_optimizer_enabled = bool((self.settings.get("task_optimizer") or {}).get("enabled", True))
        self._last_sent = None
        self._pending_send = False
        idle = self.settings.get("idle_stop") or {}
        self.idle_stop_enabled = bool(idle.get("enabled", True))
        try:
            self.idle_stop_seconds = max(5.0, min(600.0, float(idle.get("seconds", 30))))
        except (TypeError, ValueError):
            self.idle_stop_seconds = 30.0
        self._ws_colors: dict[str, str] = {}
        self._build_ui()
        self._events.connect(self._on_event)
        self._apply_settings()
        self.ball = FloatingBall(self)
        self._restore_draft()
        self._load_devices()
        self._load_sessions()
        self._load_catalog()
        self._timer = QTimer(self)
        self._timer.setInterval(100)
        self._timer.timeout.connect(self._tick)
        self._timer.start()
        self._watch = QTimer(self)
        self._watch.setInterval(1500)
        self._watch.timeout.connect(self._sync_window_from_disk)
        self._watch.start()

    # -- settings -------------------------------------------------------
    def _load_settings(self) -> dict:
        try:
            return api("/api/voice/settings")
        except Exception:  # noqa: BLE001
            return {"global_prompt": "", "session_prompts": {}, "session_goals": {},
                    "session_plans": {}, "goal": "", "plan": "", "mode": "queue",
                    "window": {"topmost": True, "alpha": 0.94, "geometry": ""},
                    "llm": {"enabled": True}}

    def _save_settings(self) -> None:
        """Save client-owned settings while preserving panel edits (LLM config, system prompt, examples)."""
        payload = dict(self.settings)
        fresh = None
        try:
            fresh = api("/api/voice/settings", timeout=2.0)
        except Exception:  # noqa: BLE001
            fresh = None
        if isinstance(fresh, dict):
            payload["language"] = fresh.get("language", payload.get("language", "auto"))
            fresh_llm = fresh.get("llm") or {}
            local_llm = payload.get("llm") or {}
            merged_llm = dict(fresh_llm)
            merged_llm["enabled"] = bool(local_llm.get("enabled", fresh_llm.get("enabled", True)))
            payload["llm"] = merged_llm
            if not getattr(self, "_global_prompt_dirty", False):
                payload["global_prompt"] = fresh.get("global_prompt", payload.get("global_prompt", ""))
            prompts = dict(fresh.get("session_prompts") or {})
            if self.current_session:
                sid = str(self.current_session.get("session_id") or "")
                if sid:
                    prompts[sid] = self.prompt_edit.toPlainText().strip()
            payload["session_prompts"] = prompts
            win = dict(fresh.get("window") or {})
            if hasattr(self, "alpha_slider"):
                win["alpha"] = round(self.alpha_slider.value() / 100.0, 2)
                win["topmost"] = bool(self.top_var)
                win["options_open"] = bool(self.more_btn.isChecked())
                win["geometry"] = "+{}+{}".format(self.x(), self.y())
                if hasattr(self, "ball"):
                    win["ball_pos"] = "+{}+{}".format(self.ball.x(), self.ball.y())
                if getattr(self, "_user_sized", False):
                    win["size"] = "{}x{}".format(self.width(), self.height())
            payload["window"] = win
            fresh_task = fresh.get("task_optimizer")
            if isinstance(fresh_task, dict):
                local_task = payload.get("task_optimizer") or {}
                merged_task = dict(fresh_task)
                if local_task.get("mode"):
                    merged_task["mode"] = local_task["mode"]
                payload["task_optimizer"] = merged_task
                self.task_optimizer_enabled = bool(fresh_task.get("enabled", self.task_optimizer_enabled))
            fresh_idle = fresh.get("idle_stop")
            if isinstance(fresh_idle, dict):
                payload["idle_stop"] = fresh_idle
                self.idle_stop_enabled = bool(fresh_idle.get("enabled", self.idle_stop_enabled))
                try:
                    self.idle_stop_seconds = max(5.0, min(600.0, float(fresh_idle.get("seconds", self.idle_stop_seconds))))
                except (TypeError, ValueError):
                    pass
        try:
            api("/api/voice/settings", "PUT", payload, timeout=2.0)
            self._global_prompt_dirty = False
        except Exception:  # noqa: BLE001
            pass

    def _apply_settings(self) -> None:
        self.setWindowFlags(Qt.FramelessWindowHint | Qt.Tool)
        self.setAttribute(Qt.WA_TranslucentBackground)
        self.set_always_on_top(self.top_var)
        idle = self.settings.get("idle_stop") or {}
        self.idle_stop_enabled = bool(idle.get("enabled", True))
        self.task_optimizer_enabled = bool((self.settings.get("task_optimizer") or {}).get("enabled", True))
        try:
            self.idle_stop_seconds = max(5.0, min(600.0, float(idle.get("seconds", 30))))
        except (TypeError, ValueError):
            self.idle_stop_seconds = 30.0
        win = self.settings.get("window") or {}
        alpha = float(win.get("alpha", 0.94))
        self.alpha_slider.setValue(int(round(alpha * 100)))
        self._apply_alpha()
        geometry = str(win.get("geometry") or "")
        if geometry:
            try:
                gx, gy = geometry.split("+")[-2:]
                self.move(int(gx), int(gy))
            except Exception:  # noqa: BLE001
                self.move(140, 140)
        else:
            self.move(140, 140)
        self._user_sized = False
        self._relayout()

    def _relayout(self) -> None:
        """Fit height to content (no blank gaps). Respect a manual resize until the next open/toggle/restore."""
        if getattr(self, "_maximized", False):
            return  # 最大化时铺满屏幕，不做自适应 resize
        layout = self.layout()
        if layout is not None:
            layout.activate()
        try:
            self.card.layout().activate()
        except Exception:  # noqa: BLE001
            pass
        self.updateGeometry()
        result_visible = self.result_card.isVisible()
        screen = self.screen() or QApplication.primaryScreen()
        area = screen.availableGeometry() if screen is not None else None
        # 自适应模式：上限为整屏高度，不再主动撑到 90%；铺满全屏交给最大化按钮
        max_height = max(400, int(area.height())) if area is not None else 1_000_000
        # 最小高度取「布局真实下限」与基准值的较大者：选项/结果区展开时不会被拖到挤成一团
        layout_min = 0
        if layout is not None:
            try:
                layout_min = int(layout.minimumSize().height())
            except Exception:  # noqa: BLE001
                layout_min = 0
        base_min = 660 if result_visible else 340
        min_height = min(max_height, max(base_min, layout_min + 12))
        width = max(452, self.width() if self.isVisible() else 452)
        content_height = max(min_height, int(self.sizeHint().height()))
        hint_height = min(max_height, content_height)
        self._auto_resize = True
        try:
            self.setMinimumWidth(440)
            self.setMaximumHeight(max_height)
            self.setMinimumHeight(min_height)
            if (not getattr(self, "_user_sized", False)
                    or self.height() < min_height or self.height() > max_height):
                self.resize(width, hint_height)
                self._last_auto_size = QSize(width, hint_height)
        finally:
            self._auto_resize = False

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        if self.isVisible() and not getattr(self, "_auto_resize", False):
            last = getattr(self, "_last_auto_size", None)
            if last is None or event.size() != last:
                self._user_sized = True

    def _update_diff(self) -> None:
        try:
            original = self.original_edit.toPlainText()
            optimized = self.optimized_edit.toPlainText()
            if not original.strip() and not optimized.strip():
                self.diff_view.setHtml("")
            elif not optimized.strip():
                self.diff_view.setHtml('<span style="color:#94A3B8; font-size:12px;">（等待整理）</span>')
            else:
                self.diff_view.setHtml(build_diff_html(original, optimized))
        except Exception:  # noqa: BLE001
            pass
        self._update_action_buttons()

    def _toggle_pin(self, checked: bool) -> None:
        self.top_var = bool(checked)
        self.set_always_on_top(self.top_var)
        self._remember_window()

    def _restore_pre_max_geometry(self) -> None:
        """Restore the exact geometry saved before entering full-screen maximize."""
        pre = getattr(self, "_pre_max_geometry", None)
        if pre is None:
            return
        self._auto_resize = True
        try:
            self.setGeometry(pre)
        finally:
            self._auto_resize = False

    def fit_window(self) -> None:
        """按当前内容自动调整窗口大小（宽度回到默认值，高度按内容）。"""
        was_maximized = bool(getattr(self, "_maximized", False))
        self._maximized = False
        if self.max_btn is not None:
            self.max_btn.setText("□")
            self.max_btn.setToolTip("最大化（铺满整个屏幕）；再次点击还原")
        self._user_sized = False
        if was_maximized:
            self._restore_pre_max_geometry()
        # 宽度强制回到默认，避免拉宽后点自适应宽度不变
        screen = self.screen() or QApplication.primaryScreen()
        area = screen.availableGeometry() if screen is not None else None
        default_w = min(452, area.width()) if area is not None else 452
        self._auto_resize = True
        try:
            self.resize(default_w, self.height())
        finally:
            self._auto_resize = False
        self._relayout()

    def toggle_maximize(self) -> None:
        """铺满整个可用屏幕；再次点击还原到最大化前的几何。"""
        screen = self.screen() or QApplication.primaryScreen()
        area = screen.availableGeometry() if screen is not None else None
        if getattr(self, "_maximized", False):
            self._maximized = False
            self.max_btn.setText("□")
            self.max_btn.setToolTip("最大化（铺满整个屏幕）；再次点击还原")
            self._user_sized = False
            # 先恢复最大化前的完整几何（含宽度），再按内容重算高度
            self._restore_pre_max_geometry()
            self._relayout()
            return
        self._maximized = True
        self._pre_max_geometry = self.geometry()
        self.max_btn.setText("❐")
        self.max_btn.setToolTip("还原窗口")
        self._auto_resize = True
        try:
            if area is not None:
                self.setMinimumHeight(0)
                self.move(area.left(), area.top())
                self.resize(area.width(), area.height())
            else:
                self.showMaximized()
        finally:
            self._auto_resize = False

    def set_always_on_top(self, flag: bool) -> None:
        self.top_var = flag
        visible = self.isVisible()
        self.setWindowFlag(Qt.WindowStaysOnTopHint, flag)
        if visible:
            self.show()

    # -- UI -------------------------------------------------------------
    def _build_ui(self) -> None:
        outer = QVBoxLayout(self)
        outer.setContentsMargins(14, 14, 14, 14)
        self.card = QFrame()
        self.card.setObjectName("card")
        self.card.setStyleSheet(
            "#card {{ background-color: rgba({}, 236); border: 1px solid rgba(255,255,255,0.10);"
            " border-radius: 18px; }}".format(CARD_BG))
        shadow = QGraphicsDropShadowEffect(self)
        shadow.setBlurRadius(32)
        shadow.setOffset(0, 6)
        shadow.setColor(QColor(0, 0, 0, 130))
        # shadow disabled for test
        outer.addWidget(self.card)

        layout = QVBoxLayout(self.card)
        layout.setContentsMargins(16, 12, 16, 14)
        layout.setSpacing(8)

        # header (draggable)
        self.header = QWidget()
        head = QHBoxLayout(self.header)
        head.setContentsMargins(0, 0, 0, 0)
        head.setSpacing(8)
        self.dot = QLabel("●")
        self.dot.setStyleSheet("color:#22C55E; font-size:10px; background:transparent;")
        head.addWidget(self.dot)
        head.addWidget(_label("DSH 语音输入", TEXT, 13, True))
        head.addStretch(1)
        head.addWidget(_label("透明度", MUTED, 10))
        self.alpha_slider = QSlider(Qt.Horizontal)
        self.alpha_slider.setRange(45, 100)
        self.alpha_slider.setFixedWidth(72)
        self.alpha_slider.setCursor(Qt.PointingHandCursor)
        self.alpha_slider.setToolTip("窗口背景透明度")
        self.alpha_slider.valueChanged.connect(self._apply_alpha)
        self.alpha_slider.sliderReleased.connect(self._remember_window)
        head.addWidget(self.alpha_slider)
        self.pin_btn = QPushButton("置顶")
        self.pin_btn.setCheckable(True)
        self.pin_btn.setChecked(self.top_var)
        self.pin_btn.setCursor(Qt.PointingHandCursor)
        self.pin_btn.setToolTip("窗口始终置顶")
        self.pin_btn.setStyleSheet(
            "QPushButton { color:" + MUTED + "; background:transparent; border:1px solid rgba(255,255,255,0.14);"
            " border-radius: 7px; padding: 2px 8px; font-size: 11px; }"
            "QPushButton:checked { color:#93C5FD; border-color:#3B82F6; background:rgba(59,130,246,0.16); }")
        self.pin_btn.toggled.connect(self._toggle_pin)
        head.addWidget(self.pin_btn)
        self.fit_btn = QPushButton("自适应")
        self.fit_btn.setFixedSize(52, 24)
        self.fit_btn.setCursor(Qt.PointingHandCursor)
        self.fit_btn.setToolTip("按内容自动调整窗口大小")
        self.fit_btn.setStyleSheet("QPushButton { color:" + MUTED + "; background:transparent; border:1px solid rgba(255,255,255,0.14);"
                                   " border-radius: 7px; font-size: 11px; }"
                                   "QPushButton:hover { color:#93C5FD; border-color:#3B82F6; }")
        self.fit_btn.clicked.connect(self.fit_window)
        head.addWidget(self.fit_btn)
        self.max_btn = QPushButton("□")
        self.max_btn.setFixedSize(24, 24)
        self.max_btn.setCursor(Qt.PointingHandCursor)
        self.max_btn.setToolTip("最大化（铺满整个屏幕）；再次点击还原")
        self.max_btn.setStyleSheet("QPushButton { color:" + MUTED + "; background:transparent; border:none; font-size:15px; }"
                                   "QPushButton:hover { color:#93C5FD; }")
        self.max_btn.clicked.connect(self.toggle_maximize)
        head.addWidget(self.max_btn)
        self.min_btn = QPushButton("—")
        self.min_btn.setFixedSize(24, 24)
        self.min_btn.setCursor(Qt.PointingHandCursor)
        self.min_btn.setToolTip("缩小为悬浮小条（显示实时音量；点击说话，双击展开）")
        self.min_btn.setStyleSheet("QPushButton { color:" + MUTED + "; background:transparent; border:none; font-size:14px; }"
                                   "QPushButton:hover { color:#93C5FD; }")
        self.min_btn.clicked.connect(self.minimize_to_ball)
        head.addWidget(self.min_btn)
        close = QPushButton("✕")
        close.setFixedSize(24, 24)
        close.setCursor(Qt.PointingHandCursor)
        close.setStyleSheet("QPushButton { color:" + MUTED + "; background:transparent; border:none; font-size:13px; }"
                            "QPushButton:hover { color:#F87171; }")
        close.clicked.connect(self.close)
        head.addWidget(close)
        layout.addWidget(self.header)

        # target row
        row = QHBoxLayout()
        row.setSpacing(6)
        self.ws_box = ColorComboBox()
        self.ws_box.setMinimumWidth(108)
        self.ws_box.setMaximumWidth(140)
        self.ws_box.currentIndexChanged.connect(self._fill_sessions)
        self.session_box = ColorComboBox()
        self.session_box.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self.session_box.currentIndexChanged.connect(self._on_session_change)
        self._color_delegate = WorkspaceItemDelegate(self)
        self.session_box.view().setItemDelegate(self._color_delegate)
        self.ws_box.view().setItemDelegate(self._color_delegate)
        refresh = QPushButton("↻")
        refresh.setFixedSize(30, 30)
        refresh.setToolTip("刷新会话")
        refresh.setCursor(Qt.PointingHandCursor)
        refresh.setStyleSheet(self._mini_btn_css())
        refresh.clicked.connect(self._load_sessions)
        row.addWidget(self.ws_box, 1)
        row.addWidget(self.session_box, 2)
        row.addWidget(refresh, 0)
        layout.addLayout(row)

        # mode row
        mode_row = QHBoxLayout()
        mode_row.setSpacing(8)
        seg = QFrame()
        seg.setObjectName("seg")
        seg.setStyleSheet("#seg { background:#0C1118; border:1px solid #243043; border-radius:9px; }")
        seg_l = QHBoxLayout(seg)
        seg_l.setContentsMargins(3, 3, 3, 3)
        seg_l.setSpacing(2)
        self.queue_btn = QPushButton("队列")
        self.steer_btn = QPushButton("插话")
        for btn in (self.queue_btn, self.steer_btn):
            btn.setCheckable(True)
            btn.setAutoExclusive(True)
            btn.setCursor(Qt.PointingHandCursor)
            btn.setStyleSheet(
                "QPushButton { color:" + MUTED + "; background:transparent; border:none; border-radius:6px;"
                " padding:4px 14px; font-size:12px; }"
                "QPushButton:checked { color:#EFF6FF; background:#2563EB; font-weight:600; }")
            seg_l.addWidget(btn)
        (self.queue_btn if (self.settings.get("mode") or "queue") == "queue" else self.steer_btn).setChecked(True)
        mode_row.addWidget(seg)
        self.llm_check = QCheckBox("小模型纠错")
        self.llm_check.setChecked(bool((self.settings.get("llm") or {}).get("enabled", True)))
        self.llm_check.setCursor(Qt.PointingHandCursor)
        self.llm_check.setStyleSheet(
            "QCheckBox { color:" + MUTED + "; font-size:12px; spacing:5px; }"
            "QCheckBox::indicator { width:14px; height:14px; border-radius:4px;"
            " border:1px solid #334155; background:#0C1118; }"
            "QCheckBox::indicator:checked { background:#2563EB; border-color:#2563EB; }")
        mode_row.addWidget(self.llm_check)
        mode_row.addStretch(1)
        self.more_btn = QPushButton("附加提示词 ▾")
        self.more_btn.setCursor(Qt.PointingHandCursor)
        self.more_btn.setCheckable(True)
        self.more_btn.setChecked(bool((self.settings.get("window") or {}).get("options_open", False)))
        self.more_btn.setStyleSheet(self._mini_btn_css())
        self.more_btn.toggled.connect(self._toggle_options)
        mode_row.addWidget(self.more_btn)
        layout.addLayout(mode_row)

        # collapsible options
        self.options_panel = QWidget()
        opt = QVBoxLayout(self.options_panel)
        opt.setContentsMargins(0, 2, 0, 0)
        opt.setSpacing(5)
        mode_head = QHBoxLayout()
        mode_head.addWidget(_label("优化模式", MUTED, 11))
        self.mode_box = QComboBox()
        self.mode_box.addItem("隔离临时会话（推荐）", "isolated")
        self.mode_box.addItem("会话分支 fork（继承上下文）", "fork")
        self.mode_box.setToolTip("隔离：轻量、minimal 预设、自动归档；fork：继承会话上下文，成本高且只能归档")
        saved_mode = str((self.settings.get("task_optimizer") or {}).get("mode") or "isolated")
        idx = self.mode_box.findData(saved_mode)
        self.mode_box.setCurrentIndex(idx if idx >= 0 else 0)
        self.mode_box.currentIndexChanged.connect(self._on_opt_mode_change)
        mode_head.addWidget(self.mode_box, 1)
        opt.addLayout(mode_head)
        mic_head = QHBoxLayout()
        mic_head.addWidget(_label("麦克风", MUTED, 11))
        self.device_box = QComboBox()
        self.device_box.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self.device_box.currentIndexChanged.connect(self._on_device_change)
        mic_head.addWidget(self.device_box, 1)
        opt.addLayout(mic_head)
        prompt_head = QHBoxLayout()
        prompt_head.addWidget(_label("附加提示词（放最前）", MUTED, 11))
        prompt_head.addStretch(1)
        self.global_btn = QPushButton("设为全局默认")
        self.global_btn.setCursor(Qt.PointingHandCursor)
        self.global_btn.setStyleSheet(self._mini_btn_css())
        self.global_btn.clicked.connect(self._set_global_prompt)
        prompt_head.addWidget(self.global_btn)
        opt.addLayout(prompt_head)
        self.prompt_edit = QPlainTextEdit()
        self.prompt_edit.setPlaceholderText("例如：切记不要影响其他业务，不要进行高危命令操作")
        self.prompt_edit.setFixedHeight(62)
        opt.addWidget(self.prompt_edit)
        self.options_panel.setVisible(self.more_btn.isChecked())
        layout.addWidget(self.options_panel)

        # mic row
        mic_row = QHBoxLayout()
        mic_row.setContentsMargins(0, 4, 0, 2)
        mic_row.setSpacing(14)
        self.mic = MicButton()
        self.mic.clicked.connect(self.toggle_recording)
        mic_row.addWidget(self.mic)
        info_col = QVBoxLayout()
        info_col.setSpacing(3)
        self.state_label = _label("点击麦克风开始说话", TEXT, 15, True)
        self.hint_label = _label("停顿自动分段 · 再点一次停止", MUTED, 11)
        self.bars = LevelBars(bars=50)
        self.bars.setFixedHeight(30)
        bar_row = QHBoxLayout()
        bar_row.setSpacing(6)
        bar_row.addWidget(self.bars, 1)
        info_col.addWidget(self.state_label)
        info_col.addLayout(bar_row)
        info_col.addWidget(self.hint_label)
        self.progress = QProgressBar()
        self.progress.setFixedHeight(4)
        self.progress.setTextVisible(False)
        self.progress.setRange(0, 0)
        self.progress.setStyleSheet(
            "QProgressBar { background:#1E293B; border:none; border-radius:2px; }"
            "QProgressBar::chunk { background:#3B82F6; border-radius:2px; }")
        self.progress.setVisible(False)
        info_col.addWidget(self.progress)
        mic_row.addLayout(info_col, 1)
        layout.addLayout(mic_row)

        # results (hidden until transcript)
        self.result_card = QFrame()
        self.result_card.setObjectName("result")
        self.result_card.setStyleSheet(
            "#result { background: rgba(9,13,20,0.76); border: 1px solid #1F2A3A; border-radius: 12px; }")
        res = QVBoxLayout(self.result_card)
        res.setContentsMargins(10, 8, 10, 8)
        res.setSpacing(4)
        res.addWidget(_label("原话（保留，可编辑）", MUTED, 11))
        self.original_edit = ResizableTextEdit()
        self.original_edit.setPlaceholderText("识别到的原始文字")
        self.original_edit.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        res.addWidget(self.original_edit, 1)
        opt_head = QHBoxLayout()
        opt_head.addWidget(_label("整理（去口水词 / 纠错，可编辑）", MUTED, 11))
        opt_head.addStretch(1)
        opt_head.addWidget(_label("删除=红删除线 · 新增=绿", "#64748B", 10))
        res.addLayout(opt_head)
        self.optimized_edit = ResizableTextEdit()
        self.optimized_edit.setPlaceholderText("整理后的文字（与原话一起发送）")
        self.optimized_edit.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        res.addWidget(self.optimized_edit, 1)
        self.original_edit.textChanged.connect(self._update_diff)
        self.optimized_edit.textChanged.connect(self._update_diff)
        res.addWidget(_label("差异预览", MUTED, 10))
        self.diff_view = QTextBrowser()
        self.diff_view.setOpenExternalLinks(False)
        self.diff_view.setFixedHeight(90)
        self.diff_view.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.diff_view.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.diff_view.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.diff_view.setStyleSheet(
            "QTextBrowser { background:#0A0F16; border:1px solid #1F2A3A; border-radius:8px;"
            " padding:3px 7px; color:#CBD5E1; }")
        res.addWidget(self.diff_view)
        self.meta_label = _label("", "#7DD3FC", 10)
        res.addWidget(self.meta_label)
        self.result_card.setVisible(False)
        layout.addWidget(self.result_card, 1)

        # footer: action row + send row
        self.action_row = QHBoxLayout()
        self.action_row.setSpacing(8)
        self.action_row.addStretch(1)

        self.optimize_btn = QPushButton("优化")
        self.optimize_btn.setFixedSize(58, 34)
        self.optimize_btn.setCursor(Qt.PointingHandCursor)
        self.optimize_btn.setToolTip("结合当前会话与工作区上下文，生成专业任务提示词预览（不自动替换/发送）")
        self.optimize_btn.setStyleSheet(
            "QPushButton { color:#FDE68A; background:rgba(245,158,11,0.10); border:1px solid #B45309;"
            " border-radius:9px; font-size:12px; font-weight:600; }"
            "QPushButton:hover { background:rgba(245,158,11,0.22); color:#FEF3C7; }"
            "QPushButton:disabled { color:#64748B; border-color:#334155; background:transparent; }")
        self.optimize_btn.clicked.connect(self.optimize_task)
        self.action_row.addWidget(self.optimize_btn)

        self.send_opt_btn = QPushButton("发送优化")
        self.send_opt_btn.setFixedSize(84, 34)
        self.send_opt_btn.setCursor(Qt.PointingHandCursor)
        self.send_opt_btn.setToolTip("发送【附加要求】【原话】【整理】【优化任务】")
        self.send_opt_btn.setStyleSheet(
            "QPushButton { color:#FEF3C7; background:#B45309; border:none; border-radius:9px;"
            " font-size:12px; font-weight:600; }"
            "QPushButton:hover { background:#92400E; }"
            "QPushButton:disabled { background:#1F2937; color:#64748B; }")
        self.send_opt_btn.clicked.connect(self.send_optimized)
        self.action_row.addWidget(self.send_opt_btn)

        self.reopt_btn = QPushButton("重新整理")
        self.reopt_btn.setFixedSize(78, 34)
        self.reopt_btn.setCursor(Qt.PointingHandCursor)
        self.reopt_btn.setToolTip("把当前全部原话重新交给规则+小模型整理，替换整理结果（不改原话）")
        self.reopt_btn.setStyleSheet(
            "QPushButton { color:#BFDBFE; background:rgba(59,130,246,0.12); border:1px solid #3B82F6;"
            " border-radius:9px; font-size:12px; }"
            "QPushButton:hover { background:rgba(59,130,246,0.24); color:#EFF6FF; }"
            "QPushButton:disabled { color:#64748B; border-color:#334155; background:transparent; }")
        self.reopt_btn.clicked.connect(self.reoptimize_all)
        self.action_row.addWidget(self.reopt_btn)

        self.clear_btn = QPushButton("清空")
        self.clear_btn.setFixedSize(58, 34)
        self.clear_btn.setCursor(Qt.PointingHandCursor)
        self.clear_btn.setToolTip("清除原话、整理、优化预览和本地草稿")
        self.clear_btn.setStyleSheet(
            "QPushButton { color:#CBD5E1; background:transparent; border:1px solid #334155; border-radius:9px;"
            " font-size:12px; }"
            "QPushButton:hover { color:#FCA5A5; border-color:#EF4444; background:rgba(239,68,68,0.10); }")
        self.clear_btn.clicked.connect(self.clear_results)
        self.action_row.addWidget(self.clear_btn)
        self.action_row.addStretch(1)

        self.send_row = QHBoxLayout()
        self.send_row.addStretch(1)
        self.load_last_btn = QPushButton("加载上一次")
        self.load_last_btn.setFixedSize(96, 36)
        self.load_last_btn.setCursor(Qt.PointingHandCursor)
        self.load_last_btn.setToolTip("从本地草稿恢复上一次的原话/整理/优化预览（不会自动发送）")
        self.load_last_btn.setStyleSheet(
            "QPushButton { color:#BFDBFE; background:rgba(59,130,246,0.10); border:1px solid #3B82F6;"
            " border-radius:10px; font-size:12px; font-weight:600; }"
            "QPushButton:hover { background:rgba(59,130,246,0.22); color:#EFF6FF; }")
        self.load_last_btn.clicked.connect(lambda: self._restore_draft(ask=True))
        self.send_row.addWidget(self.load_last_btn)
        self.send_btn = QPushButton("发送整理")
        self.send_btn.setFixedSize(180, 36)
        self.send_btn.setCursor(Qt.PointingHandCursor)
        self.send_btn.setToolTip("发送【附加要求】【原话】【整理】")
        self.send_btn.setStyleSheet(
            "QPushButton { color:white; background:#16A34A; border:none; border-radius:10px;"
            " font-size:13px; font-weight:600; }"
            "QPushButton:hover { background:#15803D; }"
            "QPushButton:disabled { background:#1F2937; color:#64748B; }")
        self.send_btn.clicked.connect(self.send)
        self.send_row.addWidget(self.send_btn)
        self.send_row.addStretch(1)
        self.size_grip = QSizeGrip(self)
        self.size_grip.setFixedSize(16, 16)
        self.size_grip.setToolTip("拖动调整窗口大小；窗口及结果框均可拉伸")
        self.send_row.addWidget(self.size_grip, 0, Qt.AlignmentFlag.AlignBottom)

        layout.addLayout(self.action_row)
        layout.addLayout(self.send_row)

        self.setStyleSheet(self._global_css())
        self.setMinimumSize(440, 340)
        self.resize(452, 520)
        self.send_btn.setEnabled(False)
        self.reopt_btn.setEnabled(False)
        self.optimize_btn.setEnabled(False)
        self.send_opt_btn.setEnabled(False)

    def _global_css(self) -> str:
        return """
        QWidget { font-family: 'Microsoft YaHei UI', 'Segoe UI', sans-serif; color: #E7EDF6; }
        QComboBox, QLineEdit, QPlainTextEdit {
            background: #0C1118; color: #E7EDF6; border: 1px solid #243043;
            border-radius: 8px; padding: 4px 8px; font-size: 12px;
            selection-background-color: #2563EB;
        }
        QComboBox:hover, QLineEdit:hover, QPlainTextEdit:hover { border-color: #334155; }
        QComboBox:focus, QLineEdit:focus, QPlainTextEdit:focus { border-color: #3B82F6; }
        QComboBox::drop-down { border: none; width: 20px; }
        QComboBox QAbstractItemView {
            background: #0F1622; color: #E7EDF6; border: 1px solid #243043;
            selection-background-color: #2563EB; outline: none; font-size: 13px;
        }
        QComboBox QAbstractItemView QScrollBar:vertical {
            width: 10px; background: #0F1622; margin: 2px 2px 2px 0; border-radius: 5px;
        }
        QComboBox QAbstractItemView QScrollBar::handle:vertical {
            background: #60A5FA; min-height: 28px; border-radius: 5px;
        }
        QComboBox QAbstractItemView QScrollBar::add-line:vertical,
        QComboBox QAbstractItemView QScrollBar::sub-line:vertical { height: 0px; }
        QComboBox QAbstractItemView QScrollBar::add-page:vertical,
        QComboBox QAbstractItemView QScrollBar::sub-page:vertical { background: transparent; }
        QPlainTextEdit { padding: 5px 7px; }
        QScrollBar:vertical { background: transparent; width: 8px; }
        QScrollBar::handle:vertical { background: #334155; border-radius: 4px; min-height: 16px; }
        QScrollBar::add-line, QScrollBar::sub-line { height: 0; }
        QToolTip { background: #0F1622; color: #E7EDF6; border: 1px solid #334155; padding: 4px; }
        """

    @staticmethod
    def _mini_btn_css() -> str:
        return ("QPushButton { color:#94A3B8; background:transparent; border:1px solid rgba(255,255,255,0.12);"
                " border-radius:7px; padding:3px 8px; font-size:11px; }"
                "QPushButton:hover { color:#E2E8F0; border-color:#3B82F6; }")

    # -- window helpers -------------------------------------------------
    @staticmethod
    def _settings_file():
        try:
            from ..core.platform import locations
            return locations().state / "voice-settings.json"
        except Exception:  # noqa: BLE001
            return None

    def _sync_window_from_disk(self) -> None:
        """Apply tray-side changes (currently always-on-top) without reloading prompts."""
        path = self._settings_file()
        if path is None:
            return
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        task_opt = (data or {}).get("task_optimizer") or {}
        self.task_optimizer_enabled = bool(task_opt.get("enabled", getattr(self, "task_optimizer_enabled", True)))
        if hasattr(self, "mode_box"):
            want_mode = str(task_opt.get("mode") or "isolated")
            idx = self.mode_box.findData(want_mode)
            if idx >= 0 and idx != self.mode_box.currentIndex():
                self.mode_box.blockSignals(True)
                self.mode_box.setCurrentIndex(idx)
                self.mode_box.blockSignals(False)
        self._update_action_buttons()
        idle = (data or {}).get("idle_stop") or {}
        self.idle_stop_enabled = bool(idle.get("enabled", self.idle_stop_enabled))
        try:
            self.idle_stop_seconds = max(5.0, min(600.0, float(idle.get("seconds", self.idle_stop_seconds))))
        except (TypeError, ValueError):
            pass
        language = str((data or {}).get("language") or "")
        if language and language != getattr(self, "language", ""):
            self.language = language
            self.settings["language"] = language
        window = (data or {}).get("window") or {}
        want = bool(window.get("topmost", self.top_var))
        if want != self.top_var:
            self.top_var = want
            self.set_always_on_top(want)
            self.pin_btn.blockSignals(True)
            self.pin_btn.setChecked(want)
            self.pin_btn.blockSignals(False)
        try:
            want_alpha = float(window.get("alpha", self.alpha_slider.value() / 100.0))
        except (TypeError, ValueError):
            want_alpha = self.alpha_slider.value() / 100.0
        if abs(want_alpha - self.alpha_slider.value() / 100.0) > 0.01 and not self.alpha_slider.isSliderDown():
            self.alpha_slider.blockSignals(True)
            self.alpha_slider.setValue(int(round(want_alpha * 100)))
            self.alpha_slider.blockSignals(False)
            self._apply_alpha()


    def _apply_alpha(self, *_args) -> None:
        alpha = self.alpha_slider.value() / 100.0
        value = int(round(alpha * 255))
        self.card.setStyleSheet(
            "#card {{ background-color: rgba({}, {}); border: 1px solid rgba(255,255,255,0.10);"
            " border-radius: 18px; }}".format(CARD_BG, max(110, value)))

    def _remember_window(self) -> None:
        win = self.settings.setdefault("window", {})
        win["topmost"] = bool(self.top_var)
        win["alpha"] = round(self.alpha_slider.value() / 100.0, 2)
        win["options_open"] = bool(self.more_btn.isChecked())
        win["geometry"] = "+{}+{}".format(self.x(), self.y())
        if getattr(self, "_user_sized", False):
            win["size"] = "{}x{}".format(self.width(), self.height())
        if hasattr(self, "ball") and getattr(self, "_ball_moved_by_user", False):
            win["ball_pos"] = "+{}+{}".format(self.ball.x(), self.ball.y())
        win.pop("size", None)
        self._save_settings()

    def _toggle_options(self, checked: bool) -> None:
        self.options_panel.setVisible(checked)
        self.more_btn.setText("附加提示词 ▴" if checked else "附加提示词 ▾")
        self._user_sized = False
        self._relayout()
        self._remember_window()

    def _draggable_at(self, pos: QPoint) -> bool:
        child = self.childAt(pos)
        while child is not None and child is not self.header and child is not self.card:
            child = child.parentWidget()
        return child is self.header

    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.LeftButton and self._draggable_at(event.position().toPoint()):
            self._drag_pos = event.globalPosition().toPoint() - self.frameGeometry().topLeft()
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event) -> None:
        if getattr(self, "_drag_pos", None) is not None and event.buttons() & Qt.LeftButton:
            self.move(event.globalPosition().toPoint() - self._drag_pos)
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event) -> None:
        if getattr(self, "_drag_pos", None) is not None:
            self._drag_pos = None
            self._remember_window()
        super().mouseReleaseEvent(event)

    def closeEvent(self, event) -> None:
        try:
            if getattr(self, "recording", False):
                self.stop_recording()
            self._save_draft()
            self._save_session_texts()
            if hasattr(self, "ball"):
                self.ball.close()
        except Exception:  # noqa: BLE001
            pass
        try:
            self.setAttribute(Qt.WidgetAttribute.WA_QuitOnClose, True)
        except Exception:  # noqa: BLE001
            pass
        super().closeEvent(event)
        _client_log("close", pid=os.getpid())
        app = QApplication.instance()
        if app is not None:
            # Qt.Tool windows do not trigger lastWindowClosed/quit automatically;
            # without this the process stayed alive with a hidden window (ghost pid).
            QTimer.singleShot(0, app.quit)

    # -- sessions -------------------------------------------------------
    def _load_sessions(self) -> None:
        def work():
            try:
                data = api("/api/web-sessions?limit=500")
                self._events.emit("sessions", data.get("sessions") or [])
            except Exception as error:  # noqa: BLE001
                self._events.emit("error", "读取会话失败：" + str(error)[:100])
        threading.Thread(target=work, daemon=True).start()

    @staticmethod
    def _session_ts(s: dict) -> float:
        value = s.get("updated_at") or s.get("updatedAt") or s.get("created_at") or 0
        if isinstance(value, str):
            try:
                return float(value)
            except ValueError:
                try:
                    return datetime.datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
                except ValueError:
                    return 0.0
        try:
            return float(value)
        except (TypeError, ValueError):
            return 0.0

    @staticmethod
    def _fmt_ts(value: float) -> str:
        if value > 1e12:
            value /= 1000.0
        if value <= 0:
            return ""
        try:
            return datetime.datetime.fromtimestamp(value).strftime("%m-%d %H:%M")
        except (OverflowError, OSError, ValueError):
            return ""

    def _on_sessions(self, sessions: list) -> None:
        sessions = [s for s in (sessions or [])
                    if not str(s.get("title") or "").startswith("DSH 语音优化")]
        self.sessions = list(sessions or [])
        workspaces = sorted({str(s.get("cwd") or "") for s in self.sessions if s.get("cwd")})
        mapping = self.settings.setdefault("workspace_colors", {})
        if not isinstance(mapping, dict):
            mapping = {}
            self.settings["workspace_colors"] = mapping
        changed = False
        for ws in workspaces:
            if mapping.get(ws) not in _WS_PALETTE:
                used = {mapping.get(other) for other in workspaces if other != ws}
                pick = next((color for color in _WS_PALETTE if color not in used), None)
                if pick is None:
                    pick = _WS_PALETTE[len(mapping) % len(_WS_PALETTE)]
                mapping[ws] = pick
                changed = True
        self._ws_colors = {ws: mapping[ws] for ws in workspaces}
        if changed:
            self._save_settings()
        self.ws_box.blockSignals(True)
        self.ws_box.clear()
        self.ws_box.addItem("全部工作区", "")
        self.ws_box.setItemData(0, QColor("#E7EDF6"), Qt.ItemDataRole.ForegroundRole)
        for ws in workspaces:
            label = ws.replace("\\", "/").rstrip("/").split("/")[-1] or ws
            index = self.ws_box.count()
            self.ws_box.addItem("● " + label + "  ·  " + ws, ws)
            self.ws_box.setItemData(index, QColor(self._ws_colors[ws]), Qt.ItemDataRole.ForegroundRole)
        self.ws_box.blockSignals(False)
        self._fill_sessions()

    def _fill_sessions(self, *_args) -> None:
        ws = self.ws_box.currentData() or ""
        rows = [s for s in self.sessions if not ws or str(s.get("cwd") or "") == ws]
        rows.sort(key=self._session_ts, reverse=True)
        self._session_rows = rows
        self.session_box.blockSignals(True)
        self.session_box.clear()
        for s in rows:
            sid = str(s.get("session_id") or "")
            title = str(s.get("title") or "(未命名)")
            raw_cwd = str(s.get("cwd") or "")
            cwd = raw_cwd.replace("\\", "/").rstrip("/").split("/")[-1]
            color = self._ws_colors.get(raw_cwd, "#CBD5E1")
            when = self._fmt_ts(self._session_ts(s))
            flag = "● " if s.get("running") else ""
            head = (when + " · ") if when else ""
            prefix = "" if ws else "〔{}〕".format(cwd or "?")
            label = "{}{}{}{} · {}".format(flag, prefix, head, title[:20], sid[:10])
            index = self.session_box.count()
            self.session_box.addItem(label, sid)
            self.session_box.setItemData(index, QColor(color), Qt.ItemDataRole.ForegroundRole)
        self.session_box.blockSignals(False)
        self._on_session_change()

    def _on_session_change(self, *_args) -> None:
        idx = self.session_box.currentIndex()
        rows = getattr(self, "_session_rows", [])
        if idx < 0 or idx >= len(rows):
            self.current_session = None
            return
        self.current_session = rows[idx]
        self.session_box.setStyleSheet("")
        sid = str(self.current_session.get("session_id") or "")
        prompts = self.settings.get("session_prompts") or {}
        goals = self.settings.get("session_goals") or {}
        plans = self.settings.get("session_plans") or {}
        self.prompt_edit.setPlainText(prompts.get(sid, self.settings.get("global_prompt") or ""))

    def _restore_draft(self, ask: bool = True) -> None:
        """Offer to restore the last draft after a restart/crash (no auto-send)."""
        draft = load_draft()
        self._apply_draft(draft, ask=ask)

    def _apply_draft(self, draft: dict | None, ask: bool = True) -> None:
        if not isinstance(draft, dict) or not draft:
            self._flash("没有可加载的上一次语音草稿", True)
            return
        original = str(draft.get("original") or "")
        cleaned = str(draft.get("cleaned") or "")
        prompt = str(draft.get("optimized_prompt") or "")
        if not (original.strip() or cleaned.strip() or prompt.strip()):
            self._flash("本地草稿为空", True)
            return
        if ask:
            title = str(draft.get("session_title") or draft.get("session_id") or "未知会话")
            saved_at = str(draft.get("saved_at") or "未知时间")
            try:
                answer = QMessageBox.question(
                    self, "加载上一次语音草稿",
                    ("检测到上次保存的语音草稿（保存于 {}）。\n\n"
                     "目标会话：{}\n原话 {} 字 / 整理 {} 字 / 优化提示词 {} 字。\n\n"
                     "是否加载？（不会自动发送）").format(
                        saved_at, title[:48], len(original), len(cleaned), len(prompt)),
                    QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                    QMessageBox.StandardButton.Yes)
            except Exception:  # noqa: BLE001
                answer = QMessageBox.StandardButton.No
            if answer != QMessageBox.StandardButton.Yes:
                return
        self._draft_restored = {
            "session_id": str(draft.get("session_id") or ""),
            "workspace": str(draft.get("workspace") or ""),
        }
        try:
            sid = self._draft_restored["session_id"]
            if sid:
                for i in range(self.session_box.count()):
                    if str(self.session_box.itemData(i) or "") == sid:
                        self.session_box.setCurrentIndex(i)
                        break
        except Exception:  # noqa: BLE001
            pass
        self._orig_base = original
        self._opt_base = cleaned
        self._recorded_at = str(draft.get("recorded_at") or "")
        self._set_results(original, cleaned)
        if prompt:
            self._optimized_prompt = prompt
            if not hasattr(self, "optimized_prompt_view"):
                self.optimized_prompt_view = QPlainTextEdit()
                self.optimized_prompt_view.setReadOnly(True)
                self.optimized_prompt_view.setFixedHeight(150)
                self.optimized_prompt_view.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
                self.result_card.layout().addWidget(_label("优化后的任务提示词（预览）", "#FBBF24", 11))
                self.result_card.layout().addWidget(self.optimized_prompt_view)
            self.optimized_prompt_view.setPlainText(prompt)
        self.result_card.setVisible(True)
        self._update_action_buttons()
        self._flash("已加载上一次草稿（{}），请核对后再发送".format(str(draft.get("saved_at") or "未知时间")))
        self._relayout()

    def _save_draft(self) -> None:
        """Persist the last editable voice state for crash recovery (never auto-sends)."""
        try:
            sid = str((self.current_session or {}).get("session_id") or "")
            original = self.original_edit.toPlainText()
            cleaned = self.optimized_edit.toPlainText()
            optimized_prompt = str(getattr(self, "_optimized_prompt", "") or "")
            if hasattr(self, "optimized_prompt_view"):
                optimized_prompt = self.optimized_prompt_view.toPlainText()
            if not (sid or original.strip() or cleaned.strip() or optimized_prompt.strip()):
                clear_draft()
                return
            save_draft({
                "session_id": sid,
                "session_title": str((self.current_session or {}).get("title") or ""),
                "workspace": str((self.current_session or {}).get("cwd") or ""),
                "original": original,
                "cleaned": cleaned,
                "optimized_prompt": optimized_prompt,
                "prompt": self.prompt_edit.toPlainText(),
                "mode": "steer" if self.steer_btn.isChecked() else "queue",
                "llm_enabled": bool(self.llm_check.isChecked()),
                "recorded_at": str(getattr(self, "_recorded_at", "") or ""),
            })
        except Exception:  # noqa: BLE001
            pass

    def _save_session_texts(self) -> None:
        self._save_draft()
        self.settings["mode"] = "steer" if self.steer_btn.isChecked() else "queue"
        self.settings.setdefault("llm", {})["enabled"] = bool(self.llm_check.isChecked())
        if self.current_session:
            sid = str(self.current_session.get("session_id") or "")
            (self.settings.setdefault("session_prompts", {}))[sid] = self.prompt_edit.toPlainText().strip()
        self._remember_window()

    def _set_global_prompt(self) -> None:
        self.settings["global_prompt"] = self.prompt_edit.toPlainText().strip()
        self._global_prompt_dirty = True
        self._save_settings()
        self._flash("已保存为全局默认提示词")

    def clear_results(self) -> None:
        clear_draft()
        self._orig_base = ""
        self._opt_base = ""
        self.transcript_parts = []
        self._auto_note = False
        self._set_results("", "")
        self._optimized_prompt = ""
        if hasattr(self, "optimized_prompt_view"):
            self.optimized_prompt_view.setPlainText("")
        self.meta_label.setText("")
        self.result_card.setVisible(False)
        self.progress.setVisible(False)
        self.state_label.setText("已清空，点击麦克风开始说话")
        self._flash("已清空原话与整理；下次录音从空白开始")
        self._user_sized = False
        self._relayout()
        self._sync_ball()

    def _update_action_buttons(self) -> None:
        if not hasattr(self, "reopt_btn"):
            return
        busy = bool(getattr(self, "recording", False)) or self.mic.mode == "busy"
        pending = bool(getattr(self, "_pending_send", False))
        self.reopt_btn.setEnabled(bool(self.original_edit.toPlainText().strip()) and not busy and not pending)
        if hasattr(self, "send_opt_btn"):
            self.send_opt_btn.setEnabled(bool(getattr(self, "_optimized_prompt", "")) and not busy and not pending)
        self.optimize_btn.setVisible(bool(getattr(self, "task_optimizer_enabled", True)))
        self.optimize_btn.setEnabled(bool(self.original_edit.toPlainText().strip()) and not busy and not pending
                                      and bool(getattr(self, "task_optimizer_enabled", True)))
        self.send_btn.setEnabled(bool(self.original_edit.toPlainText().strip()
                                      or self.optimized_edit.toPlainText().strip()) and not busy and not pending)

    # -- floating ball (minimize) ----------------------------------------
    def _sync_ball(self) -> None:
        self._update_action_buttons()
        if not hasattr(self, "ball"):
            return
        if getattr(self, "recording", False):
            mode = "recording"
        elif self.mic.mode == "busy":
            mode = "busy"
        else:
            mode = "idle"
        if not self.isVisible() and self.ball.state == "done" and mode == "idle":
            return
        self.ball.set_state(mode)

    def minimize_to_ball(self) -> None:
        self._remember_window()
        screen = self.screen() or QApplication.primaryScreen()
        area = screen.availableGeometry() if screen is not None else None
        bw, bh = self.ball.width(), self.ball.height()
        x = self.x() + self.width() - bw - 8
        y = self.y() + 12
        if area is not None:
            x = max(area.left(), min(x, area.right() - bw + 1))
            y = max(area.top(), min(y, area.bottom() - bh + 1))
        self.ball._press_global = None
        self._ball_moved_by_user = False
        self.ball.move(x, y)
        self._sync_ball()
        self.hide()
        self.ball.show()
        self.ball.raise_()

    def restore_from_ball(self) -> None:
        self.ball.hide()
        self.show()
        self.raise_()
        self.activateWindow()
        self._user_sized = False
        self._relayout()

    def reveal_to_front(self) -> None:
        """Bring the voice window above other apps, even when not pinned always-on-top."""
        try:
            if not self.isVisible():
                self.restore_from_ball()
            else:
                if not self._maximized:
                    self.showNormal()
                self.show()
                self.raise_()
                self.activateWindow()
            # Temporary top-most guarantees the window is visibly raised even when
            # Windows blocks SetForegroundWindow from a background process.
            self.setWindowFlag(Qt.WindowType.WindowStaysOnTopHint, True)
            self.show()
            self.raise_()
            self.activateWindow()
            try:
                import ctypes
                from ctypes import wintypes
                user32 = ctypes.windll.user32
                kernel32 = ctypes.windll.kernel32
                hwnd = int(self.winId())
                fg = user32.GetForegroundWindow()
                target_pid = wintypes.DWORD()
                fg_pid = wintypes.DWORD()
                target_tid = user32.GetWindowThreadProcessId(hwnd, ctypes.byref(target_pid))
                fg_tid = user32.GetWindowThreadProcessId(fg, ctypes.byref(fg_pid))
                current = kernel32.GetCurrentThreadId()
                attached = []
                for tid in {target_tid, fg_tid}:
                    if tid and tid != current and user32.AttachThreadInput(current, tid, True):
                        attached.append(tid)
                try:
                    user32.keybd_event(0x12, 0, 0, 0)
                    user32.ShowWindow(hwnd, 9)
                    user32.BringWindowToTop(hwnd)
                    user32.SetForegroundWindow(hwnd)
                    user32.SetFocus(hwnd)
                    user32.keybd_event(0x12, 0, 2, 0)
                finally:
                    for tid in attached:
                        user32.AttachThreadInput(current, tid, False)
            except Exception:  # noqa: BLE001
                pass
            QTimer.singleShot(1500, self._restore_reveal_topmost)
        except Exception:  # noqa: BLE001
            pass

    def _restore_reveal_topmost(self) -> None:
        try:
            if not self.isVisible():
                return
            self.setWindowFlag(Qt.WindowType.WindowStaysOnTopHint, bool(self.top_var))
            self.show()
        except Exception:  # noqa: BLE001
            pass

    def _ball_activated(self) -> None:
        if self.mic.mode == "busy":
            self.restore_from_ball()
        elif self.recording:
            self.stop_recording()
        else:
            self.start_recording()

    def _ball_moved(self) -> None:
        self._ball_moved_by_user = True
        win = self.settings.setdefault("window", {})
        win["ball_pos"] = "+{}+{}".format(self.ball.x(), self.ball.y())
        self._save_settings()

    # -- microphone devices ----------------------------------------------
    def _load_devices(self) -> None:
        def work():
            try:
                import sounddevice as sd
                devs = [(i, str(d.get("name") or "")) for i, d in enumerate(sd.query_devices())
                        if int(d.get("max_input_channels") or 0) > 0]
            except Exception:  # noqa: BLE001
                devs = []
            self._events.emit("devices", devs)
        threading.Thread(target=work, daemon=True).start()

    def _on_devices(self, devs) -> None:
        self.device_box.blockSignals(True)
        self.device_box.clear()
        self.device_box.addItem("系统默认麦克风", None)
        for index, name in devs or []:
            self.device_box.addItem(str(name)[:34], index)
        saved = self.settings.get("input_device")
        pos = self.device_box.findData(saved) if saved is not None else -1
        self.device_box.setCurrentIndex(pos if pos >= 0 else 0)
        self.device_box.blockSignals(False)

    def _on_opt_mode_change(self, *_args) -> None:
        self.settings.setdefault("task_optimizer", {})["mode"] = self.mode_box.currentData() or "isolated"
        self._save_settings()
        if self.mode_box.currentData() == "fork":
            self._flash("fork 模式：继承当前会话上下文；较慢，只能归档不能删除分支")
        else:
            self._flash("隔离模式：轻量临时会话，自动归档并清理")

    def _on_device_change(self, *_args) -> None:
        self.settings["input_device"] = self.device_box.currentData()
        self._save_settings()
        if self.recording:
            self._flash("麦克风将在下次录音生效")

    def _selected_device(self):
        try:
            return self.device_box.currentData()
        except Exception:  # noqa: BLE001
            return None

    def _on_rec_event(self, kind: str, data) -> None:
        if kind == "segment":
            self.seg_queue.put(("segment", data))
            self._events.emit("segment_queued", None)
        else:
            self._events.emit(kind, data)

    # -- catalog ---------------------------------------------------------
    def _load_catalog(self) -> None:
        def work():
            try:
                data = api("/api/voice/catalog", timeout=20)
                selection = data.get("selection") or {}
                self._events.emit("catalog", {
                    "provider": str(selection.get("providerId") or ""),
                    "language": str(self.settings.get("language") or selection.get("language") or "auto"),
                })
            except Exception as error:  # noqa: BLE001
                self._events.emit("catalog_error", str(error)[:120])
        threading.Thread(target=work, daemon=True).start()

    # -- events / timer --------------------------------------------------
    def _tick(self) -> None:
        now = time.time()
        if self.recording:
            m, s = divmod(int(now - self._started_at), 60)
            self.state_label.setText("正在聆听  {:02d}:{:02d}".format(m, s))
            self.dot.setStyleSheet("color:#EF4444; font-size:10px; background:transparent;")
            if self.idle_stop_enabled and now - self._last_loud >= self.idle_stop_seconds:
                self._auto_note = True
                self.stop_recording()
                return
            if self.idle_stop_enabled:
                remaining = max(0, int(math.ceil(self.idle_stop_seconds - (now - self._last_loud))))
                if now - self._last_loud > 3:
                    self._flash("未检测到声音 · {} 秒后自动停止 · 请检查麦克风".format(remaining), True)
                else:
                    self._flash("正在接收声音 · 已捕获 {} 段 · 静音倒计时 {} 秒".format(self._seg_total, remaining))
            else:
                if now - self._last_loud > 3:
                    self._flash("未检测到声音，请检查麦克风设备（不会自动停止）", True)
                elif now - self._last_loud < 1.0:
                    self._flash("正在接收声音 · 已捕获 {} 段 · 需手动停止".format(self._seg_total))
        elif self.mic.mode == "busy" and self._busy_start:
            elapsed = int(now - self._busy_start)
            if self._busy_stage == "transcribe":
                self.state_label.setText("转写中…")
                self._flash("第 {}/{} 段 · 已用 {}s（单段超时 60s）".format(
                    min(self._seg_done + 1, max(1, self._seg_total)), max(1, self._seg_total), elapsed))
            elif self._busy_stage == "optimize":
                self.state_label.setText("整理中…")
                self._flash("已用 {}s（小模型较慢时可关闭“小模型纠错”）".format(elapsed))
            elif self._busy_stage == "reoptimize":
                self.state_label.setText("重新整理中…")
                self._flash("全部原话 {} 字 · 已用 {}s".format(getattr(self, "_reopt_chars", 0), elapsed))
            elif self._busy_stage == "optimize_task":
                self.state_label.setText("优化中…")
                self._flash("结合会话/工作区上下文生成任务提示词 · 已用 {}s".format(elapsed))

    def _flash(self, text: str, error: bool = False) -> None:
        self.hint_label.setText(text)
        self.hint_label.setStyleSheet("color:{}; font-size:11px; background:transparent;".format(
            "#F87171" if error else MUTED))

    def _on_event(self, kind: str, payload) -> None:
        if kind == "level":
            rms = int(payload or 0)
            if rms > 420:
                self._last_loud = time.time()
            self.bars.set_level(rms, self.recording)
            if hasattr(self, "ball"):
                self.ball.set_level(rms, self.recording)
        elif kind == "segment_queued":
            self._seg_total += 1
        elif kind == "devices":
            self._on_devices(payload)
        elif kind == "transcribing":
            info = payload or {}
            self.state_label.setText("转写中… 第 {} 段".format(info.get("index") or 1))
            self._flash("已用 {}s · 已捕获 {} 段".format(info.get("elapsed") or 0, self._seg_total))
        elif kind == "transcribe_error":
            self._flash(str(payload), True)
        elif kind == "sessions":
            self._on_sessions(payload)
        elif kind == "catalog":
            self.provider_id = payload.get("provider", "")
            self.language = payload.get("language", "auto")
            self._flash("语音引擎：" + (self.provider_id or "默认"))
        elif kind == "catalog_error":
            self._flash("语音引擎不可用：" + str(payload), True)
        elif kind == "partial":
            text = payload.get("text") if isinstance(payload, dict) else str(payload)
            self.original_edit.setPlainText(self._combine(self._orig_base, str(text or "")))
            self.result_card.setVisible(True)
            self._relayout()
            self.state_label.setText("转写中…")
            self._flash("已识别 {} 段 · 追加到原话末尾".format(len(self.transcript_parts)))
        elif kind == "transcribed":
            self._on_transcribed(payload)
        elif kind == "optimized":
            self._on_optimized(payload or {})
        elif kind == "reoptimized":
            self._on_reoptimized(payload or {})
        elif kind == "optimized_task":
            self._on_optimized_task(payload or {})
        elif kind == "optimize_task_error":
            self._busy_stage = ""
            self._busy_start = 0.0
            self.progress.setVisible(False)
            self.mic.set_mode("idle")
            self._flash("优化失败：" + str(payload)[:180], True)
            self.state_label.setText("优化失败")
            self._sync_ball()
        elif kind == "reoptimize_error":
            self._busy_stage = ""
            self._busy_start = 0.0
            self.progress.setVisible(False)
            self.mic.set_mode("idle")
            self._flash("重新整理失败：" + str(payload)[:160], True)
            self.state_label.setText("重新整理失败")
            self._sync_ball()
        elif kind == "error":
            self._busy_stage = ""
            self._busy_start = 0.0
            if hasattr(self, "progress"):
                self.progress.setVisible(False)
            self._flash(str(payload), True)
            self.state_label.setText("出错了")
            self.mic.set_mode("idle")
            self._sync_ball()
            self.send_btn.setEnabled(bool(self.original_edit.toPlainText().strip() or self.optimized_edit.toPlainText().strip()))
        elif kind == "sent":
            info = payload if isinstance(payload, dict) else {"message": str(payload)}
            self._flash(str(info.get("message") or "已发送"))
            if info.get("fingerprint"):
                self._last_sent = info["fingerprint"]
                self._last_sent_sid = info.get("sid") or ""
            self._pending_send = False
            self.state_label.setText("已发送")
            self.dot.setStyleSheet("color:#22C55E; font-size:10px; background:transparent;")
            self.mic.set_mode("idle")
            self._sync_ball()
            self._update_action_buttons()

    # -- recording -------------------------------------------------------
    def toggle_recording(self) -> None:
        if self.recording:
            self.stop_recording()
        elif self.mic.mode == "busy":
            self._flash("正在转写/整理，请稍候…")
        else:
            self.start_recording()

    def start_recording(self) -> None:
        if not self.current_session:
            QMessageBox.information(self, "未选择会话", "请先选择目标会话")
            return
        self._save_session_texts()
        self._orig_base = self.original_edit.toPlainText().strip()
        self._opt_base = self.optimized_edit.toPlainText().strip()
        self._recorded_at = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        self.transcript_parts = []
        self._auto_note = False
        self._elapsed = 0
        self.seg_queue = queue.Queue()
        self._seg_total = 0
        self._seg_done = 0
        self.transcribe_errors = []
        self._last_loud = time.time()
        self._busy_start = 0.0
        self._busy_stage = ""
        try:
            self.recorder = Recorder(self._on_rec_event, device=self._selected_device())
            self.recorder.start()
        except Exception as error:  # noqa: BLE001
            QMessageBox.warning(self, "麦克风不可用", str(error))
            self._flash("麦克风不可用", True)
            return
        self.recording = True
        self.stopping = False
        self._started_at = time.time()
        self.progress.setVisible(False)
        self.mic.set_mode("recording")
        _client_log("record_start", hidden=not self.isVisible(), device=self._selected_device(),
                    idle_stop_enabled=self.idle_stop_enabled, idle_stop_seconds=int(self.idle_stop_seconds))
        self.state_label.setText("正在聆听  00:00")
        self.dot.setStyleSheet("color:#EF4444; font-size:10px; background:transparent;")
        self.bars.reset()
        if hasattr(self, "ball"):
            self.ball.reset_levels()
        if self.idle_stop_enabled:
            self._flash("正在接收声音 · 停顿 {} 秒自动停止 · 再点一次停止并整理".format(int(self.idle_stop_seconds)))
        else:
            self._flash("正在接收声音 · 再点一次停止并整理（已关闭停顿自动停止）")
        self._sync_ball()
        threading.Thread(target=self._transcribe_worker, daemon=True).start()

    def stop_recording(self) -> None:
        if not self.recording:
            return
        self.recording = False
        self.stopping = True
        try:
            if self.recorder:
                self.recorder.stop()
        except Exception:  # noqa: BLE001
            pass
        self.recorder = None
        self.seg_queue.put(("stop", None))
        self.bars.set_active(False)
        self.mic.set_mode("busy")
        self._busy_start = time.time()
        self._busy_stage = "transcribe"
        self.progress.setVisible(True)
        self.state_label.setText("转写中…")
        _client_log("record_stop", auto=bool(self._auto_note), segments=self._seg_total,
                    hidden=not self.isVisible())
        if self._auto_note:
            self._flash("{} 秒未检测到说话，已自动停止 · 正在转写剩余 {} 段…".format(
                int(self.idle_stop_seconds), max(0, self._seg_total - self._seg_done)))
        else:
            self._flash("正在转写剩余 {} 段…".format(max(0, self._seg_total - self._seg_done)))
        self._sync_ball()

    def _transcribe_worker(self) -> None:
        while True:
            item = self.seg_queue.get()
            if isinstance(item, tuple) and item[0] == "stop":
                break
            wav_b64 = item[1] if isinstance(item, tuple) else item
            index = self._seg_done + 1
            self._events.emit("transcribing", {
                "index": index,
                "elapsed": round(time.time() - self._busy_start, 1) if self._busy_start else 0,
            })
            seg_started = time.time()
            try:
                result = api("/api/voice/transcribe", "POST", {
                    "audio_base64": wav_b64,
                    "provider_id": self.provider_id,
                    "language": self.language,
                }, timeout=60)
                text = str(result.get("text") or "").strip()
                self._seg_done += 1
                _client_log("transcribe_client", ok=bool(text), segment=index,
                            seconds=round(time.time() - seg_started, 2), audio_b64_chars=len(wav_b64),
                            text_chars=len(text), text_preview=text[:120])
                if text:
                    self.transcript_parts.append(text)
                    self._events.emit("partial", {"text": "\n".join(self.transcript_parts),
                                                  "done": self._seg_done, "total": self._seg_total})
            except Exception as error:  # noqa: BLE001
                self._seg_done += 1
                self.transcribe_errors.append("第 {} 段：{}".format(index, str(error)[:100]))
                _client_log("transcribe_client", ok=False, segment=index,
                            seconds=round(time.time() - seg_started, 2), audio_b64_chars=len(wav_b64),
                            error=str(error)[:200])
                self._events.emit("transcribe_error", "第 {} 段转写失败：{}".format(index, str(error)[:100]))
        text = "\n".join(p for p in self.transcript_parts if p)
        self._events.emit("transcribed", {"text": text, "errors": list(self.transcribe_errors),
                                          "segments": self._seg_done})

    @staticmethod
    def _combine(base: str, new: str) -> str:
        base = str(base or "").strip()
        new = str(new or "").strip()
        if base and new:
            return base + "\n" + new
        return base or new

    def _on_transcribed(self, payload) -> None:
        if isinstance(payload, dict):
            text = str(payload.get("text") or "")
            errors = payload.get("errors") or []
        else:
            text, errors = str(payload or ""), []
        self._busy_stage = ""
        self._busy_start = 0.0
        combined_original = self._combine(self._orig_base, text)
        self._set_results(combined_original, self._opt_base)
        if combined_original.strip() or self._opt_base.strip():
            self.result_card.setVisible(True)
        self._relayout()
        if not text.strip():
            if errors:
                self._flash("转写失败：" + str(errors[0])[:120], True)
            elif self._auto_note:
                self._flash("{} 秒内未检测到语音，已自动停止".format(int(self.idle_stop_seconds)), True)
            else:
                self._flash("没有识别到语音内容，请重试", True)
            self.state_label.setText("未识别到新内容" if combined_original.strip() else "未识别到内容")
            self.progress.setVisible(False)
            self.mic.set_mode("idle")
            self._sync_ball()
            return
        self._busy_start = time.time()
        self._optimize_start = time.time()
        self._busy_stage = "optimize"
        self.progress.setVisible(True)
        self.state_label.setText("整理中…")
        self.dot.setStyleSheet("color:#F59E0B; font-size:10px; background:transparent;")
        sid = str((self.current_session or {}).get("session_id") or "")
        cwd = str((self.current_session or {}).get("cwd") or "")
        use_llm = bool(self.llm_check.isChecked())

        def work():
            try:
                result = api("/api/voice/optimize", "POST", {
                    "text": text, "session_id": sid, "cwd": cwd, "use_llm": use_llm,
                }, timeout=150)
                self._events.emit("optimized", result)
            except Exception as error:  # noqa: BLE001
                self._events.emit("error", "整理失败：" + str(error)[:120])
        threading.Thread(target=work, daemon=True).start()

    def _on_optimized(self, result: dict) -> None:
        self._busy_stage = ""
        self._busy_start = 0.0
        self.progress.setVisible(False)
        _client_log("optimize_client", llm_used=bool(result.get("llm_used")),
                    llm_model=str(result.get("llm_model") or ""),
                    llm_error=str(result.get("llm_error") or "")[:220],
                    corrections=len(result.get("corrections") or []),
                    original_chars=len(str(result.get("original") or "")),
                    optimized_chars=len(str(result.get("optimized") or "")),
                    seconds=round(time.time() - getattr(self, "_optimize_start", time.time()), 2))
        self._user_sized = False
        new_original = str(result.get("original") or "")
        new_optimized = str(result.get("optimized") or result.get("cleaned") or "")
        self._set_results(self._combine(self._orig_base, new_original),
                          self._combine(self._opt_base, new_optimized))
        self._save_draft()
        self.result_card.setVisible(True)
        self._relayout()
        notes = []
        if result.get("llm_used"):
            notes.append("小模型纠错 · " + str(result.get("llm_model") or "ollama"))
        elif result.get("llm_error"):
            notes.append("已用规则版（小模型未生效：" + str(result.get("llm_error"))[:46] + "）")
        else:
            notes.append("规则整理")
        if result.get("corrections"):
            notes.append("词表修正 {} 处".format(len(result["corrections"])))
        self.meta_label.setText(" · ".join(notes))
        self.state_label.setText("可编辑后发送")
        self.dot.setStyleSheet("color:#22C55E; font-size:10px; background:transparent;")
        self.mic.set_mode("idle")
        self._sync_ball()
        self.send_btn.setEnabled(True)
        if not self.isVisible():
            # Keep the mini bar visible after finishing; never auto-restore (looked like a flash-quit).
            self.ball.set_state("done")

    def reoptimize_all(self) -> None:
        """Re-run cleanup on the WHOLE current 原话 and replace 整理 (does not touch 原话)."""
        if self.recording or self.mic.mode == "busy":
            self._flash("正在录音/处理中，请稍后再重新整理")
            return
        original = self.original_edit.toPlainText().strip()
        if not original:
            self._flash("没有原话可重新整理", True)
            return
        self._save_session_texts()
        sid = str((self.current_session or {}).get("session_id") or "")
        cwd = str((self.current_session or {}).get("cwd") or "")
        use_llm = bool(self.llm_check.isChecked())
        self._reopt_chars = len(original)
        self._optimize_start = time.time()
        self._busy_start = time.time()
        self._busy_stage = "reoptimize"
        self.progress.setVisible(True)
        self.mic.set_mode("busy")
        self.state_label.setText("重新整理中…")
        self._flash("正在重新整理全部原话（{} 字）…".format(len(original)))
        self._sync_ball()
        _client_log("reoptimize_client", started=True, chars=len(original), use_llm=use_llm)

        def work():
            try:
                result = api("/api/voice/optimize", "POST", {
                    "text": original, "session_id": sid, "cwd": cwd, "use_llm": use_llm,
                }, timeout=150)
                self._events.emit("reoptimized", {"original": original, "result": result})
            except Exception as error:  # noqa: BLE001
                self._events.emit("reoptimize_error", str(error)[:160])
        threading.Thread(target=work, daemon=True).start()

    def _on_reoptimized(self, payload: dict) -> None:
        result = payload.get("result") or {}
        original = str(payload.get("original") or self.original_edit.toPlainText()).strip()
        new_optimized = str(result.get("optimized") or result.get("cleaned") or "").strip()
        self._busy_stage = ""
        self._busy_start = 0.0
        self.progress.setVisible(False)
        current_original = self.original_edit.toPlainText().strip()
        self._orig_base = current_original
        self._opt_base = new_optimized
        self.optimized_edit.setPlainText(new_optimized)
        self.result_card.setVisible(True)
        self._update_diff()
        notes = []
        if result.get("llm_used"):
            notes.append("小模型重新整理 · " + str(result.get("llm_model") or "ollama"))
        elif result.get("llm_error"):
            notes.append("已用规则版重新整理（小模型未生效：" + str(result.get("llm_error"))[:46] + "）")
        else:
            notes.append("规则重新整理")
        if result.get("corrections"):
            notes.append("词表修正 {} 处".format(len(result["corrections"])))
        self.meta_label.setText(" · ".join(notes))
        self.state_label.setText("已重新整理全部原话")
        self.mic.set_mode("idle")
        self._sync_ball()
        self._update_action_buttons()
        self._relayout()
        _client_log("reoptimize_client", started=False, ok=True, chars=len(original),
                    optimized_chars=len(new_optimized), llm_used=bool(result.get("llm_used")),
                    llm_error=str(result.get("llm_error") or "")[:160],
                    seconds=round(time.time() - getattr(self, "_optimize_start", time.time()), 2))
        if not self.isVisible() and hasattr(self, "ball"):
            self.ball.set_state("done")

    def optimize_task(self) -> None:
        """Generate a context-aware detailed task prompt as a separate preview."""
        if not getattr(self, "task_optimizer_enabled", True):
            self._flash("任务优化已在面板中关闭", True)
            return
        if self.recording or self.mic.mode == "busy":
            self._flash("正在录音/处理中，请稍后再优化")
            return
        session = self.current_session
        if not session:
            QMessageBox.information(self, "未选择会话", "请先选择要作为上下文的目标会话")
            return
        original = self.original_edit.toPlainText().strip()
        cleaned = self.optimized_edit.toPlainText().strip()
        if not original and not cleaned:
            self._flash("没有可优化的内容", True)
            return
        self._save_session_texts()
        payload = {
            "session_id": str(session.get("session_id") or ""),
            "title": str(session.get("title") or session.get("name") or ""),
            "workspace": str(session.get("cwd") or ""),
            "original": original,
            "cleaned": cleaned,
            "prompt": self.prompt_edit.toPlainText().strip(),
            "mode": self.mode_box.currentData() if hasattr(self, "mode_box") else "isolated",
        }
        self._busy_start = time.time()
        self._busy_stage = "optimize_task"
        self.progress.setVisible(True)
        self.mic.set_mode("busy")
        self.state_label.setText("优化中…")
        self._flash("正在读取会话/工作区上下文，请稍候…")
        self._sync_ball()
        _client_log("optimize_task", started=True, session_id=payload["session_id"],
                    original_chars=len(original), cleaned_chars=len(cleaned))

        def work():
            try:
                result = api("/api/voice/optimize-task", "POST", payload, timeout=300)
                self._events.emit("optimized_task", result)
            except Exception as error:  # noqa: BLE001
                self._events.emit("optimize_task_error", str(error)[:180])
        threading.Thread(target=work, daemon=True).start()

    def _on_optimized_task(self, result: dict) -> None:
        self._busy_stage = ""
        self._busy_start = 0.0
        self.progress.setVisible(False)
        self.mic.set_mode("idle")
        final = str(result.get("final_prompt") or "").strip()
        if not final:
            self._flash("优化未返回内容", True)
            self.state_label.setText("优化失败")
            self._sync_ball()
            return
        self._optimized_prompt = final
        if not hasattr(self, "optimized_prompt_view"):
            self.optimized_prompt_view = QPlainTextEdit()
            self.optimized_prompt_view.setReadOnly(True)
            self.optimized_prompt_view.setFixedHeight(150)
            self.optimized_prompt_view.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
            self.result_card.layout().addWidget(_label("优化后的任务提示词（预览）", "#FBBF24", 11))
            self.result_card.layout().addWidget(self.optimized_prompt_view)
        self.optimized_prompt_view.setPlainText(final)
        self._save_draft()
        self._user_sized = False
        self.result_card.setVisible(True)
        context = result.get("context") or {}
        self.meta_label.setText("优化 · {} · {}s · 上下文 {} 字 / {} 条事件".format(
            result.get("model") or result.get("provider") or "AI",
            result.get("seconds") or 0,
            context.get("workspace_chars") or 0,
            context.get("history_events") or 0))
        self.state_label.setText("优化完成（预览）")
        self._flash("任务提示词已生成，可复制使用；原话/整理未修改")
        self._relayout()
        self._sync_ball()
        _client_log("optimize_task", started=False, ok=True,
                    seconds=result.get("seconds") or 0,
                    model=result.get("model") or "", provider=result.get("provider") or "",
                    final_chars=len(final))

    def _set_results(self, original: str, optimized: str) -> None:
        self.original_edit.setPlainText(original)
        self.optimized_edit.setPlainText(optimized)
        self.meta_label.setText("")
        self._update_diff()
        self.send_btn.setEnabled(bool(original.strip() or optimized.strip()))

    # -- send ------------------------------------------------------------
    def send_optimized(self) -> None:
        session = self.current_session
        if not session:
            QMessageBox.information(self, "未选择会话", "请先选择目标会话")
            return
        optimized_prompt = str(getattr(self, "_optimized_prompt", "") or "").strip()
        if not optimized_prompt:
            QMessageBox.information(self, "没有优化内容", "请先点“优化”生成任务提示词")
            return
        original = self.original_edit.toPlainText().strip()
        cleaned = self.optimized_edit.toPlainText().strip()
        mode = "steer" if self.steer_btn.isChecked() else "queue"
        prompt_text = self.prompt_edit.toPlainText().strip()
        preview = "\n\n".join(part for part in (
            "【附加要求】\n" + prompt_text if prompt_text else "",
            "【原话】\n" + original if original else "",
            "【整理】\n" + cleaned if cleaned else "",
            "【优化任务】\n" + optimized_prompt,
        ) if part)
        if QMessageBox.question(
                self, "确认发送优化内容",
                "将向会话「{}」发送：附加要求 / 原话 / 整理 / 优化任务。\n\n"
                "优化任务长度：{} 字。\n\n确认发送？".format(
                    str(session.get("title") or session.get("session_id"))[:36], len(optimized_prompt)),
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No) != QMessageBox.StandardButton.Yes:
            return
        payload = {
            "session_id": str(session.get("session_id") or ""),
            "title": str(session.get("title") or session.get("name") or ""),
            "workspace": str(session.get("cwd") or ""),
            "recorded_at": str(getattr(self, "_recorded_at", "") or ""),
            "mode": mode,
            "prompt": prompt_text,
            "original": original,
            "optimized": cleaned,
            "optimized_task": optimized_prompt,
        }
        fingerprint = json.dumps(payload, ensure_ascii=False, sort_keys=True)
        if self._last_sent == fingerprint and getattr(self, "_last_sent_sid", "") == payload["session_id"]:
            if QMessageBox.question(
                    self, "重复发送优化内容",
                    "这次优化内容已向当前会话发送过一次，是否仍然再发送一次？",
                    QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                    QMessageBox.StandardButton.No) != QMessageBox.StandardButton.Yes:
                self._flash("已取消重复发送")
                return
        self._pending_send = True
        self._update_action_buttons()
        self.state_label.setText("发送优化内容中…")

        def work():
            try:
                api("/api/voice/send", "POST", payload, timeout=120)
                _client_log("send_optimized", ok=True, session_id=payload["session_id"], chars=len(preview))
                clear_draft()
                self._events.emit("sent", {"message": "已发送优化内容（{}）".format(
                    "插话" if mode == "steer" else "队列"),
                    "fingerprint": json.dumps(payload, ensure_ascii=False, sort_keys=True),
                    "sid": payload["session_id"]})
            except Exception as error:  # noqa: BLE001
                _client_log("send_optimized", ok=False, error=str(error)[:200], session_id=payload["session_id"])
                self._pending_send = False
                self._update_action_buttons()
                self._events.emit("error", "发送优化内容失败：" + str(error)[:140])
        threading.Thread(target=work, daemon=True).start()

    def send(self) -> None:
        session = self.current_session
        if not session:
            QMessageBox.information(self, "未选择会话", "请先选择目标会话")
            return
        original = self.original_edit.toPlainText().strip()
        optimized = self.optimized_edit.toPlainText().strip()
        if not original and not optimized:
            QMessageBox.information(self, "没有内容", "请先录音并转写")
            return
        payload = {
            "session_id": str(session.get("session_id") or ""),
            "title": str(session.get("title") or session.get("name") or ""),
            "workspace": str(session.get("cwd") or ""),
            "recorded_at": str(getattr(self, "_recorded_at", "") or ""),
            "mode": "steer" if self.steer_btn.isChecked() else "queue",
            "prompt": self.prompt_edit.toPlainText().strip(),
            "original": original,
            "optimized": optimized,
        }
        fingerprint = json.dumps(payload, ensure_ascii=False, sort_keys=True)
        if self._last_sent == fingerprint and self._last_sent_sid == payload["session_id"]:
            answer = QMessageBox.question(
                self, "重复发送确认",
                "该内容已向当前会话发送过一次，是否仍然再发送一次？\n\n"
                "会话：{}\n内容长度：{} 字".format(
                    str(session.get("title") or payload["session_id"])[:40],
                    len(original) + len(optimized)),
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No)
            if answer != QMessageBox.StandardButton.Yes:
                self._flash("已取消重复发送")
                return
        self._save_session_texts()
        self._pending_send = True
        self.send_btn.setEnabled(False)
        self.state_label.setText("发送中…")

        def work():
            try:
                api("/api/voice/send", "POST", payload, timeout=120)
                mode = "插话" if payload["mode"] == "steer" else "队列"
                _client_log("send_client", ok=True, session_id=payload["session_id"], mode=payload["mode"],
                            chars=len(original) + len(optimized))
                clear_draft()
                self._events.emit("sent", {"message": "已发送（{}）到 {}".format(mode, payload["session_id"][:14]),
                                          "fingerprint": fingerprint, "sid": payload["session_id"]})
            except Exception as error:  # noqa: BLE001
                _client_log("send_client", ok=False, session_id=payload["session_id"],
                            mode=payload["mode"], error=str(error)[:200])
                self._pending_send = False
                self._update_action_buttons()
                self._events.emit("error", "发送失败：" + str(error)[:140])
        threading.Thread(target=work, daemon=True).start()


def _pid_path():
    try:
        from ..core.platform import locations
        return locations().state / "voice.pid"
    except Exception:  # noqa: BLE001
        return None


def main(argv: list[str] | None = None) -> int:
    try:
        from .tray_app import _pid_alive as _voice_pid_alive, _pid_has_visible_window, _read_pid as _voice_read_pid
        existing = _voice_read_pid("voice.pid")
        if existing and existing != os.getpid() and _voice_pid_alive(existing):
            if _pid_has_visible_window(existing):
                _client_log("duplicate_instance_reveal", existing=existing)
                try:
                    import ctypes
                    handle = ctypes.windll.kernel32.OpenEventW(
                        0x0002, False, _REVEAL_EVENT_NAME.format(existing))
                    if handle:
                        ctypes.windll.kernel32.SetEvent(handle)
                        ctypes.windll.kernel32.CloseHandle(handle)
                except Exception as error:  # noqa: BLE001
                    _client_log("reveal_signal_error", existing=existing, error=str(error)[:120])
                return 0
            try:
                os.kill(existing, signal.SIGTERM)
                time.sleep(0.3)
            except Exception:  # noqa: BLE001
                pass
    except Exception:  # noqa: BLE001
        pass
    try:
        import faulthandler
        from ..core.platform import locations
        crash_file = open(locations().state / "voice-crash.log", "a", encoding="utf-8", buffering=1)
        faulthandler.enable(file=crash_file, all_threads=True)
    except Exception:  # noqa: BLE001
        crash_file = None
    _client_log("startup", pid=os.getpid())
    pid_file = _pid_path()
    try:
        if pid_file is not None:
            pid_file.parent.mkdir(parents=True, exist_ok=True)
            pid_file.write_text(str(os.getpid()), encoding="utf-8")
    except OSError:
        pid_file = None
    app = QApplication(sys.argv[:1])
    app.setQuitOnLastWindowClosed(True)
    app.setStyle("Fusion")
    app.setFont(QFont("Microsoft YaHei UI", 10))
    window = VoiceWindow()
    window.show()

    # 运行提醒气泡：常驻监控 DSH 会话状态，缩成悬浮球时依然弹气泡
    monitor = NotificationMonitor(3000)

    def _show_toast(kind, title, body, seconds):
        try:
            _client_log("notify", kind=kind, title=title, seconds=seconds)
            ToastNotification(kind, title, body, seconds).show()
        except Exception:  # noqa: BLE001
            pass

    monitor.sig_notify.connect(_show_toast)
    monitor.start()

    reveal_timer = None
    reveal_event = None
    try:
        import ctypes
        kernel32 = ctypes.windll.kernel32
        reveal_event = kernel32.CreateEventW(None, False, False, _reveal_event_name())
        if not reveal_event:
            raise OSError("CreateEventW failed")
        reveal_timer = QTimer()
        reveal_timer.setInterval(300)

        def _check_reveal():
            try:
                if kernel32.WaitForSingleObject(reveal_event, 0) == 0:
                    _client_log("reveal_from_tray", pid=os.getpid())
                    window.reveal_to_front()
            except Exception:  # noqa: BLE001
                pass
        reveal_timer.timeout.connect(_check_reveal)
        reveal_timer.start()
    except Exception:  # noqa: BLE001
        reveal_timer = None
        reveal_event = None
    try:
        return app.exec()
    finally:
        try:
            if pid_file is not None and pid_file.is_file() and pid_file.read_text(encoding="utf-8").strip() == str(os.getpid()):
                pid_file.unlink()
        except OSError:
            pass


if __name__ == "__main__":
    raise SystemExit(main())
