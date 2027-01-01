"""Tests for the Livebox diagnostics."""

import json
from unittest.mock import AsyncMock, MagicMock

import pytest
from aiosysbus.exceptions import RetrieveFailed, TimeoutExceededError
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from pytest_homeassistant.components.diagnostics import (
    get_diagnostics_for_config_entry,
)
from pytest_homeassistant.typing import ClientSessionGenerator


def _named(method: AsyncMock, name: str) -> AsyncMock:
    """Give a mocked API method the qualified name diagnostics key it by."""
    method.__qualname__ = name
    return method


@pytest.mark.parametrize("AIOSysbus", ["7"], indirect=True)
async def test_config_entry_diagnostics(
    hass: HomeAssistant,
    hass_client: ClientSessionGenerator,
    config_entry: ConfigEntry,
    AIOSysbus: AsyncMock | MagicMock,
) -> None:
    """Diagnostics dump the API responses with credentials redacted."""
    AIOSysbus.time.async_get_time = _named(
        AsyncMock(side_effect=RuntimeError("boom")), "Time.async_get_time"
    )
    AIOSysbus.nemo.async_lucky_addr_address = _named(
        AsyncMock(return_value={"status": "192.168.1.1"}),
        "NeMo.async_lucky_addr_address",
    )
    _named(AIOSysbus.deviceinfo.async_get_deviceinfo, "DeviceInfo.async_get_deviceinfo")
    await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()

    result = await get_diagnostics_for_config_entry(hass, hass_client, config_entry)

    assert result["entry"]["data"]["password"] == "**REDACTED**"
    assert result["entry"]["data"]["host"] == "**REDACTED**"
    assert result["entry"]["data"]["port"] == config_entry.data["port"]
    assert result["data"]["infos"]["SerialNumber"] == "**REDACTED**"
    api_raw = result["api_raw"]
    assert api_raw["DeviceInfo.async_get_deviceinfo"]["status"]["ProductClass"]
    for interface in ("lan", "data"):
        lucky_address = api_raw[f"NeMo.async_lucky_addr_address::{interface}"]
        assert lucky_address["status"] == "**REDACTED**"
    assert api_raw["Time.async_get_time"] == "Exception: boom"


@pytest.mark.parametrize("AIOSysbus", ["7"], indirect=True)
async def test_diagnostics_redact_router_secrets(
    hass: HomeAssistant,
    hass_client: ClientSessionGenerator,
    config_entry: ConfigEntry,
    AIOSysbus: AsyncMock | MagicMock,
) -> None:
    """Remote access TLS key, WPS PIN and DHCP authentication are redacted."""
    await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()

    # Diagnostics query the router live: replace the replies after setup.
    AIOSysbus.remoteaccess.async_get = _named(
        AsyncMock(
            return_value={
                "status": {
                    "Enable": True,
                    "accessURL": "FAKESERIAL.livebox.example",
                    "SSLPrivateKey": "-----BEGIN PRIVATE KEY-----fake",
                    "SSLPrivateKeyPassword": "fake-key-password",
                }
            }
        ),
        "RemoteAccess.async_get",
    )
    AIOSysbus.nmc.async_get_wifi = _named(
        AsyncMock(return_value={"status": {"Enable": True, "PINCode": "12345670"}}),
        "NMC.async_get_wifi",
    )
    dhcp_option = {"Tag": 90, "Value": "00000000000000000000fake"}
    AIOSysbus.nemo.async_get_MIBs = _named(
        AsyncMock(
            return_value={
                "status": {
                    "dhcp": {
                        "dhcp_data": {
                            "SentOption": {"90": dhcp_option},
                            "ReqOption": {"90": dhcp_option},
                        }
                    },
                    "dhcpv6": {
                        "dhcpv6_data": {
                            "SentOption": {"11": dhcp_option},
                            "ReceivedOption": {"11": dhcp_option},
                        }
                    },
                }
            }
        ),
        "NeMo.async_get_MIBs",
    )

    result = await get_diagnostics_for_config_entry(hass, hass_client, config_entry)

    api_raw = result["api_raw"]
    remote_access = api_raw["RemoteAccess.async_get"]["status"]
    assert remote_access["Enable"] is True
    assert remote_access["accessURL"] == "**REDACTED**"
    assert remote_access["SSLPrivateKey"] == "**REDACTED**"
    assert remote_access["SSLPrivateKeyPassword"] == "**REDACTED**"
    assert api_raw["NMC.async_get_wifi"]["status"]["PINCode"] == "**REDACTED**"
    mibs = api_raw["NeMo.async_get_MIBs::data"]["status"]
    assert mibs["dhcp"]["dhcp_data"] == {
        "SentOption": "**REDACTED**",
        "ReqOption": "**REDACTED**",
    }
    assert mibs["dhcpv6"]["dhcpv6_data"] == {
        "SentOption": "**REDACTED**",
        "ReceivedOption": "**REDACTED**",
    }
    assert "fake" not in str(api_raw)


