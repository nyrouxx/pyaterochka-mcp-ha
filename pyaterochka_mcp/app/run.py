from __future__ import annotations

import asyncio
import json
import logging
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
LOGGER = logging.getLogger("pyaterochka_mcp_ha")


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
        "configured": _has_credentials(config) and bool(config.store_id),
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


async def panel(_: Request):
    token = get_token()
    summary = json.dumps(_safe_config_summary(), ensure_ascii=False, indent=2)
    return HTMLResponse(f"""<!doctype html><meta charset=utf-8>
<meta name=viewport content="width=device-width,initial-scale=1"><title>MCP Пятёрочки</title>
<style>
body{{font:16px system-ui;max-width:820px;margin:2em auto;padding:0 1em;color:#202124}}
code,pre{{background:#f1f3f4;padding:.5em;overflow-wrap:anywhere}}button{{padding:.7em 1em;margin:.4em 0}}
section{{border-top:1px solid #ccc;padding:1em 0}}label{{display:block;margin:.7em 0}}
input[type=text],input[type=password]{{box-sizing:border-box;width:100%;max-width:620px;padding:.55em}}
.status{{padding:.8em;margin:.7em 0;border-radius:6px;background:#eef3f8;white-space:pre-wrap}}
.ok{{background:#e8f5e9}}.error{{background:#ffebee}}.busy{{background:#fff8e1}}
</style>
<h2>MCP Пятёрочки</h2>
<p>Загрузи HAR из браузера, где ты вошёл на 5ka.ru. Файл обрабатывается локально в Home Assistant; значения cookies и токенов не показываются.</p>
<section><h3>Импорт HAR — проще всего</h3>
<ol><li>В Chrome на компьютере войди на <code>5ka.ru</code> через X5ID и выбери адрес.</li>
<li>Открой DevTools → Network, включи Preserve log, очисти список.</li>
<li>Найди товар, добавь один товар, открой корзину и экран итога, затем удали товар. Не переходи к оплате.</li>
<li>Сохрани запросы как HAR with content и выбери файл ниже.</li></ol>
<label>HAR-файл<br><input id="har" type="file" accept=".har,application/json"></label>
<button id="import_button" type="button">Загрузить и импортировать HAR</button>
<div id="har_result" class="status" role="status" aria-live="polite">Выбери HAR-файл, затем нажми кнопку импорта.</div>
<p>После импорта появится отчёт: сколько запросов распознано, найден ли магазин и какие названия полей извлечены. Секретные значения в отчёт не попадают.</p>
</section>
<section><h3>Ручная настройка</h3>
<p>Используй этот раздел только если HAR импортировать не получается. Вставляй значения из HAR в отдельные поля, без JSON. Секреты в чат не отправляй.</p>
<form id="manual">
<label>ID магазина (store_id)<input name="store_id" type="text" autocomplete="off" placeholder="Например, 123456" required></label>
<label>x-app-version<input name="x_app_version" type="text" autocomplete="off"></label>
<label>x-authorization<input name="x_authorization" type="password" autocomplete="off"></label>
<label>x-device-id<input name="x_device_id" type="text" autocomplete="off"></label>
<label>x-session-id<input name="x_session_id" type="password" autocomplete="off"></label>
<label>x-platform<input name="x_platform" type="text" autocomplete="off" placeholder="Скопируй точное значение из HAR"></label>
<label>Cookie (необязательно; вставь целиком из HAR)<input name="cookie" type="password" autocomplete="off"></label>
<button id="manual_button" type="submit">Сохранить настройки</button></form>
<div id="manual_result" class="status" role="status" aria-live="polite">Настройки пока не менялись.</div>
</section>
<section><h3>Подключение Quasar Bridge</h3>
<p>URL: <code>http://АДРЕС_HOME_ASSISTANT:8765/mcp</code></p>
<p>Bearer-токен: <code>{token}</code></p>
<p>Состояние:</p><div id="summary" class="status"></div>
<button id="refresh_status" type="button">Обновить состояние</button></section>
<script>
const initialSummary={json.dumps(summary,ensure_ascii=False)};
document.getElementById('summary').textContent=JSON.parse(initialSummary).configured?'Настроено.':'Пока не настроено: импортируй HAR или заполни поля ниже.';
function apiUrl(name){{const base=window.location.pathname.replace(/\/+$/,'');return base+'/'+name;}}
function setStatus(id,message,kind){{const el=document.getElementById(id);el.textContent=message;el.className='status '+(kind||'');}}
function describe(data){{if(data.message)return data.message;return data.error||JSON.stringify(data,null,2);}}
async function postJson(path,payload){{const response=await fetch(apiUrl(path),{{method:'POST',headers:{{'Content-Type':'application/json'}},body:JSON.stringify(payload)}});
let data;try{{data=await response.json();}}catch(_){{throw new Error('Сервер вернул HTTP '+response.status+' без читаемого ответа. Обнови страницу аддона и проверь его журнал.');}}
if(!response.ok)throw new Error(data.error||('Ошибка HTTP '+response.status));return data;}}
document.getElementById('import_button').addEventListener('click',async()=>{{const file=document.getElementById('har').files[0];if(!file){{setStatus('har_result','Сначала выбери HAR-файл.','error');return;}}
const button=document.getElementById('import_button');button.disabled=true;setStatus('har_result','Файл «'+file.name+'» ('+(file.size/1024/1024).toFixed(1)+' МиБ): загружаю и анализирую… Это может занять до минуты.','busy');
try{{const response=await fetch(apiUrl('import-har'),{{method:'POST',headers:{{'Content-Type':'application/json'}},body:await file.arrayBuffer()}});
let data;try{{data=await response.json();}}catch(_){{throw new Error('Ответ сервера не распознан (HTTP '+response.status+'). Проверь журнал аддона.');}}
if(!response.ok){{const details=[];if(data.observed_5ka_api_calls!==undefined)details.push('Запросов 5ka.ru: '+data.observed_5ka_api_calls);if(data.captured_header_names)details.push('Заголовки: '+(data.captured_header_names.join(', ')||'не найдены'));if(data.captured_cookie_names)details.push('Cookies: '+(data.captured_cookie_names.join(', ')||'не найдены'));setStatus('har_result',(data.error||('Ошибка HTTP '+response.status))+(details.length?'\n\n'+details.join('\n'):''),'error');return;}}
setStatus('har_result',describe(data)+'\n\nНайдено API-запросов: '+data.observed_5ka_api_calls+'\nID магазина: '+(data.store_id||'не найден')+'\nСессионные заголовки: '+(data.captured_header_names.join(', ')||'не найдены')+'\nCookies: '+(data.captured_cookie_names.join(', ')||'не найдены')+'\nМаршруты: '+(data.configured_endpoint_names.join(', ')||'не найдены'),data.configured?'ok':'error');
document.getElementById('summary').textContent=data.configured?'Настроено.':'Импорт завершился, но для работы не хватает данных. Смотри отчёт импорта.';}}
catch(error){{setStatus('har_result','Импорт не выполнен: '+(error.message||String(error))+'\n\nЕсли ошибка повторится, обнови страницу и пришли сюда этот текст ошибки. HAR присылать не нужно.','error');}}
finally{{button.disabled=false;}}}});
document.getElementById('manual').addEventListener('submit',async e=>{{e.preventDefault();const button=document.getElementById('manual_button');button.disabled=true;setStatus('manual_result','Сохраняю настройки…','busy');
const form=Object.fromEntries(new FormData(e.target));const headers={{}};for(const [field,name] of [['x_app_version','x-app-version'],['x_authorization','x-authorization'],['x_device_id','x-device-id'],['x_session_id','x-session-id'],['x_platform','x-platform']])if(form[field])headers[name]=form[field];
try{{const data=await postJson('manual-config',{{store_id:form.store_id,headers,cookie:form.cookie}});setStatus('manual_result','Настройки сохранены. Заголовки: '+data.headers.join(', ')+'; cookies: '+(data.cookie_names.join(', ')||'нет')+'.','ok');document.getElementById('summary').textContent='Настроено.';}}
catch(error){{setStatus('manual_result','Не удалось сохранить: '+(error.message||String(error)),'error');}}
finally{{button.disabled=false;}}}});
document.getElementById('refresh_status').addEventListener('click',async()=>{{try{{const response=await fetch(apiUrl('healthz'));const data=await response.json();document.getElementById('summary').textContent=data.configured?'Настроено. Заголовки: '+data.headers.join(', ')+'; cookies: '+(data.cookie_names.join(', ')||'нет')+'.':'Пока не настроено.';}}catch(error){{document.getElementById('summary').textContent='Не удалось получить состояние: '+error.message;}}}});
</script>""")


