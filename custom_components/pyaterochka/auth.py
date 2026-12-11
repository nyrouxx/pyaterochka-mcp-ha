"""X5 ID phone login and refreshable OAuth credentials."""

from __future__ import annotations

import asyncio
import base64
from dataclasses import dataclass
import hashlib
import html
import json
import logging
import re
import secrets
import time
from typing import Any
from urllib.parse import parse_qs, urlencode, urljoin, urlsplit
from uuid import uuid4

import aiohttp
import httpx2 as httpx
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store
from yarl import URL

from .const import DOMAIN
from .errors import PyaterochkaAuthError
from .session import cookie_jar, cookie_records

_LOGGER = logging.getLogger(__name__)
ISSUER = "https://id.x5.ru/auth/realms/ssox5id"
DISCOVERY = f"{ISSUER}/.well-known/openid-configuration"
CLIENT_ID = "tc5_mob"
REDIRECT_URI = "ru.x5.asl://redirect"
ALLOWED_HOSTS = {"gw-cmdm.x5.ru", "id.x5.ru"}
SMS_PAGES = {"sms-check", "code-check", "idp-sms-check"}
MARKETING_PAGE = "marketing-agreement-update"
KNOWN_PAGES = SMS_PAGES | {
    "start-page", "auth-call", "mobile-id", "pending", "error", "info",
    "login-page-expired", "register", "pd-agreement", "idp-pd-agreement",
    MARKETING_PAGE, "enrich", "idp-enrich", "email-verification-page",
    "webauthn-authenticate", "webauthn-register",
}
REDIRECTS = {301, 302, 303, 307, 308}
HTTP_TIMEOUT = aiohttp.ClientTimeout(total=20)
MAX_RESPONSE = 512 * 1024
PAGE_ID = re.compile(r'''(?:["']pageId["']\s*:|kcContext\.pageId\s*=)\s*["']([a-z-]+)(?:\.ftl)?["']''')
FORM_ACTIONS = {
    name: re.compile(rf'''["']{name}["']\s*:\s*["']([^"']+)''')
    for name in ("loginAction", "registrationAction")
}
ERROR_SUMMARY = re.compile(r'''["']summary["']\s*:\s*["']([^"']+)''')
TRACE_ID = re.compile(r"[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}", re.IGNORECASE)
# Match documented themes/error texts without putting the upstream response in logs.
ERROR_MARKERS = {
    "cookie": "session_cookie",
    "неверный запрос": "invalid_request",
    "invalid request": "invalid_request",
    "непредвиденная ошибка": "upstream_error",
    "внутренняя ошибка сервера": "upstream_error",
    "пожалуйста, войдите в систему снова": "session_expired",
    "restart login": "session_expired",
    "invalid redirect_uri": "invalid_redirect",
    "captcha": "challenge_required",
    "капч": "challenge_required",
}


class LoginError(PyaterochkaAuthError):
    """An X5 login failure safe to display in Home Assistant."""

    def __init__(self, key: str, *, detail: str = "", retry_code: bool = False) -> None:
        super().__init__(detail or key)
        self.key = key
        self.detail = detail or key
        self.retry_code = retry_code


def _safe_url(url: str) -> str:
    parsed = URL(url)
    if (
        parsed.scheme != "https" or parsed.host not in ALLOWED_HOSTS
        or parsed.port != 443 or parsed.user is not None or parsed.password is not None
    ):
        raise LoginError("unexpected_response")
    return str(parsed)


def _callback(url: str) -> bool:
    parsed = urlsplit(url)
    return (parsed.scheme, parsed.netloc, parsed.path) == ("ru.x5.asl", "redirect", "")


def _phone_for_form(phone: str) -> str:
    compact = re.sub(r"[\s()\-]", "", phone)
    match = re.fullmatch(r"(?:\+?7|8)?(9[0-9]{9})", compact)
    if not match:
        raise LoginError("invalid_phone")
    return "7" + match[1]


