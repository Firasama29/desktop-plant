#!/usr/bin/env python3
"""Plantoro - a small plant that grows while you work and wilts while you're away.

Classes
  PlantState   - growth / wilt model and persistence (no Qt, no drawing)
  IdleMonitor  - system-wide idle time on X11 (XScreenSaver ext, xprintidle fallback)
  PlantWidget  - frameless, click-through window that draws and controls the plant
  FinishedRow  - small still copies of the finished plants, beside the growing one
"""
import json
import math
import os
import random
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
    print("plantoro: Wayland session detected, running through XWayland (xcb). "
          "Idle detection and window positioning may be limited.", file=sys.stderr)

from PyQt6.QtCore import QEvent, QPoint, QPointF, QRect, QRectF, Qt, QTimer
from PyQt6.QtGui import (QColor, QFont, QFontMetricsF, QGuiApplication, QImage, QPainter, QPainterPath, QPen,
                         QPixmap, QRegion, QTransform)
from PyQt6.QtWidgets import QApplication, QInputDialog, QMenu, QToolTip, QWidget

CONFIG_PATH = Path.home() / ".config" / "plantoro" / "config.json"
OLD_CONFIG_PATH = Path.home() / ".config" / "desktop-plant" / "config.json"  # before the rename

# ----------------------------------------------------------------- tunables --
DEFAULT_PERIOD_MIN = 25.0     # time from seed to full bloom
DEFAULT_IDLE_LIMIT_MIN = 5.0  # idle time before the plant starts wilting
MIN_PERIOD_MIN = 1.0
MAX_PERIOD_MIN = 1440.0       # same cap as the "Set exact period" dialog (24 h)
MIN_IDLE_LIMIT_MIN = 0.1
MAX_IDLE_LIMIT_MIN = 1440.0
MAX_POS = 100_000              # saved window coordinates are limited to this: Qt rejects huge ints (#26)
WILT_SECONDS = 180.0          # idle -> fully wilted
RECOVER_SECONDS = 20.0        # active again -> fully recovered
BREAK_SECONDS = 300.0         # length of a break
DEMO_BREAK_SECONDS = 10.0     # the same in --demo, so it can be tried quickly
FPS = 20             # the sway is slow, so 20 looks the same as 30 at roughly half the CPU (#3)
IDLE_POLL_MS = 1500
MAX_DT = 2.0                  # a longer gap between ticks is a stall/suspend: ignore it


def clamp(x, lo=0.0, hi=1.0):
    return max(lo, min(hi, x))


def smooth(x, a, b):
    """Smoothstep of x between a and b (0 below a, 1 above b)."""
    t = clamp((x - a) / (b - a))
    return t * t * (3 - 2 * t)


def bounded(value, lo, hi, default):
    """float(value) clamped to lo..hi; `default` if it isn't a finite number (inf/NaN, #26)."""
    v = float(value)
    return min(hi, max(lo, v)) if math.isfinite(v) else default


def lerp(a, b, t):
    return a + (b - a) * t


def split_secs(secs):
    """Whole seconds as (hours, minutes, seconds)."""
    h, rem = divmod(secs, 3600)
    return (h, *divmod(rem, 60))


def clock_text(secs):
    """'12:30', or '1:05:00' from an hour up."""
    h, m, sec = split_secs(secs)
    return f"{h}:{m:02d}:{sec:02d}" if h else f"{m:02d}:{sec:02d}"


