"""Config flow to configure Livebox."""

import logging
from collections.abc import Mapping
from contextlib import suppress
from typing import Any

import probatio as vol
from aiosysbus import AIOSysbus
from aiosysbus.exceptions import (
    AiosysbusException,
    AuthenticationFailed,
    HttpRequestFailed,
    InsufficientPermissionsError,
    RetrieveFailed,
)
from homeassistant import config_entries
from homeassistant.config_entries import ConfigEntry, ConfigFlowResult
from homeassistant.const import CONF_HOST, CONF_PASSWORD, CONF_PORT, CONF_USERNAME
from homeassistant.core import callback
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.aiohttp_client import async_create_clientsession
from homeassistant.helpers.selector import (
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
)
from homeassistant.helpers.service_info.ssdp import ATTR_UPNP_SERIAL, SsdpServiceInfo

from .const import (
    CONF_DISPLAY_DEVICES,
    CONF_LAN_TRACKING,
    CONF_PUSH_EVENTS,
    CONF_TRACKING_TIMEOUT,
    CONF_USE_TLS,
    CONF_VERIFY_TLS,
    CONF_WAN_ACCESS,
    CONF_WIFI_TRACKING,
    DEFAULT_DISPLAY_DEVICES,
    DEFAULT_HOST,
    DEFAULT_LAN_TRACKING,
    DEFAULT_PORT,
    DEFAULT_PUSH_EVENTS,
    DEFAULT_TRACKING_TIMEOUT,
    DEFAULT_USERNAME,
    DEFAULT_WAN_ACCESS,
    DEFAULT_WIFI_TRACKING,
    DISPLAY_DEVICES_ALL,
    DOMAIN,
)

DATA_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_HOST, default=DEFAULT_HOST): str,
        vol.Required(CONF_USERNAME, default=DEFAULT_USERNAME): str,
        vol.Required(CONF_PASSWORD): str,
        vol.Required(CONF_PORT, default=DEFAULT_PORT): cv.port,
        vol.Required(CONF_USE_TLS, default=False): bool,
        vol.Required(CONF_VERIFY_TLS, default=True): bool,
    }
)

REAUTH_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_USERNAME): str,
        vol.Required(CONF_PASSWORD): str,
    }
)

_LOGGER = logging.getLogger(__name__)