@dataclass(frozen=True, slots=True)
class Response:
    status: int
    url: str
    location: str | None
    text: str
    trace_id: str | None = None

    @property
    def page(self) -> str:
        match = PAGE_ID.search(self.text)
        return match[1] if match and match[1] in KNOWN_PAGES else "unknown"

    @property
    def success(self) -> bool:
        return 200 <= self.status < 300

    def action(self, field: str = "loginAction") -> str:
        match = FORM_ACTIONS[field].search(self.text)
        if not match:
            raise LoginError("unexpected_response")
        value = html.unescape(match[1]).replace("\\u0026", "&").replace("\\/", "/")
        return _safe_url(urljoin(self.url, value))

    def json(self) -> dict[str, Any]:
        try:
            value = json.loads(self.text)
        except (ValueError, UnicodeError) as err:
            raise LoginError("unexpected_response") from err
        if not isinstance(value, dict):
            raise LoginError("unexpected_response")
        return value

    def failure(self, step: str) -> LoginError:
        match = ERROR_SUMMARY.search(self.text)
        summary = html.unescape(match[1]).lower() if match else ""
        reason = next((code for marker, code in ERROR_MARKERS.items() if marker in summary), "unknown")
        detail = f"{step}, HTTP {self.status}, {self.page}, {reason}"
        if self.trace_id:
            detail += f", X5 trace {self.trace_id}"
        _LOGGER.warning("X5 ID: %s", detail)
        if self.status == 429:
            return LoginError("rate_limited", detail=detail)
        if self.page == "login-page-expired":
            return LoginError("expired", detail=detail)
        if self.page in {"auth-call", "mobile-id", "webauthn-authenticate", "webauthn-register"}:
            return LoginError("other_method", detail=detail)
        if step in {"sms_request", "sms_after_call"} and reason == "upstream_error":
            return LoginError("sms_service_error", detail=detail)
        return LoginError("x5_error", detail=detail)


def _capture_cookies(cookies: httpx.Cookies, response: aiohttp.ClientResponse) -> None:
    headers = response.headers.getall("Set-Cookie", [])
    if headers and response.status < 400:
        cookies.extract_cookies(httpx.Response(
            response.status,
            headers=[("Set-Cookie", value) for value in headers],
            request=httpx.Request(response.method, str(response.url)),
        ))


async def _request(
    client: aiohttp.ClientSession,
    method: str,
    url: str,
    *,
    cookies: httpx.Cookies | None = None,
    **kwargs: Any,
) -> Response:
    url = _safe_url(url)
    if cookies is not None:
        request = httpx.Request(method, url, headers=kwargs.pop("headers", None))
        cookies.set_cookie_header(request)
        kwargs["headers"] = dict(request.headers)
    try:
        async with client.request(
            method, url, allow_redirects=False, timeout=HTTP_TIMEOUT, **kwargs
        ) as raw:
            if cookies is not None:
                _capture_cookies(cookies, raw)
            if raw.status in REDIRECTS:
                return Response(raw.status, str(raw.url), raw.headers.get("Location"), "")
            data = bytearray()
            async for chunk in raw.content.iter_chunked(16 * 1024):
                data.extend(chunk)
                if len(data) > MAX_RESPONSE:
                    raise LoginError("unexpected_response")
            # X5 shows this correlation ID on its error page for support.
            cookie = raw.cookies.get("KC_TRACE_ID")
            trace = cookie.value if raw.status >= 400 and cookie is not None else ""
            return Response(
                raw.status, str(raw.url), None, data.decode("utf-8", errors="replace"),
                trace if TRACE_ID.fullmatch(trace) else None,
            )
    except (aiohttp.ClientError, TimeoutError):
        # aiohttp exceptions may embed the authorization URL.
        raise LoginError("cannot_connect") from None


async def _follow(client: aiohttp.ClientSession, response: Response, *, from_post: bool = False) -> Response:
    for _ in range(8):
        if not response.location or _callback(response.location):
            return response
        if from_post and response.status in {307, 308}:
            raise LoginError("unexpected_response")
        response = await _request(client, "GET", urljoin(response.url, response.location))
        from_post = False
    raise LoginError("unexpected_response")


