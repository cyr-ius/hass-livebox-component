"""Orange Livebox."""

import logging
import re

import probatio as vol
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import ATTR_CONFIG_ENTRY_ID, EVENT_HOMEASSISTANT_STOP
from homeassistant.core import Event, HomeAssistant, ServiceCall
from homeassistant.exceptions import ConfigEntryNotReady, ServiceValidationError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.service import async_register_admin_service
from homeassistant.helpers.typing import ConfigType

from .const import (
    ATTR_CALL_ID,
    CALLID,
    CONF_DISPLAY_DEVICES,
    CONF_WAN_ACCESS,
    DEFAULT_DISPLAY_DEVICES,
    DEFAULT_WAN_ACCESS,
    DISPLAY_DEVICES_ALL,
    DOMAIN,
    PLATFORMS,
)
from .coordinator import LiveboxDataUpdateCoordinator
from .helpers import async_call_api, device_info_as_dict

type LiveboxConfigEntry = ConfigEntry[LiveboxDataUpdateCoordinator]

CALLMISSED_SCHEMA = vol.Schema(
    {
        vol.Optional(ATTR_CALL_ID): str,
        # Name of the field before 3.0.0, still accepted.
        vol.Optional(CALLID): str,
        vol.Optional(ATTR_CONFIG_ENTRY_ID): str,
    }
)
CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)

_LOGGER = logging.getLogger(__name__)

# Matches the legacy format: "{mac}_wan_access" where mac contains colons/hyphens.
# e.g. "AA:BB:CC:DD:EE:FF_wan_access"
_LEGACY_WAN_ACCESS_RE = re.compile(
    r"^([0-9A-Fa-f]{2}[:\-]){5}[0-9A-Fa-f]{2}_wan_access$"
)


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Set up the Livebox integration."""

    async def async_remove_cmissed(call: ServiceCall) -> None:
        """Clear the call list of one Livebox, or of all of them."""
        entry_id = call.data.get(ATTR_CONFIG_ENTRY_ID)
        entries: list[LiveboxConfigEntry] = [
            entry
            for entry in hass.config_entries.async_loaded_entries(DOMAIN)
            if entry_id is None or entry.entry_id == entry_id
        ]
        if entry_id is not None and not entries:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="entry_not_loaded",
                translation_placeholders={"entry_id": entry_id},
            )
        for entry in entries:
            coordinator = entry.runtime_data
            await async_call_api(
                coordinator.api.voiceservice.async_clear_calllist(
                    {CALLID: call.data.get(ATTR_CALL_ID, call.data.get(CALLID))}
                )
            )
            await coordinator.async_refresh()

    async_register_admin_service(
        hass,
        DOMAIN,
        "remove_call_missed",
        async_remove_cmissed,
        schema=CALLMISSED_SCHEMA,
    )
    return True


async def async_migrate_entry(hass: HomeAssistant, entry: LiveboxConfigEntry) -> bool:
    """Migrate an old config entry."""
    if entry.version > 1:
        return False
    if entry.minor_version < 2:
        # 1.2: the device tracker mode values become translation keys.
        options = dict(entry.options)
        if CONF_DISPLAY_DEVICES in options:
            options[CONF_DISPLAY_DEVICES] = (
                DISPLAY_DEVICES_ALL
                if options[CONF_DISPLAY_DEVICES] == "All"
                else DEFAULT_DISPLAY_DEVICES
            )
        hass.config_entries.async_update_entry(entry, options=options, minor_version=2)
    return True


def _migrate_wan_access_unique_ids(
    hass: HomeAssistant,
    entry: LiveboxConfigEntry,
    serial: str,
) -> None:
    """Migrate WAN access switch unique_ids from legacy {mac}_wan_access format.

    Prior to this fix (item 2b / issue #287), DeviceWANAccessSwitch set
    unique_id = description.key = "{mac}_wan_access" — without the serial-number
    prefix used by every other entity. This caused collisions when two Livebox
    boxes were configured.

    Migration: rename to "{serial}_{mac}_wan_access" so existing entities are
    not orphaned after the upgrade.
    """
    entity_registry = er.async_get(hass)
    migrated = 0
    for entity_entry in er.async_entries_for_config_entry(
        entity_registry, entry.entry_id
    ):
        uid = entity_entry.unique_id
        if uid and _LEGACY_WAN_ACCESS_RE.match(uid):
            new_uid = f"{serial}_{uid}"
            _LOGGER.info(
                "Migrating WAN access switch unique_id: %s → %s (issue #287)",
                uid,
                new_uid,
            )
            entity_registry.async_update_entity(
                entity_entry.entity_id, new_unique_id=new_uid
            )
            migrated += 1
    if migrated:
        _LOGGER.info(
            "Migrated %d WAN access switch unique_id(s) for entry %s",
            migrated,
            entry.entry_id,
        )


def _remove_wan_access_switches(hass: HomeAssistant, entry: LiveboxConfigEntry) -> None:
    """Remove the WAN access switches when the option turns them off."""
    entity_registry = er.async_get(hass)
    for entity_entry in er.async_entries_for_config_entry(
        entity_registry, entry.entry_id
    ):
        if entity_entry.domain == "switch" and entity_entry.unique_id.endswith(
            "_wan_access"
        ):
            entity_registry.async_remove(entity_entry.entity_id)


async def async_setup_entry(hass: HomeAssistant, entry: LiveboxConfigEntry) -> bool:
    """Set up Livebox as config entry."""
    coordinator = LiveboxDataUpdateCoordinator(hass, entry)
    try:
        await coordinator.async_config_entry_first_refresh()
    except ConfigEntryNotReady:
        # The next attempt opens a new session, release this one.
        await coordinator.async_logout()
        raise

    # If unique_id was cleared (migration) or missing, set it from SerialNumber
    if entry.unique_id is None and coordinator.unique_id:
        hass.config_entries.async_update_entry(entry, unique_id=coordinator.unique_id)

    # Migrate legacy WAN access switch unique_ids (issue #287)
    if coordinator.unique_id:
        _migrate_wan_access_unique_ids(hass, entry, coordinator.unique_id)

    if not entry.options.get(CONF_WAN_ACCESS, DEFAULT_WAN_ACCESS):
        _remove_wan_access_switches(hass, entry)

    entry.runtime_data = coordinator

    # Entries are not unloaded when Home Assistant stops.
    async def async_logout_on_stop(event: Event) -> None:
        await coordinator.async_logout()

    entry.async_on_unload(
        hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, async_logout_on_stop)
    )

    # Register the Livebox first so per-device entities can use it as via_device_id.
    dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id, **device_info_as_dict(coordinator.device_info)
    )

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    coordinator.async_start_listening()

    return True


async def async_unload_entry(hass: HomeAssistant, entry: LiveboxConfigEntry) -> bool:
    """Unload a config entry."""
    if unload_ok := await hass.config_entries.async_unload_platforms(entry, PLATFORMS):
        await entry.runtime_data.async_logout()
    return unload_ok


async def async_remove_config_entry_device(
    hass: HomeAssistant, config_entry: LiveboxConfigEntry, device_entry: dr.DeviceEntry
) -> bool:
    """Remove config entry from a device, except the Livebox itself."""
    gateway = config_entry.runtime_data.get_parent_device_identifier(None)
    return gateway not in device_entry.identifiers
