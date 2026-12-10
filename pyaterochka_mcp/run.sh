#!/usr/bin/with-contenv bashio

export PYATEROCHKA_MCP_DISCOVERY_HOST="$(hostname)"
exec python3 /app/run.py
