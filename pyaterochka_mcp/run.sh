#!/command/with-contenv bashio
set -e
if bashio::jq.exists "$(bashio::app.options)" '.browser_engine'; then
    bashio::app.option 'browser_engine' || bashio::log.warning 'Не удалось очистить старую настройку browser_engine.'
fi
export PYATEROCHKA_MCP_HOST="$(bashio::app.hostname)"
exec python3 /app/run.py