def _manual_fields(payload: dict) -> tuple[dict[str, str], dict[str, str]]:
    raw_headers = payload.get("headers") or {}
    if not isinstance(raw_headers, dict):
        raise ValueError("Не удалось прочитать поля заголовков. Обнови страницу и попробуй снова.")
    headers = {str(k).lower(): str(v)[:16_384] for k, v in raw_headers.items() if v}
    cookie_header = str(payload.get("cookie") or "")[:32_768]
    cookies: dict[str, str] = {}
    for item in cookie_header.split(";"):
        name, sep, value = item.strip().partition("=")
        if sep and name:
            cookies[name] = value
    return headers, cookies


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
        headers, cookies = _manual_fields(payload)
        config = load_config()
        config.store_id = store_id
        config.transport = "http"
        config.headers.update(headers)
        config.cookies.update(cookies)
        if not _has_credentials(config):
            raise ValueError("Не хватает данных сессии. Вставь x-authorization или x-session-id из HAR; можно также вставить Cookie целиком.")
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
        if not config.store_id:
            return JSONResponse({
                "ok": False,
                "error": "HAR прочитан и сессия найдена, но ID магазина не обнаружен. Выбери адрес/магазин на 5ka.ru и экспортируй новый HAR.",
                "observed_5ka_api_calls": api_calls,
                "captured_header_names": report.get("captured_session_headers", []),
                "captured_cookie_names": report.get("captured_cookie_names", []),
            }, status_code=400)
        save_config(config)
        return JSONResponse({
            "ok": True,
            "configured": True,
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
