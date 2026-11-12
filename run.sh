#!/usr/bin/env bash
# PV-SQL demo — single-command launcher.
# Serves the prebuilt UI and the API from one Flask process.
set -e
DIR="$(cd "$(dirname "$0")" && pwd)"
PORT="${PORT:-5050}"
echo "▶ PV-SQL demo → http://127.0.0.1:${PORT}"
exec python3 "$DIR/backend/app.py"
