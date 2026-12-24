#!/usr/bin/env bash
set -e

cd "$(dirname "$0")"

if [ ! -d ".venv" ]; then
    echo "[Project dBmLab] Creating virtual environment (.venv)..."
    python3 -m venv .venv
fi

echo "[Project dBmLab] Installing dependencies from requirements.txt..."
.venv/bin/python -m pip install --upgrade pip >/dev/null 2>&1 || true
.venv/bin/pip install -r requirements.txt

echo "[Project dBmLab] Starting dashboard..."
exec .venv/bin/python app/app.py
