"""Sensor for Livebox router."""

import logging
from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import Any, Final

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.const import (
    SIGNAL_STRENGTH_DECIBELS_MILLIWATT,
    EntityCategory,
    UnitOfDataRate,
    UnitOfInformation,
    UnitOfTime,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.typing import StateType

from . import LiveboxConfigEntry
from .const import DOMAIN
from .coordinator import LiveboxDataUpdateCoordinator
from .entity import LiveboxEntity
from .helpers import find_item, is_wireless_device

PARALLEL_UPDATES = 0

_LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True, kw_only=True)
class LiveboxSensorEntityDescription(SensorEntityDescription):
    """Represents an Flow Sensor."""

    value_fn: Callable[..., Any]
    attrs: dict[str, Callable[..., Any]] | None = None
    rolling_32_bit: bool = False
    exists_fn: Callable[[LiveboxDataUpdateCoordinator], bool] = lambda _: True


@dataclass(frozen=True, kw_only=True)
class LiveboxDeviceSensorEntityDescription(SensorEntityDescription):
    """Represents a per-device sensor."""

    value_fn: Callable[..., Any]
    attrs: dict[str, Callable[..., Any]] | None = None


def get_rolling_32_bit_value_fn(
    read_fn: Callable[..., Any],
) -> Callable[..., Any]:
    """Returns a closure function, that extracts a rolling 32-bit value from"""
    """the coordinator data structure, and tweaks its result so that HASS"""
    """properly accumulates the total rolling value."""
    """Meant for monotonically increasing counters: fiber/DSL Tx/Rx, and WiFi Tx/Rx"""
    """Holds per-entity state: build one closure for each entity."""

    previous_reading: int = 0
    previous_uptime: int = 0
    rolls: int = 0

    def value_fn(coordinator_data: dict[str, Any]) -> int | None:
        nonlocal previous_reading, previous_uptime, rolls
        current_uptime = find_item(coordinator_data, "infos.UpTime")
        current_reading: int | None = read_fn(coordinator_data)

        if current_uptime is not None:
            if current_uptime < previous_uptime:
                # Reset even if this poll lacks the counter.
                previous_reading = 0
                rolls = 0
            previous_uptime = current_uptime

        if current_reading is None:
            return None
        if current_uptime is None and current_reading < previous_reading:
            # Wait for uptime to distinguish a wrap from a reboot.
            return None

        if current_reading < previous_reading:
            _LOGGER.debug("Rolling over 32-bit integer counter")
            rolls += 1

        previous_reading = current_reading

        return (rolls << 32) + current_reading

    return value_fn


def _counter_value_fn(
    description: LiveboxSensorEntityDescription,
) -> Callable[..., Any]:
    """Choose how to read a byte counter, even if the first poll failed."""
    rolling = get_rolling_32_bit_value_fn(description.value_fn)
    if description.key not in ("fiber_rx", "fiber_tx"):
        return rolling

    def value_fn(data: dict[str, Any]) -> Any:
        # HomeLan can drop without a wrap. Let TOTAL_INCREASING handle resets.
        if data.get("fiber_stats_from_homelan"):
            return description.value_fn(data)
        return rolling(data)

    return value_fn


def _fiber_power_dbm(coordinator_data: dict[str, Any], key: str) -> float | None:
    """Return an optical power in dBm, None when the router gave no reading."""
    value: float | None = find_item(coordinator_data, f"fiber_status.{key}")
    # 0 dBm is not a plausible GPON reading: some gateways (Funbox 6) report 0
    # for the measurements they do not support.
    if not value:
        return None
    return round(value / 1000, 2)


def _fiber_reading(
    key: str, convert: Callable[[Any], Any] | None = None
) -> Callable[[dict[str, Any]], Any]:
    """Return a fiber_status attribute getter, None when not reported (0)."""

    def _get(coordinator_data: dict[str, Any]) -> Any:
        value = find_item(coordinator_data, f"fiber_status.{key}")
        if not value:
            return None
        return convert(value) if convert else value

    return _get


