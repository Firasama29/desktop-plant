# Desktop Plant

A small plant on the bottom edge of your screen. It grows while you work, wilts while you're idle.

## Run (Ubuntu, Xorg)

    sudo apt install xprintidle libxcb-cursor0   # xprintidle = idle fallback; libxcb-cursor0 = needed by Qt 6.5+
    python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
    .venv/bin/python main.py

On Wayland it forces `QT_QPA_PLATFORM=xcb` (XWayland) and prints a warning; idle detection and
positioning may be limited there.

## Controls
- Right-click the plant: period +/-5 min, exact period, idle limit, restart, quit.
- Mouse wheel over the plant: period +/-1 min. Hover for status.
- State is saved to `~/.config/desktop-plant/config.json`.

## Autostart (optional)

    mkdir -p ~/.config/autostart
    sed "s|@DIR@|$PWD|; s|@PYTHON@|$PWD/.venv/bin/python|" desktop-plant.desktop > ~/.config/autostart/desktop-plant.desktop
