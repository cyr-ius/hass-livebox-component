"""Tests for the Livebox coordinator."""

from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from aiosysbus.exceptions import (
    AiosysbusException,
    HttpRequestFailed,
    InsufficientPermissionsError,
    RetrieveFailed,
)
from freezegun.api import FrozenDateTimeFactory
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant

from custom_components.livebox.const import CONF_LAN_TRACKING, CONF_WIFI_TRACKING
from custom_components.livebox.coordinator import (
    SCAN_INTERVAL,
    TOPOLOGY_SCAN_INTERVAL,
    TOPOLOGY_SCAN_INTERVAL_NO_REPEATERS,
)

from .helpers import load_fixture, object_not_found

ISSUE_191 = "issue_191_repeater_topology_sanitized.json"


async def _async_setup(hass: HomeAssistant, config_entry: ConfigEntry) -> Any:
    """Set up the integration and return the coordinator data."""
    await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    return config_entry.runtime_data.data


@pytest.mark.parametrize("AIOSysbus", ["7"], indirect=True)
async def test_device_counters_match_issue_233_diagnostics(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    AIOSysbus: AsyncMock | MagicMock,
) -> None:
    """Test device counts using a sanitized issue #233 diagnostics fixture."""
    fixture = load_fixture("issue_233_livebox_6_diagnostics_sanitized.json")
    query_key = (
        "Devices.async_get_devices::{'expression': {'wifi': "
        "'wifi && (edev || hnid) and .PhysAddress!=\"\"', 'eth': "
        "'eth && (edev || hnid) and .PhysAddress!=\"\"'}}"
    )
    query_response = fixture["data"]["api_raw"][query_key]
    get_devices = AIOSysbus.devices.async_get_devices.side_effect

    def _get_devices(parameters: Any = None) -> dict[str, Any]:
        # Only the tracked-devices query was captured in the issue.
        if parameters and "edev" in parameters["expression"]["eth"]:
            return query_response
        return get_devices(parameters)

    AIOSysbus.devices.async_get_devices.side_effect = _get_devices
    hass.config_entries.async_update_entry(
        config_entry, options={**config_entry.options, CONF_LAN_TRACKING: True}
    )

    data = await _async_setup(hass, config_entry)

    assert data["count_wireless_devices"] == len(query_response["status"]["wifi"])
    assert data["count_wired_devices"] == len(query_response["status"]["eth"])


@pytest.mark.usefixtures("AIOSysbus")
async def test_reboot_log_sorts_sessions_numerically(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    reboot_log: dict[str, Any],
) -> None:
    """Session keys are strings, so "99" must not sort after "134"."""
    reboot_log["NMC.Reboot.Reboot"]["status"]["99"] = {
        "BootDate": "2026-01-01T00:00:00Z",
        "BootReason": "NMC",
        "ShutdownDate": "2026-01-02T00:00:00Z",
        "ShutdownReason": "POR",
    }

    result = (await _async_setup(hass, config_entry))["reboot_log"]

    # Current session is 134; the reason it rebooted comes from session 133.
    assert result["boot_date"] == "2026-09-16T01:08:18Z"
    assert result["shutdown_reason"] == "TR069 reboot"
    assert result["shutdown_date"] == "2026-09-16T01:07:24Z"
    assert result["counters"]["BootCounter"] == 134


@pytest.mark.usefixtures("AIOSysbus")
async def test_reboot_log_handles_single_session(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    reboot_log: dict[str, Any],
) -> None:
    """A gateway with one recorded session has no previous shutdown reason."""
    reboot_log["NMC.Reboot.Reboot"]["status"] = {
        "1": {"BootDate": "2026-09-16T01:08:18Z", "BootReason": "POR"}
    }
    reboot_log["NMC.Reboot"]["status"] = {"BootCounter": 1}

    result = (await _async_setup(hass, config_entry))["reboot_log"]

    assert result["boot_reason"] == "POR"
    assert result["shutdown_reason"] is None


@pytest.mark.usefixtures("AIOSysbus")
async def test_reboot_log_ignores_unknown_shutdown_reason(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    reboot_log: dict[str, Any],
) -> None:
    """A literal "Unknown" shutdown reason is treated as missing (#412)."""
    reboot_log["NMC.Reboot.Reboot"]["status"]["133"]["ShutdownReason"] = "Unknown"

    result = (await _async_setup(hass, config_entry))["reboot_log"]

    assert result["shutdown_reason"] is None
    assert result["boot_reason"] == "NMC"


