from __future__ import annotations

import asyncio
import json
import os
import secrets
import shutil
from contextlib import asynccontextmanager
from pathlib import Path

import uvicorn
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, PlainTextResponse
from starlette.routing import Mount, Route, WebSocketRoute
from starlette.staticfiles import StaticFiles
from starlette.websockets import WebSocket, WebSocketDisconnect

DATA = Path("/data")
TOKEN_FILE = DATA / "mcp_bearer_token"
CAPTURE_LOG = DATA / "capture.log"
capture_process: asyncio.subprocess.Process | None = None


def get_token() -> str:
    DATA.mkdir(mode=0o700, parents=True, exist_ok=True)
    if not TOKEN_FILE.exists():
        TOKEN_FILE.write_text(secrets.token_urlsafe(40), encoding="ascii")
        TOKEN_FILE.chmod(0o600)
    return TOKEN_FILE.read_text(encoding="ascii").strip()


async def auth_middleware(scope, receive, send):
    if scope["type"] == "http" and scope.get("path", "").startswith("/mcp"):
        headers = dict(scope.get("headers", []))
        supplied = headers.get(b"authorization", b"").decode("latin1")
        expected = "Bearer " + get_token()
        if not secrets.compare_digest(supplied, expected):
            body = b'{"error":"unauthorized"}'
            await send({"type": "http.response.start", "status": 401,
                        "headers": [(b"content-type", b"application/json"),
                                    (b"content-length", str(len(body)).encode())]})
            await send({"type": "http.response.body", "body": body})
            return
    await app(scope, receive, send)


async def panel(_: Request):
    token = get_token()
    global capture_process
    active = capture_process is not None and capture_process.returncode is None
    log = CAPTURE_LOG.read_text(errors="replace")[-4000:] if CAPTURE_LOG.exists() else ""
    escaped_log = json.dumps(log, ensure_ascii=False)
    return HTMLResponse(f"""<!doctype html><meta charset=utf-8>
<meta name=viewport content="width=device-width,initial-scale=1"><title>Pyaterochka MCP</title>
<style>body{{font:16px system-ui;max-width:760px;margin:2em auto;padding:0 1em}}code,pre{{background:#eee;padding:.5em;overflow-wrap:anywhere}}button{{padding:.7em 1em}}iframe{{width:100%;height:520px;border:1px solid #aaa}}</style>
<h2>Pyaterochka MCP</h2><p>Сначала откройте окно ниже, войдите на 5ka.ru через X5ID и выберите адрес.
Введите SMS-код только в официальном окне 5ka.ru. Не переходите к оплате.</p>
<iframe src="vnc.html?autoconnect=1&resize=remote&path=websockify"></iframe>
<p><button onclick="fetch('capture/start',{{method:'POST'}}).then(r=>r.text()).then(alert)">Открыть 5ka.ru для входа</button>
<button onclick="fetch('capture/status').then(r=>r.text()).then(alert)">Статус входа</button></p>
<h3>Подключение Quasar Bridge</h3><p>URL: <code>http://АДРЕС_HOME_ASSISTANT:8765/mcp</code></p>
<p>Bearer token (секрет): <code>{token}</code></p>
<p>Статус MCP: <a href="healthz">healthz</a></p><pre id=log></pre>
<script>document.getElementById('log').textContent={escaped_log};</script>""")


async def health(_: Request):
    from pyaterochka_mcp.config import load_config
    config = load_config()
    return JSONResponse({"ok": True, "session_captured": config.has_browser_session(),
                         "store_selected": bool(config.store_id)})


async def start_capture(_: Request):
    global capture_process
    if capture_process is not None and capture_process.returncode is None:
        return PlainTextResponse("Окно уже открыто.")
    DATA.mkdir(mode=0o700, parents=True, exist_ok=True)
    log_file = CAPTURE_LOG.open("a", encoding="utf-8")
    capture_process = await asyncio.create_subprocess_exec(
        "pyaterochka-capture", stdout=log_file, stderr=log_file,
        env={**os.environ, "PYATEROCHKA_CHROMIUM_EXECUTABLE":
             shutil.which("chromium-browser") or shutil.which("chromium") or "chromium"},
    )
    return PlainTextResponse("Окно 5ka.ru открывается. Введите телефон и SMS-код в окне выше.")


async def capture_status(_: Request):
    from pyaterochka_mcp.config import load_config
    config = load_config()
    status = "Сессия и магазин захвачены." if config.has_browser_session() and config.store_id else "Ожидается вход и выбор магазина."
    return PlainTextResponse(status)


async def lifespan(_: Starlette):
    proc = await asyncio.create_subprocess_exec(
        "Xvfb", ":0", "-screen", "0", "1280x900x24", "-ac")
    os.environ["DISPLAY"] = ":0"
    os.environ["PYATEROCHKA_CDP_URL"] = "http://127.0.0.1:9222"
    vnc = await asyncio.create_subprocess_exec(
        "x11vnc", "-display", ":0", "-forever", "-shared", "-nopw", "-listen", "127.0.0.1", "-rfbport", "5900")
    ingress_config = uvicorn.Config(ingress_app, host="0.0.0.0", port=8099, log_level="warning")
    ingress_server = uvicorn.Server(ingress_config)
    ingress_task = asyncio.create_task(ingress_server.serve())
    try:
        async with mcp_app.router.lifespan_context(mcp_app):
            yield
    finally:
        ingress_server.should_exit = True
        await ingress_task
        for child in (vnc, proc):
            child.terminate()
        await asyncio.gather(vnc.wait(), proc.wait(), return_exceptions=True)


from pyaterochka_mcp.server import mcp

mcp_app = mcp.streamable_http_app(path="/mcp")
app = Starlette(routes=[Mount("/", app=mcp_app)], lifespan=lifespan)


async def websocket_proxy(websocket: WebSocket):
    await websocket.accept()
    try:
        reader, writer = await asyncio.open_connection("127.0.0.1", 5900)
        async def browser_to_vnc():
            while True:
                message = await websocket.receive()
                if message["type"] == "websocket.disconnect":
                    return
                data = message.get("bytes")
                if data:
                    writer.write(data)
                    await writer.drain()
        async def vnc_to_browser():
            while chunk := await reader.read(65536):
                await websocket.send_bytes(chunk)
        tasks = [asyncio.create_task(browser_to_vnc()), asyncio.create_task(vnc_to_browser())]
        done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for task in pending:
            task.cancel()
        writer.close()
        await writer.wait_closed()
    except (OSError, WebSocketDisconnect):
        await websocket.close()


ingress_app = Starlette(routes=[
    Route("/panel", panel), Route("/", panel),
    Route("/healthz", health),
    Route("/capture/start", start_capture, methods=["POST"]),
    Route("/capture/status", capture_status),
    WebSocketRoute("/websockify", websocket_proxy),
    Mount("/", StaticFiles(directory="/usr/share/novnc", html=True), name="novnc"),
])

if __name__ == "__main__":
    get_token()
    uvicorn.run(auth_middleware, host="0.0.0.0", port=8765, lifespan="on")
