# Vendored MCP source

`upstream/` contains source from [`shi-kirill/pyaterochka-mcp`](https://github.com/shi-kirill/pyaterochka-mcp), pinned at commit `91a5db429966289b0c1409d65113dc703e1d31cf` (tag `v0.6.0a6`). The upstream MIT license and notices remain in that directory.

The add-on builds from this checked-in source tree. The Home Assistant application in `app/` supplies the Firefox and Chromium transports and the browser window. MCP requests use the 5ka.ru web session from the selected browser's profile.
