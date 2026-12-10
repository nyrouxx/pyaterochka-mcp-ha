#!/usr/bin/with-contenv bashio

config="$(cat)"
bashio::discovery "mcp" "${config}" >/dev/null
