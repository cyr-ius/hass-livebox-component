"""Sensor for Livebox router."""

from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import Any, Final

from homeassistant.components.switch import SwitchEntity, SwitchEntityDescription
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import LiveboxConfigEntry
from .const import CONF_WAN_ACCESS, DEFAULT_WAN_ACCESS, DOMAIN
from .coordinator import LiveboxDataUpdateCoordinator
from .entity import LiveboxEntity
from .helpers import async_call_api

PARALLEL_UPDATES = 1


@dataclass(frozen=True, kw_only=True)
class LiveboxSwitchEntityDescription(SwitchEntityDescription):
    """Class describing Livebox button entities."""

    value_fn: Callable[..., Any]
    turn_on: Callable[..., Any]
    turn_off: Callable[..., Any]


async def async_turn_on_wifi_and_radios(api: Any) -> None:
    """Turn the Wi-Fi on, radios included, like the Livebox web UI does.

    ``NMC.Wifi.set`` only switches the global Wi-Fi state. On Livebox 6/7/W7/
    Nautilus the radios can stay disabled (``DeepPowerDown``) afterwards, so
    the Wi-Fi never comes back. The web UI "Antennas" page then enables the
    radios with ``NeMo.Intf.<radio>.setWLANConfig``: do the same for the
    radios that are still disabled.
    """
    await api.nmc.async_set_wifi({"Enable": True, "Status": True})
    response = await api.nemo.async_get_MIBs("lan", {"mibs": "base wlanradio"})
    mibs = response.get("status") or {}
    base = mibs.get("base") or {}
    radios = [
        radio
        for radio in mibs.get("wlanradio") or {}
        if (base.get(radio) or {}).get("Enable") is False
    ]
    if not radios:
        return
    await api.nemo.async_set_wlan_config(
        radios[0],
        {
            "mibs": {
                "penable": {
                    radio: {"Enable": True, "PersistentEnable": True}
                    for radio in radios
                }
            }
        },
    )


SWITCH_TYPES: Final[tuple[LiveboxSwitchEntityDescription, ...]] = (
    LiveboxSwitchEntityDescription(
        key="wifi",
        translation_key="wifi_switch",
        value_fn=lambda x: x.get("wifi"),
        turn_on=lambda x: x.nmc.async_set_wifi({"Enable": True, "Status": True}),
        turn_off=lambda x: x.nmc.async_set_wifi({"Enable": False, "Status": False}),
    ),
    LiveboxSwitchEntityDescription(
        key="guest_wifi",
        translation_key="guest_wifi",
        value_fn=lambda x: x.get("guest_wifi"),
        turn_on=lambda x: x.nmc.async_set_guest_wifi(enable=True),
        turn_off=lambda x: x.nmc.async_set_guest_wifi(enable=False),
    ),
)

SWITCH_TYPES_5: Final[tuple[LiveboxSwitchEntityDescription, ...]] = (
    LiveboxSwitchEntityDescription(
        key="wifi",
        translation_key="wifi_switch",
        value_fn=lambda x: x.get("wifi"),
        turn_on=lambda x: x.nemo.async_wifi(True),
        turn_off=lambda x: x.nemo.async_wifi(False),
    ),
    LiveboxSwitchEntityDescription(
        key="guest_wifi",
        translation_key="guest_wifi",
        value_fn=lambda x: x.get("guest_wifi"),
        turn_on=lambda x: x.nmc.async_guest_wifi(True),
        turn_off=lambda x: x.nmc.async_guest_wifi(False),
    ),
)


# Models whose web UI also drives the radios (rad2g0, rad5g0, ...).
MODELS_WITH_RADIO_CONTROL: Final = {6, 7, 7.1, 7.2}

