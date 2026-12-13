from __future__ import annotations

import asyncio
import json
import logging
import os
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from secrets import compare_digest, token_urlsafe
from tempfile import NamedTemporaryFile
from urllib.parse import urlsplit, urlunsplit

import uvicorn
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse
from starlette.routing import Route

from browser import BrowserError, BrowserTransport, Chromium, forward_to_core
from hass_mcp import HA_PATH, build_ha_mcp
from pyaterochka_mcp import server

INGRESS_PORT = int(os.environ.get("INGRESS_PORT", "8099"))
MCP_HOST = os.environ.get("PYATEROCHKA_MCP_HOST", "127.0.0.1")
MCP_TOKEN_PATH = Path("/data/mcp_token")
LOGGER = logging.getLogger("pyaterochka_mcp_ha")
INGRESS_ADDRESS = "172.30.32.2"


def load_options() -> dict:
    try:
        return json.loads(Path("/data/options.json").read_text())
    except FileNotFoundError:
        return {}
    except ValueError:
        LOGGER.warning("Проверь настройки аддона.")
        return {}


OPTIONS = load_options()
BROWSER = Chromium(
    OPTIONS.get("chromium_host", "49e24ccc-chromium"),
    OPTIONS.get("chromium_port", 9222),
)


def load_mcp_token() -> str:
    try:
        return MCP_TOKEN_PATH.read_text().strip()
    except FileNotFoundError:
        token = token_urlsafe(32)
        with NamedTemporaryFile(mode="w", dir=MCP_TOKEN_PATH.parent, delete=False) as file:
            file.write(token)
            temporary = Path(file.name)
        temporary.replace(MCP_TOKEN_PATH)
        return token


@server.mcp.tool(annotations=server.LOCAL_READ_ONLY)
async def pyaterochka_browser_status() -> dict:
    """Check the connection to Chromium and its 5ka.ru tab."""
    return {"ok": True, **await BROWSER.check()}


@server.mcp.tool(annotations=server.IDEMPOTENT_WRITE)
async def pyaterochka_open_browser() -> dict:
    """Open or focus the fixed 5ka.ru page in the separate Chromium app."""
    try:
        return {"ok": True, **await BROWSER.open_tab()}
    except BrowserError as exc:
        return {"ok": False, "error": str(exc)}


async def panel(_: Request):
    return FileResponse(Path(__file__).with_name("panel.html"), headers={"Cache-Control": "no-store"})


async def health(_: Request):
    return JSONResponse({"ok": True, **await BROWSER.check()}, headers={"Cache-Control": "no-store"})


async def announce_ha_mcp(token: str) -> None:
    config = json.dumps({
        "url": f"http://{MCP_HOST}:{INGRESS_PORT}{HA_PATH}",
        "token": token,
    }).encode()
    while True:
        process = await asyncio.create_subprocess_exec(
            "/app/discover.sh", stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
        )
        try:
            await asyncio.wait_for(process.communicate(config), timeout=10)
            if process.returncode == 0:
                LOGGER.info("MCP Пятёрочки объявлен в Home Assistant.")
                return
        except TimeoutError:
            pass
        finally:
            if process.returncode is None:
                with suppress(ProcessLookupError):
                    process.kill()
                await process.wait()
        LOGGER.warning("Не удалось объявить MCP в Supervisor. Повтор через 15 секунд.")
        await asyncio.sleep(15)


def native_bridge_options() -> tuple[str, str] | None:
    try:
        key = OPTIONS.get("home_assistant_bridge_key")
        if not key:
            return None
        url = urlsplit(OPTIONS["home_assistant_url"])
        if url.scheme not in {"http", "https"} or not url.hostname or url.username or url.password:
            raise ValueError
        if url.scheme == "http" and url.hostname != "homeassistant":
            raise ValueError
        scheme = "wss" if url.scheme == "https" else "ws"
        return urlunsplit((scheme, url.netloc, "/api/pyaterochka/chrome", "", "")), key
    except (ValueError, KeyError, TypeError):
        LOGGER.warning("Проверь адрес Home Assistant в настройках аддона.")
        return None


@asynccontextmanager
async def lifespan(application: Starlette):
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    server.set_browser_transport(lambda: BrowserTransport(BROWSER), BROWSER.status)
    application.state.mcp_token = load_mcp_token()
    try:
        async with ha_app.router.lifespan_context(ha_app), asyncio.TaskGroup() as work:
            tasks = [
                work.create_task(BROWSER.run()),
                work.create_task(announce_ha_mcp(application.state.mcp_token)),
            ]
            if settings := native_bridge_options():
                tasks.append(work.create_task(forward_to_core(BROWSER, *settings)))
            try:
                yield
            finally:
                for task in tasks:
                    task.cancel()
    finally:
        server.set_browser_transport(None, None)


class RequireIngress:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http" and scope["path"] == HA_PATH:
            token = scope["app"].state.mcp_token
            supplied = dict(scope["headers"]).get(b"authorization", b"")
            if not compare_digest(supplied, f"Bearer {token}".encode()):
                await JSONResponse({"error": "MCP authorization required"}, status_code=401)(
                    scope, receive, send,
                )
                return
        elif scope["type"] in {"http", "websocket"}:
            peer = scope.get("client")
            if peer is None or peer[0] != INGRESS_ADDRESS:
                if scope["type"] == "websocket":
                    await send({"type": "websocket.close", "code": 1008})
                else:
                    await JSONResponse({"error": "Home Assistant Ingress required"}, status_code=403)(
                        scope, receive, send,
                    )
                return
        await self.app(scope, receive, send)


ha_app = build_ha_mcp(MCP_HOST, INGRESS_PORT).streamable_http_app()
app = Starlette(routes=[
    *ha_app.routes,
    Route("/", panel),
    Route("/healthz", health),
], lifespan=lifespan)
app.add_middleware(RequireIngress)

if __name__ == "__main__":
    uvicorn.run(app, host="0.0.0.0", port=INGRESS_PORT, lifespan="on", proxy_headers=False)
