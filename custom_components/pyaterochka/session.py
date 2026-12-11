"""Persist HTTP session data issued by X5 ID and Pyaterochka."""

from __future__ import annotations

import asyncio
from http.cookiejar import Cookie, CookieJar, DefaultCookiePolicy
import logging
from typing import Any

import httpx2 as httpx
from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store

from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)
DELIVERY_API_HOST = "5d.5ka.ru"
DELIVERY_SESSION_HEADERS = {"x-authorization", "x-session-id"}


def cookie_jar(saved: list[dict[str, Any]] | None = None) -> httpx.Cookies:
    """Restore server-issued cookies with their original scope and expiry."""
    policy = DefaultCookiePolicy(strict_ns_domain=DefaultCookiePolicy.DomainStrictNonDomain)
    cookies = httpx.Cookies(CookieJar(policy=policy))
    for data in saved or []:
        fields = dict(data)
        fields["rest"] = fields.pop("_rest", {})
        cookies.jar.set_cookie(Cookie(**fields))
    cookies.jar.clear_expired_cookies()
    return cookies


def cookie_records(cookies: httpx.Cookies) -> list[dict[str, Any]]:
    cookies.jar.clear_expired_cookies()
    return [dict(vars(cookie)) for cookie in cookies.jar]


def delivery_session_store(hass: HomeAssistant, storage_id: str) -> Store[dict[str, Any]]:
    return Store(hass, 1, f"{DOMAIN}.{storage_id}.delivery_session", private=True, atomic_writes=True)


def is_delivery_api(url: httpx.URL) -> bool:
    return (
        url.scheme == "https"
        and url.host == DELIVERY_API_HOST
        and url.port in (None, 443)
        and url.path.startswith("/api/")
    )


class DeliverySession:
    """Send only cookies and session headers issued by the delivery API."""

    def __init__(
        self, store: Store[dict[str, Any]], account_session_id: str, data: dict[str, Any]
    ) -> None:
        self.store = store
        self.account_session_id = account_session_id
        self.saved = data if data.get("account_session_id") == account_session_id else {}
        self.cookies = cookie_jar(self.saved.get("cookies"))
        self.headers: dict[str, str] = {
            name: value
            for name, value in self.saved.get("headers", {}).items()
            if name in DELIVERY_SESSION_HEADERS
        }
        self.lock = asyncio.Lock()

    async def async_prepare(self, request: httpx.Request) -> None:
        request.headers.pop("Cookie", None)
        for name in DELIVERY_SESSION_HEADERS:
            request.headers.pop(name, None)
        if is_delivery_api(request.url):
            self.cookies.set_cookie_header(request)
            request.headers.update(self.headers)

    async def async_capture(self, response: httpx.Response) -> None:
        media_type = response.headers.get("content-type", "").partition(";")[0].lower()
        if not (
            response.is_success
            and is_delivery_api(response.request.url)
            and (
                media_type == "application/json"
                or media_type.endswith("+json")
                or response.status_code == 204
            )
        ):
            return
        async with self.lock:
            self.cookies.extract_cookies(response)
            for name in DELIVERY_SESSION_HEADERS:
                if name in response.headers:
                    value = response.headers[name].strip()
                    if value:
                        self.headers[name] = value
                    else:
                        self.headers.pop(name, None)
            data = {
                "account_session_id": self.account_session_id,
                "cookies": cookie_records(self.cookies),
                "headers": dict(self.headers),
            }
            if data != self.saved and (self.saved or data["headers"] or data["cookies"]):
                try:
                    await self.store.async_save(data)
                except OSError:
                    _LOGGER.warning("Could not save the Pyaterochka delivery session")
                else:
                    self.saved = data