@pytest.mark.parametrize("AIOSysbus", ["7.1"], indirect=True)
async def test_lan_lists_only_gateway_ports(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    AIOSysbus: AsyncMock | MagicMock,
) -> None:
    """Wired clients are not reported as Ethernet ports of the gateway (#412)."""
    lan = (await _async_setup(hass, config_entry))["lan"]

    ports = {item["name"]: item for item in lan if item["type"] == "Ethernet"}
    assert set(ports) == {"ETH0", "ETH1", "ETH2", "ETH3", "ETH4"}
    assert ports["ETH3"]["extra_attributes"]["current_bitrate"] == 1000
    assert ports["ETH3"]["extra_attributes"]["port_state"] == "forwarding"


@pytest.mark.usefixtures("AIOSysbus")
@pytest.mark.parametrize(
    ("sessions", "counters"), [({}, {}), ([], None), ("", {"BootCounter": 7})]
)
async def test_reboot_log_survives_unexpected_payloads(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    reboot_log: dict[str, Any],
    sessions: Any,
    counters: Any,
) -> None:
    """Models that do not expose the log must not break the update cycle."""
    reboot_log["NMC.Reboot.Reboot"]["status"] = sessions
    reboot_log["NMC.Reboot"]["status"] = counters

    result = (await _async_setup(hass, config_entry))["reboot_log"]

    assert "boot_date" not in result
    assert isinstance(result["counters"], dict)


