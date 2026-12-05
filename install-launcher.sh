#!/bin/bash
# Install the Desktop Plant launcher and icon for the current user, so it shows up in the
# app grid and in search.  Re-run it after moving this folder.  Usage: ./install-launcher.sh
set -e
DIR="$(cd "$(dirname "$0")" && pwd)"
DATA="${XDG_DATA_HOME:-$HOME/.local/share}"

# The paths go into a .desktop Exec line, where quotes, backslashes, backticks, $ and % are special.
case "$DIR$HOME" in
  *[\\\"\`\$%]*) echo "Paths containing \\ \" \` \$ or % are not supported." >&2; exit 1 ;;
esac

for sz in 512 256 128 64 48 32; do
  install -D -m 644 "$DIR/assets/icons/$sz.png" "$DATA/icons/hicolor/${sz}x${sz}/apps/desktop-plant.png"
done

mkdir -p "$DATA/applications" "$HOME/.cache"
# flock: opening the launcher twice must not start a second plant.
cat > "$DATA/applications/desktop-plant.desktop" <<EOF
[Desktop Entry]
Type=Application
Name=Desktop Plant
Comment=A plant that grows while you work and wilts while you're away
Exec=flock -n "$HOME/.cache/desktop-plant.lock" "$DIR/run.sh"
Path=$DIR
Icon=desktop-plant
StartupWMClass=desktop-plant
Terminal=false
Categories=Utility;
Keywords=plant;widget;monstera;
EOF
update-desktop-database "$DATA/applications" 2>/dev/null || true
echo "Installed. Open the app grid (or press Super) and look for \"Desktop Plant\"."
