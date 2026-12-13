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
from starlette.routing import Mount, Route, WebSocketRoute
from starlette.staticfiles import StaticFiles
from starlette.websockets import WebSocket, WebSocketDisconnect, WebSocketState

from browser import BrowserError, BrowserTransport, VNC_PORT, forward_to_core
from chrome import Chrome
from firefox import Firefox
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
BROWSER = Firefox() if OPTIONS.get("browser_engine") == "firefox" else Chrome()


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
    """Check the selected browser and its 5ka.ru tab on Home Assistant."""
    return {"ok": True, **BROWSER.status()}


@server.mcp.tool(annotations=server.IDEMPOTENT_WRITE)
async def pyaterochka_open_browser() -> dict:
    """Open or focus the fixed 5ka.ru page in the add-on browser."""
    try:
        return {"ok": True, **await BROWSER.open_tab()}
    except BrowserError as exc:
        return {"ok": False, "error": str(exc)}


async def panel(_: Request):
    return FileResponse(Path(__file__).with_name("panel.html"), headers={"Cache-Control": "no-store"})


async def health(_: Request):
    with suppress(BrowserError):
        await BROWSER.refresh_session()
    return JSONResponse({"ok": True, **BROWSER.status()}, headers={"Cache-Control": "no-store"})


async def browser_panel(_: Request):
    return FileResponse(Path(__file__).with_name("browser.html"), headers={"Cache-Control": "no-store"})


async def display(websocket: WebSocket):
    try:
        reader, writer = await asyncio.open_connection("127.0.0.1", VNC_PORT)
    except OSError:
        await websocket.close(code=1013)
        return
    try:
        protocols = websocket.scope["subprotocols"]
        await websocket.accept(subprotocol="binary" if "binary" in protocols else None)

        async def send_display():
            while data := await reader.read(65_536):
                await websocket.send_bytes(data)

        async def receive_input():
            async for data in websocket.iter_bytes():
                writer.write(data)
                await writer.drain()

        tasks = [asyncio.create_task(fn()) for fn in (send_display, receive_input)]
        try:
            await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            if websocket.client_state is not WebSocketState.DISCONNECTED:
                await websocket.close(code=1012)
    except WebSocketDisconnect:
        pass
    finally:
        writer.close()
        with suppress(OSError):
            await writer.wait_closed()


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
    Route("/browser", browser_panel),
    WebSocketRoute("/display", display),
    Mount("/novnc", app=StaticFiles(directory="/usr/share/novnc", check_dir=False)),
], lifespan=lifespan)
app.add_middleware(RequireIngress)

if __name__ == "__main__":
    uvicorn.run(app, host="0.0.0.0", port=INGRESS_PORT, lifespan="on", proxy_headers=False)
