#!/usr/bin/env bash
# Start Kitchen Companion. Loads config.env next to this script if present
# (copy config.example.env to config.env and edit; config.env is gitignored).
set -euo pipefail
cd "$(dirname "$0")"
if [ -f config.env ]; then
  set -a
  # shellcheck disable=SC1091
  . ./config.env
  set +a
fi
mkdir -p app/data app/photos
exec python3 app/server.py
