# Vendored MCP source

`upstream/` contains source from [`shi-kirill/pyaterochka-mcp`](https://github.com/shi-kirill/pyaterochka-mcp), pinned at commit `91a5db429966289b0c1409d65113dc703e1d31cf` (tag `v0.6.0a6`). The upstream MIT license and notices remain in that directory.

The add-on builds from this checked-in source tree. Its integration with Home Assistant is in `app/`; `app/x5_auth.py` implements the X5 ID OAuth phone/SMS flow. Browser, VNC, HAR capture/import, and manual session capture components have been removed from the vendored runtime.
