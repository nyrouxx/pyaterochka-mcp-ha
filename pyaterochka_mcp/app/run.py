from __future__ import annotations

import asyncio
import json
import os
import secrets
import tempfile
from contextlib import asynccontextmanager
from pathlib import Path

import uvicorn
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse
from starlette.routing import Mount, Route

from pyaterochka_mcp.config import load_config, save_config
from pyaterochka_mcp.har_import import import_har
from pyaterochka_mcp.security import validate_identifier

DATA = Path("/data")
TOKEN_FILE = DATA / "mcp_bearer_token"
MAX_HAR_BYTES = 50 * 1024 * 1024
MAX_JSON_BYTES = 256 * 1024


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
        "configured": config.has_browser_session(),
        "transport": config.transport,
        "store_id": config.store_id,
        "headers": sorted(config.headers),
        "cookie_names": sorted(config.cookies),
        "endpoints": sorted(config.endpoints),
    }


async def panel(_: Request):
    token = get_token()
    summary = json.dumps(_safe_config_summary(), ensure_ascii=False, indent=2)
    return HTMLResponse(f"""<!doctype html><meta charset=utf-8>
<meta name=viewport content="width=device-width,initial-scale=1"><title>MCP Пятёрочки</title>
<style>
body{{font:16px system-ui;max-width:820px;margin:2em auto;padding:0 1em;color:#202124}}
code,pre,textarea{{background:#f1f3f4;padding:.5em;overflow-wrap:anywhere}}
textarea{{box-sizing:border-box;width:100%;min-height:110px;font:13px monospace}}
button{{padding:.65em 1em;margin:.4em 0}}section{{border-top:1px solid #ccc;padding:1em 0}}details{{margin:1em 0}}
</style>
<h2>MCP Пятёрочки</h2>
<p>Здесь можно загрузить HAR из своего браузера или заполнить конфигурацию вручную.
Файл HAR обрабатывается локально в Home Assistant: значения cookies и токенов не показываются на странице.</p>
<section><h3>Импорт HAR — проще всего</h3>
<ol><li>В Chrome на компьютере войди на <code>5ka.ru</code> через X5ID и выбери адрес.</li>
<li>Открой DevTools → Network, включи Preserve log, очисти список.</li>
<li>Найди товар, добавь один товар, открой корзину и экран итога, затем удали товар. Не переходи к оплате.</li>
<li>Сохрани все запросы как HAR with content и выбери файл ниже.</li></ol>
<input id="har" type="file" accept=".har,application/json">
<button onclick="importHar()">Импортировать HAR</button><pre id="har_result"></pre>
<p>Импорт извлекает session-заголовки, cookies, магазин и распознанные маршруты корзины. Используется обычный HTTP-запрос; Пятёрочка может ответить 403 на прямой запрос.</p>
</section>
<section><h3>Ручная настройка</h3>
<p>Если заполняешь вручную, возьми значения из HAR локально. В чат их не отправляй.</p>
<form id="manual">
<label>store_id<br><input name="store_id" autocomplete="off"></label>
<p>Заголовки HTTP — JSON-объект:</p>
<textarea name="headers" spellcheck="false" placeholder='{{"x-app-version":"…","x-authorization":"…","x-device-id":"…","x-session-id":"…","x-platform":"…"}}'></textarea>
<p>Cookies — JSON-объект с именами и значениями cookies:</p>
<textarea name="cookies" spellcheck="false" placeholder='{{"cookie_name":"cookie_value"}}'></textarea>
<p>Маршруты endpoints — обычно их проще получить импортом HAR:</p>
<textarea name="endpoints" spellcheck="false" placeholder='{{}}'></textarea>
<button type="submit">Сохранить локально в Home Assistant</button></form><pre id="manual_result"></pre>
</section>
<section><h3>Подключение Quasar Bridge</h3>
<p>URL: <code>http://АДРЕС_HOME_ASSISTANT:8765/mcp</code></p>
<p>Bearer-токен: <code>{token}</code></p>
<p>Состояние и названия сохранённых полей (без их значений):</p><pre id="summary"></pre></section>
<script>
document.getElementById('summary').textContent={json.dumps(summary,ensure_ascii=False)};
async function showResult(id,response){{const data=await response.json();document.getElementById(id).textContent=JSON.stringify(data,null,2);}}
async function importHar(){{const f=document.getElementById('har').files[0];if(!f){{alert('Выбери HAR-файл');return;}}
const r=await fetch('import-har',{{method:'POST',headers:{{'Content-Type':'application/json'}},body:await f.text()}});await showResult('har_result',r);}}
document.getElementById('manual').addEventListener('submit',async e=>{{e.preventDefault();const d=Object.fromEntries(new FormData(e.target));
const r=await fetch('manual-config',{{method:'POST',headers:{{'Content-Type':'application/json'}},body:JSON.stringify(d)}});await showResult('manual_result',r);}});
</script>""")