@pytest.mark.parametrize("AIOSysbus", ["3"], indirect=True)
async def test_reboot_log_not_polled_when_unsupported(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    AIOSysbus: AsyncMock | MagicMock,
    reboot_log: dict[str, Any],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A gateway without `NMC.Reboot` is probed once, without errors (#361)."""
    reboot_log["NMC.Reboot.Reboot"] = object_not_found("NMC.Reboot.Reboot")
    reboot_log["NMC.Reboot"] = object_not_found("NMC.Reboot")

    assert (await _async_setup(hass, config_entry))["reboot_log"] == {}
    calls = AIOSysbus._auth.post.call_count

    coordinator = config_entry.runtime_data
    await coordinator.async_refresh()

    assert coordinator.data["reboot_log"] == {}
    assert AIOSysbus._auth.post.call_count == calls
    assert "NMC.Reboot" not in "".join(
        record.getMessage() for record in caplog.records if record.levelname == "ERROR"
    )


@pytest.mark.parametrize("AIOSysbus", ["7"], indirect=True)
async def test_reboot_log_keeps_counters_without_sessions(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    AIOSysbus: AsyncMock | MagicMock,
    reboot_log: dict[str, Any],
) -> None:
    """Only the sessions object missing still reports the counters."""
    reboot_log["NMC.Reboot.Reboot"] = object_not_found("NMC.Reboot.Reboot")

    result = (await _async_setup(hass, config_entry))["reboot_log"]

    assert result == {"counters": reboot_log["NMC.Reboot"]["status"]}


@pytest.mark.parametrize("AIOSysbus", ["7"], indirect=True)
async def test_reboot_log_retried_after_transient_error(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    AIOSysbus: AsyncMock | MagicMock,
    reboot_log: dict[str, Any],
) -> None:
    """Any other error is logged and the log is read again on the next update."""
    log = dict(reboot_log)
    reboot_log["NMC.Reboot.Reboot"] = RetrieveFailed([{"error": 13}])
    reboot_log["NMC.Reboot"] = RetrieveFailed([{"error": 13}])

    assert (await _async_setup(hass, config_entry))["reboot_log"] == {"counters": {}}

    reboot_log.update(log)
    coordinator = config_entry.runtime_data
    await coordinator.async_refresh()

    assert coordinator.data["reboot_log"]["shutdown_reason"] == "TR069 reboot"


@pytest.mark.parametrize("AIOSysbus", ["3"], indirect=True)
async def test_fiber_status_not_read_without_ont(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    AIOSysbus: AsyncMock | MagicMock,
) -> None:
    """The Livebox 3 has an external ONT: no optical reading is attempted."""
    data = await _async_setup(hass, config_entry)

    assert data["fiber_status"] == {}
    assert all(
        call.args[0] != "veip0" for call in AIOSysbus.nemo.async_get_MIBs.call_args_list
    )


@pytest.mark.usefixtures("AIOSysbus")
@pytest.mark.parametrize("api_overlay", [ISSUE_191], indirect=True)
async def test_repeaters_tracked_without_lan_tracking(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
) -> None:
    """Repeaters should stay tracked so clients can attach via_device."""
    data = await _async_setup(hass, config_entry)

    assert data["count_wireless_devices"] == 4
    assert data["count_wired_devices"] == 0
    assert "CC:CC:CC:CC:CC:01" in data["devices"]
    assert "BB:BB:BB:BB:BB:01" not in data["devices"]


@pytest.mark.usefixtures("AIOSysbus")
@pytest.mark.parametrize("api_overlay", [ISSUE_191], indirect=True)
async def test_repeaters_skipped_when_tracking_disabled(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
) -> None:
    """When both tracking modes are off, no device trackers should be created."""
    hass.config_entries.async_update_entry(
        config_entry,
        options={
            **config_entry.options,
            CONF_LAN_TRACKING: False,
            CONF_WIFI_TRACKING: False,
        },
    )

    data = await _async_setup(hass, config_entry)

    assert data["devices"] == {}
    assert data["count_wireless_devices"] == 0
    assert data["count_wired_devices"] == 0


@pytest.mark.parametrize("api_overlay", [ISSUE_191], indirect=True)
async def test_topology_kept_on_invalid_status(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    AIOSysbus: AsyncMock | MagicMock,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Malformed topology status should fall back to the existing cache."""
    data = await _async_setup(hass, config_entry)
    via_device = data["topology_via_device"]
    repeaters = data["topology_repeaters"]
    assert repeaters == {"CC:CC:CC:CC:CC:01": "Repeater-1"}

    topology = AIOSysbus.topologydiagnostics
    topology.async_get_topodiags.return_value = {"status": []}
    topology.async_set_topodiags_build.reset_mock()
    coordinator = config_entry.runtime_data
    freezer.tick(TOPOLOGY_SCAN_INTERVAL)
    await coordinator.async_refresh()

    assert coordinator.data["topology_via_device"] == via_device
    assert coordinator.data["topology_repeaters"] == repeaters
    topology.async_set_topodiags_build.assert_not_awaited()


@pytest.mark.parametrize("api_overlay", [ISSUE_191], indirect=True)
async def test_topology_rebuilt_after_scan_interval(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    AIOSysbus: AsyncMock | MagicMock,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Topology is cached, then rebuilt even when LastUpdate is unchanged."""
    await _async_setup(hass, config_entry)
    build = AIOSysbus.topologydiagnostics.async_set_topodiags_build
    build.reset_mock()
    coordinator = config_entry.runtime_data

    await coordinator.async_refresh()
    build.assert_not_awaited()

    freezer.tick(TOPOLOGY_SCAN_INTERVAL)
    await coordinator.async_refresh()
    build.assert_awaited_once()


@pytest.mark.parametrize("AIOSysbus", ["7"], indirect=True)
async def test_topology_rebuilt_daily_without_repeaters(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    AIOSysbus: AsyncMock | MagicMock,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Topology without repeaters is rebuilt daily instead of every five minutes."""
    topology = AIOSysbus.topologydiagnostics
    topology.async_get_topodiags.return_value = {"status": {}}
    topology.async_set_topodiags_build.return_value = {
        "status": [
            {
                "Key": "HGW",
                "Children": [
                    {
                        "Key": "AA:AA:AA:AA:AA:09",
                        "PhysAddress": "AA:AA:AA:AA:AA:09",
                    }
                ],
            }
        ]
    }

    data = await _async_setup(hass, config_entry)
    assert data["topology_repeaters"] == {}
    build = topology.async_set_topodiags_build
    build.assert_awaited_once()
    build.reset_mock()
    coordinator = config_entry.runtime_data

    freezer.tick(TOPOLOGY_SCAN_INTERVAL)
    await coordinator.async_refresh()
    build.assert_not_awaited()

    freezer.tick(TOPOLOGY_SCAN_INTERVAL_NO_REPEATERS)
    await coordinator.async_refresh()
    build.assert_awaited_once()


@pytest.mark.parametrize("AIOSysbus", ["7"], indirect=True)
async def test_topology_failed_build_retried_at_regular_interval(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    AIOSysbus: AsyncMock | MagicMock,
    freezer: FrozenDateTimeFactory,
) -> None:
    """A failed build is retried after five minutes, not every cycle nor daily."""
    topology = AIOSysbus.topologydiagnostics
    topology.async_set_topodiags_build.return_value = {"status": []}

    await _async_setup(hass, config_entry)
    build = topology.async_set_topodiags_build
    build.assert_awaited_once()
    coordinator = config_entry.runtime_data

    freezer.tick(SCAN_INTERVAL)
    await coordinator.async_refresh()
    build.assert_awaited_once()

    freezer.tick(TOPOLOGY_SCAN_INTERVAL)
    await coordinator.async_refresh()
    assert build.await_count == 2


async def test_stats_keep_interfaces_without_traffic(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    AIOSysbus: AsyncMock | MagicMock,
) -> None:
    """Interfaces without traffic should still produce zeroed stats."""
    AIOSysbus.homelan.async_get_interface.return_value = {
        "status": {
            "eth0": {"Name": "ETH0", "FriendlyName": "eth0"},
            "eth1": {"Name": "ETH1", "FriendlyName": "eth1"},
        }
    }
    AIOSysbus.homelan.async_get_results.return_value = {
        "status": {
            "eth0": {"Traffic": []},
            "eth1": {"Traffic": [{"Rx_Counter": 3_000_000, "Tx_Counter": 6_000_000}]},
        }
    }

    stats = (await _async_setup(hass, config_entry))["stats"]

    assert stats["ETH0"]["rate_rx"] == 0.0
    assert stats["ETH0"]["rate_tx"] == 0.0
    assert stats["ETH1"]["rate_rx"] == 0.1
    assert stats["ETH1"]["rate_tx"] == 0.2


@pytest.mark.parametrize("AIOSysbus", ["7"], indirect=True)
async def test_fiber_status_5656_with_empty_optical_values(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    AIOSysbus: AsyncMock | MagicMock,
) -> None:
    """Empty optical values on a Sagemcom 5656 do not fail the update."""
    AIOSysbus.api_raw["DeviceInfo.async_get_deviceinfo"]["status"]["ProductClass"] = (
        "SMBSLBFIBRA"
    )
    AIOSysbus.sgcomci.async_get_optical.return_value = {
        "status": {"PowerTx": "", "PowerRx": None, "Temperature": "45.5"}
    }

    fiber_status = (await _async_setup(hass, config_entry))["fiber_status"]

    assert fiber_status == {
        "SignalTxPower": 0.0,
        "SignalRxPower": 0.0,
        "Temperature": 45.5,
        "Voltage": 0.0,
        "Bias": 0.0,
    }


@pytest.mark.parametrize("AIOSysbus", ["7"], indirect=True)
async def test_transport_failure_clears_token_and_next_refresh_reauthenticates(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    AIOSysbus: AsyncMock | MagicMock,
) -> None:
    """A top-level HttpRequestFailed clears the token and the next refresh logs in."""
    AIOSysbus._auth.session_token = "session-1"
    await _async_setup(hass, config_entry)
    coordinator = config_entry.runtime_data

    AIOSysbus.deviceinfo.async_get_deviceinfo.side_effect = HttpRequestFailed(
        "Connection reset by peer"
    )
    await coordinator.async_refresh()

    assert coordinator.last_update_success is False
    assert AIOSysbus._auth.session_token is None

    logins: list[str] = []
    base = AIOSysbus.api_raw["DeviceInfo.async_get_deviceinfo"]

    async def _get_deviceinfo() -> dict[str, Any]:
        # Mimic the real aiosysbus lazy login: with the token cleared, the next
        # request authenticates again before fetching.
        if AIOSysbus._auth.session_token is None:
            AIOSysbus._auth.session_token = "session-2"
            logins.append("re-authenticated")
        return base

    AIOSysbus.deviceinfo.async_get_deviceinfo.side_effect = _get_deviceinfo
    await coordinator.async_refresh()

    assert coordinator.last_update_success is True
    assert logins == ["re-authenticated"]
    assert config_entry.runtime_data.data["devices"]


@pytest.mark.parametrize("AIOSysbus", ["7"], indirect=True)
async def test_non_transport_error_leaves_session_token(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    AIOSysbus: AsyncMock | MagicMock,
) -> None:
    """A non-transport error at the top level leaves the session token alone."""
    AIOSysbus._auth.session_token = "session-1"
    await _async_setup(hass, config_entry)
    coordinator = config_entry.runtime_data

    AIOSysbus.deviceinfo.async_get_deviceinfo.side_effect = AiosysbusException(
        "service error"
    )
    await coordinator.async_refresh()

    assert coordinator.last_update_success is False
    assert AIOSysbus._auth.session_token == "session-1"


@pytest.mark.parametrize("AIOSysbus", ["5"], indirect=True)
@pytest.mark.parametrize(
    "failure",
    [
        object_not_found("veip0"),
        RetrieveFailed([{"error": 13}]),
        InsufficientPermissionsError("Permission denied"),
    ],
)
async def test_fibre_wan_counter_fallback(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    AIOSysbus: AsyncMock,
    failure: AiosysbusException,
) -> None:
    """Expose raw HomeLan bytes even when a counter decreases without a reboot."""
    primary = AIOSysbus.nemo.async_get_net_dev_stats
    primary.side_effect = failure
    fallback = AIOSysbus.homelan.async_get_wan_counters = AsyncMock(
        return_value={"status": {"BytesReceived": 2_000_000_000, "BytesSent": 0}}
    )

    data = await _async_setup(hass, config_entry)
    assert data["fiber_stats"] == {"RxBytes": 2_000_000_000, "TxBytes": 0}
    rx = hass.states.get(f"sensor.{AIOSysbus.__unique_name}_fiber_rx")
    assert rx is not None
    assert float(rx.state) == 2

    # Do not retry the rejected endpoint or switch counter sources mid-stream.
    fallback.return_value = {"status": {"BytesReceived": 10, "BytesSent": 42}}
    await config_entry.runtime_data.async_refresh()
    primary.assert_awaited_once_with("veip0")
    assert fallback.await_count == 2
    assert config_entry.runtime_data.data["fiber_stats"] == {
        "RxBytes": 10,
        "TxBytes": 42,
    }
    rx = hass.states.get(rx.entity_id)
    assert rx is not None
    assert float(rx.state) == 10 / 1_000_000_000
    assert rx.attributes["state_class"] == "total_increasing"


@pytest.mark.parametrize("AIOSysbus", ["5"], indirect=True)
async def test_fibre_late_fallback_keeps_raw_tx(
    hass: HomeAssistant, config_entry: ConfigEntry, AIOSysbus: AsyncMock
) -> None:
    """Select HomeLan after setup and preserve a real TX drop on Livebox Fibre."""
    primary = AIOSysbus.nemo.async_get_net_dev_stats
    primary.side_effect = [HttpRequestFailed("offline"), object_not_found("veip0")]
    AIOSysbus.homelan.async_get_wan_counters = AsyncMock(
        side_effect=[
            {"status": {"BytesSent": 901_039_470}},
            {"status": {"BytesSent": 190_373_653}},
        ]
    )
    await _async_setup(hass, config_entry)
    await config_entry.runtime_data.async_refresh()
    tx = hass.states.get(f"sensor.{AIOSysbus.__unique_name}_fiber_tx")
    assert tx is not None
    assert float(tx.state) == 0.901039470

    await config_entry.runtime_data.async_refresh()
    tx = hass.states.get(tx.entity_id)
    assert tx is not None
    assert float(tx.state) == 0.190373653


@pytest.mark.parametrize("AIOSysbus", ["5"], indirect=True)
async def test_fibre_net_dev_stats_still_roll_over(
    hass: HomeAssistant, config_entry: ConfigEntry, AIOSysbus: AsyncMock
) -> None:
    """Keep extending detailed interface counters on the same model."""
    AIOSysbus.nemo.async_get_net_dev_stats.side_effect = [
        {"status": {"RxBytes": 2**32 - 1}},
        {"status": {"RxBytes": 10}},
    ]
    await _async_setup(hass, config_entry)
    await config_entry.runtime_data.async_refresh()
    rx = hass.states.get(f"sensor.{AIOSysbus.__unique_name}_fiber_rx")
    assert rx is not None
    assert float(rx.state) == (2**32 + 10) / 1_000_000_000


@pytest.mark.parametrize("AIOSysbus", ["5"], indirect=True)
async def test_fibre_keeps_working_net_dev_stats(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    AIOSysbus: AsyncMock,
) -> None:
    """Preserve detailed interface stats and ignore a transient missing poll."""
    fallback = AIOSysbus.homelan.async_get_wan_counters = AsyncMock()
    primary = AIOSysbus.nemo.async_get_net_dev_stats
    response = AIOSysbus.api_raw["NeMo.async_get_net_dev_stats::veip0"]
    primary.side_effect = [
        HttpRequestFailed("offline"),
        response,
        object_not_found("veip0"),
    ]
    data = await _async_setup(hass, config_entry)
    assert data["fiber_stats"] == {}
    await config_entry.runtime_data.async_refresh()
    assert config_entry.runtime_data.data["fiber_stats"] == response["status"]
    await config_entry.runtime_data.async_refresh()
    assert config_entry.runtime_data.data["fiber_stats"] == {}
    fallback.assert_not_awaited()


@pytest.mark.parametrize("AIOSysbus", ["5"], indirect=True)
async def test_fibre_missing_wan_counters(
    hass: HomeAssistant, config_entry: ConfigEntry, AIOSysbus: AsyncMock
) -> None:
    """Ignore invalid HomeLan responses and keep valid zeroes."""
    AIOSysbus.nemo.async_get_net_dev_stats.side_effect = None
    AIOSysbus.nemo.async_get_net_dev_stats.return_value = {"status": {}}
    AIOSysbus.homelan.async_get_wan_counters = AsyncMock(
        side_effect=[
            {"status": None},
            {"status": {"BytesSent": -1, "BytesReceived": 0}},
        ]
    )
    data = await _async_setup(hass, config_entry)
    assert data["fiber_stats"] == {}
    await config_entry.runtime_data.async_refresh()
    assert config_entry.runtime_data.data["fiber_stats"] == {"RxBytes": 0}


@pytest.mark.parametrize("AIOSysbus", ["5"], indirect=True)
@pytest.mark.parametrize("reading", [None, False, -1, "bad", 0])
async def test_fibre_selects_usable_counters(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    AIOSysbus: AsyncMock,
    reading: object,
) -> None:
    """Ignore unusable interface counters but keep a genuine zero."""
    primary = AIOSysbus.nemo.async_get_net_dev_stats
    primary.side_effect = None
    primary.return_value = {"status": {"RxBytes": reading, "TxBytes": None}}
    fallback = AIOSysbus.homelan.async_get_wan_counters = AsyncMock(
        return_value={"status": {"BytesReceived": 2_000_000_000, "BytesSent": 0}}
    )
    await _async_setup(hass, config_entry)
    await config_entry.runtime_data.async_refresh()
    rx = hass.states.get(f"sensor.{AIOSysbus.__unique_name}_fiber_rx")
    assert rx is not None
    if type(reading) is int and reading == 0:
        fallback.assert_not_awaited()
        assert float(rx.state) == 0
    else:
        assert primary.await_count == 1
        assert fallback.await_count == 2
        assert float(rx.state) == 2


@pytest.mark.parametrize("AIOSysbus", ["5"], indirect=True)
async def test_fibre_retries_after_both_sources_fail(
    hass: HomeAssistant, config_entry: ConfigEntry, AIOSysbus: AsyncMock
) -> None:
    """Retry detailed statistics until either source supplies usable counters."""
    primary = AIOSysbus.nemo.async_get_net_dev_stats
    response = AIOSysbus.api_raw["NeMo.async_get_net_dev_stats::veip0"]
    primary.side_effect = [RetrieveFailed([{"error": 13}]), response]
    fallback = AIOSysbus.homelan.async_get_wan_counters = AsyncMock(
        return_value={"status": {}}
    )
    data = await _async_setup(hass, config_entry)
    assert data["fiber_stats"] == {}
    await config_entry.runtime_data.async_refresh()
    assert config_entry.runtime_data.data["fiber_stats"] == response["status"]
    fallback.assert_awaited_once()
