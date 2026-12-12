"""Own a dedicated Chromium profile and drive its 5ka.ru tab over local CDP."""

import asyncio
from base64 import b64decode
from contextlib import suppress
import json
import logging
import os
from pathlib import Path
import re
import shutil
from urllib.parse import quote

import httpx
from websockets.asyncio.client import connect
from websockets.exceptions import WebSocketException

from pyaterochka_mcp.errors import PyaterochkaApiError, PyaterochkaConfigError
from pyaterochka_mcp.security import allowed_5ka_url

SITE = "https://5ka.ru/"
CDP = "http://127.0.0.1:9222"
VNC_PORT = 5900
X_SOCKET = Path("/tmp/.X11-unix/X99")
MAX_BODY = 2_000_000
NATIVE_ORIGIN = "http://pyaterochka-mcp"
LOGGER = logging.getLogger(__name__)
FETCH_SCRIPT = Path(__file__).with_name("fetch.js").read_text(encoding="utf-8")


class ChromeError(PyaterochkaConfigError):
    """A safe-to-display browser failure."""


async def cdp(websocket, command_id, method, params=None):
    await websocket.send(json.dumps({"id": command_id, "method": method, "params": params or {}}))
    while True:
        message = json.loads(await websocket.recv())
        if message.get("id") == command_id:
            if "error" in message:
                raise ChromeError("Chromium could not run the requested page operation.")
            return message["result"]


