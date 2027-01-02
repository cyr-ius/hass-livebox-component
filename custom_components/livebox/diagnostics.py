"""Diagnostics support for Livebox."""

import logging
import re
from collections.abc import Mapping
from ipaddress import ip_address
from time import time
from typing import Any

from aiosysbus.exceptions import AiosysbusException, TimeoutExceededError
from homeassistant.components.diagnostics import async_redact_data
from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.core import HomeAssistant

TO_REDACT = {
    "accessURL",
    "address",
    "Address",
    "api_key",
    "AuthenticationInformation",
    "BaseMAC",
    "BSSID",
    "callDestination",
    "callOrigin",
    "CIAddr",
    "city",
    "ClientID",
    "CommonName",
    "ConnectionIPv4Address",
    "ConnectionIPv6Address",
    "country",
    "date",
    "dateOfBirth",
    "DestinationIPAddress",
    "DestinationMACAddress",
    "DHCPMaxAddress",
    "DHCPMinAddress",
    "DHCPServer",
    "DHCPv4ServerMaxAddress",
    "DHCPv4ServerMinAddress",
    "DHCPv4ServerNetmask",
    "Dst",
    "DUID",
    "email",
    "ExternalIPAddress",
    "firstName",
    "FirstName",
    "Gateway",
    "host",
    "hostname",
    "Id",
    "imei",
    "ip4_addr",
    "ip6_addr",
    "IPAddress",
    "IP Address",
    "IPRouters",
    "IPv6Address",
    "IPv6DelegatedPrefix",
    "Key",
    "KeyPassPhrase",
    "lastName",
    "LastName",
    "lat",
    "latitude",
    "LeasePath",
    "LLAddress",
    "LocalIPAddress",
    "lon",
    "longitude",
    "MacAddress",
    "MACAddress",
    "MACADDRESS",
    "MACVendor",
    "Mac Address",
    "MaxAddress",
    "mDNSRecord",
    "Master",
    "MinAddress",
    "MobilePhoneNumber",
    "Netmask",
    "nickname",
    "Owner",
    "password",
    "Password",
    "Peer",
    "PINCode",
    "phone_number",
    "phone",
    "PhysAddress",
    "placeOfBirth",
    "PresentationURL",
    "PreSharedKey",
    "ProvisioningCode",
    "RadiusSecret",
    "RadiusServerIPAddr",
    "RemoteIPAddress",
    "RemoteGateway",
    "RemoteGatewayIPv6",
    "remoteName",
    "remoteNumber",
    "R0KHKey",
    "ReceivedOption",
    "ReqOption",
    "SAEPassphrase",
    "SelfPIN",
    "SentOption",
    "serial",
    "SerialNumber",
    "SourceMACAddress",
    "SourcePrefix",
    "SSLPrivateKey",
    "SSLPrivateKeyPassword",
    "SSID",
    "ssid",
    "SubnetMask",
    "system_serial",
    "terminal",
    "Text",
    "trunkLineNumber",
    "UDN",
    "UniqueID",
    "UserClassID",
    "username",
    "Username",
    "UUID",
    "VLANID",
    "WEPKey",
}

# MAC address, alone or inside a longer identifier (DUID, DHCP client id, UUID).
_MAC_RE = re.compile(
    r"(?<![0-9a-f])(?:(?:[0-9a-f]{2}[:-]){5,}[0-9a-f]{2}|[0-9a-f]{12})(?![0-9a-f])",
    re.IGNORECASE,
)
# Tags of the Livebox itself and of its interfaces, whose names are not personal.
_ROUTER_TAGS = {"interface", "self"}

_LOGGER = logging.getLogger(__name__)

# Events pushed by the router while the diagnostics are built (issue #419).
EVENT_HANDLERS = ["Devices.Device"]
EVENTS_CAPTURE_DURATION = 30
EVENTS_POLL_TIMEOUT = 10
EVENTS_MAX_POLLS = 200

_IP_RE = re.compile(r"\d{1,3}(?:\.\d{1,3}){3}|[0-9A-Fa-f]*:[0-9A-Fa-f:]+")
# Events hold device names without the tags that identify a client device.
_EVENT_NAMES = {
    "FriendlyName",
    "mDNSService",
    "Name",
    "Names",
    "NewName",
    "OldName",
}


