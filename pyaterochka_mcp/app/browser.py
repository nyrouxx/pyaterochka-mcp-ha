"""Send 5ka.ru requests through a separate Chromium add-on over CDP."""

import asyncio
from base64 import b64decode
from contextlib import suppress
import json
from ipaddress import ip_address
from pathlib import Path
import re
from urllib.parse import quote

import httpx
from websockets.asyncio.client import connect
from websockets.exceptions import WebSocketException

from pyaterochka_mcp.errors import PyaterochkaApiError, PyaterochkaConfigError
from pyaterochka_mcp.security import allowed_5ka_url

SITE = "https://5ka.ru/"
MAX_BODY = 2_000_000
NATIVE_ORIGIN = "http://pyaterochka-mcp"
FETCH_SCRIPT = Path(__file__).with_name("fetch.js").read_text(encoding="utf-8")


class BrowserError(PyaterochkaConfigError):
    """A safe-to-display browser failure."""


async def cdp(websocket, command_id, method, params=None):
    await websocket.send(json.dumps({"id": command_id, "method": method, "params": params or {}}))
    while True:
        message = json.loads(await websocket.recv())
        if message.get("id") == command_id:
            if "error" in message:
                raise BrowserError("Chromium could not run the requested page operation.")
            return message["result"]


class Chromium:
    name = "Chromium"

    def __init__(self, host: str, port: int):
        host = host.strip()
        try:
            address = ip_address(host)
        except ValueError:
            if not re.fullmatch(r"[a-zA-Z0-9](?:[a-zA-Z0-9.-]*[a-zA-Z0-9])?", host):
                raise ValueError("chromium_host must be a hostname or IP address.") from None
            authority = host
        else:
            authority = f"[{host}]" if address.version == 6 else host
        if type(port) is not int or not 1 <= port <= 65535:
            raise ValueError("chromium_port must be an integer from 1 to 65535.")

        self.started = False
        self.tab_ready = False
        self._open_lock = asyncio.Lock()
        self._host = host
        self._cdp_authority = f"localhost:{port}"
        self._http = httpx.AsyncClient(
            base_url=f"http://{authority}:{port}", timeout=4, trust_env=False,
            # CDP accepts a localhost or IP Host header, while TCP connects to the configured app.
            headers={"Host": self._cdp_authority},
        )

    def status(self):
        return {
            "browser_engine": "chromium",
            "browser_running": self.started,
            "browser_tab_ready": self.tab_ready,
        }

    async def run(self):
        try:
            while True:
                await self.check()
                await asyncio.sleep(5)
        finally:
            self.started = self.tab_ready = False
            await self._http.aclose()

    async def check(self):
        with suppress(BrowserError):
            await self._targets()
        return self.status()

    async def _targets(self):
        try:
            response = await self._http.get("/json/list")
            response.raise_for_status()
            targets = response.json()
            if not isinstance(targets, list):
                raise ValueError("Expected a list of Chromium targets.")
        except (httpx.HTTPError, ValueError):
            self.started = self.tab_ready = False
            raise BrowserError("Chromium CDP is unavailable. Check the host and port in the add-on configuration.") from None
        tabs = [
            target["id"] for target in targets
            if isinstance(target, dict) and target.get("type") == "page"
            and isinstance(target.get("url"), str) and target["url"].startswith(SITE)
            and isinstance(target.get("id"), str) and re.fullmatch(r"[a-fA-F0-9]+", target["id"])
        ]
        self.started = True
        self.tab_ready = bool(tabs)
        return tabs

    async def open_tab(self):
        async with self._open_lock:
            tabs = await self._targets()
            try:
                if tabs:
                    response = await self._http.get(f"/json/activate/{tabs[0]}")
                else:
                    response = await self._http.put("/json/new?" + quote(SITE, safe=":/"))
                response.raise_for_status()
            except httpx.HTTPError:
                raise BrowserError(f"{self.name} could not open 5ka.ru.") from None
        return self.status()

    async def fetch(self, url, method, headers, body):
        if not isinstance(url, str) or not allowed_5ka_url(url):
            raise BrowserError("The browser accepts only HTTPS requests to the 5ka.ru API.")
        target = httpx.URL(url)
        if not target.path.startswith("/api/"):
            raise BrowserError("The browser accepts only HTTPS requests to the 5ka.ru API.")
        if target.path.lower().split("/")[2] in {"authv2", "auth"}:
            raise BrowserError("This 5ka.ru API route is outside the shopping API.")
        headers = {
            key.lower(): value for key, value in headers.items()
            if key.lower() in {"accept", "content-type"} and isinstance(value, str)
        }
        tabs = await self._targets()
        if not tabs:
            return {"error": "no_tab"}
        args = {"url": url, "method": method, "headers": headers, "body": body, "limit": MAX_BODY}
        try:
            async with asyncio.timeout(22):
                return await self._run_script(tabs[0], args)
        except (BrowserError, KeyError, OSError, TimeoutError, TypeError, ValueError, WebSocketException):
            return {"error": "fetch"}

    async def _run_script(self, tab, args):
        async with connect(
            f"ws://{self._cdp_authority}/devtools/page/{tab}",
            host=self._host, proxy=None, open_timeout=5, close_timeout=1, max_size=3_000_000,
        ) as websocket:
            tree = await cdp(websocket, 1, "Page.getFrameTree")
            world = await cdp(websocket, 2, "Page.createIsolatedWorld", {
                "frameId": tree["frameTree"]["frame"]["id"],
                "worldName": "pyaterochka",
            })
            evaluation = await cdp(websocket, 3, "Runtime.evaluate", {
                "expression": f"({FETCH_SCRIPT})({json.dumps(args)})",
                "contextId": world["executionContextId"],
                "awaitPromise": True,
                "returnByValue": True,
            })
            return evaluation["result"]["value"]


