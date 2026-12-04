#!/usr/bin/env python3
"""Desktop Plant - a small plant that grows while you work and wilts while you're away.

Classes
  PlantState   - growth / wilt model and persistence (no Qt, no drawing)
  IdleMonitor  - system-wide idle time on X11 (XScreenSaver ext, xprintidle fallback)
  PlantWidget  - frameless, click-through window that draws and controls the plant
"""
import json
import math
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

# --- Wayland: must run through XWayland (xcb) *before* Qt is imported/started. ---
_wayland = (os.environ.get("XDG_SESSION_TYPE", "").lower() == "wayland"
            or bool(os.environ.get("WAYLAND_DISPLAY")))
if _wayland and os.environ.get("QT_QPA_PLATFORM") != "xcb":
    os.environ["QT_QPA_PLATFORM"] = "xcb"
    print("desktop-plant: Wayland session detected, running through XWayland (xcb). "
          "Idle detection and window positioning may be limited.", file=sys.stderr)

from PyQt6.QtCore import QEvent, QPoint, QPointF, QRect, QRectF, Qt, QTimer
from PyQt6.QtGui import (QColor, QGuiApplication, QPainter, QPainterPath, QPen,
                         QRegion)
from PyQt6.QtWidgets import QApplication, QInputDialog, QMenu, QToolTip, QWidget

CONFIG_PATH = Path.home() / ".config" / "desktop-plant" / "config.json"

# ----------------------------------------------------------------- tunables --
DEFAULT_PERIOD_MIN = 25.0     # time from seed to full bloom
DEFAULT_IDLE_LIMIT_MIN = 5.0  # idle time before the plant starts wilting
MIN_PERIOD_MIN = 1.0
WILT_SECONDS = 180.0          # idle -> fully wilted
RECOVER_SECONDS = 20.0        # active again -> fully recovered
FPS = 30
IDLE_POLL_MS = 1500
SAVE_EVERY_MS = 5000
MAX_DT = 2.0                  # a longer gap between ticks is a stall/suspend: ignore it


def clamp(x, lo=0.0, hi=1.0):
    return max(lo, min(hi, x))


def smooth(x, a, b):
    """Smoothstep of x between a and b (0 below a, 1 above b)."""
    t = clamp((x - a) / (b - a))
    return t * t * (3 - 2 * t)


def lerp(a, b, t):
    return a + (b - a) * t


def keyframes(x, keys, values):
    """Piecewise-linear interpolation through (keys, values); clamps at the ends."""
    if x <= keys[0]:
        return values[0]
    for i in range(1, len(keys)):
        if x <= keys[i]:
            return lerp(values[i - 1], values[i], (x - keys[i - 1]) / (keys[i] - keys[i - 1]))
    return values[-1]


def mix(c1, c2, t):
    """Blend two QColors (t=0 -> c1, t=1 -> c2)."""
    return QColor(int(lerp(c1.red(), c2.red(), t)), int(lerp(c1.green(), c2.green(), t)),
                  int(lerp(c1.blue(), c2.blue(), t)), int(lerp(c1.alpha(), c2.alpha(), t)))


