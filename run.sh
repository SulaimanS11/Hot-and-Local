#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "$0")"

if [ -d ".venv" ]; then
  source .venv/bin/activate
fi

echo "Running Fergie data integrity check..."
python3 data/check_data.py

echo "Starting Fergie Community Storefront Portal on http://localhost:8000 ..."
exec python3 -m uvicorn backend.main:app --host 0.0.0.0 --port 8000
