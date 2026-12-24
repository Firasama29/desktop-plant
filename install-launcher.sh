#!/bin/bash
# Install the Plantoro launcher and icon for the current user, so it shows up in the
# app grid and in search.  Re-run it after moving this folder.  Usage: ./install-launcher.sh
set -e
DIR="$(cd "$(dirname "$0")" && pwd)"
DATA="${XDG_DATA_HOME:-$HOME/.local/share}"

# The paths go into a .desktop Exec line, where quotes, backslashes, backticks, $ and % are special.
case "$DIR$HOME" in
  *[\\\"\`\$%]*) echo "Paths containing \\ \" \` \$ or % are not supported." >&2; exit 1 ;;
esac

for sz in 512 256 128 64 48 32; do
  install -D -m 644 "$DIR/assets/icons/$sz.png" "$DATA/icons/hicolor/${sz}x${sz}/apps/plantoro.png"
done

mkdir -p "$DATA/applications" "$HOME/.cache"
# flock: opening the launcher twice must not start a second plant.
cat > "$DATA/applications/plantoro.desktop" <<EOF
[Desktop Entry]
Type=Application
Name=Plantoro
Comment=A plant that grows while you work and wilts while you're away
Exec=flock -n "$HOME/.cache/plantoro.lock" "$DIR/run.sh"
Path=$DIR
Icon=plantoro
StartupWMClass=plantoro
Terminal=false
Categories=Utility;
Keywords=plant;widget;monstera;
EOF

# The app used to be called Desktop Plant: remove that entry and its icons, and move autostart over.
AUTOSTART="${XDG_CONFIG_HOME:-$HOME/.config}/autostart"
if [ -e "$AUTOSTART/desktop-plant.desktop" ]; then
  sed "s|@DIR@|$DIR|; s|@PYTHON@|$DIR/.venv/bin/python|" "$DIR/plantoro.desktop" > "$AUTOSTART/plantoro.desktop"
  rm -f "$AUTOSTART/desktop-plant.desktop"
fi
rm -f "$DATA/applications/desktop-plant.desktop" "$DATA"/icons/hicolor/*/apps/desktop-plant.png

# A running GNOME Shell only looks for new icons when this folder's own timestamp changes.
if [ -e "$DATA/icons/hicolor/icon-theme.cache" ]; then
  gtk-update-icon-cache -f -t "$DATA/icons/hicolor" 2>/dev/null || true
fi
touch "$DATA/icons/hicolor"
update-desktop-database "$DATA/applications" 2>/dev/null || true
echo "Installed. Open the app grid (or press Super) and look for \"Plantoro\"."
