from __future__ import annotations

import asyncio
import json
import logging
import os
import secrets
import subprocess
import tempfile
from contextlib import asynccontextmanager, suppress
from pathlib import Path

import uvicorn
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse
from starlette.routing import Route

from pyaterochka_mcp.config import Location, load_config, save_config
from pyaterochka_mcp.har_import import import_har
from pyaterochka_mcp.server import mcp

from delivery_har import delivery_from_har
from ha_options import SESSION_FIELDS, apply_session_options, read_options, save_session_options
from hass_mcp import HA_PATH, build_ha_mcp

DATA = Path("/data")
TOKEN_FILE = DATA / "mcp_bearer_token"
HA_TOKEN_FILE = DATA / "mcp_ha_bearer_token"
OPTIONS_FILE = DATA / "options.json"
SESSION_OPTIONS_MARKER = DATA / "ha_session_options_enabled"
MCP_PORT = 8765
DISCOVERY_HOST = os.environ.get("PYATEROCHKA_MCP_DISCOVERY_HOST")
MAX_HAR_MIB = 256
MAX_HAR_BYTES = MAX_HAR_MIB * 1024 * 1024
CONFIG_LOCK = asyncio.Lock()
LOGGER = logging.getLogger("pyaterochka_mcp_ha")


def get_token(path: Path = TOKEN_FILE) -> str:
    DATA.mkdir(mode=0o700, parents=True, exist_ok=True)
    if not path.exists():
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        with os.fdopen(fd, "w", encoding="ascii") as file:
            file.write(secrets.token_urlsafe(40))
    return path.read_text(encoding="ascii").strip()


async def auth_middleware(scope, receive, send):
    path = scope.get("path", "").rstrip("/")
    if scope["type"] == "http" and path in ("/mcp", HA_PATH):
        headers = dict(scope.get("headers", []))
        supplied = headers.get(b"authorization", b"")
        token_path = HA_TOKEN_FILE if path == HA_PATH else TOKEN_FILE
        expected = ("Bearer " + get_token(token_path)).encode("ascii")
        if not secrets.compare_digest(supplied, expected):
            body = b'{"error":"unauthorized"}'
            await send({
                "type": "http.response.start",
                "status": 401,
                "headers": [
                    (b"content-type", b"application/json"),
                    (b"content-length", str(len(body)).encode()),
                ],
            })
            await send({"type": "http.response.body", "body": body})
            return
    await app(scope, receive, send)


def _safe_config_summary() -> dict[str, object]:
    config = load_config()
    return {
        "configured": _has_credentials(config) and bool(config.store_id),
        "delivery_configured": config.location.is_set(),
        "transport": config.transport,
        "store_id": config.store_id,
        "headers": sorted(config.headers),
        "cookie_names": sorted(config.cookies),
        "endpoints": sorted(config.endpoints),
    }


def _has_credentials(config) -> bool:
    return bool(config.cookies) or any(
        config.headers.get(name)
        for name in ("authorization", "x-authorization", "x-session-id")
    )


def load_session_options() -> None:
    options = read_options(OPTIONS_FILE)
    if options is None:
        return
    config = load_config()
    if SESSION_OPTIONS_MARKER.exists() or SESSION_FIELDS.intersection(options):
        apply_session_options(config, options)
        save_config(config)
    elif _has_credentials(config):
        save_session_options(config)
    else:
        return
    SESSION_OPTIONS_MARKER.touch(mode=0o600)


async def panel(_: Request):
    summary = _safe_config_summary()
    page = Path(__file__).with_name("panel.html").read_text(encoding="utf-8")
    page = page.replace("__CONFIGURED__", "true" if summary["configured"] else "false")
    page = page.replace("__DELIVERY_CONFIGURED__", "true" if summary["delivery_configured"] else "false")
    page = page.replace("__MAX_HAR_MIB__", str(MAX_HAR_MIB))
    return HTMLResponse(page)