@pytest.mark.parametrize("AIOSysbus", ["7"], indirect=True)
async def test_diagnostics_hide_device_identities(
    hass: HomeAssistant,
    hass_client: ClientSessionGenerator,
    config_entry: ConfigEntry,
    AIOSysbus: AsyncMock | MagicMock,
) -> None:
    """MAC addresses, used as keys too, and device names get stable pseudonyms."""
    mac = "AA:BB:CC:DD:EE:01"
    other_mac = "AA:BB:CC:DD:EE:02"
    device = {
        "Key": mac,
        "PhysAddress": mac,
        "Name": "Zoe phone",
        "Names": [{"Name": "Zoe phone", "Source": "dhcp"}],
        "mDNSService": [
            {"Name": "Zoe phone", "ServiceName": "_hap._tcp", "Text": f"id={mac}"}
        ],
        "Tags": "lan edev mac physical wifi",
        "DeviceType": "Mobile",
        "InterfaceName": "vap5g0priv",
        "Active": True,
    }
    other = {**device, "Key": other_mac, "PhysAddress": other_mac, "Name": "Leo"}
    AIOSysbus.__devices["status"].extend([device, other])
    await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    assert mac in config_entry.runtime_data.data["devices"]

    # Diagnostics query the router live: replace the replies after setup.
    AIOSysbus.devices.async_get_devices = _named(
        AsyncMock(
            return_value={
                "status": [
                    device,
                    {"Key": "eth0", "Name": "eth0", "Tags": "interface eth lan"},
                ]
            }
        ),
        "Devices.async_get_devices",
    )
    AIOSysbus.dhcp.async_get_dhcp_leases = _named(
        AsyncMock(
            return_value={
                "status": {
                    "default": {
                        f"01:{mac}": {
                            "FriendlyName": "Zoe phone",
                            "MACAddress": mac,
                            "CIAddr": "192.168.1.77",
                        }
                    }
                }
            }
        ),
        "Dhcp.async_get_dhcp_leases",
    )
    AIOSysbus.nemo.async_get_MIBs = _named(
        AsyncMock(
            return_value={
                "status": {
                    "Info": f"{mac} @ wl0 => wl1",
                    "Neighbour": {f"_{mac.replace(':', '-').lower()}": {}},
                    "Route": "00:03:00:01:aa:bb:cc:dd:ee:01",
                    "Bare": mac.replace(":", ""),
                }
            }
        ),
        "NeMo.async_get_MIBs",
    )

    result = await get_diagnostics_for_config_entry(hass, hass_client, config_entry)

    dump = json.dumps(result).lower()
    for secret in ("aa:bb:cc", "aa-bb-cc", "aabbcc", "dd:ee:01", "zoe", "192.168.1.77"):
        assert secret not in dump

    # Same address, same pseudonym, whatever its format; distinct otherwise.
    mibs = result["api_raw"]["NeMo.async_get_MIBs::lan"]["status"]
    pseudonym = mibs["Bare"]
    assert mibs["Info"] == f"{pseudonym} @ wl0 => wl1"
    assert mibs["Neighbour"] == {f"_{pseudonym}": {}}
    devices = result["data"]["devices"]
    assert len(devices) == len(config_entry.runtime_data.data["devices"])
    client = devices[pseudonym]
    assert client["Names"][0]["Name"] == client["Name"]
    assert "Leo" not in {item["Name"] for item in devices.values()}
    assert len({item["Name"] for item in devices.values()}) > 1

    # What helps to debug stays readable.
    assert client["DeviceType"] == "Mobile"
    assert client["InterfaceName"] == "vap5g0priv"
    assert client["mDNSService"][0]["ServiceName"] == "_hap._tcp"
    interface = result["api_raw"]["Devices.async_get_devices"]["status"][1]
    assert interface["Name"] == "eth0"
    # The live data of the coordinator is left untouched.
    assert mac in config_entry.runtime_data.data["devices"]


