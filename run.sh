#!/bin/bash
# Run the plant, creating the venv on first use.  Usage: ./run.sh [--demo]
cd "$(dirname "$0")" || exit 1
[ -x .venv/bin/python ] || { python3 -m venv .venv && .venv/bin/pip install -q -r requirements.txt; } || exit 1
dpkg -s libxcb-cursor0 >/dev/null 2>&1 || echo "Missing: sudo apt install libxcb-cursor0 (Qt needs it)" >&2
command -v xprintidle >/dev/null || echo "Note: xprintidle not installed (optional fallback): sudo apt install xprintidle" >&2
exec .venv/bin/python main.py "$@"
