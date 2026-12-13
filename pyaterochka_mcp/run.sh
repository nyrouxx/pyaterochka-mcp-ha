#!/command/with-contenv bashio
set -e
install -d -m 1777 /tmp/.X11-unix
install -d -o browser -g browser -m 700 /data/chromium /data/firefox
export PYATEROCHKA_MCP_HOST="$(bashio::app.hostname)"
exec python3 /app/run.py