def _json_object(value: object, field: str) -> dict:
    if isinstance(value, str):
        value = json.loads(value or "{}")
    if not isinstance(value, dict):
        raise ValueError(f"Поле {field} должно быть JSON-объектом.")
    return value


def _manual_fields(payload: dict) -> tuple[dict[str, str], dict[str, str], dict]:
    raw_headers = _json_object(payload.get("headers", "{}"), "headers")
    raw_cookies = _json_object(payload.get("cookies", "{}"), "cookies")
    raw_endpoints = _json_object(payload.get("endpoints", "{}"), "endpoints")
    if len(raw_headers) > 100 or len(raw_cookies) > 300 or len(raw_endpoints) > 100:
        raise ValueError("Слишком много полей конфигурации.")
    headers = {str(k).lower(): str(v)[:16_384] for k, v in raw_headers.items()}
    cookies = {str(k): str(v)[:16_384] for k, v in raw_cookies.items()}
    if any(not isinstance(value, dict) for value in raw_endpoints.values()):
        raise ValueError("Каждый endpoint должен быть JSON-объектом.")
    endpoints = {str(k): v for k, v in raw_endpoints.items()}
    return headers, cookies, endpoints


async def manual_config(request: Request):
    try:
        if int(request.headers.get("content-length", "0") or 0) > MAX_JSON_BYTES:
            return JSONResponse({"ok": False, "error": "Конфигурация слишком большая."}, status_code=413)
        body = await request.body()
        if len(body) > MAX_JSON_BYTES:
            return JSONResponse({"ok": False, "error": "Конфигурация слишком большая."}, status_code=413)
        payload = json.loads(body)
        if not isinstance(payload, dict):
            raise ValueError("Ожидается JSON-объект конфигурации.")
        store_id = validate_identifier(str(payload.get("store_id") or ""), field="store_id")
        headers, cookies, endpoints = _manual_fields(payload)
        config = load_config()
        config.store_id = store_id
        config.transport = "http"
        config.headers = headers
        config.cookies = cookies
        config.endpoints = endpoints
        if not config.has_browser_session():
            raise ValueError("Добавь session-заголовки или cookies из своей сессии 5ka.ru.")
        save_config(config)
        return JSONResponse({"ok": True, **_safe_config_summary()})
    except (ValueError, json.JSONDecodeError) as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)


async def import_har_upload(request: Request):
    try:
        if int(request.headers.get("content-length", "0") or 0) > MAX_HAR_BYTES:
            return JSONResponse({"ok": False, "error": "HAR больше лимита 50 МиБ."}, status_code=413)
        body = await request.body()
        if len(body) > MAX_HAR_BYTES:
            return JSONResponse({"ok": False, "error": "HAR больше лимита 50 МиБ."}, status_code=413)
        with tempfile.NamedTemporaryFile(prefix="5ka-", suffix=".har", delete=False) as stream:
            temp_path = Path(stream.name)
            os.chmod(temp_path, 0o600)
            stream.write(body)
        try:
            config, report = await asyncio.to_thread(
                import_har, temp_path, existing=load_config()
            )
        finally:
            temp_path.unlink(missing_ok=True)
        config.transport = "http"
        save_config(config)
        return JSONResponse({
            "ok": True,
            "observed_5ka_api_calls": report["observed_5ka_api_calls"],
            "store_id": config.store_id,
            "session_captured": config.has_browser_session(),
            "captured_header_names": report["captured_session_headers"],
            "captured_cookie_names": report["captured_cookie_names"],
            "configured_endpoint_names": sorted(config.endpoints),
            "transport": config.transport,
            "note": "Значения секретов не выводились; временный HAR удалён.",
        })
    except (ValueError, json.JSONDecodeError, OSError) as exc:
        return JSONResponse({"ok": False, "error": f"Не удалось импортировать HAR: {type(exc).__name__}. Проверь формат файла."}, status_code=400)


async def health(_: Request):
    return JSONResponse({"ok": True, **_safe_config_summary()})


async def lifespan(_: Starlette):
    ingress_config = uvicorn.Config(ingress_app, host="0.0.0.0", port=8099, log_level="warning")
    ingress_server = uvicorn.Server(ingress_config)
    ingress_task = asyncio.create_task(ingress_server.serve())
    try:
        async with mcp_app.router.lifespan_context(mcp_app):
            yield
    finally:
        ingress_server.should_exit = True
        await ingress_task


from pyaterochka_mcp.server import mcp

mcp_app = mcp.streamable_http_app()
app = Starlette(routes=[Mount("/", app=mcp_app)], lifespan=lifespan)
ingress_app = Starlette(routes=[
    Route("/", panel),
    Route("/import-har", import_har_upload, methods=["POST"]),
    Route("/manual-config", manual_config, methods=["POST"]),
    Route("/healthz", health),
])

if __name__ == "__main__":
    get_token()
    uvicorn.run(auth_middleware, host="0.0.0.0", port=8765, lifespan="on")