def _onu_state(coordinator_data: dict[str, Any]) -> str | None:
    """Return the ONU state, whose key casing differs between firmwares."""
    state: str | None = find_item(
        coordinator_data, "fiber_status.ONUState"
    ) or find_item(coordinator_data, "fiber_status.OnuState")
    return state


def get_closure_value_fn(path: str) -> Callable[..., Any]:
    """Returns a closure function for value_fn of entities with variable name"""
    return lambda x: find_item(x, path)


def kilobits_per_second_to_megabits_per_second(value: float) -> float:
    """Convert a Kbit/s API value to Mbit/s."""
    return value / 1000


def kilobits_per_second_to_gigabits_per_second(value: float) -> float:
    """Convert a Kbit/s API value to Gbit/s."""
    return value / 1000000


def megabits_per_second_to_gigabits_per_second(value: float) -> float:
    """Convert a Mbit/s API value to Gbit/s."""
    return value / 1000


def _normalize_device_key(device_key: str) -> str:
    """Return a stable entity key fragment for a device key."""
    return device_key.lower().replace(":", "_")


def _get_wireless_device_value_fn(
    device_key: str, path: str, default: Any = None
) -> Callable[..., Any]:
    """Return a sensor value function for a device field."""
    return lambda data: find_item(data, f"devices.{device_key}.{path}", default)


def _get_wireless_device_rate_value_fn(
    device_key: str, path: str
) -> Callable[..., Any]:
    """Return a Mbit/s sensor value function for a Kbit/s device rate field."""
    return lambda data: kilobits_per_second_to_megabits_per_second(
        find_item(data, f"devices.{device_key}.{path}", 0)
    )


def _get_associated_wifi_device(
    coordinator_data: dict[str, Any], device_key: str
) -> dict[str, Any] | None:
    """Return the AP-side payload for a Wi-Fi client when available."""
    device = coordinator_data.get("devices", {}).get(device_key, {})
    address = (device.get("PhysAddress") or device_key).lower()
    for lan_device in coordinator_data.get("lan", []):
        if lan_device.get("type") != "Wireless":
            continue
        associated_devices = lan_device.get("extra_attributes", {}).get(
            "associated_devices", {}
        )
        if not isinstance(associated_devices, dict):
            continue
        for associated_device in associated_devices.values():
            if not isinstance(associated_device, dict):
                continue
            mac = associated_device.get("MACAddress")
            if (
                associated_device.get("Active", True)
                and isinstance(mac, str)
                and mac.lower() == address
            ):
                return associated_device
    return None


def _get_associated_wifi_metric_value_fn(
    device_key: str, metric: str
) -> Callable[..., Any]:
    """Return a sensor value function for AP-side Wi-Fi statistics."""

    def value_fn(coordinator_data: dict[str, Any]) -> Any:
        associated_device = _get_associated_wifi_device(coordinator_data, device_key)
        return associated_device.get(metric) if associated_device else None

    return value_fn