class Chrome:
    def __init__(self):
        self.started = False
        self.tab_ready = False
        self.signed_in = None
        self._processes = []
        self._open_lock = asyncio.Lock()
        self._http = httpx.AsyncClient(base_url=CDP, timeout=2, trust_env=False)

    def status(self):
        return {
            "browser_running": self.started,
            "browser_tab_ready": self.tab_ready,
            "browser_signed_in": self.signed_in,
        }

    async def _spawn(self, *args):
        prefix = ("su-exec", "browser") if os.getuid() == 0 else ()
        environment = {
            "PATH": "/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin",
            "DISPLAY": ":99",
            "LANG": "ru_RU.UTF-8",
        }
        if timezone := os.environ.get("TZ"):
            environment["TZ"] = timezone
        process = await asyncio.create_subprocess_exec(
            *prefix, *args, env=environment,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        self._processes.append(process)

    async def _start(self):
        await self._spawn(
            "Xvnc", ":99", "-geometry", "1280x800", "-depth", "24", "-nolisten", "tcp",
            "-localhost", "-rfbport", str(VNC_PORT), "-SecurityTypes", "None", "-AlwaysShared",
        )
        for _ in range(50):
            if X_SOCKET.is_socket():
                break
            if self._processes[0].returncode is not None:
                raise ChromeError("Xvnc exited before opening its display.")
            await asyncio.sleep(0.1)
        else:
            raise ChromeError("Xvnc did not open a display.")
        await self._spawn("openbox")
        await self._spawn(
            shutil.which("chromium") or "chromium-browser",
            "--no-sandbox", "--disable-dev-shm-usage", "--no-first-run",
            "--no-default-browser-check", "--disable-extensions",
            "--accept-lang=ru-RU,ru,en-US,en",
            "--remote-debugging-address=127.0.0.1", "--remote-debugging-port=9222",
            "--user-data-dir=/data/chromium", "--window-size=1280,800", SITE,
        )

    async def _stop(self):
        self.started = self.tab_ready = False
        self.signed_in = None
        for process in reversed(self._processes):
            if process.returncode is None:
                with suppress(ProcessLookupError):
                    process.terminate()
                try:
                    await asyncio.wait_for(process.wait(), 4)
                except TimeoutError:
                    with suppress(ProcessLookupError):
                        process.kill()
                    await process.wait()
        self._processes.clear()

    async def run(self):
        try:
            while True:
                try:
                    await self._start()
                    last_tab = None
                    next_session_check = 0
                    loop = asyncio.get_running_loop()
                    while all(process.returncode is None for process in self._processes):
                        with suppress(ChromeError):
                            tabs = await self._targets()
                            tab = tabs[0] if tabs else None
                            if tab and (tab != last_tab or loop.time() >= next_session_check):
                                await self.refresh_session(tab)
                                next_session_check = loop.time() + 30
                            last_tab = tab
                        await asyncio.sleep(3)
                    LOGGER.warning("Процесс браузера или дисплея завершился, перезапускаю.")
                except (ChromeError, OSError) as exc:
                    LOGGER.warning("Не удалось запустить Chromium (%s).", type(exc).__name__)
                finally:
                    await self._stop()
                await asyncio.sleep(3)
        finally:
            await self._http.aclose()

    async def _targets(self):
        try:
            response = await self._http.get("/json/list")
            response.raise_for_status()
            targets = response.json()
        except (httpx.HTTPError, ValueError):
            self.started = self.tab_ready = False
            self.signed_in = None
            raise ChromeError("The Chromium process is starting or unavailable.") from None
        self.started = True
        tabs = [
            target["id"] for target in targets
            if target.get("type") == "page" and target.get("url", "").startswith(SITE)
            and re.fullmatch(r"[a-fA-F0-9]+", target.get("id", ""))
        ]
        self.tab_ready = bool(tabs)
        if not self.tab_ready:
            self.signed_in = None
        return tabs

    async def refresh_session(self, tab=None):
        if tab is None:
            tabs = await self._targets()
            if not tabs:
                return
            tab = tabs[0]
        result = await self._evaluate(tab, {}, timeout=8)
        self.signed_in = result.get("signed_in")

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
                raise ChromeError("Chromium could not open 5ka.ru.") from None
        return self.status()

    async def fetch(self, url, method, headers, body):
        if not isinstance(url, str) or not allowed_5ka_url(url):
            raise ChromeError("Chromium accepts only HTTPS requests to the 5ka.ru API.")
        target = httpx.URL(url)
        if not target.path.startswith("/api/"):
            raise ChromeError("Chromium accepts only HTTPS requests to the 5ka.ru API.")
        auth_route = target.path.lower().startswith(("/api/authv2/", "/api/auth/"))
        if target.host == "5ka.ru" and auth_route:
            raise ChromeError("Chromium handles the X5 ID session internally.")
        allowed = {"accept", "content-type"}
        if target.host == "5d.5ka.ru":
            allowed.add("x-session-id")
        headers = {
            key.lower(): value for key, value in headers.items()
            if key.lower() in allowed and isinstance(value, str)
        }
        tabs = await self._targets()
        if not tabs:
            return {"error": "no_tab"}
        args = {"url": url, "method": method, "headers": headers, "body": body, "limit": MAX_BODY}
        return await self._evaluate(tabs[0], args, timeout=22)

    async def _evaluate(self, tab, args, *, timeout):
        try:
            async with asyncio.timeout(timeout), connect(
                f"ws://127.0.0.1:9222/devtools/page/{tab}",
                proxy=None, max_size=3_000_000, close_timeout=1,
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
        except (ChromeError, KeyError, OSError, TimeoutError, ValueError, WebSocketException):
            return {"error": "fetch"}


class ChromeTransport(httpx.AsyncBaseTransport):
    def __init__(self, browser):
        self.browser = browser

    async def handle_async_request(self, request):
        result = await self.browser.fetch(
            str(request.url), request.method, request.headers,
            (await request.aread()).decode("utf-8") or None,
        )
        if result.get("error") == "no_tab":
            raise ChromeError("Open 5ka.ru in the Home Assistant add-on browser.")
        if result.get("error") == "too_large":
            raise PyaterochkaApiError("The 5ka.ru response exceeded the size limit.")
        if result.get("error"):
            raise httpx.ReadError("Chromium could not complete the request.", request=request)
        return httpx.Response(
            result["status"], content=b64decode(result["body"]), headers=result["headers"],
        )


async def forward_to_core(browser, url, key):
    """Serve the existing native integration through the same local browser."""
    async def perform(websocket, message):
        try:
            result = await browser.fetch(
                message["url"], message["method"], message["headers"], message.get("body"),
            )
        except (ChromeError, KeyError, TypeError, ValueError):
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
