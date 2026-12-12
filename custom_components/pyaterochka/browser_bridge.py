"""Send shopping requests through the Chromium add-on on Home Assistant."""

from __future__ import annotations

import asyncio
from base64 import b64decode
from collections.abc import Callable
import json
from secrets import compare_digest, token_urlsafe
from typing import Any
from uuid import uuid4

from aiohttp import WSMsgType, web
import httpx2 as httpx
from homeassistant.components.http import HomeAssistantView
from homeassistant.helpers.storage import Store

from .const import DOMAIN
from .errors import PyaterochkaApiError, PyaterochkaConfigError
from .security import MAX_JSON_BYTES, allowed_5ka_url
from .session import DELIVERY_SESSION_HEADERS, is_delivery_api

BRIDGE_KEY = f"{DOMAIN}_chrome"
BRIDGE_PATH = "/api/pyaterochka/chrome"
_PROTOCOL = "pyaterochka"
_ADDON_ORIGIN = "http://pyaterochka-mcp"
_RESPONSE_HEADERS = {"content-type"} | DELIVERY_SESSION_HEADERS
_BROWSER_HEADERS = {
    "accept-encoding", "connection", "content-length", "cookie", "host",
    "origin", "referer", "user-agent",
}


class ChromeUnavailableError(PyaterochkaConfigError):
    """Chrome is disconnected or has no available Pyaterochka tab."""


def chrome_key_store(hass, storage_id: str) -> Store[dict[str, str]]:
    return Store(hass, 1, f"{DOMAIN}.{storage_id}.chrome", private=True, atomic_writes=True)


class ChromeTransport(httpx.AsyncBaseTransport):
    """Send only first-party API requests over the private browser connection."""

    def __init__(self, store: Store[dict[str, str]], key: str) -> None:
        self.store = store
        self.key = key
        self.socket: web.WebSocketResponse | None = None
        self.tab_ready = False
        self.on_ready: Callable[[], None] | None = None
        self.pending: dict[str, asyncio.Future[dict[str, Any]]] = {}
        self.key_lock = asyncio.Lock()

    async def rotate_key(self) -> None:
        async with self.key_lock:
            key = token_urlsafe(32)
            await self.store.async_save({"key": key})
            self.key = key
            await self.aclose()

    async def aclose(self) -> None:
        if self.socket is not None:
            socket = self.socket
            self.disconnect(socket)
            if socket.prepared:
                await socket.close()

    def disconnect(self, socket: web.WebSocketResponse) -> None:
        if self.socket is not socket:
            return
        self.socket = None
        self.tab_ready = False
        for future in self.pending.values():
            if not future.done():
                future.set_exception(httpx.ReadError("The Chrome connection closed."))

    def receive(self, message: dict[str, Any]) -> None:
        if message.get("type") == "status":
            ready = message.get("tab") is True
            became_ready = ready and not self.tab_ready
            self.tab_ready = ready
            if became_ready and self.on_ready is not None:
                self.on_ready()
        elif message.get("type") == "response" and isinstance(message.get("id"), str):
            future = self.pending.get(message["id"])
            if future is not None and not future.done():
                future.set_result(message)

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if not allowed_5ka_url(url) or not request.url.path.startswith("/api/"):
            raise PyaterochkaConfigError("Chrome requires an HTTPS Pyaterochka API URL.")
        socket = self.socket
        if socket is None or socket.closed:
            raise ChromeUnavailableError("Start the Pyaterochka MCP add-on and connect it in its settings.")
        if not self.tab_ready:
            raise ChromeUnavailableError("Open 5ka.ru in Chromium in the Pyaterochka MCP add-on.")

        headers = {
            name: value
            for name, value in request.headers.items()
            if name not in _BROWSER_HEADERS and not name.startswith(("sec-", "proxy-"))
        }
        if not is_delivery_api(request.url):
            for name in DELIVERY_SESSION_HEADERS | {"authorization"}:
                headers.pop(name, None)

        request_id = uuid4().hex
        future = asyncio.get_running_loop().create_future()
        self.pending[request_id] = future
        try:
            async with asyncio.timeout(23):
                await socket.send_json({
                    "type": "request",
                    "id": request_id,
                    "url": url,
                    "method": request.method,
                    "headers": headers,
                    "body": (await request.aread()).decode("utf-8") or None,
                })
                reply = await future
        except (ConnectionError, TimeoutError):
            raise httpx.ReadError("The Chrome request was interrupted.", request=request) from None
        finally:
            self.pending.pop(request_id, None)
            if not future.done():
                future.cancel()
            elif not future.cancelled():
                future.exception()

        if reply.get("error") == "no_tab":
            raise ChromeUnavailableError("Open 5ka.ru in Chromium in the Pyaterochka MCP add-on.")
        if reply.get("error") == "too_large":
            raise PyaterochkaApiError("The Pyaterochka response exceeded the size limit.")
        if reply.get("error") == "fetch":
            raise httpx.ReadError("Chrome could not complete the request.", request=request)
        try:
            status = reply["status"]
            if type(status) is not int or not 200 <= status <= 599:
                raise ValueError
            content = b64decode(reply["body"], validate=True)
            response_headers = {
                name: value for name, value in reply["headers"].items()
                if name in _RESPONSE_HEADERS and isinstance(value, str)
                and len(value) <= 8192 and "\r" not in value and "\n" not in value
            }
        except (AttributeError, KeyError, TypeError, ValueError):
            raise httpx.ReadError("Invalid response from the browser add-on.", request=request) from None
        if len(content) > MAX_JSON_BYTES:
            raise PyaterochkaApiError("The Pyaterochka response exceeded the size limit.")
        return httpx.Response(status, content=content, headers=response_headers)


class ChromeView(HomeAssistantView):
    """Accept connections authenticated by the integration-specific key."""

    url = BRIDGE_PATH
    name = "api:pyaterochka:chrome"
    requires_auth = False

    def __init__(self, hass) -> None:
        self.hass = hass

    async def get(self, request: web.Request) -> web.WebSocketResponse:
        if request.headers.get("Origin") != _ADDON_ORIGIN:
            raise web.HTTPForbidden
        bridge: ChromeTransport | None = self.hass.data.get(BRIDGE_KEY)
        if bridge is None:
            raise web.HTTPServiceUnavailable
        protocols = request.headers.get("Sec-WebSocket-Protocol", "").split(",")
        if (
            len(protocols) != 2 or protocols[0].strip() != _PROTOCOL
            or not compare_digest(bridge.key.encode("ascii"), protocols[1].strip().encode())
        ):
            raise web.HTTPForbidden
        if bridge.socket is not None:
            raise web.HTTPConflict
        socket = web.WebSocketResponse(
            protocols=(_PROTOCOL,), receive_timeout=50, max_msg_size=3_000_000, compress=False,
        )
        if not socket.can_prepare(request).ok:
            raise web.HTTPBadRequest
        bridge.socket = socket
        try:
            await socket.prepare(request)
            if bridge.socket is not socket:
                await socket.close()
                return socket
            async for frame in socket:
                if frame.type is WSMsgType.TEXT:
                    message = json.loads(frame.data)
                    if isinstance(message, dict):
                        bridge.receive(message)
        except (ConnectionError, TimeoutError, ValueError):
            pass
        finally:
            bridge.disconnect(socket)
            if socket.prepared:
                await socket.close()
        return socket
