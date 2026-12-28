# Plantoro

A small monstera on the bottom edge of your screen. It grows while you work, wilts while you're idle.

It grows from a seed through a rolled-up spear, one heart-shaped leaf, then more leaves, which
develop random Swiss-cheese holes and edge slits as they mature. There is no flower: fully grown is
a full leafy plant (status "Fully bloomed") that keeps swaying. Each leaf gets its own repeatable
hole pattern. When you're idle the stalks bow, the leaves curl and turn yellow-brown.

![Monstera growing, then wilting: sprout, first leaf, more leaves, fully grown, half wilted, fully wilted](docs/monstera.png)

## Run (Ubuntu, Xorg)

    sudo apt install xprintidle libxcb-cursor0   # xprintidle = idle fallback; libxcb-cursor0 = needed by Qt 6.5+
    python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
    .venv/bin/python main.py

Or just `./run.sh` (creates the venv on first use). `./run.sh --demo` is a quick try-out: 1-minute
growth, wilts after 6 s idle, breaks last 10 s instead of 5 minutes, throwaway config.

On Wayland it forces `QT_QPA_PLATFORM=xcb` (XWayland) and prints a warning; idle detection and
positioning may be limited there.

## Size
The plant is drawn at 75% of its design size so it blocks less of the screen. Change `SCALE` near the top
of `main.py` (1.0 = original size).

## Finish cue
When the growth period ends, the plant throws a non-stop stream of multicolour paper confetti for
3.5 s that flutters down, while three small fireworks go off above it (about 6 s in total). No sound.

## A new pot each session
Right-click -> "Start new session" plants a seed in a new pot, at any time. The current plant shrinks to about
a third of its size, at whatever stage it has reached, and stands to the left of the new pot (to the right if there is no
room on the left). The last 4 plants are kept. They are still pictures, so they use next to no CPU, and they
are cleared when you quit.

![Three small finished plants beside the growing one, as a seed, half grown and fully grown](docs/finished-row.png)

## 5-minute break
Right-click -> "Start 5-minute break", at any time. Breaks never start by themselves. The timer beside the pot counts
the break down, and the plant neither grows nor wilts. When the break is over the plant
hops three times, leaning left and right (no confetti or fireworks), every 6 s, and the timer reads "Break over".
Both go on until you start a new session. After a break in the middle of a session, a click on the plant stops them.

A break adds no pot and starts no new session: a plant that was still growing carries on from where it was, a fully
grown one waits for "Start new session". "End break" in the same menu stops a break early, and so does starting a
new session. The countdown stands still while the computer is suspended.

![The timer during a break, and after it](docs/break.png)

## Timer
A small countdown (`MM:SS`, or `H:MM:SS` over an hour) sits to the right of the pot, showing the time left
until full bloom, starting at the full period when growth starts or a new session begins. It dims while you're idle
(growth paused) and reads `00:00` once the plant is fully grown.

It is dark over a light background and light over a dark one, with a thin outline in the opposite colour for
backgrounds that are neither. On X11 the plant looks at the few pixels behind the timer every 1.5 s to choose; they are
not kept. Wayland doesn't let an app see behind its window, so there the timer stays light with a dark outline.

![The timer, the break and "Break over" on white, black, gray and busy backgrounds](docs/timer.png)

## Controls
- Right-click the plant: start/pause/resume, 5-minute break, period +/-5 min, exact period, idle limit, new session, quit.
- Every launch (including after a reboot) begins as a seed and does **not** grow until you choose
  right-click -> "Start growth". Growth progress is not kept between launches.
- Start growth and Start new session play a short planting animation (about 2.5 s): a seed drops into the
  pot, a small watering can tilts in, waters it and disappears. Growth and the timer start only once the
  watering is done (until then the timer shows the full period).
- Pause growth freezes growth and wilting, even while idle; the timer dims and the tooltip says `(paused)`.
  Resume from the same menu item. Start new session also starts/resumes. Pause is not remembered across launches.
- Mouse wheel over the plant: period +/-1 min. Hover, or left-click without dragging, to see how much time is left.
- Hold the left mouse button on the plant and drag to move it anywhere; the position is remembered.
- Settings (period, idle limit, position) are saved to `~/.config/plantoro/config.json`.
  Settings from before the rename (`~/.config/desktop-plant/`) are copied over on the first launch.

## Tests

    .venv/bin/pip install -r requirements-dev.txt
    .venv/bin/python -m pytest -q

`tests/test_plant_state.py` covers the growth/wilt/pause model, the timer text and config loading/saving
(no window needed). GitHub Actions (`.github/workflows/ci.yml`) runs the same on every push and PR.

## App launcher (optional)

    ./install-launcher.sh

Needs `flock` (util-linux, preinstalled on Ubuntu). Adds "Plantoro" with its icon to your app grid and search. Opening it while the plant is
already running does nothing (only one copy runs). Re-run it if you move this folder.

While it runs the plant behaves like a normal app: the dock shows it as running, clicking the dock
icon focuses it, and right-click -> Quit closes it (so it also shows in Alt+Tab). You can still
quit from the plant's own right-click menu.

The icons in `assets/icons/` are generated from the plant's own leaf drawing:
`.venv/bin/python tools/make_icon.py`.

## Autostart (optional)

    mkdir -p ~/.config/autostart
    sed "s|@DIR@|$PWD|; s|@PYTHON@|$PWD/.venv/bin/python|" plantoro.desktop > ~/.config/autostart/plantoro.desktop
