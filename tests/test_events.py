"""Tests for the events pushed by the Livebox."""

import asyncio
from collections.abc import Iterator
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from aiosysbus import EventChannel
from aiosysbus.exceptions import RetrieveFailed, TimeoutExceededError
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from pytest_homeassistant.components.diagnostics import (
    get_diagnostics_for_config_entry,
)
from pytest_homeassistant.typing import ClientSessionGenerator

from custom_components.livebox.const import CONF_PUSH_EVENTS, CONF_TRACKING_TIMEOUT

from .helpers import load_fixture

PHONE = "AA:AA:AA:AA:AA:01"
TABLET = "AA:AA:AA:AA:AA:02"


def _device(key: str, name: str) -> dict[str, Any]:
    """Return a connected wireless device."""
    return {
        "Key": key,
        "PhysAddress": key,
        "Name": name,
        "Active": True,
        "Tags": "lan edev mac physical wifi",
    }


def _changed(key: str, **attributes: Any) -> dict[str, Any]:
    """Return an event as sent by the router."""
    return {
        "data": {
            "handler": f"Devices.Device.{key}",
            "object": {"reason": "changed", "attributes": attributes},
        }
    }


class FakeChannel(EventChannel):
    """Event channel whose responses come from the test."""

    def __init__(self) -> None:
        """Init."""
        super().__init__(MagicMock())
        self.responses: asyncio.Queue[list[dict[str, Any]] | Exception] = (
            asyncio.Queue()
        )
        self.polling = 0
        self.timeout: float = 0

    async def async_poll(
        self, handlers: list[str], timeout: float = 30
    ) -> list[dict[str, Any]]:
        """Wait for the next response."""
        self.polling += 1
        self.timeout = timeout
        try:
            async with asyncio.timeout(timeout):
                response = await self.responses.get()
        finally:
            self.polling -= 1
        if isinstance(response, Exception):
            raise response
        return response

    async def push(
        self, hass: HomeAssistant, response: list[dict[str, Any]] | Exception
    ) -> None:
        """Send a response, and wait until it is handled."""
        self.responses.put_nowait(response)
        await asyncio.sleep(0.05)
        await hass.async_block_till_done(wait_background_tasks=False)


@pytest.fixture(name="channel")
def mock_channel(AIOSysbus: MagicMock) -> Iterator[FakeChannel]:
    """Replace the event channel, without the delays."""
    AIOSysbus.event_channel = FakeChannel()
    AIOSysbus.__devices["status"].append(_device(PHONE, "Phone"))
    with (
        patch("custom_components.livebox.coordinator.EVENTS_COOLDOWN", 0),
        patch("custom_components.livebox.coordinator.EVENTS_RETRY_DELAY", 0),
        patch("custom_components.livebox.coordinator.EVENTS_POLL_INTERVAL", 0),
    ):
        yield AIOSysbus.event_channel


async def _setup(hass: HomeAssistant, config_entry: ConfigEntry) -> None:
    """Set up the integration with the option on."""
    hass.config_entries.async_update_entry(
        config_entry,
        options={
            **config_entry.options,
            CONF_PUSH_EVENTS: True,
            CONF_TRACKING_TIMEOUT: 0,
        },
    )
    await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()


def _state(hass: HomeAssistant, entity_id: str) -> str | None:
    """Return the state of an entity."""
    state = hass.states.get(entity_id)
    return state.state if state else None


async def test_no_listener_by_default(
    hass: HomeAssistant, config_entry: ConfigEntry, channel: FakeChannel
) -> None:
    """The channel is not used while the option is off."""
    await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()

    assert channel.polling == 0


