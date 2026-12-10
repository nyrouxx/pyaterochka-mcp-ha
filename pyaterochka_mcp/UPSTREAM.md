# Vendored MCP source

The `upstream/` directory contains the source of
[`shi-kirill/pyaterochka-mcp`](https://github.com/shi-kirill/pyaterochka-mcp)
at commit `91a5db429966289b0c1409d65113dc703e1d31cf` (tag `v0.6.0a6`). The
upstream MIT license and third-party notices are retained in that directory.

The Home Assistant add-on installs this checked-in source tree during its
container build. It does not fetch the upstream project at build or run time.
`upstream/src/pyaterochka_mcp/browser_bridge.py` is adapted to communicate with
the add-on's local Chromium instance through CDP; other add-on integration code
is under `app/`.