# =============================================================== PlantState ==
class PlantState:
    """Growth and wilt model. progress and wilt are both fractions in 0..1.

    Because progress is a fraction, changing the period mid-growth keeps the
    current percentage and simply rescales the remaining time.
    """

    def __init__(self, path=CONFIG_PATH):
        self.path = Path(path)
        self.period_min = DEFAULT_PERIOD_MIN
        self.idle_limit_min = DEFAULT_IDLE_LIMIT_MIN
        self.progress = 0.0   # 0 = seed, 1 = full bloom
        self.wilt = 0.0       # 0 = healthy, 1 = fully wilted
        self.idle = False
        self.pos = None       # (x, y) of the window if the user dragged it, else None

    # -- simulation --
    def update(self, dt, idle_seconds):
        """Advance by dt seconds given the current system idle time."""
        self.idle = idle_seconds > self.idle_limit_min * 60.0
        if self.idle:
            # Growth is paused; the plant wilts gradually and then stays wilted.
            self.wilt = clamp(self.wilt + dt / WILT_SECONDS)
        else:
            self.wilt = clamp(self.wilt - dt / RECOVER_SECONDS)
            self.progress = clamp(self.progress + dt / (self.period_min * 60.0))

    def restart(self):
        self.progress = 0.0
        self.wilt = 0.0

    def set_period(self, minutes):
        self.period_min = max(MIN_PERIOD_MIN, float(minutes))

    @property
    def status(self):
        if self.idle:
            return "Paused (idle)" if self.wilt < 0.02 else "Wilting"
        if self.wilt > 0.0:
            return "Recovering"
        return "Fully bloomed" if self.progress >= 1.0 else "Growing"

    # -- persistence (only fractions/settings: closed time never counts) --
    def to_dict(self):
        return {"period_min": self.period_min, "idle_limit_min": self.idle_limit_min,
                "progress": self.progress, "wilt": self.wilt,
                "pos": list(self.pos) if self.pos else None}

    def load(self):
        try:
            data = json.loads(self.path.read_text())
            self.period_min = max(MIN_PERIOD_MIN, float(data.get("period_min", self.period_min)))
            self.idle_limit_min = max(0.1, float(data.get("idle_limit_min", self.idle_limit_min)))
            self.progress = clamp(float(data.get("progress", 0.0)))
            self.wilt = clamp(float(data.get("wilt", 0.0)))
            pos = data.get("pos")
            self.pos = (int(pos[0]), int(pos[1])) if pos else None
        except FileNotFoundError:
            pass
        except (ValueError, TypeError, IndexError, KeyError, OSError) as e:
            print(f"desktop-plant: ignoring unreadable config ({e})", file=sys.stderr)

    def save(self):
        try:
            path = self.path
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self.to_dict(), indent=2))
            os.replace(tmp, path)  # atomic: never leaves a half-written file
        except OSError as e:
            print(f"desktop-plant: could not save config ({e})", file=sys.stderr)


# ============================================================== IdleMonitor ==
class IdleMonitor:
    """System-wide idle time in seconds (keyboard + mouse), X11 only.

    Tries the XScreenSaver extension through python-xlib, then `xprintidle`.
    If neither works it reports 0 (always active) so the plant just keeps growing.
    """

    def __init__(self):
        self._started = time.monotonic()
        self._root = None
        self._display = None
        self._xprintidle = shutil.which("xprintidle")
        try:
            from Xlib import display
            d = display.Display()
            if d.has_extension("MIT-SCREEN-SAVER"):
                from Xlib.ext import screensaver  # noqa: F401  (registers the request)
                self._display, self._root = d, d.screen().root
                self._root.screensaver_query_info()  # make sure it really works
            else:
                d.close()
        except Exception:
            self._display = self._root = None
        if not self._root and not self._xprintidle:
            print("desktop-plant: no idle source (XScreenSaver ext / xprintidle). "
                  "Install with: sudo apt install xprintidle. Plant will never wilt.",
                  file=sys.stderr)

    def idle_seconds(self):
        raw = self._read()
        # Idle time from before we started must not count (e.g. app was closed).
        return min(raw, time.monotonic() - self._started)

    def _read(self):
        if self._root:
            try:
                return self._root.screensaver_query_info().idle / 1000.0
            except Exception:
                self._root = None  # fall through to xprintidle from now on
        if self._xprintidle:
            try:
                out = subprocess.run([self._xprintidle], capture_output=True, text=True,
                                     timeout=1).stdout.strip()
                return int(out) / 1000.0
            except (OSError, ValueError, subprocess.SubprocessError):
                pass
        return 0.0


# ============================================================== PlantWidget ==
# Window / drawing geometry (pixels)
WIN_W, WIN_H = 300, 330
POT_W, POT_H = 80, 46
STEM_KEYS = [0.0, 0.2, 0.4, 0.6, 0.8, 1.0]       # stages: seed, sprout, stem, leaves, bud, flower
STEM_LEN = [0.0, 14.0, 70.0, 115.0, 145.0, 165.0]  # stem length at each stage
SEGMENTS = 22
MASK_MARGIN = 52   # room around the stem for leaves / flower head in the input mask

