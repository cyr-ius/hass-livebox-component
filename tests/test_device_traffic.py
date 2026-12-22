"""Tests for the per-device traffic sensors (HomeLan getDeviceResults)."""

from unittest.mock import AsyncMock

import homeassistant.helpers.entity_registry as er
import pytest
from aiosysbus.exceptions import HttpRequestFailed
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import STATE_UNKNOWN, UnitOfDataRate
from homeassistant.core import HomeAssistant

from custom_components.livebox.const import CONF_LAN_TRACKING, DOMAIN

from .helpers import object_not_found

WIRED_MAC = "AA:AA:AA:AA:AA:01"
WIFI_MAC = "AA:AA:AA:AA:AA:02"


def _add_devices(AIOSysbus: AsyncMock) -> None:
    """Add one wired and one Wi-Fi client to the mocked router."""
    AIOSysbus.__devices["status"].extend(
        [
            {
                "Key": WIRED_MAC,
                "Name": "Wired PC",
                "PhysAddress": WIRED_MAC,
                "Active": True,
                "Tags": "lan edev mac physical eth ipv4 dhcp events",
                "InterfaceName": "eth1",
            },
            {
                "Key": WIFI_MAC,
                "Name": "Phone",
                "PhysAddress": WIFI_MAC,
                "Active": True,
                "Tags": "lan edev mac physical wifi ipv4 dhcp events",
                "InterfaceName": "vap5g0priv0",
            },
        ]
    )


def _set_readings(AIOSysbus: AsyncMock, readings: dict[str, list]) -> None:
    """Set the getDeviceResults response, keyed by MAC address."""
    AIOSysbus.api_raw["HomeLan.async_get_devices_results"]["status"] = {
        mac: {"Interface": "eth1", "Traffic": traffic}
        for mac, traffic in readings.items()
    }


async def _setup(hass: HomeAssistant, config_entry: ConfigEntry) -> None:
    hass.config_entries.async_update_entry(
        config_entry, options={**config_entry.options, CONF_LAN_TRACKING: True}
    )
    await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()


def _entity_id(
    hass: HomeAssistant, config_entry: ConfigEntry, mac: str, key: str
) -> str | None:
    fragment = mac.lower().replace(":", "_")
    return er.async_get(hass).async_get_entity_id(
        "sensor",
        DOMAIN,
        f"{config_entry.runtime_data.unique_id}_{fragment}_{key}",
    )


def _state(hass: HomeAssistant, config_entry: ConfigEntry, mac: str, key: str) -> str:
    entity_id = _entity_id(hass, config_entry, mac, key)
    assert entity_id is not None, key
    state = hass.states.get(entity_id)
    assert state is not None, key
    return state.state


@pytest.mark.usefixtures("entity_registry_enabled_by_default")
@pytest.mark.parametrize("AIOSysbus", ["7.1"], indirect=True)
async def test_traffic_sensors_for_wired_and_wifi_devices(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    AIOSysbus: AsyncMock,
) -> None:
    """Wired and Wi-Fi clients expose their traffic in Mbit/s, device side."""
    _add_devices(AIOSysbus)
    _set_readings(
        AIOSysbus,
        {
            # Bits over the 30 s interval: the newest reading is used.
            WIRED_MAC: [
                {"Timestamp": 1797708967, "Rx_Counter": 30000000, "Tx_Counter": 0},
                {"Timestamp": 1797708997, "Rx_Counter": 960000000, "Tx_Counter": 3e6},
            ],
            WIFI_MAC: [
                {
                    "Timestamp": 1797708997,
                    "Rx_Counter": 457703736,
                    "Tx_Counter": 2641944,
                }
            ],
        },
    )

    await _setup(hass, config_entry)

    # Sensors enabled at setup are polled from the next update on.
    await config_entry.runtime_data.async_refresh()
    await hass.async_block_till_done()

    assert _state(hass, config_entry, WIRED_MAC, "traffic_download_rate") == "32.0"
    assert _state(hass, config_entry, WIRED_MAC, "traffic_upload_rate") == "0.1"
    assert _state(hass, config_entry, WIFI_MAC, "traffic_download_rate") == "15.26"
    assert _state(hass, config_entry, WIFI_MAC, "traffic_upload_rate") == "0.09"
    entity_id = _entity_id(hass, config_entry, WIRED_MAC, "traffic_download_rate")
    assert entity_id is not None
    state = hass.states.get(entity_id)
    assert state is not None
    assert state.attributes["unit_of_measurement"] == (
        UnitOfDataRate.MEGABITS_PER_SECOND
    )
    AIOSysbus.homelan.async_get_devices_results.assert_any_await(
        {"DeviceName": WIRED_MAC, "NumberOfReadings": 1}
    )

    # The next update follows the router.
    _set_readings(
        AIOSysbus,
        {WIRED_MAC: [{"Timestamp": 1, "Rx_Counter": 3000000, "Tx_Counter": 0}]},
    )
    await config_entry.runtime_data.async_refresh()
    await hass.async_block_till_done()
    assert _state(hass, config_entry, WIRED_MAC, "traffic_download_rate") == "0.1"
    assert (
        _state(hass, config_entry, WIFI_MAC, "traffic_download_rate") == STATE_UNKNOWN
    )