async def _post_form(
    client: aiohttp.ClientSession,
    page: Response,
    data: dict[str, str],
    *,
    action_field: str = "loginAction",
) -> Response:
    action = page.action(action_field)
    origin = str(URL(page.url).origin())
    if URL(action).origin() != URL(origin):
        raise LoginError("unexpected_response")
    response = await _request(client, "POST", action, data=urlencode(data), headers={
        "Origin": origin, "Referer": page.url, "Content-Type": "application/x-www-form-urlencoded",
    })
    return await _follow(client, response, from_post=True)


async def _token_endpoint(
    client: aiohttp.ClientSession, *, cookies: httpx.Cookies | None = None
) -> str:
    discovery = await _request(client, "GET", DISCOVERY, cookies=cookies)
    if not discovery.success:
        raise discovery.failure("discovery")
    endpoint = discovery.json().get("token_endpoint")
    if not isinstance(endpoint, str):
        raise LoginError("unexpected_response")
    return _safe_url(endpoint)


def _credentials(payload: dict[str, Any], previous: dict[str, Any] | None = None) -> dict[str, Any]:
    previous = previous or {}
    access = payload.get("access_token")
    refresh = payload.get("refresh_token") or previous.get("refresh_token")
    if not isinstance(access, str) or not access or not isinstance(refresh, str) or not refresh:
        raise LoginError("unexpected_response")
    now = time.time()
    try:
        access_ttl = int(payload.get("expires_in", 300))
        refresh_ttl = int(payload["refresh_expires_in"]) if "refresh_expires_in" in payload else None
    except (TypeError, ValueError, OverflowError):
        raise LoginError("unexpected_response") from None
    return {
        "account_session_id": previous.get("account_session_id") or uuid4().hex,
        "access_token": access,
        "refresh_token": refresh,
        "expires_at": now + access_ttl,
        "refresh_expires_at": (
            previous.get("refresh_expires_at", 0) if refresh_ttl is None
            else now + refresh_ttl if refresh_ttl > 0 else 0
        ),
    }


class PhoneLogin:
    """One phone/SMS attempt with a private cookie jar and PKCE state."""

    def __init__(self) -> None:
        self.cookies = cookie_jar()
        trace = aiohttp.TraceConfig()
        trace.on_request_end.append(self._capture_login_cookies)
        self.client = aiohttp.ClientSession(timeout=HTTP_TIMEOUT, trace_configs=[trace])
        self.verifier = secrets.token_urlsafe(64)
        self.state = secrets.token_urlsafe(32)
        self.phone = ""
        self.page: Response | None = None
        self.expires = 0.0

    async def close(self) -> None:
        await self.client.close()

    async def _capture_login_cookies(self, _client, _context, params) -> None:
        _capture_cookies(self.cookies, params.response)

    async def start(self, phone: str) -> None:
        self.phone = _phone_for_form(phone)
        discovery = await _request(self.client, "GET", DISCOVERY)
        if not discovery.success:
            raise discovery.failure("discovery")
        endpoint = discovery.json().get("authorization_endpoint")
        if not isinstance(endpoint, str):
            raise LoginError("unexpected_response")
        challenge = base64.urlsafe_b64encode(hashlib.sha256(self.verifier.encode()).digest()).decode().rstrip("=")
        result = await _request(self.client, "GET", endpoint, params={
            "client_id": CLIENT_ID, "redirect_uri": REDIRECT_URI, "response_type": "code",
            "scope": "profile offline_access", "state": self.state,
            "code_challenge": challenge, "code_challenge_method": "S256", "prompt": "login",
        })
        page = await _follow(self.client, result)
        if not page.success or page.page != "start-page":
            raise page.failure("start")
        # The X5 login page sets this first-party cookie before posting the number.
        self.client.cookie_jar.update_cookies({"loginHint": self.phone}, response_url=URL(page.url).origin())
        page = await _post_form(self.client, page, {
            "mobile_phone": self.phone, "rememberMe": "on", "is_browser_support_passkey": "false",
        })
        step = "sms_request"
        if page.success and page.page == "auth-call":
            # This is the form behind X5 ID's «Войти через SMS» button.
            step = "sms_after_call"
            page = await _post_form(self.client, page, {})
        if not page.success or page.page not in SMS_PAGES:
            raise page.failure(step)
        self.page = page
        self.expires = time.monotonic() + 600

    async def verify(self, code: str) -> dict[str, Any] | None:
        if self.page is None or time.monotonic() >= self.expires:
            raise LoginError("expired")
        if self.page.page not in SMS_PAGES:
            raise LoginError("unexpected_response")
        code = code.strip()
        if not re.fullmatch(r"[0-9]{4}", code):
            raise LoginError("invalid_code_format", retry_code=True)
        result = await _post_form(self.client, self.page, {
            "mobile_phone": self.phone, "rememberMe": "on", "code": code,
            **{f"code{i}": digit for i, digit in enumerate(code, 1)},
        })
        if result.success and result.page == MARKETING_PAGE:
            result.action("registrationAction")
            self.page = result
            return None
        if result.status in {200, 400, 401} and result.page in SMS_PAGES:
            self.page = result
            raise LoginError("invalid_code", retry_code=True)
        return await self._exchange(result, "sms_verify")

    async def submit_marketing(self, allow: bool) -> dict[str, Any]:
        if self.page is None or time.monotonic() >= self.expires:
            raise LoginError("expired")
        if self.page.page != MARKETING_PAGE:
            raise LoginError("unexpected_response")
        result = await _post_form(
            self.client,
            self.page,
            {"permission_marketing": "true" if allow else "false"},
            action_field="registrationAction",
        )
        return await self._exchange(result, "marketing_agreement")

    async def _exchange(self, result: Response, step: str) -> dict[str, Any]:
        if result.location and _callback(result.location):
            query = parse_qs(urlsplit(result.location).query)
            if query.get("state") != [self.state] or len(query.get("code", [])) != 1:
                raise LoginError("unexpected_response")
            endpoint = await _token_endpoint(self.client)
            tokens = await _request(self.client, "POST", endpoint, data={
                "grant_type": "authorization_code", "client_id": CLIENT_ID,
                "redirect_uri": REDIRECT_URI, "code": query["code"][0],
                "code_verifier": self.verifier,
            })
            if not tokens.success:
                raise tokens.failure("token_exchange")
            credentials = _credentials(tokens.json())
            credentials["cookies"] = cookie_records(self.cookies)
            return credentials
        raise result.failure(step)


