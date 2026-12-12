"""X5 ID phone/SMS login and private OAuth token storage."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import html
import json
import logging
import os
import re
import secrets
import tempfile
import time
from pathlib import Path
from urllib.parse import parse_qs, urljoin, urlparse

import httpx

LOGGER = logging.getLogger("pyaterochka_mcp_ha.auth")
ISSUER = "https://gw-cmdm.x5.ru/auth/realms/ssox5id"
CLIENT_ID = "tc5_mob"
REDIRECT_URI = "ru.x5.asl://redirect"
SCOPES = "profile offline_access"
ALLOWED_HOSTS = {"gw-cmdm.x5.ru", "id.x5.ru"}
SMS_PAGES = {"sms-check", "code-check", "idp-sms-check"}
LOGIN_PAGES = SMS_PAGES | {
    "start-page", "auth-call", "mobile-id", "pending", "error", "info",
    "login-page-expired", "register", "pd-agreement", "idp-pd-agreement",
    "marketing-agreement-update", "enrich", "idp-enrich",
    "email-verification-page", "webauthn-authenticate", "webauthn-register",
}
CALLBACK = urlparse(REDIRECT_URI)
DATA = Path("/data")
TOKEN_FILE = DATA / "x5id_session.json"
PENDING_TTL = 600
_pending: dict[str, dict] = {}
_lock = asyncio.Lock()
_refresh_lock = asyncio.Lock()


def _safe_url(url: str) -> str:
    parsed = urlparse(url)
    if (
        parsed.scheme != "https"
        or parsed.hostname not in ALLOWED_HOSTS
        or parsed.port not in (443, None)
        or parsed.username is not None
        or parsed.password is not None
    ):
        raise ValueError("X5 ID returned an unexpected authentication address.")
    return url


def _page(response: httpx.Response) -> str:
    match = re.search(
        r'(?:["\']pageId["\']\s*:|kcContext\.pageId\s*=)\s*["\']([a-z-]+)(?:\.ftl)?["\']',
        response.text,
    )
    return match[1] if match and match[1] in LOGIN_PAGES else "unknown"


def _action(response: httpx.Response) -> str:
    # Keycloak embeds the submit URL in the page's context.
    match = re.search(r'["\']?loginAction["\']?\s*:\s*["\']([^"\']+)', response.text)
    if match:
        value = html.unescape(match[1]).replace("\\u0026", "&").replace("\\/", "/")
        return _safe_url(urljoin(str(response.url), value))
    raise ValueError("X5 ID не вернул адрес отправки формы. Начни вход заново.")


def _phone_for_form(phone: str) -> str:
    compact = re.sub(r"[\s()\-]", "", phone)
    match = re.fullmatch(r"(?:\+?7|8)?(9[0-9]{9})", compact)
    if not match:
        raise ValueError("Введи номер мобильного телефона, например +7 900 123-45-67.")
    return "7" + match[1]


def _is_callback(url: str) -> bool:
    parsed = urlparse(url)
    return (parsed.scheme, parsed.netloc, parsed.path) == (
        CALLBACK.scheme, CALLBACK.netloc, CALLBACK.path,
    )


async def _follow_login_redirects(
    client: httpx.AsyncClient, response: httpx.Response,
) -> httpx.Response:
    for _ in range(8):
        if response.status_code not in (301, 302, 303, 307, 308):
            return response
        location = response.headers.get("location")
        if not location or _is_callback(location):
            return response
        if response.status_code in (307, 308) and response.request.method == "POST":
            raise ValueError("X5 ID запросил повторную отправку формы. Начни вход заново.")
        response = await client.get(_safe_url(urljoin(str(response.url), location)))
    raise ValueError("Слишком много перенаправлений X5 ID. Начни вход заново.")


async def _submit_login_form(
    client: httpx.AsyncClient, page: httpx.Response, data: dict[str, str],
) -> httpx.Response:
    action = _action(page)
    origin = str(page.url.copy_with(path="/", query=None, fragment=None)).rstrip("/")
    response = await client.post(action, data=data, headers={
        "Origin": origin,
        "Content-Type": "application/x-www-form-urlencoded",
    })
    return await _follow_login_redirects(client, response)


def _login_error(step: str, response: httpx.Response) -> ValueError:
    page = _page(response)
    LOGGER.warning("X5 ID: этап %s, HTTP %d, форма %s.", step, response.status_code, page)
    if page == "login-page-expired":
        return ValueError("Сессия входа X5 ID истекла. Запроси код заново.")
    if response.status_code == 429:
        return ValueError("X5 ID ограничил частоту попыток. Попробуй позже.")
    if page in {"auth-call", "mobile-id", "webauthn-authenticate", "webauthn-register"}:
        return ValueError("X5 ID предложил другой способ подтверждения. Код из SMS недоступен.")
    return ValueError(f"X5 ID не завершил этап «{step}» (HTTP {response.status_code}, {page}).")


def _token_data() -> dict:
    try:
        value = json.loads(TOKEN_FILE.read_text(encoding="utf-8"))
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_token_data(value: dict) -> None:
    DATA.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(DATA, 0o700)
    temporary: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=DATA, prefix=".x5id-", delete=False
        ) as stream:
            temporary = Path(stream.name)
            os.chmod(temporary, 0o600)
            json.dump(value, stream)
            stream.flush()
            os.fsync(stream.fileno())
        temporary.replace(TOKEN_FILE)
    except Exception:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
        raise
    os.chmod(TOKEN_FILE, 0o600)


async def start_login(phone: str) -> str:
    normalized = _phone_for_form(phone)

    async with _lock:
        for key in list(_pending):
            if _pending[key]["expires"] < time.time():
                await _pending.pop(key)["client"].aclose()
        client = httpx.AsyncClient(timeout=20, follow_redirects=False)
        try:
            response = await client.get(f"{ISSUER}/.well-known/openid-configuration")
            response.raise_for_status()
            discovery = response.json()
            auth_endpoint = _safe_url(discovery["authorization_endpoint"])
            token_endpoint = _safe_url(discovery["token_endpoint"])
            verifier = secrets.token_urlsafe(64)
            challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
            state = secrets.token_urlsafe(32)
            params = {
                "client_id": CLIENT_ID, "redirect_uri": REDIRECT_URI,
                "response_type": "code", "scope": SCOPES,
                "state": state, "code_challenge": challenge,
                "code_challenge_method": "S256", "prompt": "login",
            }
            response = await _follow_login_redirects(client, await client.get(auth_endpoint, params=params))
            if not response.is_success or _page(response) != "start-page":
                raise _login_error("открытие формы", response)
            response = await _submit_login_form(client, response, {
                "mobile_phone": normalized, "rememberMe": "on",
                "is_browser_support_passkey": "false",
            })
            if response.is_success and _page(response) == "auth-call":
                # X5 ID's «Войти через SMS» button submits an empty form.
                response = await _submit_login_form(client, response, {})
            if not response.is_success or _page(response) not in SMS_PAGES:
                raise _login_error("запрос SMS", response)
            _action(response)
            flow_id = secrets.token_urlsafe(24)
            _pending[flow_id] = {
                "client": client, "page": response,
                "phone": normalized, "verifier": verifier,
                "state": state, "token_endpoint": token_endpoint,
                "expires": time.time() + PENDING_TTL,
            }
            return flow_id
        except Exception:
            await client.aclose()
            raise


async def verify_login(flow_id: str, code: str) -> None:
    digits = code.strip()
    if not re.fullmatch(r"[0-9]{4}", digits):
        raise ValueError("Введи четыре цифры из SMS.")
    async with _lock:
        flow = _pending.pop(flow_id, None)
        if not flow:
            raise ValueError("Сессия входа истекла. Запроси код заново.")
        if flow["expires"] < time.time():
            await flow["client"].aclose()
            raise ValueError("Сессия входа истекла. Запроси код заново.")
    client: httpx.AsyncClient = flow["client"]
    keep_flow = False
    try:
        response = await _submit_login_form(client, flow["page"], {
            "mobile_phone": flow["phone"], "rememberMe": "on",
            "code": digits,
            **{f"code{i + 1}": digit for i, digit in enumerate(digits)},
        })
        location = response.headers.get("location")
        if response.is_redirect and location and _is_callback(location):
            query = parse_qs(urlparse(location).query)
            if query.get("state") != [flow["state"]]:
                raise ValueError("X5 ID вернул ответ для другой сессии. Начни вход заново.")
            auth_codes = query.get("code", [])
            if len(auth_codes) != 1:
                raise ValueError("X5 ID не вернул код авторизации. Начни вход заново.")
            token_response = await client.post(flow["token_endpoint"], data={
                "grant_type": "authorization_code", "client_id": CLIENT_ID,
                "redirect_uri": REDIRECT_URI, "code": auth_codes[0],
                "code_verifier": flow["verifier"],
            })
            if not token_response.is_success:
                raise _login_error("обмен кода на токен", token_response)
            tokens = token_response.json()
            if not tokens.get("access_token") or not tokens.get("refresh_token"):
                raise ValueError("X5 ID не вернул обновляемую сессию.")
            now = time.time()
            refresh_ttl = int(tokens.get("refresh_expires_in") or 0)
            _save_token_data({
                "access_token": tokens["access_token"],
                "refresh_token": tokens["refresh_token"],
                "expires_at": now + int(tokens.get("expires_in", 300)),
                "refresh_expires_at": now + refresh_ttl if refresh_ttl > 0 else 0,
            })
            return
        if response.status_code in (200, 400, 401) and _page(response) in SMS_PAGES:
            _action(response)
            flow["page"] = response
            async with _lock:
                _pending[flow_id] = flow
            keep_flow = True
            raise ValueError("X5 ID не принял код из SMS. Проверь код и попробуй снова.")
        raise _login_error("проверка SMS", response)
    finally:
        if not keep_flow:
            await client.aclose()


async def apply_session(config) -> None:
    async with _refresh_lock:
        tokens = _token_data()
        if not tokens.get("refresh_token"):
            config.headers.pop("authorization", None)
            return
        if tokens.get("expires_at", 0) <= time.time() + 30:
            if tokens.get("refresh_expires_at", 0) and tokens["refresh_expires_at"] <= time.time():
                raise ValueError("X5 ID session expired. Sign in again in the add-on panel.")
            async with httpx.AsyncClient(timeout=20) as client:
                discovery = (await client.get(f"{ISSUER}/.well-known/openid-configuration")).json()
                endpoint = _safe_url(discovery["token_endpoint"])
                response = await client.post(endpoint, data={
                    "grant_type": "refresh_token", "client_id": CLIENT_ID,
                    "refresh_token": tokens["refresh_token"],
                })
                if response.status_code >= 400:
                    raise ValueError("X5 ID session expired. Sign in again in the add-on panel.")
                refreshed = response.json()
            tokens["access_token"] = refreshed["access_token"]
            tokens["refresh_token"] = refreshed.get("refresh_token", tokens["refresh_token"])
            tokens["expires_at"] = time.time() + int(refreshed.get("expires_in", 300))
            if refreshed.get("refresh_expires_in"):
                tokens["refresh_expires_at"] = time.time() + int(refreshed["refresh_expires_in"])
            _save_token_data(tokens)
        config.headers["authorization"] = "Bearer " + tokens["access_token"]


def status() -> dict:
    tokens = _token_data()
    signed_in = bool(tokens.get("refresh_token"))
    return {"signed_in": signed_in, "token_valid": bool(tokens.get("expires_at", 0) > time.time())}


async def logout() -> None:
    tokens = _token_data()
    async with _lock:
        pending = list(_pending.values())
        _pending.clear()
    for flow in pending:
        await flow["client"].aclose()
    refresh = tokens.get("refresh_token")
    if refresh:
        try:
            async with httpx.AsyncClient(timeout=10) as client:
                discovery = (await client.get(f"{ISSUER}/.well-known/openid-configuration")).json()
                endpoint = discovery.get("revocation_endpoint")
                if endpoint:
                    await client.post(_safe_url(endpoint), data={
                        "client_id": CLIENT_ID,
                        "token": refresh,
                        "token_type_hint": "refresh_token",
                    })
        except Exception as exc:  # noqa: BLE001
            LOGGER.info("Удалённую сессию X5 ID не удалось отозвать (%s).", type(exc).__name__)
    TOKEN_FILE.unlink(missing_ok=True)
