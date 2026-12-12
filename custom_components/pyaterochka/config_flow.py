"""Configure an X5 ID account from Devices & Services."""

from __future__ import annotations

from uuid import uuid4

import probatio as vol
from homeassistant import config_entries
from homeassistant.core import callback
from homeassistant.helpers.selector import TextSelector, TextSelectorConfig, TextSelectorType

from .auth import LoginError, PhoneLogin, credential_store
from .const import CONF_STORAGE_ID, DOMAIN, NAME
from .shopping import Shopping

PHONE_SCHEMA = vol.Schema({
    vol.Required("phone"): TextSelector(TextSelectorConfig(type=TextSelectorType.TEL)),
})
CODE_SCHEMA = vol.Schema({
    vol.Required("code"): TextSelector(TextSelectorConfig(
        type=TextSelectorType.PASSWORD, autocomplete="one-time-code",
    )),
})
MARKETING_SCHEMA = vol.Schema({
    vol.Required("allow_marketing", default=False): bool,
})


class PyaterochkaConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Set up or reauthorize the account bound to the shared cart."""

    VERSION = 1
    _login: PhoneLogin | None = None

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: config_entries.ConfigEntry) -> config_entries.OptionsFlow:
        return DeliveryOptionsFlow()

    async def async_step_user(self, user_input=None):
        """Allow a single configured account."""
        await self.async_set_unique_id(DOMAIN)
        self._abort_if_unique_id_configured()
        return await self.async_step_phone(user_input)

    async def async_step_reauth(self, entry_data):
        """Ask for a fresh X5 ID sign-in."""
        return await self.async_step_phone()

    async def async_step_phone(self, user_input=None):
        """Request a code after the user enters their number."""
        if user_input is None:
            return self.async_show_form(step_id="phone", data_schema=PHONE_SCHEMA)

        await self._close_login()
        self._login = PhoneLogin()
        try:
            await self._login.start(user_input["phone"])
        except LoginError as error:
            await self._close_login()
            return self._phone_error(error)
        except BaseException:
            await self._close_login()
            raise
        return await self.async_step_code()

    async def async_step_code(self, user_input=None):
        """Exchange the SMS code for OAuth tokens."""
        if self._login is None:
            return await self.async_step_phone()
        if user_input is None:
            return self.async_show_form(step_id="code", data_schema=CODE_SCHEMA)

        try:
            tokens = await self._login.verify(user_input["code"])
        except LoginError as error:
            if error.retry_code:
                return self.async_show_form(step_id="code", data_schema=CODE_SCHEMA, errors={"code": error.key})
            await self._close_login()
            return self._phone_error(error)
        except BaseException:
            await self._close_login()
            raise
        if tokens is None:
            return await self.async_step_marketing()
        return await self._save_tokens(tokens)

    async def async_step_marketing(self, user_input=None):
        """Send the user's choice about X5 ID marketing messages."""
        if self._login is None:
            return await self.async_step_phone()
        if user_input is None:
            return self.async_show_form(step_id="marketing", data_schema=MARKETING_SCHEMA)

        try:
            tokens = await self._login.submit_marketing(user_input["allow_marketing"])
        except LoginError as error:
            await self._close_login()
            return self._phone_error(error)
        except BaseException:
            await self._close_login()
            raise
        return await self._save_tokens(tokens)

    async def _save_tokens(self, tokens):
        await self._close_login()

        if self.context.get("source") == config_entries.SOURCE_REAUTH:
            entry = self._get_reauth_entry()
            await credential_store(self.hass, entry.data[CONF_STORAGE_ID]).async_save(tokens)
            return self.async_update_reload_and_abort(entry)

        self._abort_if_unique_id_configured()
        storage_id = uuid4().hex
        await credential_store(self.hass, storage_id).async_save(tokens)
        return self.async_create_entry(title=NAME, data={CONF_STORAGE_ID: storage_id})

    def _phone_error(self, error: LoginError):
        return self.async_show_form(
            step_id="phone",
            data_schema=PHONE_SCHEMA,
            errors={"phone" if error.key == "invalid_phone" else "base": error.key},
            description_placeholders=(
                {"detail": error.detail} if error.key in {"x5_error", "sms_service_error"} else None
            ),
        )

    async def _close_login(self) -> None:
        if self._login is not None:
            login, self._login = self._login, None
            await login.close()

    @callback
    def async_remove(self) -> None:
        """Close the session when the user cancels the setup dialog."""
        if self._login is not None:
            self.hass.async_create_task(self._close_login())


class DeliveryOptionsFlow(config_entries.OptionsFlow):
    """Pair Chrome and refresh the delivery setup."""

    async def async_step_init(self, user_input=None):
        entry: config_entries.ConfigEntry[Shopping] = self.config_entry
        if entry.state is not config_entries.ConfigEntryState.LOADED:
            return self.async_abort(reason="not_loaded")
        shopping = entry.runtime_data
        errors = {}
        if user_input is not None:
            if user_input["rotate_chrome_key"]:
                await shopping.chrome.rotate_key()
            elif not shopping.chrome.tab_ready:
                errors["base"] = (
                    "chrome_tab_required" if shopping.chrome.socket is not None else "chrome_required"
                )
            else:
                await shopping.async_initialize_delivery(refresh=True)
                if shopping.delivery_setup == "ready":
                    return self.async_create_entry(title="", data=dict(entry.options))
                errors["base"] = shopping.delivery_setup

        return self.async_show_form(
            step_id="init",
            data_schema=vol.Schema({vol.Required("rotate_chrome_key", default=False): bool}),
            errors=errors,
            description_placeholders={
                "chrome_key": shopping.chrome.key,
                "detail": shopping.delivery_error or "",
            },
        )
