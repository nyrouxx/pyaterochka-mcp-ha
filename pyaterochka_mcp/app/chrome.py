"""Chromium's local Chrome DevTools Protocol adapter."""

import json
import re
import shutil
from urllib.parse import quote

import httpx
from websockets.asyncio.client import connect

from browser import Browser, BrowserError, FETCH_SCRIPT, SITE


CDP = "http://127.0.0.1:9222"


async def cdp(websocket, command_id, method, params=None):
    await websocket.send(json.dumps({"id": command_id, "method": method, "params": params or {}}))
    while True:
        message = json.loads(await websocket.recv())
        if message.get("id") == command_id:
            if "error" in message:
                raise BrowserError("Chromium could not run the requested page operation.")
            return message["result"]


class Chrome(Browser):
    engine = "chromium"
    name = "Chromium"

    def __init__(self):
        super().__init__()
        self._http = httpx.AsyncClient(base_url=CDP, timeout=2, trust_env=False)

    def command(self):
        return (
            shutil.which("chromium") or "chromium-browser",
            "--no-sandbox", "--disable-dev-shm-usage", "--no-first-run",
            "--no-default-browser-check", "--disable-extensions",
            "--accept-lang=ru-RU,ru,en-US,en",
            "--remote-debugging-address=127.0.0.1", "--remote-debugging-port=9222",
            "--user-data-dir=/data/chromium", "--window-size=1280,800", SITE,
        )

    async def run(self):
        try:
            await super().run()
        finally:
            await self._http.aclose()

    async def _site_tabs(self):
        response = await self._http.get("/json/list")
        response.raise_for_status()
        return [
            target["id"] for target in response.json()
            if target.get("type") == "page" and target.get("url", "").startswith(SITE)
            and re.fullmatch(r"[a-fA-F0-9]+", target.get("id", ""))
        ]

    async def _open_or_activate(self, tab):
        if tab:
            response = await self._http.get(f"/json/activate/{tab}")
        else:
            response = await self._http.put("/json/new?" + quote(SITE, safe=":/"))
        response.raise_for_status()

    async def _run_script(self, tab, args):
        async with connect(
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
