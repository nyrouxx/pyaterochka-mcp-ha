from __future__ import annotations

import asyncio
import json
import logging
import os
from contextlib import asynccontextmanager, suppress
from pathlib import Path

import uvicorn
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse
from starlette.routing import Route

from hass_mcp import HA_PATH, build_ha_mcp
from pyaterochka_mcp.config import Location, load_config, save_config
from x5_auth import apply_session, logout, start_login, status, verify_login
from pyaterochka_mcp import server

INGRESS_PORT = int(os.environ.get("INGRESS_PORT", "8099"))
LOGGER = logging.getLogger("pyaterochka_mcp_ha")


async def panel(_: Request):
    page = Path(__file__).with_name("panel.html").read_text(encoding="utf-8")
    page = page.replace("__SIGNED_IN__", "true" if status()["signed_in"] else "false")
    return HTMLResponse(page)


async def health(_: Request):
    return JSONResponse({"ok": True, **status()})


async def auth_start(request: Request):
    try:
        body = await request.json()
        flow_id = await start_login(str(body.get("phone") or ""))
        return JSONResponse({"ok": True, "flow_id": flow_id, "message": "SMS sent."})
    except (ValueError, KeyError) as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
    except Exception as exc:  # noqa: BLE001
        LOGGER.error("Не удалось начать вход X5 ID (%s)", type(exc).__name__)
        return JSONResponse({"ok": False, "error": "Не удалось связаться с X5 ID."}, status_code=502)


async def auth_verify(request: Request):
    try:
        body = await request.json()
        await verify_login(str(body.get("flow_id") or ""), str(body.get("code") or ""))
        return JSONResponse({"ok": True, **status()})
    except ValueError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
    except Exception as exc:  # noqa: BLE001
        LOGGER.error("Не удалось завершить вход X5 ID (%s)", type(exc).__name__)
        return JSONResponse({"ok": False, "error": "X5 ID не завершил вход. Попробуй запросить новый код."}, status_code=502)


async def auth_logout(_: Request):
    await logout()
    return JSONResponse({"ok": True, **status()})


def migrate_old_capture_config() -> None:
    config = load_config()
    if not (config.headers or config.store_id or config.location.is_set() or config.endpoints or config.saved_addresses):
        return
    # Discard stale manually captured credentials and delivery data from 0.2.x.
    config.headers.clear()
    config.store_id = None
    config.location = Location()
    config.endpoints.clear()
    config.saved_addresses.clear()
    save_config(config)
    LOGGER.info("Удалены старые данные ручной настройки; войдите через X5 ID в панели.")


async def announce_ha_mcp() -> None:
    config = json.dumps({"url": f"http://127.0.0.1:{INGRESS_PORT}{HA_PATH}"}).encode()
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


@asynccontextmanager
async def lifespan(_: Starlette):
    # HTTPX info logs contain complete OAuth URLs, including session parameters.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    server.set_session_provider(apply_session)
    server.set_session_status_provider(lambda: status()["signed_in"])
    migrate_old_capture_config()
    discovery_task = asyncio.create_task(announce_ha_mcp())
    try:
        async with ha_app.router.lifespan_context(ha_app):
            yield
    finally:
        discovery_task.cancel()
        with suppress(asyncio.CancelledError):
            await discovery_task


ha_app = build_ha_mcp("127.0.0.1", INGRESS_PORT).streamable_http_app()
app = Starlette(routes=[
    *ha_app.routes,
    Route("/", panel),
    Route("/healthz", health),
    Route("/auth/start", auth_start, methods=["POST"]),
    Route("/auth/verify", auth_verify, methods=["POST"]),
    Route("/auth/logout", auth_logout, methods=["POST"]),
], lifespan=lifespan)

if __name__ == "__main__":
    uvicorn.run(app, host="0.0.0.0", port=INGRESS_PORT, lifespan="on")