async def import_har_upload(request: Request):
    if request.client is None or request.client.host != "172.30.32.2":
        return JSONResponse({"ok": False, "error": "Открой панель аддона через Home Assistant."}, status_code=403)
    too_large = {"ok": False, "error": f"HAR превышает лимит {MAX_HAR_MIB} МиБ."}
    try:
        if int(request.headers.get("content-length", "0") or 0) > MAX_HAR_BYTES:
            return JSONResponse(too_large, status_code=413)
        with tempfile.TemporaryDirectory(prefix="5ka-") as temp_dir:
            temp_path = Path(temp_dir) / "capture.har"
            received = 0
            with temp_path.open("wb") as stream:
                async for chunk in request.stream():
                    received += len(chunk)
                    if received > MAX_HAR_BYTES:
                        return JSONResponse(too_large, status_code=413)
                    stream.write(chunk)
            async with CONFIG_LOCK:
                existing = load_config()
                previous_store = existing.store_id
                config, report = await asyncio.to_thread(import_har, temp_path, existing=existing)
                api_calls = report.get("observed_5ka_api_calls", 0)
                if api_calls == 0:
                    return JSONResponse({
                        "ok": False,
                        "error": "HAR открылся, но в нём не найдено запросов к API 5ka.ru. Экспортируй HAR with content со страницы 5ka.ru после входа и действий с корзиной.",
                    }, status_code=400)
                config.transport = "http"
                if not _has_credentials(config):
                    return JSONResponse({
                        "ok": False,
                        "error": "HAR прочитан, запросы 5ka.ru есть, но сессионные данные не найдены. Проверь, что был выполнен вход и HAR экспортирован с content.",
                        "observed_5ka_api_calls": api_calls,
                        "captured_header_names": report.get("captured_session_headers", []),
                        "captured_cookie_names": report.get("captured_cookie_names", []),
                    }, status_code=400)
                delivery = await asyncio.to_thread(delivery_from_har, temp_path)
                if delivery is not None:
                    config.store_id, config.location = delivery
                elif config.store_id != previous_store:
                    config.location = Location()
                if not config.store_id:
                    return JSONResponse({
                        "ok": False,
                        "error": "HAR прочитан и сессия найдена, но ID магазина не обнаружен. Выбери адрес/магазин на 5ka.ru и экспортируй новый HAR.",
                        "observed_5ka_api_calls": api_calls,
                        "captured_header_names": report.get("captured_session_headers", []),
                        "captured_cookie_names": report.get("captured_cookie_names", []),
                    }, status_code=400)
                try:
                    await asyncio.to_thread(save_session_options, config)
                except (OSError, subprocess.SubprocessError):
                    LOGGER.warning("Не удалось обновить поля конфигурации через Supervisor.")
                    return JSONResponse({"ok": False, "error": "Home Assistant не сохранил поля конфигурации аддона. Повтори импорт."}, status_code=502)
                save_config(config)
                SESSION_OPTIONS_MARKER.touch(mode=0o600)
        return JSONResponse({
            "ok": True,
            "configured": True,
            "delivery_configured": config.location.is_set(),
            "message": "HAR успешно импортирован и настройки сохранены.",
            "observed_5ka_api_calls": api_calls,
            "store_id": config.store_id,
            "captured_header_names": report.get("captured_session_headers", []),
            "captured_cookie_names": report.get("captured_cookie_names", []),
            "configured_endpoint_names": sorted(config.endpoints),
            "transport": config.transport,
            "note": "Значения секретов не выводились; временный HAR удалён.",
        })
    except (ValueError, json.JSONDecodeError) as exc:
        return JSONResponse({"ok": False, "error": f"Файл не удалось разобрать: {exc}"}, status_code=400)
    except OSError as exc:
        LOGGER.exception("Ошибка чтения временного HAR-файла")
        return JSONResponse({"ok": False, "error": f"Не удалось прочитать файл на стороне аддона ({type(exc).__name__}). Проверь свободное место и журнал аддона."}, status_code=500)
    except Exception as exc:
        LOGGER.exception("Неожиданная ошибка импорта HAR")
        return JSONResponse({"ok": False, "error": f"Внутренняя ошибка импорта ({type(exc).__name__}). Подробности записаны в журнал аддона без содержимого HAR."}, status_code=500)


async def health(_: Request):
    return JSONResponse({"ok": True, **_safe_config_summary()})


async def announce_ha_mcp(host: str) -> None:
    config = json.dumps({
        "url": f"http://{host}:{MCP_PORT}{HA_PATH}",
        "token": get_token(HA_TOKEN_FILE),
    }).encode()
    while True:
        try:
            _, connection = await asyncio.open_connection("127.0.0.1", MCP_PORT)
            connection.close()
            await connection.wait_closed()
        except OSError:
            await asyncio.sleep(1)
            continue

        process = await asyncio.create_subprocess_exec(
            "/app/discover.sh",
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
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
    ingress_config = uvicorn.Config(ingress_app, host="0.0.0.0", port=8099, log_level="warning")
    ingress_server = uvicorn.Server(ingress_config)
    ingress_task = asyncio.create_task(ingress_server.serve())
    discovery_task = asyncio.create_task(announce_ha_mcp(DISCOVERY_HOST)) if DISCOVERY_HOST else None
    try:
        async with (
            mcp_app.router.lifespan_context(mcp_app),
            ha_app.router.lifespan_context(ha_app),
        ):
            yield
    finally:
        if discovery_task:
            discovery_task.cancel()
            with suppress(asyncio.CancelledError):
                await discovery_task
        ingress_server.should_exit = True
        await ingress_task


mcp_app = mcp.streamable_http_app()
ha_app = build_ha_mcp(DATA / "options.json", DISCOVERY_HOST or "127.0.0.1", MCP_PORT).streamable_http_app()
app = Starlette(routes=[*mcp_app.routes, *ha_app.routes], lifespan=lifespan)
ingress_app = Starlette(routes=[
    Route("/", panel),
    Route("/import-har", import_har_upload, methods=["POST"]),
    Route("/healthz", health),
])

if __name__ == "__main__":
    try:
        load_session_options()
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        LOGGER.error("Не удалось применить конфигурацию аддона (%s).", type(error).__name__)
    get_token()
    get_token(HA_TOKEN_FILE)
    uvicorn.run(auth_middleware, host="0.0.0.0", port=MCP_PORT, lifespan="on")
