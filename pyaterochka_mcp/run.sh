#!/usr/bin/with-contenv bashio

if ! /app/options.sh clear-network; then
    bashio::log.warning "Не удалось очистить сохранённый проброс портов."
fi
exec python3 /app/run.py