def _mask_ips(data: Any) -> Any:
    """Replace the IP addresses of events by aliases, in their keys and texts.

    An address keeps the same alias, so events can still be correlated.
    """
    aliases: dict[str, str] = {}

    def _replace(match: re.Match[str]) -> str:
        address = match[0].lower()
        try:
            ip_address(address)
        except ValueError:  # a MAC address, a time, a version, ...
            return match[0]
        return aliases.setdefault(address, f"**IP_{len(aliases) + 1}**")

    def _mask(value: Any) -> Any:
        if isinstance(value, dict):
            return {_mask(key): _mask(item) for key, item in value.items()}
        if isinstance(value, list):
            return [_mask(item) for item in value]
        if isinstance(value, str):
            return _IP_RE.sub(_replace, value)
        return value

    return _mask(data)


async def _async_capture_events(api: Any) -> list[dict[str, Any]]:
    """Listen to the event channel for a while and return each response."""
    polls: list[dict[str, Any]] = []
    capture_end = time() + EVENTS_CAPTURE_DURATION
    while (remaining := capture_end - time()) > 0 and len(polls) < EVENTS_MAX_POLLS:
        start = time()
        poll: dict[str, Any] = {}
        polls.append(poll)
        try:
            poll["events"] = await api.event_channel.async_poll(
                EVENT_HANDLERS, timeout=min(EVENTS_POLL_TIMEOUT, remaining)
            )
        except TimeoutExceededError:
            poll["timeout"] = True
        except AiosysbusException as err:
            poll["error"] = str(err)
            break
        finally:
            poll["channel_open"] = api.event_channel.channel_id is not None
            poll["elapsed"] = round(time() - start, 2)
    return polls


class _Pseudonymizer:
    """Replace MAC addresses and device names with pseudonyms.

    async_redact_data only masks values, by key. MAC addresses are also used as
    keys or inside longer strings, and "Name" holds interface names too. Distinct
    pseudonyms, stable within one dump, keep the links between its parts.
    """

    def __init__(self) -> None:
        """Start without any known identity."""
        self._macs: dict[str, str] = {}
        self._names: dict[str, str] = {}

    def _mac(self, match: re.Match[str]) -> str:
        """Return the pseudonym of an address, whatever its format."""
        mac = re.sub("[:-]", "", match[0]).upper()
        number = len(self._macs) + 1
        return self._macs.setdefault(
            mac, f"AA:AA:AA:AA:{number >> 8:02X}:{number & 0xFF:02X}"
        )

    def _name(self, name: Any) -> Any:
        """Return the pseudonym of a device name."""
        if not isinstance(name, str) or not name:
            return name
        return self._names.setdefault(name, f"device-{len(self._names) + 1}")

    def _device(self, device: Mapping[Any, Any]) -> dict[Any, Any]:
        """Replace the names of a client device or of a DHCP lease."""
        result = dict(device)
        for key in ("Name", "FriendlyName"):
            if key in result:
                result[key] = self._name(result[key])
        for key in ("Names", "mDNSService"):
            if isinstance(items := result.get(key), list):
                result[key] = [
                    {**item, "Name": self._name(item.get("Name"))}
                    if isinstance(item, Mapping)
                    else item
                    for item in items
                ]
        return result

    def apply(self, data: Any) -> Any:
        """Return a copy of the data without MAC address nor device name."""
        if isinstance(data, str):
            return _MAC_RE.sub(self._mac, data)
        if isinstance(data, list | tuple | set):
            return [self.apply(item) for item in data]
        if not isinstance(data, Mapping):
            return data
        if _is_client(data):
            data = self._device(data)
        return {
            self.apply(key): (
                {self.apply(k): self._name(name) for k, name in value.items()}
                if key == "topology_repeaters" and isinstance(value, Mapping)
                else self.apply(value)
            )
            for key, value in data.items()
        }


