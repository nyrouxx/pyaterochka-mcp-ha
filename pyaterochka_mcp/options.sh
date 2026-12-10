#!/usr/bin/with-contenv bashio
set -eo pipefail

info="$(bashio::api.supervisor GET /addons/self/info false 2>/dev/null)"
case "${1:-}" in
  clear-network)
    if jq -e '.network != null' <<<"${info}" >/dev/null; then
      bashio::api.supervisor POST /addons/self/options '{"network":null}' >/dev/null 2>&1
    fi
    ;;
  save-session)
    patch="$(cat)"
    payload="$(printf '%s\n%s\n' "${info}" "${patch}" | jq -cse '
      .[1] as $patch
      | (.[0].options // {} | delpaths($patch | keys | map([.])))
        + ($patch | with_entries(select(.value != null)))
      | {options: .}
    ')"
    bashio::api.supervisor POST /addons/self/options "${payload}" >/dev/null 2>&1
    ;;
  *) exit 2 ;;
esac
