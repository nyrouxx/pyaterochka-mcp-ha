"""Send 5ka API calls through the authenticated Chromium tab in Home Assistant.

The upstream macOS bridge used Apple Events and only worked with a desktop
Chrome session. This bridge talks to the add-on's loopback-only Chromium CDP
endpoint. It never accepts arbitrary URLs: requests remain restricted to HTTPS
5ka.ru API routes.
"""

from __future__ import annotations

import asyncio
import json
import os
from dataclasses import dataclass
from typing import Any, Callable
from urllib.request import urlopen

from websockets.asyncio.client import ClientConnection, connect

from .security import allowed_5ka_url

MAX_BODY_BYTES = 2_100_000
CDP_MAX_MESSAGE_BYTES = 5_000_000
FORBIDDEN_BROWSER_HEADERS = {
    "accept-encoding",
    "connection",
    "content-length",
    "cookie",
    "host",
    "origin",
    "referer",
    "user-agent",
}


class BrowserBridgeError(RuntimeError):
    """A safe-to-display Chromium bridge failure."""


@dataclass(frozen=True)
class BrowserResponse:
    status_code: int
    content: bytes

    def json(self) -> Any:
        return json.loads(self.content)


def _safe_headers(headers: dict[str, str], *, has_body: bool) -> dict[str, str]:
    result = {
        str(name): str(value)
        for name, value in headers.items()
        if name.lower() not in FORBIDDEN_BROWSER_HEADERS
        and not name.lower().startswith("sec-")
    }
    if has_body and not any(name.lower() == "content-type" for name in result):
        result["Content-Type"] = "application/json"
    return result


def _read_targets() -> list[dict[str, Any]]:
    endpoint = os.environ.get("PYATEROCHKA_CDP_URL", "http://127.0.0.1:9222")
    try:
        with urlopen(f"{endpoint.rstrip('/')}/json/list", timeout=2) as response:
            value = json.loads(response.read())
    except Exception as exc:  # noqa: BLE001
        raise BrowserBridgeError(
            "Start the 5ka browser from the Home Assistant add-on panel."
        ) from exc
    return value if isinstance(value, list) else []


async def find_page_target() -> dict[str, Any]:
    targets = await asyncio.to_thread(_read_targets)
    pages = [
        target
        for target in targets
        if target.get("type") == "page" and target.get("webSocketDebuggerUrl")
    ]
    target = next(
        (page for page in pages if str(page.get("url", "")).startswith("https://5ka.ru/")),
        pages[0] if pages else None,
    )
    if target is None:
        raise BrowserBridgeError(
            "Start the 5ka browser from the Home Assistant add-on panel."
        )
    return target


EventHandler = Callable[[str, dict[str, Any]], Any]
_SHARED_SESSION: CDPSession | None = None


def set_shared_session(session: CDPSession | None) -> None:
    """Use the add-on's existing CDP connection for capture and API calls."""
    global _SHARED_SESSION
    _SHARED_SESSION = session


class CDPSession:
    """Small asynchronous Chrome DevTools Protocol connection."""

    def __init__(self, socket_url: str, event_handler: EventHandler | None = None):
        self.socket_url = socket_url
        self.event_handler = event_handler
        self.websocket: ClientConnection | None = None
        self.reader_task: asyncio.Task[None] | None = None
        self.pending: dict[int, asyncio.Future[dict[str, Any]]] = {}
        self.next_id = 0
        self.send_lock = asyncio.Lock()

    async def connect(self) -> CDPSession:
        try:
            self.websocket = await connect(
                self.socket_url,
                max_size=CDP_MAX_MESSAGE_BYTES,
                open_timeout=5,
                close_timeout=2,
            )
        except Exception as exc:  # noqa: BLE001
            raise BrowserBridgeError("Could not connect to the 5ka browser.") from exc
        self.reader_task = asyncio.create_task(self._read_loop())
        return self

    async def _read_loop(self) -> None:
        assert self.websocket is not None
        try:
            async for message in self.websocket:
                try:
                    payload = json.loads(message)
                except (TypeError, json.JSONDecodeError):
                    continue
                message_id = payload.get("id")
                if isinstance(message_id, int):
                    future = self.pending.pop(message_id, None)
                    if future is not None and not future.done():
                        future.set_result(payload)
                    continue
                method = payload.get("method")
                params = payload.get("params")
                if (
                    isinstance(method, str)
                    and isinstance(params, dict)
                    and self.event_handler is not None
                ):
                    try:
                        result = self.event_handler(method, params)
                        if asyncio.iscoroutine(result):
                            asyncio.create_task(result)
                    except Exception:  # noqa: BLE001
                        continue
        except Exception:  # noqa: BLE001
            pass
        finally:
            for future in self.pending.values():
                if not future.done():
                    future.set_exception(BrowserBridgeError("Browser connection closed."))
            self.pending.clear()

    async def command(
        self, method: str, params: dict[str, Any] | None = None, *, timeout: float = 25
    ) -> dict[str, Any]:
        if self.websocket is None:
            raise BrowserBridgeError("Browser connection is not open.")
        self.next_id += 1
        message_id = self.next_id
        future: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        self.pending[message_id] = future
        message = {"id": message_id, "method": method, "params": params or {}}
        try:
            async with self.send_lock:
                await self.websocket.send(json.dumps(message, separators=(",", ":")))
            result = await asyncio.wait_for(future, timeout=timeout)
        except Exception as exc:  # noqa: BLE001
            self.pending.pop(message_id, None)
            if isinstance(exc, BrowserBridgeError):
                raise
            raise BrowserBridgeError("The 5ka browser did not answer in time.") from exc
        if "error" in result:
            raise BrowserBridgeError("The 5ka browser rejected a local command.")
        value = result.get("result")
        return value if isinstance(value, dict) else {}

    async def close(self) -> None:
        if self.reader_task is not None:
            self.reader_task.cancel()
            try:
                await self.reader_task
            except asyncio.CancelledError:
                pass
            self.reader_task = None
        if self.websocket is not None:
            await self.websocket.close()
            self.websocket = None