# (fraction along stem, growth start, growth end, max length)
LEAF_PAIRS = [(0.30, 0.10, 0.35, 26), (0.50, 0.35, 0.55, 34), (0.68, 0.50, 0.65, 30)]

C_STEM, C_STEM_WILT = QColor(70, 160, 75), QColor(125, 112, 60)
C_LEAF, C_LEAF_VEIN = QColor(72, 176, 84), QColor(40, 120, 55)
C_LEAF_WILT = QColor(170, 138, 50)
C_PETAL, C_PETAL_IN = QColor(236, 72, 153), QColor(250, 160, 210)
C_PETAL_WILT = QColor(150, 124, 112)
C_CENTER, C_CENTER_WILT = QColor(250, 204, 21), QColor(140, 110, 40)
C_POT, C_POT_RIM, C_SOIL = QColor(196, 106, 64), QColor(168, 84, 48), QColor(84, 56, 38)


class PlantWidget(QWidget):
    def __init__(self, state, monitor):
        super().__init__()
        self.state, self.monitor = state, monitor
        self.idle_s = 0.0
        self.phase = 0.0           # sway phase, integrated so speed changes never jump
        self._wheel_acc = 0
        self._mask_rect = QRect()
        self._pts = None
        self._last = time.monotonic()

        # Frameless, transparent, always on top, no taskbar entry, never steals focus.
        self.setWindowFlags(Qt.WindowType.FramelessWindowHint | Qt.WindowType.Tool |
                            Qt.WindowType.WindowStaysOnTopHint |
                            Qt.WindowType.WindowDoesNotAcceptFocus)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        self.setFixedSize(WIN_W, WIN_H)
        self.setMouseTracking(True)
        self.setCursor(Qt.CursorShape.OpenHandCursor)
        self._drag_offset = None
        self._drag_origin = None
        self._place_on_screen()

        self.idle_s = self.monitor.idle_seconds()
        self._tick_timer = QTimer(self, timeout=self._tick, interval=1000 // FPS)
        self._idle_timer = QTimer(self, timeout=self._poll_idle, interval=IDLE_POLL_MS)
        self._save_timer = QTimer(self, timeout=self.state.save, interval=SAVE_EVERY_MS)
        for t in (self._tick_timer, self._idle_timer, self._save_timer):
            t.start()

    def _place_on_screen(self):
        """Restore the dragged position if still on a screen, else bottom centre
        of the usable area (so it sits above the dock/panel)."""
        if self.state.pos:
            x, y = self.state.pos
            pot_centre = QPoint(x + WIN_W // 2, y + WIN_H - POT_H // 2)
            if any(s.geometry().contains(pot_centre) for s in QGuiApplication.screens()):
                self.move(x, y)
                return
        geo = QGuiApplication.primaryScreen().availableGeometry()
        self.move(geo.center().x() - WIN_W // 2, geo.bottom() - WIN_H + 1)

    # ------------------------------------------------------------- dragging --
    def mousePressEvent(self, e):
        if e.button() == Qt.MouseButton.LeftButton:
            self._drag_offset = e.globalPosition().toPoint() - self.pos()
            self._drag_origin = self.pos()
            self.setCursor(Qt.CursorShape.ClosedHandCursor)
            QToolTip.hideText()

    def mouseMoveEvent(self, e):
        if self._drag_offset is not None:
            self.move(e.globalPosition().toPoint() - self._drag_offset)

    def mouseReleaseEvent(self, e):
        if e.button() == Qt.MouseButton.LeftButton and self._drag_offset is not None:
            self._drag_offset = None
            self.setCursor(Qt.CursorShape.OpenHandCursor)
            if self.pos() != self._drag_origin:  # a plain click must not pin the position
                self.state.pos = (self.x(), self.y())
                self.state.save()  # remember the spot right away

    # ------------------------------------------------------------- updating --
    def _poll_idle(self):
        self.idle_s = self.monitor.idle_seconds()

    def _tick(self):
        now = time.monotonic()
        dt = now - self._last
        self._last = now
        if dt > MAX_DT:  # suspend / stall: that time counts for nothing
            dt = 0.0
        self.state.update(dt, self.idle_s)
        # Wilted plants sway slower; phase is integrated so the change is seamless.
        self.phase += dt * lerp(1.3, 0.5, self._wilt_eased())
        self.update()
        if self._pts:
            self._update_mask(self._pts, WIN_H - POT_H)

    def _wilt_eased(self):
        return smooth(self.state.wilt, 0.0, 1.0)

    # -------------------------------------------------------------- drawing --
    def _stem_points(self, base, g, w):
        """Polyline for the stem. Wilt bends the upper part over; sway wobbles it."""
        length = keyframes(g, STEM_KEYS, STEM_LEN)
        seg = length / SEGMENTS
        sway_amp = lerp(0.16, 0.05, w)
        sway = sway_amp * (math.sin(self.phase) + 0.4 * math.sin(self.phase * 0.63 + 1.0))
        bend_total = w * 2.1                      # radians of droop over the whole stem
        weights = [((i + 1) / SEGMENTS) ** 1.6 for i in range(SEGMENTS)]
        wsum = sum(weights)
        pts, theta = [QPointF(base)], -math.pi / 2
        for i in range(SEGMENTS):
            s = (i + 1) / SEGMENTS
            theta += bend_total * weights[i] / wsum + sway * s / SEGMENTS * 2.0
            last = pts[-1]
            pts.append(QPointF(last.x() + math.cos(theta) * seg, last.y() + math.sin(theta) * seg))
        return pts, theta

    def _draw_leaf(self, p, origin, side, tilt_deg, size, w, color):
        """One leaf: a pointed blade that droops, narrows and curls with wilt."""
        if size < 1.0:
            return
        length = size * (1 - 0.25 * w)
        width = size * 0.38 * (1 - 0.45 * w)
        curl = length * 0.38 * w                         # tip curls downward
        angle = lerp(-35.0, 72.0, w) + side * tilt_deg * 0.7
        p.save()
        p.translate(origin)
        p.scale(side, 1)
        p.rotate(angle)
        path = QPainterPath(QPointF(0, 0))
        path.quadTo(length * 0.5, -width, length, curl)
        path.quadTo(length * 0.5, width * 0.9 + curl * 0.3, 0, 0)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(color)
        p.drawPath(path)
        p.setPen(QPen(mix(C_LEAF_VEIN, C_LEAF_WILT, w * 0.8), 1.2))
        p.drawLine(QPointF(0, 0), QPointF(length * 0.85, curl * 0.85))
        p.restore()

    def _draw_head(self, p, tip, tip_theta, g, w):
        """Bud that opens into a flower; nods over when wilted."""
        r_bud = 3 + 11 * smooth(g, 0.55, 0.80)
        if g < 0.55:
            return
        openness = smooth(g, 0.80, 1.0)
        p.save()
        p.translate(tip)
        p.rotate(math.degrees(tip_theta) + 90 + w * 38)   # face follows stem, then bows
        p.scale(1.0, 1.0 - 0.3 * w)                       # nodding head looks side-on
        p.setPen(Qt.PenStyle.NoPen)
        green = mix(C_STEM, C_STEM_WILT, w)
        petal = mix(C_PETAL, C_PETAL_WILT, w * 0.9)
        petal_in = mix(C_PETAL_IN, C_PETAL_WILT, w * 0.9)

        # Petals: outer ring, then a smaller inner ring.
        plen = lerp(2, 30, openness) * (1 - 0.3 * w)
        pwid = lerp(3, 11, openness) * (1 - 0.25 * w)
        for ring, (n, scale, col, off) in enumerate([(8, 1.0, petal, 0.0), (8, 0.68, petal_in, 22.5)]):
            p.setBrush(col)
            for i in range(n):
                p.save()
                p.rotate(i * 360.0 / n + off)
                p.drawEllipse(QPointF(0, -plen * scale * 0.5), pwid * (0.6 + 0.4 * scale),
                              plen * scale * 0.5)
                p.restore()
        # Centre disc.
        p.setBrush(mix(C_CENTER, C_CENTER_WILT, w))
        p.drawEllipse(QPointF(0, 0), 8 * openness, 8 * openness)
        # Green bud covers the petals until they open, leaving a small calyx behind.
        cover = 1.0 - smooth(g, 0.84, 0.95)
        bud = QColor(mix(green, petal, smooth(g, 0.72, 0.84) * 0.6))
        bud.setAlphaF(cover)
        p.setBrush(bud)
        p.drawEllipse(QPointF(0, -r_bud * 0.6), r_bud * 0.8, r_bud)
        calyx = QColor(green)
        calyx.setAlphaF(smooth(g, 0.8, 0.9))
        p.setBrush(calyx)
        p.drawEllipse(QPointF(0, 2), 6, 4)
        p.restore()

    def _draw_pot(self, p, cx, top):
        p.setPen(Qt.PenStyle.NoPen)
        body = QPainterPath()
        body.moveTo(cx - POT_W / 2 + 6, top + 12)
        body.lineTo(cx + POT_W / 2 - 6, top + 12)
        body.lineTo(cx + POT_W / 2 - 16, top + POT_H)
        body.lineTo(cx - POT_W / 2 + 16, top + POT_H)
        body.closeSubpath()
        p.setBrush(C_POT)
        p.drawPath(body)
        p.setBrush(C_POT_RIM)
        p.drawRoundedRect(QRectF(cx - POT_W / 2, top, POT_W, 14), 4, 4)

    def paintEvent(self, _):
        g, w = self.state.progress, self._wilt_eased()
        cx, pot_top = WIN_W / 2, WIN_H - POT_H
        soil_y = pot_top + 3
        base = QPointF(cx, soil_y)

        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)

        # Soil mound, then a seed that sinks out of sight as the sprout appears.
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(C_SOIL)
        p.drawEllipse(QPointF(cx, soil_y), POT_W / 2 - 8, 9)
        seed_a = 1.0 - smooth(g, 0.04, 0.16)
        if seed_a > 0:
            seed = QColor(120, 80, 40)
            seed.setAlphaF(seed_a)
            p.setBrush(seed)
            p.drawEllipse(QPointF(cx, soil_y - 3), 5, 3.5)

        pts, tip_theta = self._stem_points(base, g, w)

        # Stem width and colour.
        stem_col = mix(C_STEM, C_STEM_WILT, w * 0.9)
        pen = QPen(stem_col, lerp(1.5, 5.0, smooth(g, 0.0, 0.5)))
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
        if g > 0.02:
            path = QPainterPath(pts[0])
            for pt in pts[1:]:
                path.lineTo(pt)
            p.setPen(pen)
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.drawPath(path)

        # Leaves along the stem (tilt = how far the stem leans from vertical there).
        leaf_col = mix(C_LEAF, C_LEAF_WILT, w * 0.9)
        for frac, g0, g1, max_len in LEAF_PAIRS:
            size = max_len * smooth(g, g0, g1)
            i = max(1, min(SEGMENTS, round(frac * SEGMENTS)))
            a = math.atan2(pts[i].y() - pts[i - 1].y(), pts[i].x() - pts[i - 1].x())
            tilt = math.degrees(a) + 90
            for side in (1, -1):
                self._draw_leaf(p, pts[i], side, tilt, size, w, leaf_col)

        self._draw_head(p, pts[-1], tip_theta, g, w)
        self._draw_pot(p, cx, pot_top)
        p.end()
        self._pts = pts  # used by the tick to keep the input mask in sync

    # ------------------------------------------------------- click-through --
    def _update_mask(self, pts, pot_top):
        """Only the plant + pot receive mouse input; everything else is click-through.

        The mask is rounded outward and only changed when the plant leaves it (or
        shrinks well inside it), so we don't hammer the X server at 30 FPS.
        """
        xs = [pt.x() for pt in pts]
        ys = [pt.y() for pt in pts]
        need = QRect(int(min(xs) - MASK_MARGIN), int(min(ys) - MASK_MARGIN),
                     int(max(xs) - min(xs) + 2 * MASK_MARGIN),
                     int(WIN_H - (min(ys) - MASK_MARGIN)))
        need = need.united(QRect(int(WIN_W / 2 - POT_W / 2), int(pot_top), POT_W, POT_H))
        need = need.intersected(self.rect())
        cur = self._mask_rect
        slack = 40
        if (not cur.contains(need)) or cur.width() > need.width() + slack \
                or cur.height() > need.height() + slack:
            self._mask_rect = need.adjusted(-8, -8, 8, 8).intersected(self.rect())
            self.setMask(QRegion(self._mask_rect))

    # ---------------------------------------------------------- interaction --
    def event(self, e):
        if e.type() == QEvent.Type.ToolTip:  # built fresh on every hover
            s = self.state
            QToolTip.showText(e.globalPos(),
                              f"{s.status}\n{s.progress * 100:.0f}% of {s.period_min:g} min"
                              f"  ·  idle limit {s.idle_limit_min:g} min", self)
            return True
        return super().event(e)

    def wheelEvent(self, e):
        # Accumulate so smooth-scroll touchpads still give one step per notch (120).
        self._wheel_acc += e.angleDelta().y()
        steps = int(self._wheel_acc / 120)
        if steps:
            self._wheel_acc -= steps * 120
            self._change_period(steps, e.globalPosition().toPoint())
        e.accept()

    def _change_period(self, delta_min, pos=None):
        self.state.set_period(self.state.period_min + delta_min)
        QToolTip.showText(pos or self.mapToGlobal(self.rect().center()),
                          f"Period: {self.state.period_min:g} min", self)

    def contextMenuEvent(self, e):
        menu = QMenu(self)
        menu.addAction("Increase period (+5 min)", lambda: self._change_period(5))
        menu.addAction("Decrease period (-5 min)", lambda: self._change_period(-5))
        menu.addAction("Set exact period...", self._ask_period)
        menu.addAction("Set idle limit...", self._ask_idle_limit)
        menu.addSeparator()
        menu.addAction("Restart growth", self.state.restart)
        menu.addSeparator()
        menu.addAction("Quit", QApplication.quit)
        menu.exec(e.globalPos())

    def _ask_period(self):
        v, ok = QInputDialog.getDouble(self, "Growth period", "Minutes until full bloom:",
                                       self.state.period_min, MIN_PERIOD_MIN, 1440, 1)
        if ok:
            self.state.set_period(v)

    def _ask_idle_limit(self):
        v, ok = QInputDialog.getDouble(self, "Idle limit", "Minutes idle before wilting:",
                                       self.state.idle_limit_min, 0.1, 1440, 1)
        if ok:
            self.state.idle_limit_min = v


# ==================================================================== main ==
def main():
    if "--demo" in sys.argv:
        # Quick manual test: throwaway config, 1-min growth, wilts after 6 s idle.
        sys.argv.remove("--demo")
        state = PlantState(Path(tempfile.gettempdir()) / "desktop-plant-demo.json")
        state.period_min, state.idle_limit_min = 1.0, 0.1
        print("desktop-plant: demo mode (1 min growth, wilts after 6 s idle, real config untouched)")
    else:
        state = PlantState()
        state.load()
    app = QApplication(sys.argv)
    app.setApplicationName("desktop-plant")
    app.setQuitOnLastWindowClosed(False)  # dialogs closing must not quit the app
    app.aboutToQuit.connect(state.save)
    signal.signal(signal.SIGINT, lambda *_: app.quit())
    signal.signal(signal.SIGTERM, lambda *_: app.quit())
    widget = PlantWidget(state, IdleMonitor())
    widget.show()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