SWITCH_TYPES_RADIOS: Final[tuple[LiveboxSwitchEntityDescription, ...]] = (
    replace(SWITCH_TYPES[0], turn_on=async_turn_on_wifi_and_radios),
    *SWITCH_TYPES[1:],
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: LiveboxConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the sensors."""
    coordinator = entry.runtime_data
    if coordinator.model == 5:
        switchs_description = SWITCH_TYPES_5
    elif coordinator.model in MODELS_WITH_RADIO_CONTROL:
        switchs_description = SWITCH_TYPES_RADIOS
    else:
        switchs_description = SWITCH_TYPES
    entities = [
        LiveboxSwitch(coordinator, description) for description in switchs_description
    ]

    async_add_entities(entities)

    if not entry.options.get(CONF_WAN_ACCESS, DEFAULT_WAN_ACCESS):
        return

    wan_access: set[str] = set()

    @callback
    def async_update_wan_access() -> None:
        entities = []
        for key, device in coordinator.data["devices"].items():
            if key in wan_access:
                continue
            entities.append(
                DeviceWANAccessSwitch(
                    coordinator,
                    SwitchEntityDescription(
                        key=f"{key}_wan_access", translation_key="wan_access"
                    ),
                    device,
                )
            )
            wan_access.add(key)

        async_add_entities(entities)

    entry.async_on_unload(
        async_dispatcher_connect(
            hass, coordinator.signal_wan_access_new, async_update_wan_access
        )
    )

    async_update_wan_access()


class LiveboxSwitch(LiveboxEntity, SwitchEntity):
    """Representation of a livebox switch."""

    entity_description: LiveboxSwitchEntityDescription

    @property
    def is_on(self) -> bool:
        """Return true if device is on."""
        return self.entity_description.value_fn(self.coordinator.data) is True

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Turn the switch on."""
        await async_call_api(self.entity_description.turn_on(self.coordinator.api))
        await self.coordinator.async_request_refresh()

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Turn the switch off."""
        await async_call_api(self.entity_description.turn_off(self.coordinator.api))
        await self.coordinator.async_request_refresh()


class DeviceWANAccessSwitch(LiveboxEntity, SwitchEntity):
    """Representation of a livebox device WAN access switch."""

    def __init__(
        self,
        coordinator: LiveboxDataUpdateCoordinator,
        description: SwitchEntityDescription,
        device: dict[str, Any],
    ) -> None:
        """Initialize the sensor."""
        super().__init__(coordinator, description)
        self._device_key: str = device.get(
            "Key", description.key.removesuffix("_wan_access")
        )
        self._device = device
        self._attr_unique_id = f"{coordinator.unique_id or DOMAIN}_{description.key}"

    @property
    def device_info(self) -> DeviceInfo:
        """Return device info to link the switch to the tracked device."""
        return self._client_device_info(self._device_key, self._device.get("Name"))

    @callback
    def _handle_coordinator_update(self) -> None:
        """Respond to a DataUpdateCoordinator update."""
        self._async_update_via_device(self._device_key)
        super()._handle_coordinator_update()

    def _get_device_schedule(self) -> dict[str, Any]:
        """Get device schedule."""
        schedule: dict[str, Any] = self.coordinator.data.get(
            "devices_wan_access", {}
        ).get(self._device_key, {})
        return schedule

    @property
    def is_on(self) -> bool:
        """Return true if device currently have WAN access."""
        schedule = self._get_device_schedule()
        return not (schedule and (schedule.get("override") == "Disable"))

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Turn the switch on."""
        schedule = self._get_device_schedule()
        if schedule:
            parameters = {"type": "ToD", "ID": self._device_key, "override": "Enable"}
            result = await async_call_api(
                self.coordinator.api.schedule.async_set_schedule(parameters)
            )
            if not isinstance(result, dict) or not result.get("status"):
                raise HomeAssistantError(
                    translation_domain=DOMAIN,
                    translation_key="wan_access_unlock_failed",
                    translation_placeholders={
                        "name": str(self._device.get("Name")),
                        "key": str(self._device_key),
                    },
                )
            await self.coordinator.async_request_refresh()

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Turn the switch off."""
        schedule = self._get_device_schedule()
        if schedule:
            parameters: dict[str, Any] = {
                "type": "ToD",
                "ID": self._device_key,
                "override": "Disable",
            }
            result = await async_call_api(
                self.coordinator.api.schedule.async_set_schedule(parameters)
            )
            if not isinstance(result, dict) or not result.get("status"):
                raise HomeAssistantError(
                    translation_domain=DOMAIN,
                    translation_key="wan_access_lock_failed",
                    translation_placeholders={
                        "name": str(self._device.get("Name")),
                        "key": str(self._device_key),
                    },
                )
            await self.coordinator.async_request_refresh()
        else:
            parameters = {
                "type": "ToD",
                "ID": self._device_key,
                "info": {
                    "base": "Weekly",
                    "def": "Enable",
                    "ID": self._device_key,
                    "schedule": [],
                    "enable": True,
                    "override": "Disable",
                },
            }
            result = await async_call_api(
                self.coordinator.api.schedule.async_add_schedule(parameters)
            )
            if not isinstance(result, dict) or not result.get("status"):
                raise HomeAssistantError(
                    translation_domain=DOMAIN,
                    translation_key="wan_access_lock_failed",
                    translation_placeholders={
                        "name": str(self._device.get("Name")),
                        "key": str(self._device_key),
                    },
                )
            await self.coordinator.async_request_refresh()