DEVICE_SENSOR_TYPES: Final[list[dict[str, Any]]] = [
    {
        "key": "downlink_rate",
        "value_fn_factory": lambda device_key: _get_wireless_device_rate_value_fn(
            device_key, "LastDataDownlinkRate"
        ),
        "native_unit_of_measurement": UnitOfDataRate.MEGABITS_PER_SECOND,
        "suggested_unit_of_measurement": UnitOfDataRate.MEGABITS_PER_SECOND,
        "state_class": SensorStateClass.MEASUREMENT,
        "device_class": SensorDeviceClass.DATA_RATE,
    },
    {
        "key": "uplink_rate",
        "value_fn_factory": lambda device_key: _get_wireless_device_rate_value_fn(
            device_key, "LastDataUplinkRate"
        ),
        "native_unit_of_measurement": UnitOfDataRate.MEGABITS_PER_SECOND,
        "suggested_unit_of_measurement": UnitOfDataRate.MEGABITS_PER_SECOND,
        "state_class": SensorStateClass.MEASUREMENT,
        "device_class": SensorDeviceClass.DATA_RATE,
    },
    {
        "key": "tx_bytes",
        "value_fn_factory": lambda device_key: _get_associated_wifi_metric_value_fn(
            device_key, "TxBytes"
        ),
        "native_unit_of_measurement": UnitOfInformation.BYTES,
        "suggested_unit_of_measurement": UnitOfInformation.MEGABYTES,
        "state_class": SensorStateClass.TOTAL_INCREASING,
        "device_class": SensorDeviceClass.DATA_SIZE,
    },
    {
        "key": "rx_bytes",
        "value_fn_factory": lambda device_key: _get_associated_wifi_metric_value_fn(
            device_key, "RxBytes"
        ),
        "native_unit_of_measurement": UnitOfInformation.BYTES,
        "suggested_unit_of_measurement": UnitOfInformation.MEGABYTES,
        "state_class": SensorStateClass.TOTAL_INCREASING,
        "device_class": SensorDeviceClass.DATA_SIZE,
    },
    {
        "key": "signal_strength",
        "value_fn_factory": lambda device_key: _get_wireless_device_value_fn(
            device_key, "SignalStrength", None
        ),
        "native_unit_of_measurement": SIGNAL_STRENGTH_DECIBELS_MILLIWATT,
        "state_class": SensorStateClass.MEASUREMENT,
        "device_class": SensorDeviceClass.SIGNAL_STRENGTH,
    },
    {
        "key": "signal_noise_ratio",
        "value_fn_factory": lambda device_key: _get_wireless_device_value_fn(
            device_key, "SignalNoiseRatio", None
        ),
        "native_unit_of_measurement": "dB",
        "state_class": SensorStateClass.MEASUREMENT,
    },
]


def _get_device_traffic_value_fn(device_key: str, field: str) -> Callable[..., Any]:
    """Return a sensor value function for HomeLan per-device traffic."""
    return lambda data: find_item(data, f"devices_traffic.{device_key}.{field}")


# HomeLan per-device traffic, wired and Wi-Fi: polled only while enabled.
DEVICE_TRAFFIC_SENSOR_TYPES: Final[list[dict[str, Any]]] = [
    {
        "key": "traffic_download_rate",
        "value_fn_factory": lambda device_key: _get_device_traffic_value_fn(
            device_key, "rate_rx"
        ),
    },
    {
        "key": "traffic_upload_rate",
        "value_fn_factory": lambda device_key: _get_device_traffic_value_fn(
            device_key, "rate_tx"
        ),
    },
]