def words_text(secs):
    """'12 min 30 s', or '1 h 5 min' from an hour up."""
    h, m, sec = split_secs(secs)
    return " ".join(part for part in (f"{h} h" if h else "", f"{m} min" if m else "",
                                      f"{sec} s" if sec and not h else "") if part)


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
        self.started = False  # every launch begins as a seed that waits for "Start growth" (not saved)
        self.paused = True    # frozen: no growth, no wilting (not saved; True until started)
        self.done_pending = False   # growth just finished and the user hasn't noticed yet (not saved)
        self.break_s = BREAK_SECONDS
        self.break_left = None      # seconds left of the break, None = no break (not saved)
        self.break_over = False     # a break ended and the user hasn't got back to work yet (not saved)
        self._since_break = math.inf   # idle time from before the end of a break doesn't count
        self.pos = None       # (x, y) of the window if the user dragged it, else None

    # -- simulation --
    def update(self, dt, idle_seconds):
        """Advance by dt seconds given the current system idle time."""
        if self.break_left is not None:   # the plant neither grows nor wilts during a break
            self.idle = False
            self.break_left -= dt
            if self.break_left <= 0:
                self.end_break()
                self.break_over = True
            return
        self._since_break += dt
        if self.paused:
            self.idle = False   # frozen: no growth, no wilting, whatever the idle time
            return
        was_growing = self.progress < 1.0
        self.idle = min(idle_seconds, self._since_break) > self.idle_limit_min * 60.0
        if self.idle:
            # Growth is paused; the plant wilts gradually and then stays wilted.
            self.wilt = clamp(self.wilt + dt / WILT_SECONDS)
        else:
            self.wilt = clamp(self.wilt - dt / RECOVER_SECONDS)
            self.progress = clamp(self.progress + dt / (self.period_min * 60.0))
            if was_growing and self.progress >= 1.0:
                self.done_pending = True
                self.break_over = False   # the session went on and finished: old news

    def start_break(self):
        self.acknowledge()
        self.break_over = False
        self.break_left = self.break_s

    def end_break(self):
        """Back to whatever the plant was doing before the break."""
        if self.break_left is not None:
            self.break_left, self._since_break = None, 0.0

    def restart(self):
        self.end_break()
        self.started, self.paused = True, False   # a fresh start grows right away
        self.progress = 0.0
        self.wilt = 0.0
        self.acknowledge()
        self.break_over = False

    def acknowledge(self):
        """The user has seen that the period ended: stop showing the finish cue."""
        self.done_pending = False

    def acknowledge_break(self):
        """Back to work in the session the break interrupted. Without one (seed or fully grown
        plant), "Break over" stays until a session is started."""
        if self.started and self.progress < 1.0:
            self.break_over = False

    def set_period(self, minutes):
        self.period_min = bounded(minutes, MIN_PERIOD_MIN, MAX_PERIOD_MIN, self.period_min)

    def _secs_left(self):
        return max(1, math.ceil(round((1.0 - self.progress) * self.period_min * 60.0, 3)))

    @property
    def time_left_clock(self):
        """Time until full bloom as a clock, e.g. '12:30' or '1:05:00' ('00:00' once fully grown)."""
        if self.progress >= 1.0:
            return "00:00"
        return clock_text(self._secs_left())

    @property
    def timer_text(self):
        """What the small timer shows: the break while there is one, else the time until full bloom."""
        if self.break_left is not None:
            return f"Break\n{clock_text(math.ceil(self.break_left))}"
        return "Break\nover" if self.break_over else self.time_left_clock

    @property
    def time_left_text(self):
        """Time until full bloom, e.g. '12 min 30 s left' ('' once fully grown), or of the break."""
        if self.break_left is not None:
            return f"Break: {words_text(math.ceil(self.break_left))} left"
        if self.progress >= 1.0 or not self.started:
            return ""
        return f"{words_text(self._secs_left())} left" + (" (paused)" if self.idle or self.paused else "")

    @property
    def status(self):
        if not self.started:
            return "Not started (right-click -> Start growth)"
        if self.break_over and self.progress >= 1.0:
            return "Break over (right-click -> Start new session)"
        if self.paused:
            return "Paused"
        if self.idle:
            return "Paused (idle)" if self.wilt < 0.02 else "Wilting"
        if self.wilt > 0.0:
            return "Recovering"
        return "Fully bloomed" if self.progress >= 1.0 else "Growing"

    # -- persistence (settings only: growth, wilt and pause never carry over a restart) --
    def to_dict(self):
        return {"period_min": self.period_min, "idle_limit_min": self.idle_limit_min,
                "pos": list(self.pos) if self.pos else None}

    def load(self):
        try:
            data = json.loads(self.path.read_text())
            self.period_min = bounded(data.get("period_min", self.period_min),
                                      MIN_PERIOD_MIN, MAX_PERIOD_MIN, DEFAULT_PERIOD_MIN)
            self.idle_limit_min = bounded(data.get("idle_limit_min", self.idle_limit_min),
                                          MIN_IDLE_LIMIT_MIN, MAX_IDLE_LIMIT_MIN,
                                          DEFAULT_IDLE_LIMIT_MIN)
            pos = data.get("pos")
            self.pos = (tuple(int(clamp(int(pos[i]), -MAX_POS, MAX_POS)) for i in (0, 1))
                        if pos else None)
        except FileNotFoundError:
            pass
        except (ValueError, TypeError, IndexError, KeyError, AttributeError, OverflowError, OSError) as e:
            print(f"plantoro: ignoring unreadable config ({e})", file=sys.stderr)

    def save(self):
        try:
            path = self.path
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self.to_dict(), indent=2))
            os.replace(tmp, path)  # atomic: never leaves a half-written file
        except OSError as e:
            print(f"plantoro: could not save config ({e})", file=sys.stderr)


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
            print("plantoro: no idle source (XScreenSaver ext / xprintidle). "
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


# ============================================================ ConfettiBurst ==
PAPER = (QColor(235, 87, 87), QColor(255, 159, 67), QColor(255, 214, 82), QColor(80, 190, 120),
         QColor(72, 160, 235), QColor(160, 110, 225), QColor(255, 120, 175))


class ConfettiBurst(QWidget):
    """Paper confetti that pops out of the plant's crown and flutters down, plus the
    rings of sparks of small fireworks above it.

    A separate transparent, click-through window (the plant's own window is too small to
    hold a burst), centred on the crown. It closes itself once everything has faded.
    """
    W, H = 640, 520
    ORIGIN = QPointF(W / 2, 330)   # where the particles start, in this window's pixels
    GRAVITY = 650.0
    DT = 1 / 60

    def __init__(self, crown_global):
        super().__init__()
        self.setWindowFlags(Qt.WindowType.FramelessWindowHint | Qt.WindowType.Tool |
                            Qt.WindowType.WindowStaysOnTopHint |
                            Qt.WindowType.WindowTransparentForInput |
                            Qt.WindowType.WindowDoesNotAcceptFocus)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.setFixedSize(self.W, self.H)
        self.move(int(crown_global.x() - self.ORIGIN.x()), int(crown_global.y() - self.ORIGIN.y()))
        self.particles = []
        self._last = time.monotonic()
        self._timer = QTimer(self, timeout=self._step, interval=int(1000 * self.DT))

    def throw(self, n):
        """Throw n particles up and out in a wide fan."""
        for _ in range(n):
            ang = math.radians(random.uniform(-150, -30))   # upward fan (screen y points down)
            speed = random.uniform(320, 640)
            self.particles.append({
                "x": self.ORIGIN.x() + random.uniform(-25, 25), "y": self.ORIGIN.y(),
                "vx": math.cos(ang) * speed, "vy": math.sin(ang) * speed,
                "rot": random.uniform(0, 360), "spin": random.uniform(-300, 300),
                "size": random.uniform(5, 8), "kind": "paper", "colour": random.choice(PAPER),
                "age": 0.0, "life": random.uniform(2.0, 2.9),
                "flutter": random.uniform(0, 6.28)})
        self._run()

    def firework(self, dx, dy, colour, n=30):
        """One ring of n sparks, centred (dx, dy) pixels from the crown."""
        for i in range(n):
            ang = math.tau * i / n
            speed = random.uniform(170, 200)
            self.particles.append({
                "x": self.ORIGIN.x() + dx, "y": self.ORIGIN.y() + dy,
                "vx": math.cos(ang) * speed, "vy": math.sin(ang) * speed,
                "size": random.uniform(2.0, 2.8), "kind": "spark", "colour": colour,
                "age": 0.0, "life": random.uniform(1.2, 1.6)})
        self._run()

    def _run(self):
        if not self._timer.isActive():
            self._last = time.monotonic()
            self._timer.start()
            self.show()

    def _step(self):
        now = time.monotonic()
        dt = min(now - self._last, 0.1)
        self._last = now
        for q in self.particles:
            q["age"] += dt
            if q["kind"] == "spark":   # spreads, slows and droops slightly
                drag = max(0.0, 1.0 - 2.2 * dt)
                q["vx"] *= drag
                q["vy"] = q["vy"] * drag + 60 * dt
                q["x"] += q["vx"] * dt
                q["y"] += q["vy"] * dt
                continue
            q["vy"] += self.GRAVITY * dt
            q["vx"] *= max(0.0, 1.0 - 1.6 * dt)   # air drag: the burst slows into a flutter
            q["vy"] *= max(0.0, 1.0 - 0.9 * dt)
            q["flutter"] += dt * 5
            q["x"] += (q["vx"] + math.sin(q["flutter"]) * 40) * dt
            q["y"] += q["vy"] * dt
            q["rot"] += q["spin"] * dt
        self.particles = [q for q in self.particles if q["age"] < q["life"]]
        self.update()

    def done(self):
        return not self.particles

    def paintEvent(self, _):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.setPen(Qt.PenStyle.NoPen)
        for q in self.particles:
            fade = clamp((q["life"] - q["age"]) / 0.7)   # fade over the last 0.7 s
            c = QColor(q["colour"])
            c.setAlphaF(fade)
            if q["kind"] == "spark":   # a short streak trailing behind the spark
                head = QPointF(q["x"], q["y"])
                p.setPen(QPen(c, q["size"], Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
                p.drawLine(head, head - QPointF(q["vx"], q["vy"]) * 0.06)
                p.setPen(Qt.PenStyle.NoPen)
                continue
            p.save()
            p.translate(q["x"], q["y"])
            p.rotate(q["rot"])
            sz = q["size"]
            p.setBrush(c)
            flip = math.cos(q["flutter"] * 2)   # the strip turns over as it falls
            if flip < 0:
                p.setBrush(c.darker(130))       # its shaded back
            p.drawRect(QRectF(-sz, -sz * 0.55 * abs(flip), sz * 2, sz * 1.1 * abs(flip)))
            p.restore()
        p.end()


# ============================================================== PlantWidget ==
# Window / drawing geometry (pixels)
# The plant is drawn on a fixed 300x330 canvas and scaled to SCALE when painted, so shrinking it
# (to block less of the screen) is a one-number change. 1.0 = original size.
WIN_W, WIN_H = 300, 330
POT_W, POT_H = 80, 46
SCALE = 0.75
VIEW_W, VIEW_H = round(WIN_W * SCALE), round(WIN_H * SCALE)   # the plant's area in pixels
TIMER_W = 66                      # extra room right of the plant's area
TIMER_PX = 18                     # timer font size in pixels (the plant is ~248 px tall)
TIMER_BOX_W, TIMER_BOX_H = 104, 42 # the timer's own room (fits '24:00:00' in a wide font, and two lines)
TIMER_OUTLINE = 1.5               # pixels of outline around the timer's letters, in the opposite colour
C_TIMER_LIGHT, C_TIMER_DARK = QColor(255, 255, 255), QColor(20, 20, 20)
# Brightness behind the timer (0..255) at which its letters change colour. Two limits, so that a
# background in between doesn't make them flicker.
TIMER_TO_DARK, TIMER_TO_LIGHT = 150, 110
CONFETTI_S, CONFETTI_PER_S = 3.5, 35  # finish cue: one non-stop stream of confetti, this long and this dense
CUE_FIREWORKS = (                     # (seconds after the end, x and y from the crown, colour)
    (0.4, -110, -170, QColor(255, 196, 64)),
    (1.6, 115, -200, QColor(255, 110, 160)),
    (2.8, -10, -220, QColor(110, 200, 255)))
# Finished plants: each new session shrinks the current plant and stands it beside the new pot.
MINI = 0.35                       # their size relative to the growing plant; the spacing below follows it
MINI_W, MINI_H = round(VIEW_W * MINI), round(VIEW_H * MINI)
MINI_STEP = round(208 * MINI)     # pixels from one finished pot to the next (their leaves just clear)
# Growing pot's centre to the nearest small pot's: its leaves just clear the pot, or the timer on the right.
MINI_GAP_LEFT = round(POT_W * SCALE / 2) + MINI_STEP // 2 + 2
MINI_GAP_RIGHT = MINI_GAP_LEFT + 84
MAX_FINISHED = 4                  # the oldest makes room beyond this
MASK_MARGIN = 14   # slack around the leaves in the input mask
# Planting animation (Start / Restart): a seed drops into the pot, a small watering can tilts in from the right,
# sprays drops onto the soil, then fades away. Growth and the timer start once it has finished.
PLANT_S = 2.6                     # total length in seconds
SEED_FALL_S, SEED_DROP_PX = 0.55, 80   # the seed falls this many design pixels in this long
CAN_IN, POUR_FROM, POUR_TO, CAN_OUT = 0.5, 0.95, 2.0, 2.6   # can: fades in, pours, fades out (s)
STREAMS, DROPS, DROP_GAP_S, DROP_FALL_S = 5, 7, 0.14, 0.35   # rose sprays STREAMS streams of DROPS drops each
# After a break the whole plant hops, pot and all, leaning left and right in turn. It repeats every WAKE_EVERY_S
# seconds until the user is back at work. Quick and big, to be noticed from the corner of the eye.
HOPS, HOP_S = 3, 0.5
WAKE_S, WAKE_EVERY_S = HOPS * HOP_S, 6.0
HOP_PX = 76                       # height in design pixels: it just fits in the window
HOP_LEAN_LEFT, HOP_LEAN_RIGHT = 7, 11   # degrees; the window has less room on the left
HOP_FPS = 40                      # quick movement needs more frames than the slow sway
C_CAN, C_CAN_DARK, C_DROP = QColor(96, 140, 176), QColor(66, 104, 138), QColor(150, 200, 236)

# One entry per leaf, drawn back to front:
#   (grow_start, grow_end, split_start, split_end, lean_deg, petiole_len, leaf_size, sway_offset)
# Growth fractions are 0..1 of the whole growth period, so leaves appear one after
# another and only start to split (monstera fenestration) once they are big.
LEAVES = [
    (0.10, 0.50, 0.55, 0.90,   0, 156, 80, 0.0),   # first leaf: the "small stem" stage
    (0.30, 0.65, 0.65, 0.95, -40, 124, 68, 1.7),
    (0.40, 0.75, 0.70, 1.00,  42, 130, 72, 3.1),
    (0.55, 0.88, 0.80, 1.00, -74,  74, 54, 4.4),
    (0.62, 0.95, 0.85, 1.00,  76,  80, 56, 5.6),
]

# Monstera leaf anatomy in unit-leaf coordinates (length 1, midrib along +x).
# Lateral veins leave the midrib at VEIN_X and run outward, angled toward the tip.
# Slits are cut between the veins, holes are punched along them.
VEIN_ANGLES = tuple(math.radians(a) for a in (66, 55, 44))   # fan out toward the tip
VEIN_X = (0.12, 0.31, 0.50)
SLIT_X = tuple(x + 0.10 for x in VEIN_X)
SLIT_LEN = (1.0, 0.95, 0.80)


def hop_pose(t):
    """(height 0..1, lean -1..1) of the plant t seconds into its hops; None = not hopping."""
    if t is None or t >= WAKE_S:
        return 0.0, 0.0
    x = t / HOP_S
    return 1.0 - (2.0 * (x % 1.0) - 1.0) ** 2, -math.sin(math.pi * x)


def slit_shape(x0, side, length, depth, angle):
    """A narrow cut following a vein: tapered, slightly bowed toward the tip, with
    a rounded inner end. `depth` (0..1) is how far in from the edge it reaches."""
    c, s = math.cos(angle), math.sin(angle)
    t0, n = 1.0 - depth, 8
    centre = []
    for i in range(n + 1):
        t = lerp(t0, 1.0, i / n)
        d = length * t
        centre.append((x0 + d * c + 0.06 * t * t, side * (0.21 + d * s), lerp(0.016, 0.060, t)))
    left = [(x - side * s * hw, y + c * hw) for x, y, hw in centre]
    right = [(x + side * s * hw, y - c * hw) for x, y, hw in centre]
    path = QPainterPath(QPointF(*left[0]))
    for pt in left[1:] + right[::-1]:
        path.lineTo(QPointF(*pt))
    # Rounded inner end as part of the same outline (a separate circle would
    # overlap the strip and cancel itself out when erased).
    x, y, hw = centre[0]
    for i in range(1, 8):
        phi = math.pi * i / 8
        path.lineTo(QPointF(x + hw * (side * s * math.cos(phi) - c * math.sin(phi)),
                            y + hw * (-c * math.cos(phi) - side * s * math.sin(phi))))
    path.closeSubpath()
    return path


C_STEM, C_STEM_WILT = QColor(86, 150, 72), QColor(125, 112, 60)
C_LEAF, C_LEAF_EDGE = QColor(34, 139, 84), QColor(18, 96, 56)
C_LEAF_WILT, C_LEAF_EDGE_WILT = QColor(176, 142, 52), QColor(120, 90, 36)
C_RIB = QColor(168, 226, 160)
C_POT, C_POT_RIM, C_SOIL = QColor(196, 106, 64), QColor(168, 84, 48), QColor(84, 56, 38)


class FinishedRow(QWidget):
    """The plants of earlier sessions, small and still, in a row beside the growing one.

    A separate transparent, click-through window. Each plant is a picture taken once, and nothing
    here runs on a timer, so the row costs no CPU while the growing plant animates.
    """

    def __init__(self, plant):
        # Being a child window of the plant, it is minimised and closed together with it.
        super().__init__(plant, Qt.WindowType.FramelessWindowHint | Qt.WindowType.Tool |
                         Qt.WindowType.WindowStaysOnTopHint |
                         Qt.WindowType.WindowTransparentForInput |
                         Qt.WindowType.WindowDoesNotAcceptFocus)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        self.pots = []            # pictures of the finished plants, oldest first
        self.on_left = True

    def add(self, picture):
        self.pots = (self.pots + [picture])[-MAX_FINISHED:]
        self.setFixedSize((len(self.pots) - 1) * MINI_STEP + MINI_W, MINI_H)
        self.follow()
        self.update()
        self.show()

    def follow(self):
        """Stand left of the growing plant, or right of its timer if the left side is off the screen."""
        # Measured from the pot, not the plant's window, which is mostly empty around a young plant.
        plant = self.parentWidget().geometry()
        pot_x = plant.x() + VIEW_W // 2
        left_x = pot_x - MINI_GAP_LEFT + MINI_W // 2 - self.width()
        on_left = left_x >= self.parentWidget().screen().availableGeometry().x()
        if on_left != self.on_left:
            self.on_left = on_left
            self.update()
        self.move(left_x if on_left else pot_x + MINI_GAP_RIGHT - MINI_W // 2,
                  plant.y() + plant.height() - self.height())

    def paintEvent(self, _):
        p = QPainter(self)
        for i, picture in enumerate(self.pots):   # the oldest stands next to the growing plant
            slot = len(self.pots) - 1 - i if self.on_left else i
            p.drawPixmap(slot * MINI_STEP, 0, picture)
        p.end()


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
        self._cue_on, self._cue_t = False, 0.0   # finish cue running / seconds since it started
        self._confetti_thrown = 0                # confetti particles thrown so far in this cue
        self._fireworks_fired = 0                # how many of CUE_FIREWORKS have gone off
        self._plant_t = None                     # seconds into the planting animation (None = off)
        self._wake_t = None                      # seconds since the hops after a break began (None = off)
        self._confetti = None
        self._finished = None                    # FinishedRow, created with the second session
        self._timer_font = QFont()
        self._timer_font.setPixelSize(TIMER_PX)
        self._timer_font.setWeight(QFont.Weight.DemiBold)
        self._timer_dark = False                 # dark letters, for a light background
        self._timer_pic, self._timer_key = None, None   # the timer as last drawn, and what it shows

        # Frameless, transparent, always on top, never steals focus. Deliberately NOT a
        # Qt.Tool window: tool windows are skip-taskbar, so the dock would not see the
        # plant as a running app (no running dot, no right-click Quit).
        self.setWindowTitle("Plantoro")
        self.setWindowFlags(Qt.WindowType.FramelessWindowHint |
                            Qt.WindowType.WindowStaysOnTopHint |
                            Qt.WindowType.WindowDoesNotAcceptFocus)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        # The plant never takes focus, so it is never the active window; without this Qt
        # suppresses its hover tooltip.
        self.setAttribute(Qt.WidgetAttribute.WA_AlwaysShowToolTips)
        self.setFixedSize(VIEW_W + TIMER_W, VIEW_H)   # plant stays at the left; timer room on the right
        self.setMouseTracking(True)
        self.setCursor(Qt.CursorShape.OpenHandCursor)
        self._drag_offset = None
        self._drag_origin = None
        self._place_on_screen()

        self.idle_s = self.monitor.idle_seconds()
        self._tick_timer = QTimer(self, timeout=self._tick, interval=1000 // FPS)
        self._idle_timer = QTimer(self, timeout=self._poll_idle, interval=IDLE_POLL_MS)
        for t in (self._tick_timer, self._idle_timer):
            t.start()

    def _place_on_screen(self):
        """Restore the dragged position if still on a screen, else bottom centre
        of the usable area (so it sits above the dock/panel)."""
        if self.state.pos:
            x, y = self.state.pos
            pot_centre = QPoint(x + VIEW_W // 2, y + VIEW_H - round(POT_H * SCALE) // 2)
            if any(s.geometry().contains(pot_centre) for s in QGuiApplication.screens()):
                self.move(x, y)
                return
        geo = QGuiApplication.primaryScreen().availableGeometry()
        self.move(geo.center().x() - VIEW_W // 2, geo.bottom() - VIEW_H + 1)

    def closeEvent(self, e):
        """The dock's Quit (and Alt+F4) close the window; closing the only window quits."""
        QApplication.quit()
        e.accept()

    def moveEvent(self, e):
        super().moveEvent(e)
        if self._finished is not None:
            self._finished.follow()

    # ------------------------------------------------------------- dragging --
    def enterEvent(self, e):
        self.state.acknowledge()
        super().enterEvent(e)

    def mousePressEvent(self, e):
        if e.button() == Qt.MouseButton.LeftButton:
            self.state.acknowledge()
            self.state.acknowledge_break()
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
            else:
                self._show_status(e.globalPosition().toPoint())  # plain click: show time left

    # ------------------------------------------------------------- updating --
    def _poll_idle(self):
        self.idle_s = self.monitor.idle_seconds()
        self._match_timer_to_background()

    def _tick(self):
        now = time.monotonic()
        dt = now - self._last
        self._last = now
        if dt > MAX_DT:  # suspend / stall: that time counts for nothing
            dt = 0.0
        if self._wake_t is not None:
            self._wake_t += dt
            if self._wake_t >= (WAKE_EVERY_S if self.state.break_over else WAKE_S):
                self._wake_t = None   # hops that have begun are always finished
        if self._plant_t is None:   # growth and the timer wait until the watering has finished
            self.state.update(dt, self.idle_s)
        if self.state.break_over and self._wake_t is None:
            self._wake_t = 0.0
        hopping = self._wake_t is not None and self._wake_t < WAKE_S
        interval = 1000 // (HOP_FPS if hopping else FPS)
        if self._tick_timer.interval() != interval:
            self._tick_timer.setInterval(interval)
        # Wilted plants sway slower; phase is integrated so the change is seamless.
        self.phase += dt * lerp(1.3, 0.5, self._wilt_eased())
        self._tick_cue(dt)
        if self._plant_t is not None:
            self._plant_t += dt
            if self._plant_t >= PLANT_S:
                self._plant_t = None
        self.update()
        if self._pts:
            self._update_mask(self._pts, WIN_H - POT_H)

    def _tick_cue(self, dt):
        """Finish cue: the plant streams paper confetti for a few seconds while three
        small fireworks go off above it."""
        pending = self.state.done_pending
        if pending and not self._cue_on:
            self._cue_t, self._confetti_thrown, self._fireworks_fired = 0.0, 0, 0
        self._cue_on = pending
        if pending:
            self._cue_t += dt
            due = int(min(self._cue_t, CONFETTI_S) * CONFETTI_PER_S)
            if due > self._confetti_thrown:
                self._overlay().throw(due - self._confetti_thrown)
                self._confetti_thrown = due
            while (self._fireworks_fired < len(CUE_FIREWORKS)
                   and self._cue_t >= CUE_FIREWORKS[self._fireworks_fired][0]):
                self._overlay().firework(*CUE_FIREWORKS[self._fireworks_fired][1:])
                self._fireworks_fired += 1
        if (self._confetti is not None and self._confetti.done()
                and (not pending or self._cue_t >= CONFETTI_S)):
            self._confetti.close()
            self._confetti.deleteLater()
            self._confetti = None

    def _overlay(self):
        """The particle window, created on first use."""
        if self._confetti is None:
            crown = self.mapToGlobal(QPoint(VIEW_W // 2, int(VIEW_H * 0.42)))
            self._confetti = ConfettiBurst(crown)
        return self._confetti

    def _wilt_eased(self):
        return smooth(self.state.wilt, 0.0, 1.0)

    # -------------------------------------------------------------- drawing --
    _leaf_cache = {}
    _design_cache = {}
    _HEART = None

    @classmethod
    def _heart(cls):
        """Unit leaf outline: length 1, notch at the origin, tip at +x."""
        if cls._HEART is None:
            h = QPainterPath(QPointF(1.0, 0.0))
            h.cubicTo(0.80, -0.58, 0.34, -0.84, -0.02, -0.54)
            h.cubicTo(-0.26, -0.36, -0.06, -0.10, 0.06, 0.0)
            h.cubicTo(-0.06, 0.10, -0.26, 0.36, -0.02, 0.54)
            h.cubicTo(0.34, 0.84, 0.80, 0.58, 1.0, 0.0)
            h.closeSubpath()
            cls._HEART = h
        return cls._HEART

    @classmethod
    def _leaf_design(cls, variant):
        """Random-but-repeatable fenestration for one leaf (seeded by `variant`).

        Real leaves are irregular and asymmetric: holes scattered between the
        veins in all sizes, oriented along them, plus a couple of slits at the
        edge. Each hole/slit gets its own growth threshold, so they appear one
        by one as the leaf matures.
        """
        if variant in cls._design_cache:
            return cls._design_cache[variant]
        rng = random.Random(variant * 7919 + 13)
        heart = cls._heart()
        slits, holes = [], []
        for side in (-1, 1):
            # Two edge slits per side, picked from the vein gaps, jittered.
            side_slits = []
            for k in sorted(rng.sample(range(len(SLIT_X)), 2)):
                side_slits.append((SLIT_X[k] + rng.uniform(-0.03, 0.03),
                                   SLIT_LEN[k] * rng.uniform(0.85, 1.0),
                                   VEIN_ANGLES[k] + math.radians(rng.uniform(-5, 5)),
                                   rng.uniform(0.35, 0.65), side))
            slits += side_slits
            slit_lines = []                        # sample points along each slit, to keep holes clear
            for x0, ln, ang, _, sd in side_slits:
                slit_lines += [(x0 + ln * t * math.cos(ang), sd * (0.21 + ln * t * math.sin(ang)))
                               for t in (i / 10 for i in range(11))]
            placed = []
            for _ in range(400):
                if len(placed) >= 10:
                    break
                u = rng.uniform(0.08, 0.78)                       # where along the midrib
                d = rng.uniform(0.12, 0.62)                       # how far out along the vein
                ang = lerp(math.radians(68), math.radians(40), (u - 0.08) / 0.7)
                cx, cy = u + d * math.cos(ang), side * d * math.sin(ang)
                rx = rng.uniform(0.028, 0.095)
                ry = rx * rng.uniform(0.35, 0.6)
                rot = side * (math.degrees(ang) + rng.uniform(-14, 14))
                # Must stay well inside the blade, clear of the midrib, slits and other holes.
                t = QTransform().translate(cx, cy).rotate(rot)
                ends = [t.map(QPointF(px * 1.5, py * 1.5)) for px, py in
                        ((rx, 0), (-rx, 0), (0, ry), (0, -ry))] + [QPointF(cx, cy)]
                if not all(heart.contains(e) for e in ends) or abs(cy) < ry + 0.05:
                    continue
                if any(math.hypot(cx - x, cy - y) < 0.075 + rx for x, y in slit_lines):
                    continue
                if any(math.hypot(cx - ox, cy - oy) < (rx + orx) * 1.25 + 0.02 for ox, oy, orx in placed):
                    continue
                placed.append((cx, cy, rx))
                holes.append((cx, cy, rx, ry, rot, rng.uniform(0.05, 0.85)))
        cls._design_cache[variant] = (slits, holes)
        return cls._design_cache[variant]

    @classmethod
    def _leaf_path(cls, split, variant=0):
        """(outline, cuts) of one unit-size leaf at maturity `split` (0..1), cached in
        1/20 steps. Cuts are erased from the drawn leaf by the caller rather than
        boolean-subtracted (Qt's path ops mangle curved outlines)."""
        q = round(split * 20)
        key = (q, variant)
        if key in cls._leaf_cache:
            return cls._leaf_cache[key]
        sp = q / 20.0
        slits, holes = cls._leaf_design(variant)
        cuts = QPainterPath()
        cuts.setFillRule(Qt.FillRule.WindingFill)
        for x0, ln, ang, thr, side in slits:
            depth = smooth(sp, thr, thr + 0.4)
            if depth > 0:
                cuts.addPath(slit_shape(x0, side, ln, depth, ang))
        for cx, cy, rx, ry, rot, thr in holes:
            grow = smooth(sp, thr * 0.9, thr * 0.9 + 0.25)
            if grow > 0:
                oval = QPainterPath()
                oval.addEllipse(QPointF(0, 0), rx * grow, ry * grow)
                cuts.addPath(QTransform().translate(cx, cy).rotate(rot).map(oval))
        cls._leaf_cache[key] = (cls._heart(), cuts)
        return cls._leaf_cache[key]

    _pix_cache = {}

    def _leaf_pixmap(self, size, wf, split, w, variant=0):
        """A leaf pre-rendered to a small bitmap (cached), so each frame only has to
        move and rotate it instead of rebuilding and filling its paths.

        Parameters are quantised so the cache stays small; steps are under a pixel
        or a few percent of colour, far too small to see while the plant grows.
        """
        key = (max(1, round(size)), round(wf * 50), round(split * 20), round(w * 40), variant)
        hit = self._pix_cache.get(key)
        if hit:
            return hit
        sz, wfq, spq, wq = key[0], key[1] / 50, key[2] / 20, key[3] / 40
        dpr = self.devicePixelRatioF() * SCALE   # leaf bitmaps are made at on-screen resolution
        ox, oy = 0.3 * sz + 3, 0.86 * sz * wfq + 3        # where the leaf notch sits in the bitmap
        pm = QPixmap(int((1.35 * sz + 6) * dpr) + 1, int((1.72 * sz * wfq + 6) * dpr) + 1)
        pm.setDevicePixelRatio(dpr)
        pm.fill(Qt.GlobalColor.transparent)
        q = QPainter(pm)
        q.setRenderHint(QPainter.RenderHint.Antialiasing)
        q.translate(ox, oy)
        q.scale(sz, sz * wfq)
        q.setBrush(mix(C_LEAF, C_LEAF_WILT, wq * 0.9))
        leaf, cuts = self._leaf_path(spq, variant)
        edge = QPen(mix(C_LEAF_EDGE, C_LEAF_EDGE_WILT, wq * 0.9), 1.0)
        edge.setCosmetic(True)
        edge.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
        q.setPen(edge)
        q.drawPath(leaf)
        # Lateral veins, only inside the blade (so never across a hole).
        vein_col = mix(C_RIB, C_LEAF_WILT, wq * 0.8)
        vein_col.setAlpha(120)
        vein = QPen(vein_col, 0.9)
        vein.setCosmetic(True)
        q.save()
        q.setClipPath(leaf)
        q.setPen(vein)
        for xv, ang in zip(VEIN_X, VEIN_ANGLES):
            for side in (-1, 1):
                q.drawLine(QPointF(xv, 0), QPointF(xv + 1.0 * math.cos(ang), side * 1.0 * math.sin(ang)))
        q.restore()
        # Erase the slits and holes (this keeps the rounded outline intact), then
        # outline their edges, but only where they cut into the blade.
        q.setCompositionMode(QPainter.CompositionMode.CompositionMode_Clear)
        q.setPen(Qt.PenStyle.NoPen)
        q.drawPath(cuts)
        q.setCompositionMode(QPainter.CompositionMode.CompositionMode_SourceOver)
        q.save()
        q.setClipPath(leaf)
        q.setBrush(Qt.BrushStyle.NoBrush)
        q.setPen(edge)
        q.drawPath(cuts)
        q.restore()
        rib = QPen(mix(C_RIB, C_LEAF_WILT, wq * 0.8), 1.4)
        rib.setCosmetic(True)
        q.setPen(rib)
        q.drawLine(QPointF(0.02, 0), QPointF(0.9, 0))
        q.end()
        if len(self._pix_cache) > 400:
            self._pix_cache.clear()
        self._pix_cache[key] = (pm, ox, oy)
        return self._pix_cache[key]

    def _draw_leaf(self, p, base, spec, g, w, variant=0):
        """One petiole (stalk) plus its heart-shaped leaf. Returns points for the input mask."""
        g0, g1, s0, s1, lean, plen, size, off = spec
        u = smooth(g, g0, g1)
        if u <= 0:
            return []
        side = 1 if lean >= 0 else -1
        sway = (math.sin(self.phase + off) + 0.4 * math.sin(self.phase * 0.63 + off * 1.7)) \
            * lerp(1.0, 0.35, w)

        lift = hop_pose(self._wake_t)[0]   # the leaves flap up with every hop

        # Petiole: grows first, then bows over toward the outside when wilted.
        length = plen * smooth(u, 0.0, 0.7) * (1 - 0.18 * w)
        theta = math.radians((lean + side * w * 70) * (1 - 0.22 * lift))
        ctrl_a = theta * 0.35                                # arch: rises, then curves out
        attach = QPointF(base.x() + length * math.sin(theta) + sway * length * 0.06,
                         base.y() - length * math.cos(theta) + w * length * 0.15)
        # Leaf size/angle: starts as a rolled-up spear (narrow), unfurls, then splits.
        size_now = size * (0.06 + 0.94 * smooth(u, 0.2, 1.0))
        width = (0.15 + 0.85 * smooth(u, 0.4, 1.0)) * (1 - 0.35 * w)   # wilt curls it inward
        alpha = lerp(90 - 0.6 * lean - (12 if lean == 0 else 0), 90, w * 0.7) + sway * 4 - side * 16 * lift
        a = math.radians(alpha)
        ca, sa = math.cos(a), math.sin(a)
        ext = [(1.0, 0.0), (0.3, 0.82 * width), (0.3, -0.82 * width),
               (-0.1, 0.55 * width), (-0.1, -0.55 * width)]
        # Wilted leaves rest on the pot rim and never poke out of the window.
        lowest = max(size_now * (x * sa + y * ca) for x, y in ext)
        attach.setY(min(attach.y(), base.y() - 6 - lowest))
        reach = size_now * 0.9 + 4
        attach.setX(max(reach, min(WIN_W - reach, attach.x())))
        ctrl = QPointF(base.x() + 0.6 * length * math.sin(ctrl_a),
                       base.y() - 0.6 * length * math.cos(ctrl_a))
        stem = QPainterPath(base)
        stem.quadTo(ctrl, attach)
        pen = QPen(mix(C_STEM, C_STEM_WILT, w * 0.9), lerp(1.5, 4.0, smooth(u, 0, 0.6)))
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        p.setPen(pen)
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.drawPath(stem)

        pm, ox, oy = self._leaf_pixmap(size_now, width, smooth(g, s0, s1), w, variant)
        p.save()
        p.translate(attach)
        p.rotate(alpha)
        p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        p.drawPixmap(QPointF(-ox, -oy), pm)
        p.restore()

        # Extents for the click-through mask.
        return [attach] + [QPointF(attach.x() + size_now * (x * ca - y * sa),
                                   attach.y() + size_now * (x * sa + y * ca)) for x, y in ext]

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

    def _draw_planting(self, p, cx, soil_y):
        """Seed drop + watering can + drops (design units; the caller has already scaled)."""
        t = self._plant_t
        p.setPen(Qt.PenStyle.NoPen)
        if t < SEED_FALL_S:
            k = t / SEED_FALL_S
            p.setBrush(QColor(120, 80, 40))
            p.drawEllipse(QPointF(cx, soil_y - 3 - SEED_DROP_PX * (1 - k * k)), 5, 3.5)
        if t < CAN_IN or t >= CAN_OUT:
            return
        vis = smooth(t, CAN_IN, CAN_IN + 0.3) * (1 - smooth(t, CAN_OUT - 0.35, CAN_OUT))
        tilt = 26 * smooth(t, CAN_IN, POUR_FROM) * (1 - smooth(t, POUR_TO, CAN_OUT - 0.2))
        # The can comes in from the right (mirrored: spout points left) and is drawn 1.3x.
        pivot = QPointF(cx + 56 + 30 * (1 - smooth(t, CAN_IN, POUR_FROM)), soil_y - 54)
        tf = QTransform().translate(pivot.x(), pivot.y()).scale(-1.3, 1.3).rotate(tilt)
        p.save()
        p.setOpacity(vis)
        p.setTransform(tf, True)
        p.setPen(QPen(C_CAN_DARK, 3))   # drawn back to front: handle, spout + rose, then the body
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.drawArc(QRectF(-26, -16, 18, 22), 40 * 16, 220 * 16)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(C_CAN_DARK)
        p.drawPolygon(QPointF(8, -2), QPointF(8, 6), QPointF(31, -10), QPointF(31, -14))
        # The rose: a flared sprinkler head on the end of the spout (face is ~7 wide each side).
        p.drawPolygon(QPointF(32.0, -10.3), QPointF(30.0, -13.7), QPointF(33.3, -21.6), QPointF(40.6, -9.7))
        p.setPen(QPen(C_CAN, 1.5))
        p.drawLine(QPointF(33.3, -21.6), QPointF(40.6, -9.7))   # lighter rim on the spray face
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(C_CAN)
        p.drawRoundedRect(QRectF(-16, -12, 30, 24), 5, 5)
        p.setBrush(C_CAN_DARK)
        p.drawRect(QRectF(-16, -12, 30, 4))
        p.restore()
        # Shower: several streams leave across the rose face and fan out over the soil.
        p.setBrush(C_DROP)
        for j in range(STREAMS):
            off = (j - STREAMS // 2) * 3.0                       # position across the face
            start = tf.map(QPointF(37.0 + 0.52 * off, -15.6 + 0.855 * off))
            land_x = cx + (j - STREAMS // 2) * 8
            for i in range(DROPS):
                born = POUR_FROM + 0.1 + i * DROP_GAP_S + j * 0.03
                k = (t - born) / DROP_FALL_S
                if 0.0 <= k < 1.0 and born < POUR_TO:
                    p.drawEllipse(QPointF(lerp(start.x(), land_x, k), lerp(start.y(), soil_y - 2, k * k)),
                                  1.7, 2.5)

    def _play_planting(self):
        self._plant_t = 0.0

    def _draw_plant(self, p, g, w):
        """The potted plant at growth g and wilt w, in design units. Returns points for the input mask."""
        cx, pot_top = WIN_W / 2, WIN_H - POT_H
        soil_y = pot_top + 3
        # Soil mound, then a seed that sinks out of sight as the sprout appears.
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(C_SOIL)
        p.drawEllipse(QPointF(cx, soil_y), POT_W / 2 - 8, 9)
        seed_a = 1.0 - smooth(g, 0.04, 0.16)
        if self._plant_t is not None and self._plant_t < SEED_FALL_S:
            seed_a = 0.0   # the animated seed is still on its way down
        if seed_a > 0:
            seed = QColor(120, 80, 40)
            seed.setAlphaF(seed_a)
            p.setBrush(seed)
            p.drawEllipse(QPointF(cx, soil_y - 3), 5, 3.5)

        pts = [QPointF(cx, soil_y)]
        for i, spec in enumerate(LEAVES):
            pts += self._draw_leaf(p, QPointF(cx + spec[4] * 0.08, soil_y), spec, g, w, i)
        self._draw_pot(p, cx, pot_top)
        return pts

    def _finished_picture(self):
        """A small still picture of the plant as it looks now."""
        dpr = self.devicePixelRatioF()
        pm = QPixmap(math.ceil(MINI_W * dpr), math.ceil(MINI_H * dpr))
        pm.setDevicePixelRatio(dpr)
        pm.fill(Qt.GlobalColor.transparent)
        p = QPainter(pm)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.scale(MINI_W / WIN_W, MINI_H / WIN_H)
        self._draw_plant(p, self.state.progress, self._wilt_eased())
        p.end()
        return pm

    def paintEvent(self, _):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.scale(SCALE, SCALE)   # the plant is drawn in the 300x330 design units
        height, lean = hop_pose(self._wake_t)
        if height:
            p.translate(WIN_W / 2, WIN_H - height * HOP_PX)   # turn around the foot of the pot
            p.rotate(lean * (HOP_LEAN_LEFT if lean < 0 else HOP_LEAN_RIGHT))
            p.translate(-WIN_W / 2, -WIN_H)
        pts = self._draw_plant(p, self.state.progress, self._wilt_eased())
        if self._plant_t is not None:
            self._draw_planting(p, WIN_W / 2, WIN_H - POT_H + 3)
        self._draw_timer(p)
        p.end()
        self._pts = pts  # used by the tick to keep the input mask in sync

    @staticmethod
    def _timer_rect():
        """Where the countdown is drawn, in whole window pixels (right of the pot, at pot height)."""
        return QRect(VIEW_W // 2 + round(POT_W * SCALE / 2) + 3, VIEW_H - TIMER_BOX_H,
                     TIMER_BOX_W, TIMER_BOX_H)

    def _timer_picture(self):
        """The timer's text with its outline, drawn again only when something about it changes."""
        dpr = self.devicePixelRatioF()
        key = (self.state.timer_text, self._timer_dark, dpr)
        if key != self._timer_key:
            box = self._timer_rect()
            pic = QImage(math.ceil(box.width() * dpr), math.ceil(box.height() * dpr),
                         QImage.Format.Format_ARGB32_Premultiplied)
            pic.setDevicePixelRatio(dpr)
            pic.fill(Qt.GlobalColor.transparent)
            lines = key[0].split("\n")
            cap = QFontMetricsF(self._timer_font).capHeight()
            step = TIMER_PX + 2
            y = (box.height() + cap - step * (len(lines) - 1)) / 2   # centred on the letters' height
            text = QPainterPath()
            for i, line in enumerate(lines):
                text.addText(QPointF(TIMER_OUTLINE + 1, y + i * step), self._timer_font, line)
            ink, edge = (C_TIMER_DARK, C_TIMER_LIGHT) if self._timer_dark else (C_TIMER_LIGHT, C_TIMER_DARK)
            p = QPainter(pic)
            p.setRenderHint(QPainter.RenderHint.Antialiasing)
            p.strokePath(text, QPen(edge, 2 * TIMER_OUTLINE, Qt.PenStyle.SolidLine,
                                    Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin))
            p.fillPath(text, ink)
            p.end()
            self._timer_pic, self._timer_key = pic, key
        return self._timer_pic

    def _draw_timer(self, p):
        """Small countdown to the right of the pot: dimmed while idle or paused, but not for a break."""
        s = self.state
        on_break = s.break_left is not None or s.break_over
        p.resetTransform()
        p.setOpacity(0.7 if (s.idle or s.paused) and not on_break else 1.0)
        p.drawImage(self._timer_rect().topLeft(), self._timer_picture())

    def _brightness_behind_timer(self):
        """Typical brightness (0..255) of the screen around the timer's letters, None if unknown.

        Only X11 lets an app see what is behind its window. The few pixels read are not kept.
        """
        if _wayland or QGuiApplication.platformName() != "xcb" or self._timer_pic is None:
            return None
        box = self._timer_rect().translated(self.pos())
        screen = QGuiApplication.screenAt(box.center())
        if screen is None:
            return None
        seen = box.intersected(screen.geometry())
        at = seen.topLeft() - screen.geometry().topLeft()
        grab = screen.grabWindow(0, at.x(), at.y(), seen.width(), seen.height()).toImage()
        if grab.isNull():
            return None
        grey = grab.convertToFormat(QImage.Format.Format_Grayscale8)
        dpr = self._timer_pic.devicePixelRatio()
        dx, dy = (round(v * dpr) for v in (seen.x() - box.x(), seen.y() - box.y()))
        letters = self._timer_pic.copy(dx, dy, grey.width(), grey.height()) \
            .convertToFormat(QImage.Format.Format_Alpha8)
        size = grey.sizeInBytes()   # both have one byte per pixel and the same row length
        around = sorted(g for g, a in zip(grey.constBits().asstring(size),
                                          letters.constBits().asstring(size)) if not a)
        return around[len(around) // 2] if around else None

    def _match_timer_to_background(self):
        """Dark letters on a light background, light letters on a dark one."""
        level = self._brightness_behind_timer()
        if level is not None:
            self._timer_dark = level > (TIMER_TO_LIGHT if self._timer_dark else TIMER_TO_DARK)

    # ------------------------------------------------------- click-through --
    def _update_mask(self, pts, pot_top):
        """Only the plant + pot receive mouse input; everything else is click-through.

        The mask is rounded outward and only changed when the plant leaves it (or
        shrinks well inside it), so we don't hammer the X server every frame.
        """
        xs = [pt.x() for pt in pts]
        ys = [pt.y() for pt in pts]
        need = QRect(int(min(xs) - MASK_MARGIN), int(min(ys) - MASK_MARGIN),
                     int(max(xs) - min(xs) + 2 * MASK_MARGIN),
                     int(WIN_H - (min(ys) - MASK_MARGIN)))
        need = need.united(QRect(int(WIN_W / 2 - POT_W / 2), int(pot_top), POT_W, POT_H))
        # `need` is in design units; the window is SCALE times that size.
        need = QRectF(need.x() * SCALE, need.y() * SCALE, need.width() * SCALE,
                      need.height() * SCALE).toAlignedRect().intersected(self.rect())
        # the mask is also the visible shape: the timer must be inside it
        need = need.united(self._timer_rect()).intersected(self.rect())
        if self._plant_t is not None:   # room for the falling seed and the watering can
            cx = WIN_W / 2
            area = QRectF((cx - 20) * SCALE, (pot_top - 105) * SCALE, 140 * SCALE, 105 * SCALE)
            need = need.united(area.toAlignedRect()).intersected(self.rect())
        if self._wake_t is not None and self._wake_t < WAKE_S:   # room for the hops
            side = round(35 * SCALE)
            need = need.adjusted(-side, -round((HOP_PX + 20) * SCALE), side, 0).intersected(self.rect())
        cur = self._mask_rect
        slack = 40
        if (not cur.contains(need)) or cur.width() > need.width() + slack \
                or cur.height() > need.height() + slack:
            self._mask_rect = need.adjusted(-8, -8, 8, 8).intersected(self.rect())
            self.setMask(QRegion(self._mask_rect))

    # ---------------------------------------------------------- interaction --
    def event(self, e):
        if e.type() == QEvent.Type.ToolTip:  # built fresh on every hover
            self._show_status(e.globalPos())
            return True
        return super().event(e)

    def _show_status(self, pos):
        s = self.state
        QToolTip.showText(pos, s.time_left_text or s.status, self)   # just the time left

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
        self.state.save()
        QToolTip.showText(pos or self.mapToGlobal(self.rect().center()),
                          f"Period: {self.state.period_min:g} min", self)

    def contextMenuEvent(self, e):
        menu = QMenu(self)
        menu.addAction("Increase period (+5 min)", lambda: self._change_period(5))
        menu.addAction("Decrease period (-5 min)", lambda: self._change_period(-5))
        menu.addAction("Set exact period...", self._ask_period)
        menu.addAction("Set idle limit...", self._ask_idle_limit)
        menu.addSeparator()
        on_break = self.state.break_left is not None
        if on_break:
            menu.addAction("End break", self.state.end_break)
        else:
            menu.addAction("Start 5-minute break", self.state.start_break)
        if not self.state.started:
            menu.addAction("Start growth", self._toggle_pause)
        elif self.state.paused:
            menu.addAction("Resume growth", self._toggle_pause)
        elif not on_break:   # a break already holds the growth
            menu.addAction("Pause growth", self._toggle_pause)
        if self.state.started:   # nothing to restart before the first Start
            menu.addAction("Start new session", self._restart)
        menu.addSeparator()
        menu.addAction("Quit", QApplication.quit)
        menu.exec(e.globalPos())

    def _toggle_pause(self):
        self.state.end_break()   # starting or resuming growth during a break ends it
        if not self.state.started:   # first click after launch: begin growing
            self.state.started, self.state.paused = True, False
            self._play_planting()
        else:
            self.state.paused = not self.state.paused
        self.state.acknowledge_break()

    def _restart(self):
        """Plant a seed in a new pot. The plant so far is kept, small, beside it."""
        self._wake_t = None         # keep its picture in the normal pose
        if self.state.progress > 0.0:   # a seed still being watered just starts over
            if self._finished is None:
                self._finished = FinishedRow(self)
            self._finished.add(self._finished_picture())
        self.state.restart()
        self._play_planting()

    def _ask_period(self):
        v, ok = QInputDialog.getDouble(self, "Growth period", "Minutes until full bloom:",
                                       self.state.period_min, MIN_PERIOD_MIN, MAX_PERIOD_MIN, 1)
        if ok:
            self.state.set_period(v)
            self.state.save()

    def _ask_idle_limit(self):
        v, ok = QInputDialog.getDouble(self, "Idle limit", "Minutes idle before wilting:",
                                       self.state.idle_limit_min, MIN_IDLE_LIMIT_MIN, MAX_IDLE_LIMIT_MIN, 1)
        if ok:
            self.state.idle_limit_min = v
            self.state.save()


def migrate_config(old=OLD_CONFIG_PATH, new=CONFIG_PATH):
    """Copy the settings saved under the app's old name, once. The old file stays as a backup."""
    if new.exists() or not old.exists():
        return
    try:
        new.parent.mkdir(parents=True, exist_ok=True)
        tmp = new.with_suffix(".tmp")
        shutil.copyfile(old, tmp)
        os.replace(tmp, new)
    except OSError as e:
        print(f"plantoro: could not copy the old settings ({e})", file=sys.stderr)


# ==================================================================== main ==
def main():
    if "--demo" in sys.argv:
        # Quick manual test: throwaway config, 1-min growth, wilts after 6 s idle, 10 s breaks.
        sys.argv.remove("--demo")
        state = PlantState(Path(tempfile.gettempdir()) / "plantoro-demo.json")
        state.period_min, state.idle_limit_min = 1.0, 0.1
        state.started, state.paused = True, False   # the demo runs right away
        state.break_s = DEMO_BREAK_SECONDS
        state.progress = 0.9   # start nearly grown so the leaves show right away
        print("plantoro: demo mode (1 min growth, wilts after 6 s idle, 10 s breaks, "
              "real config untouched)")
    else:
        migrate_config()
        state = PlantState()
        state.load()
    app = QApplication(sys.argv)
    app.setApplicationName("plantoro")
    app.setQuitOnLastWindowClosed(False)  # dialogs closing must not quit the app
    app.aboutToQuit.connect(state.save)
    signal.signal(signal.SIGINT, lambda *_: app.quit())
    signal.signal(signal.SIGTERM, lambda *_: app.quit())
    widget = PlantWidget(state, IdleMonitor())
    widget.show()
    # It opens without taking focus, which GNOME flags as "demands attention" (a pulsing
    # dock icon / "is ready" popup). Clear that once the window is up.
    QTimer.singleShot(400, lambda: QApplication.alert(widget, 0))
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