class BrowserTransport(httpx.AsyncBaseTransport):
    def __init__(self, browser):
        self.browser = browser

    async def handle_async_request(self, request):
        result = await self.browser.fetch(
            str(request.url), request.method, request.headers,
            (await request.aread()).decode("utf-8") or None,
        )
        if result.get("error") == "no_tab":
            raise BrowserError("Open 5ka.ru in Chromium with pyaterochka_open_browser.")
        if result.get("error") == "too_large":
            raise PyaterochkaApiError("The 5ka.ru response exceeded the size limit.")
        if result.get("error"):
            raise httpx.ReadError(f"{self.browser.name} could not complete the request.", request=request)
        return httpx.Response(
            result["status"], content=b64decode(result["body"]), headers=result["headers"],
        )


async def forward_to_core(browser, url, key):
    """Serve the existing native integration through the same Chromium app."""
    async def perform(websocket, message):
        try:
            result = await browser.fetch(
                message["url"], message["method"], message["headers"], message.get("body"),
            )
        except (BrowserError, KeyError, TypeError, ValueError):
            result = {"error": "fetch"}
        await websocket.send(json.dumps({"type": "response", "id": message["id"], **result}))

    async def report(websocket):
        while True:
            await websocket.send(json.dumps({"type": "status", "tab": browser.tab_ready}))
            await asyncio.sleep(3)

    while True:
        try:
            async with connect(
                url, subprotocols=["pyaterochka", key], origin=NATIVE_ORIGIN,
                proxy=None, open_timeout=5,
            ) as websocket:
                async with asyncio.TaskGroup() as work:
                    status_task = work.create_task(report(websocket))
                    try:
                        async for data in websocket:
                            message = json.loads(data)
                            if message.get("type") == "request":
                                work.create_task(perform(websocket, message))
                    finally:
                        status_task.cancel()
        except (ExceptionGroup, OSError, TimeoutError, ValueError, WebSocketException):
            pass
        await asyncio.sleep(5)
