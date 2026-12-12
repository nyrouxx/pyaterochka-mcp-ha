"""Pyaterochka shopping for Home Assistant."""

from secrets import token_urlsafe
from typing import Any

from aiohttp import DummyCookieJar
import httpx2 as httpx
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EVENT_HOMEASSISTANT_STOP
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.aiohttp_client import async_create_clientsession
from homeassistant.helpers.llm import async_register_api
from homeassistant.helpers.storage import Store

from .auth import AccountSession, credential_store
from .browser_bridge import BRIDGE_KEY, ChromeTransport, ChromeView, chrome_key_store
from .config import Config
from .const import CONF_STORAGE_ID, DOMAIN
from .llm import PyaterochkaAPI
from .session import DeliverySession, delivery_session_store
from .shopping import Shopping


def _shopping_store(hass: HomeAssistant, storage_id: str) -> Store[dict[str, Any]]:
    return Store(hass, 1, f"{DOMAIN}.{storage_id}.shopping", private=True, atomic_writes=True)


async def async_setup(hass: HomeAssistant, config: dict[str, Any]) -> bool:
    """Register the endpoint used by the Chromium add-on."""
    hass.http.register_view(ChromeView(hass))
    return True


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry[Shopping]) -> None:
    """Register the account's tools for Home Assistant's MCP server."""
    storage_id = entry.data[CONF_STORAGE_ID]
    credentials = credential_store(hass, storage_id)
    tokens = await credentials.async_load()
    if not tokens or not tokens.get("refresh_token"):
        raise ConfigEntryAuthFailed("X5 ID sign-in required")
    tokens = {"account_session_id": storage_id, **tokens}
    store = _shopping_store(hass, storage_id)
    config = Config.from_dict(await store.async_load())
    oidc_http = async_create_clientsession(hass, cookie_jar=DummyCookieJar())
    session = AccountSession(hass, entry, credentials, tokens, oidc_http)
    delivery_store = delivery_session_store(hass, storage_id)
    delivery = DeliverySession(
        delivery_store, tokens["account_session_id"],
        await delivery_store.async_load() or {},
    )
    key_store = chrome_key_store(hass, storage_id)
    if not (key := (await key_store.async_load() or {}).get("key")):
        key = token_urlsafe(32)
        await key_store.async_save({"key": key})
    chrome = ChromeTransport(key_store, key)
    delivery_http = httpx.AsyncClient(
        transport=chrome,
        event_hooks={"request": [delivery.async_prepare], "response": [delivery.async_capture]},
    )
    entry.async_on_unload(delivery_http.aclose)

    async def close_browser(_event) -> None:
        await chrome.aclose()

    entry.async_on_unload(hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, close_browser))
    shopping = Shopping(config, session, store, delivery_http, chrome)
    entry.runtime_data = shopping
    entry.async_on_unload(async_register_api(hass, PyaterochkaAPI(hass, shopping)))
    hass.data[BRIDGE_KEY] = chrome

    def remove_bridge() -> None:
        hass.data.pop(BRIDGE_KEY, None)

    def on_browser_ready() -> None:
        if shopping.delivery_setup not in {"loading", "ready"}:
            entry.async_create_background_task(
                hass, shopping.async_initialize_delivery(), "load Pyaterochka delivery",
            )

    entry.async_on_unload(remove_bridge)
    chrome.on_ready = on_browser_ready


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Let Home Assistant unregister the API via the entry cleanup callback."""


async def async_remove_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Remove the local credentials and delivery profiles for the deleted entry."""
    storage_id = entry.data[CONF_STORAGE_ID]
    await credential_store(hass, storage_id).async_remove()
    await chrome_key_store(hass, storage_id).async_remove()
    await delivery_session_store(hass, storage_id).async_remove()
    await _shopping_store(hass, storage_id).async_remove()