SENSOR_TYPES: Final[list[LiveboxSensorEntityDescription]] = [
    LiveboxSensorEntityDescription(
        key="down",
        translation_key="down_rate",
        value_fn=lambda x: find_item(x, "dsl_status.DownstreamCurrRate", 0),
        native_unit_of_measurement=UnitOfDataRate.KILOBITS_PER_SECOND,
        suggested_unit_of_measurement=UnitOfDataRate.MEGABITS_PER_SECOND,
        state_class=SensorStateClass.MEASUREMENT,
        device_class=SensorDeviceClass.DATA_RATE,
        attrs={
            "downstream_maxrate": lambda x: find_item(
                x, "dsl_status.DownstreamMaxRate"
            ),
            "downstream_lineattenuation": lambda x: find_item(
                x, "dsl_status.DownstreamLineAttenuation"
            ),
            "downstream_noisemargin": lambda x: find_item(
                x, "dsl_status.DownstreamNoiseMargin"
            ),
            "downstream_power": lambda x: find_item(x, "dsl_status.DownstreamPower"),
        },
    ),
    LiveboxSensorEntityDescription(
        key="up",
        translation_key="up_rate",
        value_fn=lambda x: x.get("dsl_status", {}).get("UpstreamCurrRate", 0),
        native_unit_of_measurement=UnitOfDataRate.KILOBITS_PER_SECOND,
        suggested_unit_of_measurement=UnitOfDataRate.MEGABITS_PER_SECOND,
        state_class=SensorStateClass.MEASUREMENT,
        device_class=SensorDeviceClass.DATA_RATE,
        attrs={
            "upstream_maxrate": lambda x: find_item(x, "dsl_status.UpstreamMaxRate"),
            "upstream_lineattenuation": lambda x: find_item(
                x, "dsl_status.UpstreamLineAttenuation"
            ),
            "upstream_noisemargin": lambda x: find_item(
                x, "dsl_status.UpstreamNoiseMargin"
            ),
            "upstream_power": lambda x: find_item(x, "dsl_status.UpstreamPower"),
        },
    ),
    LiveboxSensorEntityDescription(
        key="wifi_rx",
        value_fn=lambda x: find_item(x, "wifi_stats.RxBytes"),
        rolling_32_bit=True,
        native_unit_of_measurement=UnitOfInformation.BYTES,
        suggested_unit_of_measurement=UnitOfInformation.MEGABYTES,
        state_class=SensorStateClass.TOTAL_INCREASING,
        device_class=SensorDeviceClass.DATA_SIZE,
        translation_key="wifi_rx",
        entity_registry_enabled_default=False,
    ),
    LiveboxSensorEntityDescription(
        key="wifi_tx",
        value_fn=lambda x: find_item(x, "wifi_stats.TxBytes"),
        rolling_32_bit=True,
        native_unit_of_measurement=UnitOfInformation.BYTES,
        suggested_unit_of_measurement=UnitOfInformation.MEGABYTES,
        state_class=SensorStateClass.TOTAL_INCREASING,
        device_class=SensorDeviceClass.DATA_SIZE,
        translation_key="wifi_tx",
        entity_registry_enabled_default=False,
    ),
    LiveboxSensorEntityDescription(
        key="fiber_power_rx",
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda x: _fiber_power_dbm(x, "SignalRxPower"),
        exists_fn=lambda coordinator: coordinator.has_ont,
        native_unit_of_measurement=SIGNAL_STRENGTH_DECIBELS_MILLIWATT,
        state_class=SensorStateClass.MEASUREMENT,
        device_class=SensorDeviceClass.SIGNAL_STRENGTH,
        translation_key="fiber_power_rx",
        attrs={
            "Downstream max rate Gbps": _fiber_reading(
                "DownstreamMaxRate", kilobits_per_second_to_gigabits_per_second
            ),
            "Downstream current rate Gbps": _fiber_reading(
                "DownstreamCurrRate", kilobits_per_second_to_gigabits_per_second
            ),
            "Max bitrate (Gbps)": lambda x: megabits_per_second_to_gigabits_per_second(
                find_item(x, "fiber_status.MaxBitRateSupported", 0)
            ),
            "Temperature (°C)": lambda x: find_item(x, "fiber_status.Temperature"),
            "Voltage (V)": lambda x: find_item(x, "fiber_status.Voltage"),
            "Bias (mA)": _fiber_reading("Bias"),
            "ONU State": _onu_state,
        },
    ),
    LiveboxSensorEntityDescription(
        key="fiber_power_tx",
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda x: _fiber_power_dbm(x, "SignalTxPower"),
        exists_fn=lambda coordinator: coordinator.has_ont,
        native_unit_of_measurement=SIGNAL_STRENGTH_DECIBELS_MILLIWATT,
        state_class=SensorStateClass.MEASUREMENT,
        device_class=SensorDeviceClass.SIGNAL_STRENGTH,
        translation_key="fiber_power_tx",
        attrs={
            "Upstream max rate (Gbps)": _fiber_reading(
                "UpstreamMaxRate", kilobits_per_second_to_gigabits_per_second
            ),
            "Upstream current rate (Gbps)": _fiber_reading(
                "UpstreamCurrRate", kilobits_per_second_to_gigabits_per_second
            ),
            "Max bitrate (Gbps)": lambda x: megabits_per_second_to_gigabits_per_second(
                find_item(x, "fiber_status.MaxBitRateSupported", 0)
            ),
            "Tx power (dbm)": lambda x: _fiber_power_dbm(x, "SignalTxPower"),
            "Temperature (°C)": lambda x: find_item(x, "fiber_status.Temperature"),
            "Voltage (V)": lambda x: find_item(x, "fiber_status.Voltage"),
            "Bias (mA)": _fiber_reading("Bias"),
            "ONU State": _onu_state,
        },
    ),
    LiveboxSensorEntityDescription(
        key="fiber_tx",
        value_fn=lambda x: find_item(x, "fiber_stats.TxBytes"),
        rolling_32_bit=True,
        native_unit_of_measurement=UnitOfInformation.BYTES,
        suggested_unit_of_measurement=UnitOfInformation.GIGABYTES,
        state_class=SensorStateClass.TOTAL_INCREASING,
        device_class=SensorDeviceClass.DATA_SIZE,
        translation_key="fiber_tx",
        attrs={"Tx errors": lambda x: find_item(x, "fiber_stats.TxErrors")},
    ),
    LiveboxSensorEntityDescription(
        key="fiber_rx",
        value_fn=lambda x: find_item(x, "fiber_stats.RxBytes"),
        rolling_32_bit=True,
        native_unit_of_measurement=UnitOfInformation.BYTES,
        suggested_unit_of_measurement=UnitOfInformation.GIGABYTES,
        state_class=SensorStateClass.TOTAL_INCREASING,
        device_class=SensorDeviceClass.DATA_SIZE,
        translation_key="fiber_rx",
        attrs={"Rx errors": lambda x: find_item(x, "fiber_stats.RxErrors")},
    ),
    LiveboxSensorEntityDescription(
        key="callers",
        value_fn=lambda x: len(x.get("callers", {})),
        state_class=SensorStateClass.TOTAL,
        translation_key="callers",
        attrs={"callers": lambda x: x.get("callers")},
    ),
    LiveboxSensorEntityDescription(
        key="upnp",
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda x: len(x.get("upnp", {})),
        state_class=SensorStateClass.TOTAL,
        translation_key="upnp",
        attrs={"Ports": lambda x: x.get("upnp")},
        entity_registry_enabled_default=False,
    ),
    LiveboxSensorEntityDescription(
        key="dhcp_leases",
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda x: len(x.get("dhcp_leases", {})),
        state_class=SensorStateClass.TOTAL,
        translation_key="dhcp_leases",
        attrs={"Leases": lambda x: x.get("dhcp_leases")},
        entity_registry_enabled_default=False,
    ),
    LiveboxSensorEntityDescription(
        key="guest_dhcp_leases",
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda x: len(x.get("guest_dhcp_leases", {})),
        state_class=SensorStateClass.TOTAL,
        translation_key="guest_dhcp_leases",
        attrs={"Leases": lambda x: x.get("guest_dhcp_leases")},
        entity_registry_enabled_default=False,
    ),
    LiveboxSensorEntityDescription(
        key="last_reboot_reason",
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda x: (
            find_item(x, "reboot_log.shutdown_reason")
            or find_item(x, "reboot_log.boot_reason")
            or "unknown"
        ),
        # Empty when the gateway has no `NMC.Reboot` object (Livebox 3, ...).
        exists_fn=lambda coordinator: bool(coordinator.data.get("reboot_log")),
        translation_key="last_reboot_reason",
        attrs={
            "Boot date": lambda x: find_item(x, "reboot_log.boot_date"),
            "Boot reason": lambda x: find_item(x, "reboot_log.boot_reason"),
            "Shutdown date": lambda x: find_item(x, "reboot_log.shutdown_date"),
            "Boot counter": lambda x: find_item(x, "reboot_log.counters.BootCounter"),
            "Watchdog reboot counter": lambda x: find_item(
                x, "reboot_log.counters.WatchdogRebootCounter"
            ),
            "Reboots since last upgrade": lambda x: find_item(
                x, "reboot_log.counters.RebootSinceLastUpgrade"
            ),
        },
    ),
    LiveboxSensorEntityDescription(
        key="uptime",
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda x: find_item(x, "infos.UpTime"),
        native_unit_of_measurement=UnitOfTime.SECONDS,
        state_class=SensorStateClass.TOTAL,
        device_class=SensorDeviceClass.DURATION,
        translation_key="uptime",
        entity_registry_enabled_default=False,
    ),
]