class LiveboxFlowHandler(config_entries.ConfigFlow, domain=DOMAIN):
    """Handle a Livebox config flow."""

    VERSION = 1
    MINOR_VERSION = 2

    @staticmethod
    @callback
    def async_get_options_flow(
        config_entry: ConfigEntry,
    ) -> LiveboxOptionsFlowHandler:
        """Get option flow."""
        return LiveboxOptionsFlowHandler()

    async def _async_validate_input(
        self, user_input: Mapping[str, Any]
    ) -> tuple[dict[str, Any] | None, dict[str, str]]:
        """Validate user credentials against the Livebox."""
        errors: dict[str, str] = {}
        api: Any = AIOSysbus(
            username=user_input[CONF_USERNAME],
            password=user_input[CONF_PASSWORD],
            session=async_create_clientsession(self.hass),
            host=user_input[CONF_HOST],
            port=user_input[CONF_PORT],
            use_tls=user_input[CONF_USE_TLS],
            verify_tls=user_input[CONF_VERIFY_TLS],
        )

        try:
            await api.async_connect()
            await api.async_get_permissions()
            infos = await api.deviceinfo.async_get_deviceinfo()
        except AuthenticationFailed as err:
            _LOGGER.warning("Fail to authenticate to the Livebox: %s", err)
            errors["base"] = "login_incorrect"
        except InsufficientPermissionsError as err:
            _LOGGER.warning(
                "Insufficient permissions error occurred connecting to the Livebox: %s",
                err,
            )
            errors["base"] = "insufficient_permission"
        except (RetrieveFailed, HttpRequestFailed) as err:
            _LOGGER.warning("Fail to connect to the Livebox: %s", err)
            errors["base"] = "cannot_connect"
        except AiosysbusException:
            _LOGGER.exception("Unknown error connecting to the Livebox")
            errors["base"] = "unknown"
        else:
            if infos.get("status", {}).get("SerialNumber") is not None:
                return infos, errors

            errors["base"] = "cannot_connect"
        finally:
            # The integration opens its own session once set up.
            with suppress(AiosysbusException):
                await api.async_logout()

        return None, errors

    def _get_data_schema(
        self, suggested_values: Mapping[str, Any] | None = None
    ) -> vol.Schema:
        """Build the config form schema."""
        schema = DATA_SCHEMA
        if suggested_values:
            schema = self.add_suggested_values_to_schema(schema, suggested_values)
        return schema

    async def async_step_user(
        self, user_input: Mapping[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle a flow initialized by the user."""
        errors: dict[str, str] = {}
        if user_input:
            infos, errors = await self._async_validate_input(user_input)
            if (
                infos
                and (sn := infos.get("status", {}).get("SerialNumber")) is not None
            ):
                await self.async_set_unique_id(sn)
                self._abort_if_unique_id_configured()

                product_class = infos["status"].get("ProductClass") or (
                    DOMAIN.capitalize()
                )
                return self.async_create_entry(
                    title=f"{product_class} ({sn})",
                    data=user_input,
                )

        return self.async_show_form(
            step_id="user", data_schema=self._get_data_schema(), errors=errors
        )

    async def async_step_ssdp(
        self, discovery_info: SsdpServiceInfo
    ) -> ConfigFlowResult:
        """Handle a discovered device."""
        unique_id = discovery_info.upnp[ATTR_UPNP_SERIAL]
        await self.async_set_unique_id(unique_id)
        # Announcements are not authenticated: following a new address would send
        # the stored credentials to any host claiming this serial number.
        self._abort_if_unique_id_configured()
        return await self.async_step_user()

    async def async_step_reconfigure(
        self, user_input: Mapping[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle a reconfiguration flow."""
        entry = self._get_reconfigure_entry()
        errors: dict[str, str] = {}

        if user_input:
            infos, errors = await self._async_validate_input(user_input)
            if (
                infos
                and (sn := infos.get("status", {}).get("SerialNumber")) is not None
            ):
                await self.async_set_unique_id(sn)
                self._abort_if_unique_id_mismatch()
                return self.async_update_reload_and_abort(
                    entry,
                    data=user_input,
                )

        return self.async_show_form(
            step_id="reconfigure",
            # The form is sent to the browser: never prefill the stored password.
            data_schema=self._get_data_schema(
                {k: v for k, v in entry.data.items() if k != CONF_PASSWORD}
            ),
            errors=errors,
        )

    async def async_step_reauth(
        self, entry_data: Mapping[str, Any]
    ) -> ConfigFlowResult:
        """Handle a rejected password."""
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: Mapping[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask for new credentials."""
        entry = self._get_reauth_entry()
        errors: dict[str, str] = {}

        if user_input:
            infos, errors = await self._async_validate_input(
                {**entry.data, **user_input}
            )
            if (
                infos
                and (sn := infos.get("status", {}).get("SerialNumber")) is not None
            ):
                await self.async_set_unique_id(sn)
                self._abort_if_unique_id_mismatch()
                return self.async_update_reload_and_abort(
                    entry, data_updates=user_input
                )

        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=self.add_suggested_values_to_schema(
                REAUTH_SCHEMA, {CONF_USERNAME: entry.data[CONF_USERNAME]}
            ),
            description_placeholders={"name": entry.title},
            errors=errors,
        )


class LiveboxOptionsFlowHandler(config_entries.OptionsFlowWithReload):
    """Handle option."""

    async def async_step_init(
        self, user_input: Mapping[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle a flow initialized by the user."""
        if user_input:
            return self.async_create_entry(title="", data=user_input)

        return self.async_show_form(
            step_id="init",
            data_schema=self.add_suggested_values_to_schema(
                vol.Schema(
                    {
                        vol.Required(
                            CONF_WIFI_TRACKING, default=DEFAULT_WIFI_TRACKING
                        ): bool,
                        vol.Required(
                            CONF_LAN_TRACKING, default=DEFAULT_LAN_TRACKING
                        ): bool,
                        vol.Required(
                            CONF_TRACKING_TIMEOUT, default=DEFAULT_TRACKING_TIMEOUT
                        ): int,
                        vol.Required(
                            CONF_DISPLAY_DEVICES, default=DEFAULT_DISPLAY_DEVICES
                        ): SelectSelector(
                            SelectSelectorConfig(
                                options=[DISPLAY_DEVICES_ALL, DEFAULT_DISPLAY_DEVICES],
                                mode=SelectSelectorMode.DROPDOWN,
                                translation_key=CONF_DISPLAY_DEVICES,
                            )
                        ),
                        vol.Required(CONF_WAN_ACCESS, default=DEFAULT_WAN_ACCESS): bool,
                        vol.Required(
                            CONF_PUSH_EVENTS, default=DEFAULT_PUSH_EVENTS
                        ): bool,
                    },
                ),
                self.config_entry.options,
            ),
        )