def credential_store(hass: HomeAssistant, storage_id: str) -> Store[dict[str, Any]]:
    return Store(hass, 1, f"{DOMAIN}.{storage_id}.auth", private=True, atomic_writes=True)


class AccountSession:
    """Keep the bearer token current for one HA config entry."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry, store: Store, tokens: dict, http_client: aiohttp.ClientSession) -> None:
        self.hass = hass
        self.entry = entry
        self.store = store
        self.tokens = tokens
        self.http_client = http_client
        self.lock = asyncio.Lock()
        self.requires_login = False

    @property
    def signed_in(self) -> bool:
        return bool(self.tokens.get("refresh_token")) and not self.requires_login

    async def access_token(self, *, rejected_token: str | None = None) -> str:
        async with self.lock:
            now = time.time()
            token = self.tokens.get("access_token")
            if (
                not self.requires_login
                and token
                and token != rejected_token
                and self.tokens.get("expires_at", 0) > now + 30
            ):
                return token
            expiry = self.tokens.get("refresh_expires_at", 0)
            if not self.signed_in or (expiry and expiry <= now):
                self._reauth()
            cookies = cookie_jar(self.tokens.get("cookies"))
            endpoint = await _token_endpoint(self.http_client, cookies=cookies)
            response = await _request(self.http_client, "POST", endpoint, cookies=cookies, data={
                "grant_type": "refresh_token", "client_id": CLIENT_ID,
                "refresh_token": self.tokens["refresh_token"],
            })
            if not response.success:
                if response.status in {400, 401} and response.json().get("error") == "invalid_grant":
                    self._reauth()
                raise response.failure("token_refresh")
            tokens = _credentials(response.json(), self.tokens)
            tokens["cookies"] = cookie_records(cookies)
            await self.store.async_save(tokens)
            self.tokens = tokens
            return tokens["access_token"]

    def _reauth(self) -> None:
        if not self.requires_login:
            self.requires_login = True
            self.entry.async_start_reauth(self.hass)
        raise PyaterochkaAuthError("Sign in again in the Pyaterochka integration in Home Assistant.")