def _is_client(data: Mapping[Any, Any]) -> bool:
    """Return True for a device of the user or its DHCP lease."""
    if "Tags" in data:
        return not _ROUTER_TAGS & set(str(data["Tags"]).split())
    return any(key in data for key in ("IP Address", "MACAddress", "mDNSService"))


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: ConfigEntry
) -> dict[str, Any]:
    """Return diagnostics for a config entry."""
    coordinator = entry.runtime_data

    api_methods = [
        coordinator.api.async_get_permissions,
        coordinator.api.deviceinfo.async_get_deviceinfo,
        coordinator.api.voiceservice.async_get_calllist,
        (coordinator.api.nemo.async_lucky_addr_address, ["lan"]),
        (coordinator.api.nemo.async_lucky_addr_address, ["data"]),
        (coordinator.api.nemo.async_get_MIBs, ["data"]),
        (coordinator.api.nemo.async_get_MIBs, ["lan"]),
        (coordinator.api.nemo.async_get_MIBs, ["veip0"]),
        (
            coordinator.api.nemo.async_get_MIBs,
            ["lan", {"mibs": "base eth"}],
        ),
        (
            coordinator.api.nemo.async_get_MIBs,
            ["guest", {"mibs": "base wlanradio wlanvap"}],
        ),
        (
            coordinator.api.nemo.async_get_MIBs,
            ["lan", {"mibs": "base wlanradio wlanvap"}],
        ),
        (coordinator.api.nemo.async_get_net_dev_stats, ["ETH0"]),
        (coordinator.api.nemo.async_get_net_dev_stats, ["ETH1"]),
        (coordinator.api.nemo.async_get_net_dev_stats, ["ETH2"]),
        (coordinator.api.nemo.async_get_net_dev_stats, ["veip0"]),
        (coordinator.api.nemo.async_get_net_dev_stats, ["vap2g0priv"]),
        (coordinator.api.nemo.async_get_net_dev_stats, ["vap5g0priv"]),
        coordinator.api.nemo.async_get_dsl0_line_stats,
        coordinator.api.sfp.async_get,
        coordinator.api.firewall.async_get_protocol_forwarding,
        coordinator.api.firewall.async_get_port_forwarding,
        coordinator.api.upnpigd.async_get,
        coordinator.api.schedule.async_get_scheduletypes,
        coordinator.api.dhcp.async_get_dhcp_pool,
        coordinator.api.dhcp.async_get_dhcp_leases,
        (coordinator.api.dhcp.async_get_dhcp_leases, [None, "guest"]),
        coordinator.api.dhcp.async_get_dhcp_staticleases,
        # coordinator.api.dhcp.async_get_dhcp_stats,
        coordinator.api.dhcp.async_get_dhcp6_status,
        coordinator.api.dyndns.async_get_hosts,
        coordinator.api.dyndns.async_get_services,
        coordinator.api.dyndns.async_get_global_enable,
        # coordinator.api.event.async_get_events,  # take 10s
        coordinator.api.userinterface.async_get_language,
        coordinator.api.userinterface.async_get_state,
        coordinator.api.upnpigd.async_get,
        coordinator.api.homelan.async_get_interface,
        # coordinator.api.homelan.async_get_results,  # take 5s
        # coordinator.api.homelan.async_get_devices_results,  # take 13s
        coordinator.api.homelan.async_get_maxnumber_records,
        coordinator.api.homelan.async_get_reading_interval,
        coordinator.api.homelan.async_get_devices_reading_interval,
        coordinator.api.homelan.async_get_devices_status,
        coordinator.api.screen.async_get_show_wifi_password,
        coordinator.api.pnp.async_get,
        coordinator.api.iotservice.async_get_status,
        coordinator.api.time.async_get_time,
        coordinator.api.time.async_get_utctime,
        coordinator.api.time.async_get_status,
        coordinator.api.time.async_get_ntp,
        coordinator.api.time.async_get_localtime_zonename,
        coordinator.api.nmc.async_get,
        coordinator.api.nmc.async_get_wifi,
        coordinator.api.nmc.async_get_guest_wifi,
        coordinator.api.nmc.async_get_wifi_stats,
        coordinator.api.nmc.async_get_lan_ip,
        coordinator.api.nmc.async_get_wanmodelist,
        coordinator.api.nmc.async_get_wan_status,
        coordinator.api.nmc.async_update_versioninfo,
        coordinator.api.nmc.async_get_network,
        coordinator.api.nmc.async_get_iptv_status,
        coordinator.api.nmc.async_get_iptv_config,
        coordinator.api.nmc.async_get_iptv_multi_screens,
        coordinator.api.nmc.async_autodetect,
        coordinator.api.nmc.async_get_wan_status,
        coordinator.api.nmc.async_get_remote_access,
        coordinator.api.usermanagement.async_get_users,
        coordinator.api.usermanagement.async_get_groups,
        coordinator.api.remoteaccess.async_get,
        coordinator.api.orangeremoteaccess.async_get,
        coordinator.api.speedtest.async_get_wan_results,
        coordinator.api.devices.async_get_devices,
        (
            coordinator.api.devices.async_get_devices,
            [
                {
                    "expression": {
                        "wifi": 'wifi && (edev || hnid) and .PhysAddress!=""',
                        "eth": 'eth && (edev || hnid) and .PhysAddress!=""',
                    }
                }
            ],
        ),
        (
            coordinator.api.devices.async_get_devices,
            [
                {
                    "expression": {
                        "wifi": "lan && vap && .Active==True",
                        "eth": "lan && eth && .Active==True",
                    }
                }
            ],
        ),
        coordinator.api.topologydiagnostics.async_get_topodiags,
        (
            coordinator.api.topologydiagnostics.async_set_topodiags_build,
            [
                {
                    "Timeout": 30,
                    "LLTDIcon": False,
                    "SendXmlFile": False,
                }
            ],
        ),
    ]

    _LOGGER.debug("Start building diagnostics data...")
    build_start = time()
    api_raw: dict[str, Any] = {}

    # First, so that the user knows when to connect or disconnect a device.
    # The integration would take a part of the events of the channel.
    await coordinator.async_stop_listening()
    try:
        events: Any = await _async_capture_events(coordinator.api)
    except Exception as err:  # pylint: disable=broad-exception-caught
        events = f"Exception: {err}"
    finally:
        if entry.state is ConfigEntryState.LOADED:
            coordinator.async_start_listening()

    for api_method in api_methods:
        call_args: list[Any] = []
        qualified_name = "unknown"
        try:
            if isinstance(api_method, tuple):
                api_method, call_args = api_method
                str_p = "_".join(str(e) for e in call_args)
                qualified_name = f"{api_method.__qualname__}::{str_p}"
            else:
                qualified_name = api_method.__qualname__

            _LOGGER.debug("Call API %s method...", qualified_name)
            result = await api_method(*call_args)
            api_raw[qualified_name] = (
                result
                if isinstance(result, (dict, list, set, float, int, str, tuple))
                or result is None
                else (
                    vars(result)
                    if hasattr(result, "__dict__")
                    else f"Can't dump {type(result)!s} data"
                )
            )
        except Exception as err:  # pylint: disable=broad-exception-caught
            api_raw[qualified_name] = f"Exception: {err}"
    _LOGGER.debug("Diagnostics data built in %0.1fs", time() - build_start)

    lucky_address = api_raw.get("NeMo.async_lucky_addr_address::lan", {})
    if isinstance(lucky_address, dict) and lucky_address.get("status"):
        lucky_address["status"] = "**REDACTED**"

    lucky_address = api_raw.get("NeMo.async_lucky_addr_address::data", {})
    if isinstance(lucky_address, dict) and lucky_address.get("status"):
        lucky_address["status"] = "**REDACTED**"

    pseudonymizer = _Pseudonymizer()
    return {
        "entry": {
            "data": async_redact_data(entry.data, TO_REDACT),
            "options": async_redact_data(entry.options, TO_REDACT),
        },
        "data": pseudonymizer.apply(async_redact_data(coordinator.data, TO_REDACT)),
        "api_raw": pseudonymizer.apply(async_redact_data(api_raw, TO_REDACT)),
        "events": pseudonymizer.apply(
            async_redact_data(_mask_ips(events), TO_REDACT | _EVENT_NAMES)
            if isinstance(events, list)
            else events
        ),
    }