@pytest.mark.parametrize("AIOSysbus", ["7"], indirect=True)
async def test_diagnostics_events(
    hass: HomeAssistant,
    hass_client: ClientSessionGenerator,
    config_entry: ConfigEntry,
    AIOSysbus: AsyncMock | MagicMock,
) -> None:
    """Pushed events are captured, without identities."""
    await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    phone, other = "AA:BB:CC:DD:EE:01", "AA:BB:CC:DD:EE:02"
    AIOSysbus.event_channel.channel_id = 7
    AIOSysbus.event_channel.async_poll.side_effect = [
        [
            {
                "data": {
                    "handler": f"Devices.Device.{phone}",
                    "object": {
                        "reason": "device_updated",
                        "attributes": {
                            phone: {
                                "PhysAddress": phone,
                                "Active": "0",
                                "Name": "Zoe phone",
                                "LastChanged": "2026-12-23T09:43:38Z",
                            }
                        },
                    },
                }
            },
            {"data": {"handler": f"Devices.Device.{other}.IPv4Address.192.168.1.12"}},
            {"data": {"handler": f"Devices.Device.{phone}.IPv6Address.fe80::12"}},
        ],
        TimeoutExceededError("quiet"),
        RetrieveFailed("expired"),
    ]

    result = await get_diagnostics_for_config_entry(hass, hass_client, config_entry)

    first, second, third = result["events"]
    phone_alias = first["events"][0]["data"]["handler"].removeprefix("Devices.Device.")
    other_alias = first["events"][1]["data"]["handler"].split(".")[2]
    assert len({phone, other, phone_alias, other_alias}) == 4
    assert first["channel_open"] is True
    assert first["elapsed"] >= 0
    assert [event["data"] for event in first["events"]] == [
        {
            "handler": f"Devices.Device.{phone_alias}",
            "object": {
                "reason": "device_updated",
                "attributes": {
                    phone_alias: {
                        "PhysAddress": "**REDACTED**",
                        "Active": "0",
                        "Name": "**REDACTED**",
                        "LastChanged": "2026-12-23T09:43:38Z",
                    }
                },
            },
        },
        {"handler": f"Devices.Device.{other_alias}.IPv4Address.**IP_1**"},
        {"handler": f"Devices.Device.{phone_alias}.IPv6Address.**IP_2**"},
    ]
    assert second["timeout"] is True
    assert third["error"] == "expired"
    assert AIOSysbus.event_channel.async_poll.await_count == 3


@pytest.mark.parametrize("AIOSysbus", ["7"], indirect=True)
async def test_diagnostics_events_failure(
    hass: HomeAssistant,
    hass_client: ClientSessionGenerator,
    config_entry: ConfigEntry,
    AIOSysbus: AsyncMock | MagicMock,
) -> None:
    """A failing event capture does not prevent the diagnostics."""
    await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    AIOSysbus.event_channel.async_poll.side_effect = RuntimeError("boom")

    result = await get_diagnostics_for_config_entry(hass, hass_client, config_entry)

    assert result["events"] == "Exception: boom"
    assert result["api_raw"]