async def async_setup_entry(
    hass: HomeAssistant,
    entry: LiveboxConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the sensors."""
    coordinator = entry.runtime_data
    entities: list[LiveboxSensor] = []
    tracked: set[str] = set()
    linktype = coordinator.data.get("wan_status", {}).get("LinkType", "").lower()

    sensor_stats = []
    for name, item in coordinator.data.get("stats", {}).items():
        sensor_stats.append(
            LiveboxSensorEntityDescription(
                key=f"{name}_rate_rx",
                value_fn=get_closure_value_fn(f"stats.{name}.rate_rx"),
                translation_key="interface_rate_rx",
                translation_placeholders={"interface": item["friendly_name"]},
                native_unit_of_measurement=UnitOfDataRate.MEGABITS_PER_SECOND,
                suggested_unit_of_measurement=UnitOfDataRate.MEGABITS_PER_SECOND,
                state_class=SensorStateClass.MEASUREMENT,
                device_class=SensorDeviceClass.DATA_RATE,
            )
        )
        sensor_stats.append(
            LiveboxSensorEntityDescription(
                key=f"{name}_rate_tx",
                value_fn=get_closure_value_fn(f"stats.{name}.rate_tx"),
                translation_key="interface_rate_tx",
                translation_placeholders={"interface": item["friendly_name"]},
                native_unit_of_measurement=UnitOfDataRate.MEGABITS_PER_SECOND,
                suggested_unit_of_measurement=UnitOfDataRate.MEGABITS_PER_SECOND,
                state_class=SensorStateClass.MEASUREMENT,
                device_class=SensorDeviceClass.DATA_RATE,
            )
        )

    for description in SENSOR_TYPES + sensor_stats:
        if description.key in ["up", "down"] and linktype in ["gpon", "sfp"]:
            continue
        if not description.exists_fn(coordinator):
            continue
        if description.rolling_32_bit:
            description = replace(
                description,
                value_fn=_counter_value_fn(description),
            )
        entities.append(LiveboxSensor(coordinator, description))

    @callback
    def _async_update_device_sensors() -> None:
        """Add per-device sensors when new devices appear."""
        async_add_new_device_entities(coordinator, async_add_entities, tracked)

    entry.async_on_unload(
        async_dispatcher_connect(
            hass,
            coordinator.signal_device_new,
            _async_update_device_sensors,
        )
    )

    # Traffic sensors appear once the router reports per-device recording,
    # which may only be known after a later update.
    entry.async_on_unload(coordinator.async_add_listener(_async_update_device_sensors))

    _async_update_device_sensors()
    async_add_entities(entities)


@callback
def async_add_new_device_entities(
    coordinator: LiveboxDataUpdateCoordinator,
    async_add_entities: AddEntitiesCallback,
    tracked: set[str],
) -> None:
    """Add per-device sensor entities from the router."""
    new_entities: list[LiveboxDeviceSensor] = []

    traffic_supported = coordinator.data.get("devices_traffic") is not None

    for device_key, device in coordinator.data.get("devices", {}).items():
        device_name = device.get("Name") or device_key
        device_key_fragment = _normalize_device_key(device_key)

        if traffic_supported:
            for template in DEVICE_TRAFFIC_SENSOR_TYPES:
                entity_key = f"{device_key_fragment}_{template['key']}"
                if entity_key in tracked:
                    continue
                new_entities.append(
                    LiveboxDeviceTrafficSensor(
                        coordinator,
                        LiveboxDeviceSensorEntityDescription(
                            key=entity_key,
                            translation_key=template["key"],
                            value_fn=template["value_fn_factory"](device_key),
                            native_unit_of_measurement=(
                                UnitOfDataRate.MEGABITS_PER_SECOND
                            ),
                            suggested_unit_of_measurement=(
                                UnitOfDataRate.MEGABITS_PER_SECOND
                            ),
                            state_class=SensorStateClass.MEASUREMENT,
                            device_class=SensorDeviceClass.DATA_RATE,
                            entity_category=EntityCategory.DIAGNOSTIC,
                            entity_registry_enabled_default=False,
                        ),
                        device_key=device_key,
                        device_name=device_name,
                    )
                )
                tracked.add(entity_key)

        if not is_wireless_device(device):
            continue

        for template in DEVICE_SENSOR_TYPES:
            entity_key = f"{device_key_fragment}_{template['key']}"
            if entity_key in tracked:
                continue

            description = LiveboxDeviceSensorEntityDescription(
                key=entity_key,
                translation_key=template["key"],
                value_fn=template["value_fn_factory"](device_key),
                native_unit_of_measurement=template.get("native_unit_of_measurement"),
                suggested_unit_of_measurement=template.get(
                    "suggested_unit_of_measurement"
                ),
                state_class=template.get("state_class"),
                device_class=template.get("device_class"),
                entity_category=EntityCategory.DIAGNOSTIC,
                entity_registry_enabled_default=False,
            )
            new_entities.append(
                LiveboxDeviceSensor(
                    coordinator,
                    description,
                    device_key=device_key,
                    device_name=device_name,
                )
            )
            tracked.add(entity_key)

    if new_entities:
        async_add_entities(new_entities)


class LiveboxSensor(LiveboxEntity, SensorEntity):
    """Representation of a livebox sensor."""

    entity_description: (
        LiveboxSensorEntityDescription | LiveboxDeviceSensorEntityDescription
    )

    @property
    def native_value(self) -> StateType:
        """Return the native value of the device."""
        value: StateType = self.entity_description.value_fn(self.coordinator.data)
        return value

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Return the device state attributes."""
        description = self.entity_description
        if description.attrs:
            return {
                key: attr(self.coordinator.data)
                for key, attr in description.attrs.items()
            }
        return None


class LiveboxDeviceSensor(LiveboxSensor):
    """Representation of a per-device sensor."""

    def __init__(
        self,
        coordinator: LiveboxDataUpdateCoordinator,
        description: LiveboxDeviceSensorEntityDescription,
        device_key: str,
        device_name: str,
    ) -> None:
        """Initialize the sensor."""
        super().__init__(coordinator, description)
        self._attr_device_info = DeviceInfo(
            name=device_name, identifiers={(DOMAIN, device_key)}
        )


class LiveboxDeviceTrafficSensor(LiveboxDeviceSensor):
    """Per-device traffic sensor: the router is polled only while it is enabled."""

    def __init__(
        self,
        coordinator: LiveboxDataUpdateCoordinator,
        description: LiveboxDeviceSensorEntityDescription,
        device_key: str,
        device_name: str,
    ) -> None:
        """Initialize the sensor."""
        super().__init__(coordinator, description, device_key, device_name)
        self._device_key = device_key

    async def async_added_to_hass(self) -> None:
        """Start polling the device traffic."""
        await super().async_added_to_hass()
        self.async_on_remove(
            self.coordinator.async_track_device_traffic(self._device_key)
        )
        traffic = self.coordinator.data.get("devices_traffic") or {}
        if self._device_key not in traffic:
            # Fetch the first reading now rather than at the next poll.
            await self.coordinator.async_request_refresh()