async def connect_page(event_handler: EventHandler | None = None) -> CDPSession:
    if _SHARED_SESSION is not None and _SHARED_SESSION.websocket is not None:
        return _SHARED_SESSION
    target = await find_page_target()
    return await CDPSession(target["webSocketDebuggerUrl"], event_handler).connect()


def _evaluate_result(result: dict[str, Any]) -> Any:
    exception = result.get("exceptionDetails")
    if exception:
        raise BrowserBridgeError("The browser could not make the 5ka API request.")
    remote = result.get("result")
    if not isinstance(remote, dict):
        raise BrowserBridgeError("The browser returned an unreadable response.")
    return remote.get("value")


async def _fetch(
    session: CDPSession,
    method: str,
    url: str,
    params: dict[str, Any],
    json_body: Any | None,
    headers: dict[str, str],
) -> BrowserResponse:
    options: dict[str, Any] = {
        "method": method.upper(),
        "headers": _safe_headers(headers, has_body=json_body is not None),
        "credentials": "include",
        "mode": "cors",
        "cache": "no-store",
        "redirect": "error",
    }
    if json_body is not None:
        options["body"] = json.dumps(
            json_body, ensure_ascii=False, separators=(",", ":")
        )
    expression = f"""(async () => {{
      const response = await fetch({json.dumps(url)}, {json.dumps(options, ensure_ascii=True)});
      const body = await response.text();
      return JSON.stringify({{status: response.status, body}});
    }})()"""
    value = _evaluate_result(
        await session.command(
            "Runtime.evaluate",
            {"expression": expression, "awaitPromise": True, "returnByValue": True},
        )
    )
    if not isinstance(value, str):
        raise BrowserBridgeError("The browser returned an unreadable response.")
    try:
        decoded = json.loads(value)
        body = str(decoded.get("body") or "").encode("utf-8")
        status = int(decoded.get("status"))
    except (TypeError, ValueError, json.JSONDecodeError) as exc:
        raise BrowserBridgeError("The browser returned an unreadable response.") from exc
    if len(body) > MAX_BODY_BYTES:
        raise BrowserBridgeError("The 5ka response is too large to expose safely.")
    return BrowserResponse(status, body)


async def _refresh_page(session: CDPSession) -> None:
    await session.command("Page.enable")
    await session.command("Page.reload", {"ignoreCache": True})
    for _ in range(40):
        await asyncio.sleep(0.25)
        try:
            value = _evaluate_result(
                await session.command(
                    "Runtime.evaluate",
                    {"expression": "document.readyState", "returnByValue": True},
                    timeout=3,
                )
            )
        except BrowserBridgeError:
            continue
        if value in {"interactive", "complete"}:
            return


class ChromeBridge:
    """Use a logged-in 5ka Chromium tab for API calls, refreshing safe reads once."""

    def __init__(self, *, timeout: float = 20.0):
        self.timeout = timeout

    async def request(
        self,
        method: str,
        url: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: Any | None = None,
        headers: dict[str, str] | None = None,
    ) -> BrowserResponse:
        if not allowed_5ka_url(url):
            raise BrowserBridgeError(
                "Browser transport refused a request outside the 5ka.ru HTTPS domain."
            )
        from urllib.parse import urlencode

        if params:
            encoded = urlencode(
                [(str(key), value) for key, value in params.items() if value is not None],
                doseq=True,
            )
            if encoded:
                url = f"{url}{'&' if '?' in url else '?'}{encoded}"
        session = await connect_page()
        try:
            try:
                response = await asyncio.wait_for(
                    _fetch(session, method, url, params or {}, json_body, headers or {}),
                    timeout=self.timeout,
                )
            except asyncio.TimeoutError as exc:
                raise BrowserBridgeError("The 5ka browser did not answer in time.") from exc
            if response.status_code in (401, 403) and method.upper() in {"GET", "HEAD"}:
                await _refresh_page(session)
                response = await asyncio.wait_for(
                    _fetch(session, method, url, params or {}, json_body, headers or {}),
                    timeout=self.timeout,
                )
            return response
        finally:
            await session.close()
