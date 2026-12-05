"""Helpers functions."""

import re
from collections.abc import Awaitable
from typing import Any

from aiosysbus.exceptions import AiosysbusException
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.device_registry import DeviceInfo

from .const import DOMAIN


def device_info_as_dict(device_info: DeviceInfo) -> dict[str, Any]:
    """Return a device info as keyword arguments for the device registry.

    Home Assistant 2026.12 turns ``DeviceInfo`` into a dataclass and deprecates
    unpacking it; older releases define it as a ``TypedDict`` (issue #396).
    """
    if (as_dict := getattr(device_info, "as_dict", None)) is not None:
        return dict(as_dict())
    return dict(device_info)


_WIRED_INTERFACE_RE = re.compile(r"eth\d+", re.IGNORECASE)
_WIRELESS_INTERFACE_PREFIXES = ("vap", "wlan", "wl")


def _client_link(device: dict[str, Any]) -> str | None:
    """Return "wifi" or "eth" for the link of a Livebox client, None if unknown.

    The ``wifi`` and ``eth`` tags describe the client link and win over
    ``InterfaceName``, which is the Livebox side of the link: Wi-Fi clients
    of a wired repeater sit on ``ETH*`` (issue #191) and wired clients of a
    Wi-Fi repeater sit on its ``vap*`` backhaul (issue #326).
    """
    tags = device.get("Tags")
    tag_list = tags.split() if isinstance(tags, str) else []
    if "wifi" in tag_list:
        return "wifi"
    if "eth" in tag_list:
        return "eth"
    interface_name = device.get("InterfaceName")
    if not isinstance(interface_name, str):
        return None
    if interface_name.startswith(_WIRELESS_INTERFACE_PREFIXES):
        return "wifi"
    if _WIRED_INTERFACE_RE.fullmatch(interface_name):
        return "eth"
    return None


def is_wireless_device(device: dict[str, Any]) -> bool:
    """Return whether a Livebox device is a Wi-Fi client."""
    return _client_link(device) == "wifi"


def is_wired_device(device: dict[str, Any]) -> bool:
    """Return whether a Livebox device is an Ethernet client."""
    return _client_link(device) == "eth"


def find_item(data: dict[str, Any], key_chain: str, default: Any = None) -> Any:
    """Get recursive key and return value.

    Parameters:
        data (dict[str, Any]) : dictionary to search
        key (str): searched string with dot for key delimited (ex: "key.key.key")
            It is possible to integrate an element of an array
            by indicating its index number
        default (Any): default value to return if key not found
    Returns:
        Any: value of the key or default if not found
    Example:
        >>> find_item({"a": {"b": [{"c": "value_a"},{"d": "value_b"}]}}, "a.b.0.c")
        "value_a"
        >>> find_item({"a": {"b": [{"c": "value"}]}}, "a.b.1.c", "default")
        "default"
    """
    current: Any = data
    for key in key_chain.split("."):
        if isinstance(current, dict):
            current = current.get(key)
        elif isinstance(current, list) and key.isdigit() and int(key) < len(current):
            current = current[int(key)]
        else:
            # Missing list index or scalar on the path: the key does not exist.
            current = None
        if current is None:
            break
    return default if current is None and default is not None else current


async def async_call_api[T](request: Awaitable[T]) -> T:
    """Await a Livebox request sent by an action, as a translated error on failure."""
    try:
        return await request
    except AiosysbusException as error:
        raise HomeAssistantError(
            translation_domain=DOMAIN,
            translation_key="communication_error",
            translation_placeholders={"error": str(error)},
        ) from error
