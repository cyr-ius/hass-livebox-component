"""Tests for the Livebox integration setup helpers and services."""

from unittest.mock import AsyncMock, MagicMock

import pytest
from aiosysbus.exceptions import HttpRequestFailed
from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.core import Context, HomeAssistant
from homeassistant.exceptions import (
    HomeAssistantError,
    ServiceValidationError,
    Unauthorized,
)
from homeassistant.helpers import device_registry as dr
from homeassistant.setup import async_setup_component
from pytest_homeassistant.common import MockUser
from pytest_homeassistant.typing import WebSocketGenerator

from custom_components.livebox.const import (
    CONF_DISPLAY_DEVICES,
    DEFAULT_DISPLAY_DEVICES,
    DISPLAY_DEVICES_ALL,
    DOMAIN,
)


async def test_remove_call_missed_targets_loaded_entries(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    AIOSysbus: AsyncMock | MagicMock,
) -> None:
    """The service clears the call list of loaded entries only."""
    clear = AIOSysbus.voiceservice.async_clear_calllist = AsyncMock()
    await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()

    await hass.services.async_call(
        DOMAIN,
        "remove_call_missed",
        {"call_id": "1", "config_entry_id": config_entry.entry_id},
        blocking=True,
    )
    clear.assert_awaited_once_with({"callId": "1"})

    # Field name before 3.0.0.
    clear.reset_mock()
    await hass.services.async_call(
        DOMAIN, "remove_call_missed", {"callId": "2"}, blocking=True
    )
    clear.assert_awaited_once_with({"callId": "2"})

    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(
            DOMAIN, "remove_call_missed", {"config_entry_id": "unknown"}, blocking=True
        )

    # The service outlives the entry and no longer reaches its coordinator.
    assert await hass.config_entries.async_unload(config_entry.entry_id)
    clear.reset_mock()
    await hass.services.async_call(DOMAIN, "remove_call_missed", {}, blocking=True)
    clear.assert_not_awaited()


@pytest.mark.usefixtures("AIOSysbus")
async def test_livebox_device_cannot_be_removed(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    hass_ws_client: WebSocketGenerator,
) -> None:
    """Client devices can be removed from the UI, the Livebox itself cannot."""
    assert await async_setup_component(hass, "config", {})
    await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()

    device_registry = dr.async_get(hass)
    gateway = device_registry.async_get_device_by_identifier(
        (DOMAIN, "012345678901234"), config_entry.entry_id
    )
    assert gateway is not None
    client_device = next(
        device
        for device in dr.async_entries_for_config_entry(
            device_registry, config_entry.entry_id
        )
        if device.id != gateway.id
    )

    client = await hass_ws_client(hass)

    async def _remove(device_id: str) -> bool:
        await client.send_json_auto_id(
            {
                "type": "config/device_registry/remove",
                "device_id": device_id,
            }
        )
        return (await client.receive_json())["success"]

    assert not await _remove(gateway.id)
    assert await _remove(client_device.id)


async def test_remove_call_missed_requires_admin(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    AIOSysbus: AsyncMock | MagicMock,
    hass_admin_user: MockUser,
    hass_read_only_user: MockUser,
) -> None:
    """Only administrators can clear the call list."""
    clear = AIOSysbus.voiceservice.async_clear_calllist = AsyncMock()
    await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()

    with pytest.raises(Unauthorized):
        await hass.services.async_call(
            DOMAIN,
            "remove_call_missed",
            {},
            blocking=True,
            context=Context(user_id=hass_read_only_user.id),
        )
    clear.assert_not_awaited()

    await hass.services.async_call(
        DOMAIN,
        "remove_call_missed",
        {},
        blocking=True,
        context=Context(user_id=hass_admin_user.id),
    )
    clear.assert_awaited_once()


async def test_remove_call_missed_communication_error(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    AIOSysbus: AsyncMock | MagicMock,
) -> None:
    """A Livebox error while clearing calls is reported as a translated error."""
    AIOSysbus.voiceservice.async_clear_calllist = AsyncMock(
        side_effect=HttpRequestFailed("boom")
    )
    await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()

    with pytest.raises(HomeAssistantError) as err:
        await hass.services.async_call(DOMAIN, "remove_call_missed", {}, blocking=True)

    assert err.value.translation_key == "communication_error"


@pytest.mark.parametrize(
    ("stored", "migrated"),
    [
        ("All", DISPLAY_DEVICES_ALL),
        ("Active only", DEFAULT_DISPLAY_DEVICES),
        ("Active", DEFAULT_DISPLAY_DEVICES),
    ],
)
@pytest.mark.usefixtures("AIOSysbus")
async def test_migrate_device_tracker_mode(
    hass: HomeAssistant, config_entry: ConfigEntry, stored: str, migrated: str
) -> None:
    """Entries of 1.1 store the device tracker mode as translation keys."""
    hass.config_entries.async_update_entry(
        config_entry,
        options={**config_entry.options, CONF_DISPLAY_DEVICES: stored},
        minor_version=1,
    )

    await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()

    assert config_entry.minor_version == 2
    assert config_entry.options[CONF_DISPLAY_DEVICES] == migrated


async def test_migrate_from_future_version(
    hass: HomeAssistant, config_entry: ConfigEntry
) -> None:
    """An entry created by a newer version of the integration is not loaded."""
    hass.config_entries.async_update_entry(config_entry, version=2)

    await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()

    assert config_entry.state == ConfigEntryState.MIGRATION_ERROR
