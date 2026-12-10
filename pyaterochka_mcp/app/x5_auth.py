"""X5 ID phone/SMS login and private OAuth token storage."""

from __future__ import annotations

import asyncio
import html
import json
import logging
import os
import re
import secrets
import tempfile
import time
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urljoin, urlparse

import httpx

LOGGER = logging.getLogger("pyaterochka_mcp_ha.auth")
ISSUER = "https://gw-cmdm.x5.ru/auth/realms/ssox5id"
CLIENT_ID = "tc5_mob"
REDIRECT_URI = "ru.x5.asl://redirect"
SCOPES = "profile offline_access"
ALLOWED_HOSTS = {"gw-cmdm.x5.ru", "id.x5.ru"}
DATA = Path("/data")
TOKEN_FILE = DATA / "x5id_session.json"
PENDING_TTL = 600
_pending: dict[str, dict] = {}
_lock = asyncio.Lock()
_refresh_lock = asyncio.Lock()


def _safe_url(url: str) -> str:
    parsed = urlparse(url)
    if parsed.scheme != "https" or parsed.hostname not in ALLOWED_HOSTS:
        raise ValueError("X5 ID returned an unexpected authentication address.")
    return url


def _action(content: str) -> str:
    # Keycloak's X5 React page embeds its current action URLs in a JSON script.
    for key in ("loginAction", "oauthAction"):
        match = re.search(rf'["\']?{key}["\']?\s*:\s*["\']([^"\']+)', content)
        if match:
            value = html.unescape(match.group(1)).replace("\\u0026", "&").replace("\\/", "/")
            return _safe_url(urljoin(ISSUER + "/", value))
    match = re.search(r'<form[^>]+action=["\']([^"\']+)', content, re.I)
    if match:
        return _safe_url(urljoin(ISSUER + "/", html.unescape(match.group(1))))
    raise ValueError("X5 ID did not return a phone/SMS login form.")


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
    normalized = re.sub(r"[\s()\-]", "", phone)
    if normalized.startswith("8") and len(normalized) == 11:
        normalized = "+7" + normalized[1:]
    elif normalized.startswith("7") and len(normalized) == 11:
        normalized = "+" + normalized
    if not re.fullmatch(r"\+7\d{10}", normalized):
        raise ValueError("Enter a Russian phone number, for example +7 900 123-45-67.")

    async with _lock:
        for key in list(_pending):
            if _pending[key]["expires"] < time.time():
                await _pending.pop(key)["client"].aclose()
        client = httpx.AsyncClient(timeout=20, follow_redirects=False)
        try:
            discovery = (await client.get(f"{ISSUER}/.well-known/openid-configuration")).json()
            auth_endpoint = _safe_url(discovery["authorization_endpoint"])
            token_endpoint = _safe_url(discovery["token_endpoint"])
            verifier = secrets.token_urlsafe(64)
            import base64, hashlib
            challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
            state = secrets.token_urlsafe(32)
            params = {
                "client_id": CLIENT_ID, "redirect_uri": REDIRECT_URI,
                "response_type": "code", "scope": SCOPES,
                "state": state, "code_challenge": challenge,
                "code_challenge_method": "S256", "prompt": "login",
            }
            response = await client.get(auth_endpoint, params=params)
            action = _action(response.text)
            response = await client.post(action, data={
                "mobile_phone": normalized, "rememberMe": "on",
                "is_browser_support_passkey": "false",
            })
            if response.status_code >= 400:
                raise ValueError(f"X5 ID rejected the phone number (HTTP {response.status_code}).")
            sms_action = _action(response.text)
            flow_id = secrets.token_urlsafe(24)
            _pending[flow_id] = {
                "client": client, "action": sms_action,
                "phone": normalized, "verifier": verifier,
                "state": state, "token_endpoint": token_endpoint,
                "expires": time.time() + PENDING_TTL,
            }
            return flow_id
        except Exception:
            await client.aclose()
            raise


async def verify_login(flow_id: str, code: str) -> None:
    digits = re.sub(r"\s", "", code)
    if not re.fullmatch(r"\d{4}", digits):
        raise ValueError("Enter the four-digit SMS code.")
    async with _lock:
        flow = _pending.pop(flow_id, None)
        if not flow:
            raise ValueError("Login expired. Start again to request a new SMS code.")
        if flow["expires"] < time.time():
            await flow["client"].aclose()
            raise ValueError("Login expired. Start again to request a new SMS code.")
    client: httpx.AsyncClient = flow["client"]
    keep_flow = False
    try:
        response = await client.post(flow["action"], data={
            "mobile_phone": flow["phone"], "rememberMe": "on",
            **{f"code{i + 1}": digit for i, digit in enumerate(digits)},
        })
        for _ in range(8):
            location = response.headers.get("location")
            if not location:
                break
            if location.startswith(REDIRECT_URI):
                query = parse_qs(urlparse(location).query)
                if query.get("state", [None])[0] != flow["state"]:
                    raise ValueError("X5 ID login state did not match; start again.")
                auth_code = query.get("code", [None])[0]
                if not auth_code:
                    raise ValueError("X5 ID did not return an authorization code.")
                token_response = await client.post(flow["token_endpoint"], data={
                    "grant_type": "authorization_code", "client_id": CLIENT_ID,
                    "redirect_uri": REDIRECT_URI, "code": auth_code,
                    "code_verifier": flow["verifier"],
                })
                if token_response.status_code >= 400:
                    raise ValueError(f"X5 ID token exchange failed (HTTP {token_response.status_code}).")
                tokens = token_response.json()
                if not tokens.get("access_token") or not tokens.get("refresh_token"):
                    raise ValueError("X5 ID returned no refreshable session.")
                _save_token_data({
                    "access_token": tokens["access_token"],
                    "refresh_token": tokens["refresh_token"],
                    "expires_at": time.time() + int(tokens.get("expires_in", 300)),
                    "refresh_expires_at": time.time() + int(tokens.get("refresh_expires_in", 0)),
                })
                return
            next_url = _safe_url(urljoin(str(response.url), location))
            response = await client.get(next_url)
        if "code1" in response.text:
            flow["action"] = _action(response.text)
            flow["expires"] = time.time() + PENDING_TTL
            async with _lock:
                _pending[flow_id] = flow
            keep_flow = True
            raise ValueError("X5 ID did not accept the SMS code. Check it and try again.")
        if response.status_code >= 400:
            raise ValueError(f"X5 ID rejected the SMS code (HTTP {response.status_code}). Request a new code.")
        raise ValueError("X5 ID login did not complete the expected mobile-app callback.")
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