async def test_events_refresh_devices(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    AIOSysbus: AsyncMock | MagicMock,
    channel: FakeChannel,
) -> None:
    """Departures, returns and new devices are seen without a full update."""
    await _setup(hass, config_entry)
    assert _state(hass, "device_tracker.phone") == "home"
    count = config_entry.runtime_data.data["count_wireless_devices"]
    AIOSysbus.deviceinfo.async_get_deviceinfo.reset_mock()
    phone = AIOSysbus.__devices["status"][-1]

    phone["Active"] = False
    AIOSysbus.__devices["status"].append(_device(TABLET, "Tablet"))
    await channel.push(hass, [_changed(PHONE, Active="0")])
    assert _state(hass, "device_tracker.phone") == "not_home"
    assert _state(hass, "device_tracker.tablet") == "home"
    assert config_entry.runtime_data.data["count_wireless_devices"] == count

    phone["Active"] = True
    await channel.push(hass, [_changed(PHONE, Active="1")])
    assert _state(hass, "device_tracker.phone") == "home"
    assert config_entry.runtime_data.data["count_wireless_devices"] == count + 1
    AIOSysbus.deviceinfo.async_get_deviceinfo.assert_not_awaited()


async def test_events_are_grouped_and_filtered(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    AIOSysbus: AsyncMock | MagicMock,
    channel: FakeChannel,
) -> None:
    """A band change reads the devices once, unrelated events never do."""
    await _setup(hass, config_entry)
    get_devices = AIOSysbus.devices.async_get_devices
    get_devices.reset_mock()

    statistics = _changed(PHONE, Active="1")
    statistics["data"]["object"]["reason"] = "Statistics"
    await channel.push(
        hass,
        [
            {},
            {"data": {"handler": "Devices.Device", "object": None}},
            _changed(PHONE, SignalStrength=-50),
            statistics,
        ],
    )
    get_devices.assert_not_awaited()

    await channel.push(hass, [_changed(PHONE, Active="0"), _changed(PHONE, Active="1")])
    get_devices.assert_awaited_once()
    assert _state(hass, "device_tracker.phone") == "home"

    get_devices.reset_mock()
    added = _changed(TABLET)
    added["data"]["object"]["reason"] = "wifi_device_added"
    await channel.push(hass, [added])
    get_devices.assert_awaited_once()


async def test_failed_refresh_keeps_devices(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    AIOSysbus: AsyncMock | MagicMock,
    channel: FakeChannel,
) -> None:
    """A refresh that fails does not mark every device as away."""
    await _setup(hass, config_entry)
    AIOSysbus.devices.async_get_devices.side_effect = RetrieveFailed("boom")

    await channel.push(hass, [_changed(PHONE, Active="0")])

    assert _state(hass, "device_tracker.phone") == "home"


async def test_event_during_update(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    AIOSysbus: AsyncMock | MagicMock,
    channel: FakeChannel,
) -> None:
    """A regular update does not restore devices older than an event."""
    await _setup(hass, config_entry)
    wan_status = AIOSysbus.nmc.async_get_wan_status.return_value

    async def _leave_during_update() -> dict[str, Any]:
        AIOSysbus.__devices["status"][-1]["Active"] = False
        await channel.push(hass, [_changed(PHONE, Active="0")])
        return wan_status

    AIOSysbus.nmc.async_get_wan_status.side_effect = _leave_during_update
    await asyncio.create_task(config_entry.runtime_data.async_refresh())

    assert PHONE not in config_entry.runtime_data.data["devices"]
    assert _state(hass, "device_tracker.phone") == "not_home"


async def test_listener_recovers_then_stops(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    AIOSysbus: AsyncMock | MagicMock,
    channel: FakeChannel,
) -> None:
    """The channel is opened again after an error, and closed before the logout."""
    await _setup(hass, config_entry)
    await channel.push(hass, RetrieveFailed("expired"))
    assert channel.polling == 1

    AIOSysbus.__devices["status"][-1]["Active"] = False
    await channel.push(hass, [_changed(PHONE, Active="0")])
    assert _state(hass, "device_tracker.phone") == "not_home"

    polling_at_logout = []
    AIOSysbus.async_logout.side_effect = lambda: polling_at_logout.append(
        channel.polling
    )
    assert await hass.config_entries.async_unload(config_entry.entry_id)
    assert polling_at_logout == [0]