@pytest.mark.parametrize("AIOSysbus", ["7.1"], indirect=True)
async def test_traffic_sensors_disabled_by_default_are_not_polled(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    AIOSysbus: AsyncMock,
) -> None:
    """Disabled traffic sensors exist but cost no request to the router."""
    _add_devices(AIOSysbus)

    await _setup(hass, config_entry)

    entity_id = _entity_id(hass, config_entry, WIRED_MAC, "traffic_download_rate")
    assert entity_id is not None
    entry = er.async_get(hass).async_get(entity_id)
    assert entry is not None
    assert entry.disabled_by is er.RegistryEntryDisabler.INTEGRATION
    AIOSysbus.homelan.async_get_devices_results.assert_not_awaited()
    assert config_entry.runtime_data.data["devices_traffic"] == {}


@pytest.mark.usefixtures("entity_registry_enabled_by_default")
@pytest.mark.parametrize("AIOSysbus", ["7.1"], indirect=True)
async def test_no_traffic_sensors_when_recording_is_off(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    AIOSysbus: AsyncMock,
) -> None:
    """No traffic sensor when the router does not record devices."""
    _add_devices(AIOSysbus)
    AIOSysbus.homelan.async_get_devices_status.return_value = {"status": False}

    await _setup(hass, config_entry)

    assert config_entry.runtime_data.data["devices_traffic"] is None
    assert _entity_id(hass, config_entry, WIRED_MAC, "traffic_download_rate") is None
    AIOSysbus.homelan.async_get_devices_results.assert_not_awaited()


@pytest.mark.usefixtures("entity_registry_enabled_by_default")
@pytest.mark.parametrize("AIOSysbus", ["7.1"], indirect=True)
async def test_no_traffic_sensors_when_unsupported(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    AIOSysbus: AsyncMock,
) -> None:
    """A router without per-device recording is checked once only."""
    _add_devices(AIOSysbus)
    AIOSysbus.homelan.async_get_devices_status.side_effect = object_not_found(
        "getDevicesStatus"
    )

    await _setup(hass, config_entry)
    await config_entry.runtime_data.async_refresh()

    assert config_entry.runtime_data.data["devices_traffic"] is None
    assert _entity_id(hass, config_entry, WIRED_MAC, "traffic_download_rate") is None
    assert AIOSysbus.homelan.async_get_devices_status.await_count == 1


@pytest.mark.usefixtures("entity_registry_enabled_by_default")
@pytest.mark.parametrize("AIOSysbus", ["7.1"], indirect=True)
async def test_traffic_support_checked_again_after_transient_error(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    AIOSysbus: AsyncMock,
) -> None:
    """A communication failure does not disable the traffic sensors for good."""
    _add_devices(AIOSysbus)
    _set_readings(
        AIOSysbus,
        {WIRED_MAC: [{"Timestamp": 1, "Rx_Counter": 30000000, "Tx_Counter": 0}]},
    )
    AIOSysbus.homelan.async_get_devices_status.side_effect = HttpRequestFailed(
        "timeout"
    )

    await _setup(hass, config_entry)
    assert config_entry.runtime_data.data["devices_traffic"] is None

    AIOSysbus.homelan.async_get_devices_status.side_effect = None
    AIOSysbus.homelan.async_get_devices_reading_interval.return_value = {"status": 60}
    # First update: the sensors are created; second one: they get a reading.
    for _ in range(2):
        await config_entry.runtime_data.async_refresh()
        await hass.async_block_till_done()

    assert _state(hass, config_entry, WIRED_MAC, "traffic_download_rate") == "0.5"