async def test_cancel_turned_into_error(
    hass: HomeAssistant, config_entry: ConfigEntry, channel: FakeChannel
) -> None:
    """The listener stops even when aiosysbus hides the cancellation."""
    calls = 0

    async def _poll(handlers: list[str], timeout: float = 30) -> list[dict[str, Any]]:
        nonlocal calls
        calls += 1
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError as error:
            raise TimeoutExceededError("login failed") from error
        return []

    with patch.object(channel, "async_poll", _poll):
        await _setup(hass, config_entry)
        assert await hass.config_entries.async_unload(config_entry.entry_id)
        await asyncio.sleep(0.05)

    assert calls == 1


async def test_diagnostics_pause_the_listener(
    hass: HomeAssistant,
    hass_client: ClientSessionGenerator,
    config_entry: ConfigEntry,
    channel: FakeChannel,
) -> None:
    """The diagnostics get every event, then the integration listens again."""
    await _setup(hass, config_entry)
    listen_timeout = channel.timeout
    download = asyncio.create_task(
        get_diagnostics_for_config_entry(hass, hass_client, config_entry)
    )
    async with asyncio.timeout(5):
        while channel.timeout == listen_timeout:
            await asyncio.sleep(0.01)
    assert channel.polling == 1
    channel.responses.put_nowait([_changed(PHONE, Active="0")])
    channel.responses.put_nowait(RetrieveFailed("end of the capture"))
    result = await download

    assert len(result["events"][0]["events"]) == 1
    assert result["events"][1]["error"] == "end of the capture"
    await asyncio.sleep(0)
    assert channel.polling == 1


async def test_livebox_6_capture(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    AIOSysbus: AsyncMock | MagicMock,
    channel: FakeChannel,
) -> None:
    """A phone leaves, returns on 2.4 GHz, then moves to 5 GHz (issue #419)."""
    await _setup(hass, config_entry)
    phone = AIOSysbus.__devices["status"][-1]
    get_devices = AIOSysbus.devices.async_get_devices
    get_devices.reset_mock()
    states = []

    capture = load_fixture("issue_419_livebox6_events_sanitized.json")
    for poll in capture["events"]:
        events = poll.get("events", [])
        for event in events:
            active = event["data"]["object"]["attributes"].get("Active")
            if active is not None:
                phone["Active"] = active == "1"
        reads = get_devices.await_count
        await channel.push(hass, events)
        if get_devices.await_count > reads:
            states.append(_state(hass, "device_tracker.phone"))

    # Statistics and other updates never read the devices.
    assert states == ["not_home", "home", "not_home", "home"]
    assert get_devices.await_count == 4


async def test_pause_between_polls(
    hass: HomeAssistant, config_entry: ConfigEntry, channel: FakeChannel
) -> None:
    """A response is followed by a pause, a quiet channel is polled at once."""
    with patch("custom_components.livebox.coordinator.EVENTS_POLL_INTERVAL", 60):
        await _setup(hass, config_entry)
        await channel.push(hass, TimeoutExceededError("quiet"))
        assert channel.polling == 1

        await channel.push(hass, [])
        assert channel.polling == 0


async def test_unload_during_diagnostics(
    hass: HomeAssistant,
    hass_client: ClientSessionGenerator,
    config_entry: ConfigEntry,
    channel: FakeChannel,
) -> None:
    """The listener does not come back once the integration is unloaded."""
    await _setup(hass, config_entry)
    listen_timeout = channel.timeout
    download = asyncio.create_task(
        get_diagnostics_for_config_entry(hass, hass_client, config_entry)
    )
    async with asyncio.timeout(5):
        while channel.timeout == listen_timeout:
            await asyncio.sleep(0.01)
    assert await hass.config_entries.async_unload(config_entry.entry_id)
    channel.responses.put_nowait(RetrieveFailed("end of the capture"))
    await download
    await asyncio.sleep(0)

    assert channel.polling == 0
