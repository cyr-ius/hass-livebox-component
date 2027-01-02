"""Coordinator for Livebox."""

import asyncio
import logging
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Any

from aiosysbus import AIOSysbus
from aiosysbus.exceptions import (
    AiosysbusException,
    AuthenticationFailed,
    HttpRequestFailed,
    InsufficientPermissionsError,
    RetrieveFailed,
    TimeoutExceededError,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_HOST, CONF_PASSWORD, CONF_PORT, CONF_USERNAME
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.aiohttp_client import async_create_clientsession
from homeassistant.helpers.debounce import Debouncer
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util.dt import DEFAULT_TIME_ZONE, UTC

from .const import (
    CONF_DISPLAY_DEVICES,
    CONF_LAN_TRACKING,
    CONF_PUSH_EVENTS,
    CONF_USE_TLS,
    CONF_VERIFY_TLS,
    CONF_WAN_ACCESS,
    CONF_WIFI_TRACKING,
    DEFAULT_DISPLAY_DEVICES,
    DEFAULT_LAN_TRACKING,
    DEFAULT_PUSH_EVENTS,
    DEFAULT_WAN_ACCESS,
    DEFAULT_WIFI_TRACKING,
    DISPLAY_DEVICES_ALL,
    DOMAIN,
)
from .helpers import find_item

_LOGGER = logging.getLogger(__name__)
SCAN_INTERVAL = timedelta(minutes=1)
LOGOUT_TIMEOUT = 10
TOPOLOGY_SCAN_INTERVAL = timedelta(minutes=5)
TOPOLOGY_SCAN_INTERVAL_NO_REPEATERS = timedelta(hours=24)
TOPOLOGY_BUILD_TIMEOUT = 30
SESSION_STORE_VERSION = 1
EVENT_HANDLERS = ["Devices.Device"]
# Groups the events of a device, e.g. when it moves to another Wi-Fi band.
EVENTS_COOLDOWN = 1
# The Livebox answers as soon as it has one event, mostly statistics: wait
# between two requests to receive the events in batches.
EVENTS_POLL_INTERVAL = 2
EVENTS_RETRY_DELAY = 5
EVENTS_MAX_RETRY_DELAY = 300
# Sysbus error code returned when the requested object does not exist.
OBJECT_NOT_FOUND = 196618
# Models whose optical termination (ONT) is an external box: the gateway
# exposes no optical measurement (no `veip0`, no `gpon` MIB).
MODELS_WITHOUT_ONT = (3, 4)


def _is_object_not_found(error: AiosysbusException) -> bool:
    """Return True when the router answered that the object does not exist."""
    details = error.args[0] if error.args else None
    return isinstance(details, list) and any(
        isinstance(item, dict) and item.get("error") == OBJECT_NOT_FOUND
        for item in details
    )


def _is_connection_event(event: dict[str, Any]) -> bool:
    """Return True when an event may change the list of connected devices.

    The channel also carries frequent events (statistics, signal, ...), which
    are left to the regular updates.
    """
    data = event.get("data")
    content = data.get("object") if isinstance(data, dict) else None
    if not isinstance(content, dict):
        return False
    reason = str(content.get("reason", ""))
    if reason.endswith(("device_added", "device_deleted")):
        return True
    attributes = content.get("attributes")
    return (
        reason != "Statistics"
        and isinstance(attributes, dict)
        and not attributes.keys().isdisjoint({"Active", "IPAddress"})
    )


def _is_wired_wifi_bridge(device: dict[str, Any]) -> bool:
    """Return True for a genuine Wi-Fi bridge seen on an Ethernet port.

    Such a device is matched by the eth query only through its wifi_bridge
    tag; a client tagged wifi_bridge keeps its own type (Desktop, ...).
    """
    tags = set(str(device.get("Tags", "")).split())
    return not tags & {"edev", "hnid"} and device.get("DeviceType") == "WiFi Bridge"


class LiveboxDataUpdateCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """Define an object to fetch data."""

    def __init__(
        self,
        hass: HomeAssistant,
        config_entry: ConfigEntry,
    ) -> None:
        """Class to manage fetching data API."""
        super().__init__(hass, _LOGGER, name=DOMAIN, update_interval=SCAN_INTERVAL)
        self.config_entry: Any = config_entry
        self.api: Any

        self.unique_id: str | None = None
        self.model: int | float | None = None
        self._reboot_log_supported = True
        self._use_wan_counters: bool | None = None
        # HomeLan per-device recording: None until checked, then the reading
        # interval in seconds, or 0 when the router does not record devices.
        self._devices_traffic_interval: int | None = None
        # Device keys whose traffic sensors are enabled: only those are polled.
        self._traffic_devices: set[str] = set()
        self._topology_cache: tuple[dict[str, str], dict[str, str]] = ({}, {})
        self._topology_cache_at: datetime | None = None
        self._topology_scan_interval = TOPOLOGY_SCAN_INTERVAL
        # Session saved so that a later run can release it after a crash.
        self._session_store: Store[dict[str, Any]] = Store(
            hass, SESSION_STORE_VERSION, f"{DOMAIN}_session.{config_entry.entry_id}"
        )
        self._saved_session: dict[str, Any] | None = None
        self._events_task: asyncio.Task[None] | None = None
        self._events_debouncer: Debouncer[Any] | None = None
        # Incremented each time an event refreshed the devices.
        self._devices_revision = 0

    async def _async_setup(self) -> None:
        """Coordinator setup."""
        self.api = AIOSysbus(
            username=self.config_entry.data[CONF_USERNAME],
            password=self.config_entry.data[CONF_PASSWORD],
            session=async_create_clientsession(self.hass),
            host=self.config_entry.data[CONF_HOST],
            port=self.config_entry.data[CONF_PORT],
            use_tls=self.config_entry.data.get(CONF_USE_TLS, False),
            verify_tls=self.config_entry.data.get(CONF_VERIFY_TLS, True),
        )
        await self._async_release_orphaned_session()

    async def _async_release_orphaned_session(self) -> None:
        """Release a session left open by a crash or a power loss.

        A clean stop releases the session and clears the store, so a saved
        session means the previous run never reached async_logout.
        """
        if not (saved := await self._session_store.async_load()):
            return
        try:
            async with asyncio.timeout(LOGOUT_TIMEOUT):
                released = await self.api.async_release_session(saved)
        except (AiosysbusException, TimeoutError) as error:
            released = False
            _LOGGER.debug("Failed to release the orphaned session: %s", error)
        _LOGGER.debug("Orphaned Livebox session released: %s", released)
        # The context expires on its own anyway, do not retry on every start.
        await self._session_store.async_remove()

    async def _async_save_session(self) -> None:
        """Save the open session, only when it changed."""
        session = self.api.session_state
        if session == self._saved_session:
            return
        if session is None:
            await self._session_store.async_remove()
        else:
            await self._session_store.async_save(session)
        self._saved_session = session

    async def async_logout(self) -> None:
        """Release the session, the Livebox accepts a limited number of them."""
        # Before the release: the listener would open a new session.
        await self.async_stop_listening()
        try:
            async with asyncio.timeout(LOGOUT_TIMEOUT):
                await self.api.async_logout()
        except (AiosysbusException, TimeoutError) as error:
            _LOGGER.debug("Failed to release the Livebox session: %s", error)
        self._saved_session = None
        await self._session_store.async_remove()

    @callback
    def async_start_listening(self) -> None:
        """Listen to the events of the Livebox, when the option is on."""
        if self._events_task is not None or not self.config_entry.options.get(
            CONF_PUSH_EVENTS, DEFAULT_PUSH_EVENTS
        ):
            return
        self._events_debouncer = Debouncer(
            self.hass,
            _LOGGER,
            cooldown=EVENTS_COOLDOWN,
            immediate=False,
            function=self._async_refresh_devices,
            background=True,
        )
        self._events_task = self.config_entry.async_create_background_task(
            self.hass, self._async_listen(), f"{DOMAIN} events"
        )

    async def async_stop_listening(self) -> None:
        """Stop listening to the events of the Livebox."""
        if self._events_debouncer is not None:
            self._events_debouncer.async_shutdown()
            self._events_debouncer = None
        if self._events_task is not None:
            task, self._events_task = self._events_task, None
            task.cancel()
            await asyncio.wait({task}, timeout=LOGOUT_TIMEOUT)

    async def _async_listen(self) -> None:
        """Listen to the events, and open the channel again when it is lost.

        Meanwhile, the regular updates keep the devices up to date.
        """
        delay = EVENTS_RETRY_DELAY
        while True:
            try:
                events = await self.api.event_channel.async_poll(EVENT_HANDLERS)
            except AiosysbusException as error:
                # aiosysbus turns a cancellation during the login into an error.
                if (task := asyncio.current_task()) and task.cancelling():
                    return
                if isinstance(error, TimeoutExceededError):
                    continue  # nothing happened
                _LOGGER.debug("Events lost, retry in %s s: %s", delay, error)
                await asyncio.sleep(delay)
                delay = min(delay * 2, EVENTS_MAX_RETRY_DELAY)
                continue
            delay = EVENTS_RETRY_DELAY
            for event in events:
                self._handle_event(event)
            await asyncio.sleep(EVENTS_POLL_INTERVAL)

    @callback
    def _handle_event(self, event: dict[str, Any]) -> None:
        """Schedule a refresh of the devices when a connection changed."""
        if self._events_debouncer is not None and _is_connection_event(event):
            self._events_debouncer.async_schedule_call()

    async def _async_refresh_devices(self) -> None:
        """Refresh the devices only, between two regular updates."""
        devices, device_counters = await self.async_get_devices(
            self.config_entry.options.get(CONF_LAN_TRACKING, DEFAULT_LAN_TRACKING),
            self.config_entry.options.get(CONF_WIFI_TRACKING, DEFAULT_WIFI_TRACKING),
            set(self.data["topology_repeaters"]),
        )
        if not devices:
            # Also the result of a failed request: leave it to the next update.
            return
        await self.async_detect_new_dvices(devices)
        self._devices_revision += 1
        self.data.update(
            devices=devices,
            count_wired_devices=device_counters["wired"],
            count_wireless_devices=device_counters["wireless"],
        )
        # async_set_updated_data would postpone the next regular update.
        self.async_update_listeners()

    async def _async_update_data(self) -> dict[str, Any]:
        """Fetch data."""
        try:
            # Mandatory information
            infos = await self.async_get_infos()
            serial = infos.get("SerialNumber")
            product_class = infos.get("ProductClass")
            if not serial or not product_class:
                raise UpdateFailed(
                    translation_domain=DOMAIN,
                    translation_key="incomplete_device_info",
                    translation_placeholders={
                        "serial": repr(serial),
                        "product_class": repr(product_class),
                    },
                )
            self.unique_id = serial
            match product_class:
                case "Livebox 3":
                    self.model = 3
                case "Livebox 4":
                    self.model = 4
                case "Livebox Fibre":
                    self.model = 5
                case "Livebox 6":
                    self.model = 6
                case "Livebox 7":
                    self.model = 7
                case "Livebox W7":
                    self.model = 7.1
                case "SMBSLBFIBRA":
                    self.model = 5656  # Sagemcom f@st 5656
                case "Livebox Nautilus":
                    self.model = 7.2
                case "Funbox6":
                    self.model = 6.1  # SagemcomFast5670_OPL
            # Optionals
            wifi_tracking = self.config_entry.options.get(
                CONF_WIFI_TRACKING, DEFAULT_WIFI_TRACKING
            )
            lan_tracking = self.config_entry.options.get(
                CONF_LAN_TRACKING, DEFAULT_LAN_TRACKING
            )
            wan_access = self.config_entry.options.get(
                CONF_WAN_ACCESS, DEFAULT_WAN_ACCESS
            )
            topology_via_device, topology_repeaters = await self.async_get_topology()
            devices_revision = self._devices_revision
            devices, device_counters = await self.async_get_devices(
                lan_tracking, wifi_tracking, set(topology_repeaters)
            )
            callers, cmissed = await self.async_get_callers()

            await self.async_detect_new_dvices(devices)

            data = {
                "cmissed": cmissed,
                "callers": callers,
                "devices": devices,
                "dsl_status": await self.async_get_dsl_status(),
                "infos": infos,
                "nmc": await self.async_get_nmc(),
                "wan_status": await self.async_get_wan_status(),
                "wifi": await self.async_is_wifi(),
                "guest_wifi": await self.async_is_guest_wifi(),
                "count_wired_devices": device_counters["wired"],
                "count_wireless_devices": device_counters["wireless"],
                # One request per device: skipped when the switches are off.
                "devices_wan_access": (
                    {key: await self.async_get_device_schedule(key) for key in devices}
                    if wan_access
                    else {}
                ),
                "ddns": await self.async_get_ddns(),
                "wifi_stats": await self.async_get_wifi_stats(),
                "reboot_log": await self.async_get_reboot_log(),
                "fiber_status": await self.async_get_fiber_status(),
                "fiber_stats": await self.async_get_fiber_stats(),
                "fiber_stats_from_homelan": self._use_wan_counters is True,
                "remote_access": await self.async_is_remote_access(),
                "topology_via_device": topology_via_device,
                "topology_repeaters": topology_repeaters,
                "lan": await self.async_get_lan(devices),
                "upnp": await self.async_get_port_forwarding(),
                **await self.async_get_dhcp_leases(),
                "stats": await self.async_get_results(),
                "devices_traffic": await self.async_get_devices_traffic(devices),
            }
            if self._devices_revision != devices_revision:
                # An event refreshed the devices during this update.
                for key in ("devices", "count_wired_devices", "count_wireless_devices"):
                    data[key] = self.data[key]
            await self._async_save_session()
            return data
        except AuthenticationFailed as error:
            raise ConfigEntryAuthFailed(
                translation_domain=DOMAIN,
                translation_key="invalid_auth",
            ) from error
        except AiosysbusException as error:
            # If the Livebox API is unreachable (empty reply, connection reset),
            # invalidate the session token so aiosysbus will re-authenticate
            # on the next polling cycle instead of reusing a stale token.
            if isinstance(error, HttpRequestFailed):
                self.api._auth.session_token = None
                _LOGGER.debug(
                    "Cleared session token after communication failure, "
                    "will re-authenticate on next update"
                )
            raise UpdateFailed(
                translation_domain=DOMAIN,
                translation_key="update_failed",
                translation_placeholders={"error": str(error)},
            ) from error

    async def async_get_infos(self) -> dict[str, Any]:
        """Get router infos."""
        infos: dict[str, Any] = (await self.api.deviceinfo.async_get_deviceinfo()).get(
            "status", {}
        )
        return infos

    async def async_get_devices(
        self,
        lan_tracking: bool = False,
        wifi_tracking: bool = True,
        repeater_keys: set[str] | None = None,
    ) -> tuple[dict[str, Any], dict[str, int]]:
        """Get all devices."""
        devices_tracker: dict[str, dict[str, Any]] = {}
        device_counters = {"wireless": 0, "wired": 0}
        mode = self.config_entry.options.get(
            CONF_DISPLAY_DEVICES, DEFAULT_DISPLAY_DEVICES
        )
        if mode == DISPLAY_DEVICES_ALL:
            parameters = {
                "expression": {
                    "wifi": (
                        'wifi && (edev || hnid || wifi_bridge) and .PhysAddress!=""'
                    ),
                    "eth": (
                        'eth && (edev || hnid || wifi_bridge) and .PhysAddress!=""'
                    ),
                }
            }
        else:
            parameters = {
                "expression": {
                    "wifi": (
                        ".Active==true && wifi && (edev || hnid || wifi_bridge)"
                        ' and .PhysAddress!=""'
                    ),
                    "eth": (
                        ".Active==true && eth && (edev || hnid || wifi_bridge)"
                        ' and .PhysAddress!=""'
                    ),
                }
            }
        devices = (
            await self._make_request(self.api.devices.async_get_devices, parameters)
        ).get("status", {})
        _LOGGER.debug("Fetch Devices: %s", devices)
        if isinstance(devices, dict) and isinstance(devices.get("eth"), list):
            # Wired clients may be tagged wifi_bridge without edev (issue #364),
            # but genuine wired Wi-Fi bridges must stay untracked.
            devices["eth"] = [
                device for device in devices["eth"] if not _is_wired_wifi_bridge(device)
            ]
        if wifi_tracking:
            device_counters["wireless"] = len(devices.get("wifi", {}))
            for device in devices.get("wifi", {}):
                if device.get("Key"):
                    tracked_device = devices_tracker.setdefault(device.get("Key"), {})
                    if isinstance(tracked_device, dict):
                        tracked_device.update(device)

        if lan_tracking:
            device_counters["wired"] = len(devices.get("eth", {}))
            for device in devices.get("eth", {}):
                if device.get("Key"):
                    tracked_device = devices_tracker.setdefault(device.get("Key"), {})
                    if isinstance(tracked_device, dict):
                        tracked_device.update(device)
        elif wifi_tracking:
            for device in devices.get("eth", {}):
                device_key = device.get("Key")
                if not isinstance(device_key, str) or device_key not in (
                    repeater_keys or set()
                ):
                    continue
                # Repeaters are needed for Home Assistant's via_device topology even
                # when generic LAN tracking is disabled, so we keep only the
                # Ethernet devices that buildTopology identified as repeaters.
                tracked_device = devices_tracker.setdefault(device_key, {})
                if isinstance(tracked_device, dict):
                    tracked_device.update(device)

        return devices_tracker, device_counters

    async def async_get_topology(self) -> tuple[dict[str, str], dict[str, str]]:
        """Build a device-to-repeater map from topology diagnostics."""
        now = datetime.now(tz=UTC)
        # LastUpdate only moves when buildTopology runs, so it cannot tell
        # whether a client roamed: rebuild periodically instead.
        if (
            self._topology_cache_at is not None
            and now - self._topology_cache_at < self._topology_scan_interval
        ):
            return self._topology_cache
        # A failed build is retried at the regular interval: a mesh must not
        # lose its via_device links for a day because one build timed out.
        self._topology_cache_at = now
        self._topology_scan_interval = TOPOLOGY_SCAN_INTERVAL

        topo_status = (
            await self._make_request(self.api.topologydiagnostics.async_get_topodiags)
        ).get("status", {})
        if not isinstance(topo_status, dict):
            return self._topology_cache

        data = (
            await self._make_request(
                self.api.topologydiagnostics.async_set_topodiags_build,
                {
                    "Timeout": TOPOLOGY_BUILD_TIMEOUT,
                    "LLTDIcon": False,
                    "SendXmlFile": False,
                },
            )
        ).get("status", [])
        if not data or not isinstance(data, list) or not isinstance(data[0], dict):
            return self._topology_cache

        topology_via_device: dict[str, str] = {}
        topology_repeaters: dict[str, str] = {}

        def _is_repeater(node: dict[str, Any]) -> bool:
            ssw = node.get("SSW", {})
            return isinstance(ssw, dict) and ssw.get("CurrentMode") == "Slave"

        def _walk(node: dict[str, Any], repeater_key: str | None = None) -> None:
            key = node.get("Key")
            current_repeater = repeater_key

            if isinstance(key, str) and _is_repeater(node):
                current_repeater = key
                topology_repeaters[key] = node.get("Name", key)
            elif repeater_key and isinstance(key, str) and node.get("PhysAddress"):
                topology_via_device[key] = repeater_key

            for child in node.get("Children", []) or []:
                if isinstance(child, dict):
                    _walk(child, current_repeater)

        _walk(data[0])
        self._topology_cache = (topology_via_device, topology_repeaters)
        if not topology_repeaters:
            # Without repeaters clients cannot roam: rebuild once a day only.
            self._topology_scan_interval = TOPOLOGY_SCAN_INTERVAL_NO_REPEATERS
        return self._topology_cache

    @property
    def device_info(self) -> DeviceInfo:
        """Return the device info of the Livebox itself."""
        infos = (self.data or {}).get("infos", {})
        entry_data = self.config_entry.data
        scheme = "https" if entry_data.get(CONF_USE_TLS) else "http"
        return DeviceInfo(
            identifiers={(DOMAIN, self.unique_id or DOMAIN)},
            manufacturer=infos.get("Manufacturer"),
            model=infos.get("ModelName"),
            name=infos.get("ProductClass", DOMAIN.capitalize()),
            sw_version=infos.get("SoftwareVersion"),
            configuration_url=f"{scheme}://{entry_data.get(CONF_HOST)}:{entry_data.get(CONF_PORT)}",
        )

    def get_parent_device_identifier(self, device_key: str | None) -> tuple[str, str]:
        """Return the parent device identifier for a tracked device."""
        unique_id = self.unique_id or DOMAIN
        data = self.data or {}
        if isinstance(device_key, str):
            parent_key = data.get("topology_via_device", {}).get(device_key)
            if isinstance(parent_key, str):
                return (DOMAIN, parent_key)
        return (DOMAIN, unique_id)

    def get_parent_device_id(self, device_key: str | None) -> str | None:
        """Return the registry id of the parent device of a tracked device."""
        parent = dr.async_get(self.hass).async_get_device_by_identifier(
            self.get_parent_device_identifier(device_key), self.config_entry.entry_id
        )
        return parent.id if parent is not None else None

    def get_repeater_name(self, device_key: str | None) -> str | None:
        """Return the repeater name for a tracked device, if any."""
        data = self.data or {}
        if not isinstance(device_key, str):
            return None
        parent_key = data.get("topology_via_device", {}).get(device_key)
        if not isinstance(parent_key, str):
            return None
        device_id: str | None = data.get("topology_repeaters", {}).get(parent_key)
        return device_id

    async def async_get_callers(
        self,
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """Get caller missed."""
        callers = []
        cmisseds = []
        calls = (
            await self._make_request(self.api.voiceservice.async_get_calllist)
        ).get("status", {})
        for call in calls:
            start_time = call.get("startTime")
            if not start_time:
                continue
            try:
                utc_dt = datetime.strptime(start_time, "%Y-%m-%dT%H:%M:%SZ")
            except ValueError, TypeError:
                _LOGGER.debug("Skipping call with unparsable startTime: %s", start_time)
                continue
            local_dt = utc_dt.replace(tzinfo=UTC).astimezone(tz=DEFAULT_TIME_ZONE)
            caller = {
                "phone_number": call.get("remoteNumber"),
                "date": str(local_dt),
                "status": call.get("callType"),
                "duration": call.get("duration"),
                "id": call.get("callId"),
                "origin": call.get("callOrigin"),
            }
            callers.append(caller)
            if call.get("callType") == "missed":
                cmisseds.append(caller)

        return callers, cmisseds

    async def async_get_dsl_status(self) -> dict[str, Any]:
        """Get dsl status."""
        parameters = {"mibs": "dsl", "flag": "", "traverse": "down"}
        dsl0 = (
            await self._make_request(self.api.nemo.async_get_MIBs, "data", parameters)
        ).get("status", {})
        dsl_status: dict[str, Any] = find_item(dsl0, "dsl.dsl0", {})
        return dsl_status

    async def async_get_reboot_log(self) -> dict[str, Any]:
        """Get the gateway reboot history (why it went down, how it came back).

        `aiosysbus` only exposes `async_reboot` / `async_flush_reboot`, so the
        two read-only calls are made directly: `NMC.Reboot.Reboot:get` returns
        the numbered boot sessions and `NMC.Reboot:get` the counters.
        """
        if not self._reboot_log_supported:
            return {}
        sessions = await self._async_get_optional("NMC.Reboot.Reboot")
        counters = await self._async_get_optional("NMC.Reboot")
        if sessions is None and counters is None:
            # Some gateways (Livebox 3, ...) have no `NMC.Reboot` object: stop
            # asking instead of logging two errors on every refresh.
            _LOGGER.debug("Reboot log is not supported by this Livebox")
            self._reboot_log_supported = False
            return {}
        counters = counters if isinstance(counters, dict) else {}

        if not isinstance(sessions, dict) or not sessions:
            return {"counters": counters}

        # Session keys are numbers as strings, so they must be sorted
        # numerically: a lexical sort puts "99" after "134".
        keys = sorted((k for k in sessions if str(k).isdigit()), key=int)
        if not keys:
            return {"counters": counters}

        current = sessions.get(keys[-1]) or {}
        # The reason lives in the ShutdownReason of the PREVIOUS session — that
        # is why the gateway went down. BootReason of the current session only
        # says how it came back up.
        previous = (sessions.get(keys[-2]) or {}) if len(keys) > 1 else {}
        # Some firmwares (Livebox W7) record a literal "Unknown" shutdown
        # reason: treat it as missing so the boot reason can be used instead.
        shutdown_reason = previous.get("ShutdownReason")
        if str(shutdown_reason or "").strip().lower() in ("", "unknown"):
            shutdown_reason = None

        return {
            "boot_date": current.get("BootDate"),
            "boot_reason": current.get("BootReason"),
            "shutdown_reason": shutdown_reason,
            "shutdown_date": previous.get("ShutdownDate"),
            "counters": counters,
        }

    async def async_get_fiber_status(self) -> dict[str, Any]:
        """Get fiber status."""
        if not self.has_ont:
            return {}
        if self.model == 5656:
            optical = (
                await self._make_request(self.api.sgcomci.async_get_optical)
            ).get("status", {})

            def _float(key: str) -> float:
                # Empty or null while the fiber link is down.
                try:
                    return float(optical.get(key) or 0)
                except TypeError, ValueError:
                    return 0.0

            return {
                "SignalTxPower": _float("PowerTx") * 1000,
                "SignalRxPower": _float("PowerRx") * 1000,
                "Temperature": _float("Temperature"),
                "Voltage": _float("Vcc"),
                "Bias": _float("BiasCurrent"),
            }

        parameters = {"mibs": "gpon"}
        veip0 = (
            await self._make_request(self.api.nemo.async_get_MIBs, "veip0", parameters)
        ).get("status", {})
        fiber_status = dict(find_item(veip0, "gpon.veip0", {}))
        # The gpon MIB gives the supply voltage in units of 100 uV (SFF-8472).
        if isinstance(voltage := fiber_status.get("Voltage"), int | float):
            fiber_status["Voltage"] = round(voltage / 10000, 4)
        # Match the W7 displayONTInfo scale, keeping sub-tenth precision.
        # Livebox 7 and Nautilus share its raw range. Fibre reports whole mA.
        bias = fiber_status.get("Bias")
        if self.model in (7, 7.1, 7.2) and isinstance(bias, int | float):
            fiber_status["Bias"] = round(bias / 10000, 4)
        return fiber_status

    async def async_get_lan(
        self, lan_devices: dict[str, dict[str, Any]]
    ) -> list[dict[str, Any]]:
        """Get lan status."""
        self_devices = (
            await self._make_request(
                self.api.devices.async_get_devices,
                # `self` keeps the gateway's own ports: wired clients also carry
                # the `eth` and `lan` tags but have no port state or bit rate.
                {"expression": {"wifi": "vap && lan", "eth": "self && eth && lan"}},
            )
        ).get("status", {})

        wlanvap_data = (
            await self._make_request(
                self.api.nemo.async_get_MIBs, "lan", {"mibs": "wlanvap"}
            )
        ).get("status") or {}

        # Firmware can return either the interface map or the full WLAN MIB.
        wlanvap_data = wlanvap_data.get("wlanvap", wlanvap_data) or {}
        devices = []
        for mode, items in self_devices.items():
            for item in items:
                if mode == "wifi":
                    intf = item.get("Name", "Unknown")
                    band = item.get("OperatingFrequencyBand", intf)
                    ess_identifier = item.get("EssIdentifier", "guest").lower()
                    wlanvap = wlanvap_data.get(intf) or {}
                    devices.append(
                        {
                            "name": f"{band} ({ess_identifier})",
                            "status": item.get("Active"),
                            "type": "Wireless",
                            "extra_attributes": {
                                "last_change": item.get("LastChanged"),
                                "channel": item.get("Channel"),
                                "ssid": item.get("SSID"),
                                "associated_devices": wlanvap.get("AssociatedDevice"),
                            },
                        }
                    )
                if mode == "eth":
                    devices.append(
                        {
                            "name": item.get("Name", "Unknown"),
                            "status": item.get("Active"),
                            "type": "Ethernet",
                            "extra_attributes": {
                                "current_bitrate": item.get("CurrentBitRate"),
                                "last_change": item.get("LastChanged"),
                                "port_state": item.get("PortState"),
                            },
                        }
                    )
        return devices

    async def async_get_wifi_stats(self) -> dict[str, Any]:
        """Get wifi stats."""
        stats: dict[str, Any] = (
            await self._make_request(self.api.nmc.async_get_wifi_stats)
        ).get("data", {})
        return stats

    async def async_get_fiber_stats(self) -> dict[str, Any]:
        """Get fiber stats."""
        if self.model == 4:
            intf = "eth0"
        elif self.model == 3:
            intf = "bridge_vmulti"
        elif self.model == 5656:
            intf = "bridge"
        elif self.model == 6.1:
            intf = "ETH0"
        else:
            intf = "veip0"

        # Only verified on Livebox Fibre. External ONTs use a different path (#207).
        if self.model == 5 and self._use_wan_counters is not False:
            return await self._async_get_fibre_counters(intf)
        stats: dict[str, Any] = (
            await self._make_request(self.api.nemo.async_get_net_dev_stats, intf)
        ).get("status", {})
        return stats

    async def _async_get_fibre_counters(self, intf: str) -> dict[str, Any]:
        """Select one counter source per setup to avoid artificial wraps."""
        # Livebox Fibre can deny getNetDevStats on veip0 over remote access.
        if self._use_wan_counters is None:
            try:
                # Bypass _make_request to distinguish access errors from outages.
                response = await self.api.nemo.async_get_net_dev_stats(intf)
            except InsufficientPermissionsError, RetrieveFailed:
                # Select HomeLan only after it supplies a usable counter.
                pass
            except AiosysbusException as error:
                _LOGGER.error("Error reading %s statistics: %s", intf, error)
                return {}
            else:
                stats = response.get("status")
                if isinstance(stats, dict) and any(
                    type(value := stats.get(field)) is int and value >= 0
                    for field in ("RxBytes", "TxBytes")
                ):
                    self._use_wan_counters = False
                    return stats

        counters = (
            await self._make_request(self.api.homelan.async_get_wan_counters)
        ).get("status")
        if not isinstance(counters, dict):
            return {}
        result = {
            key: value
            for field, key in (("BytesReceived", "RxBytes"), ("BytesSent", "TxBytes"))
            if type(value := counters.get(field)) is int and value >= 0
        }
        if result:
            self._use_wan_counters = True
        return result

    async def async_get_wan_status(self) -> dict[str, Any]:
        """Get status."""
        wan_status: dict[str, Any] = (
            await self._make_request(self.api.nmc.async_get_wan_status)
        ).get("data", {})
        return wan_status

    async def async_get_nmc(self) -> dict[str, Any]:
        """Get dsl status."""
        nmc: dict[str, Any] = (await self._make_request(self.api.nmc.async_get)).get(
            "status", {}
        )
        return nmc

    async def async_is_wifi(self) -> bool:
        """Get wireless status."""
        wifi = (await self._make_request(self.api.nmc.async_get_wifi)).get("status", {})
        return wifi.get("Enable") is True and wifi.get("Status") is not False

    async def async_is_guest_wifi(self) -> bool:
        """Get Guest Wifi status."""
        guest_wifi = (await self._make_request(self.api.nmc.async_get_guest_wifi)).get(
            "status", {}
        )
        return guest_wifi.get("Enable") is True

    async def async_get_ddns(self) -> list[Any]:
        """Get DDNS status."""
        ddns = (await self._make_request(self.api.dyndns.async_get_hosts)).get(
            "status", {}
        )
        return ddns if isinstance(ddns, list) else []

    async def async_get_device_schedule(self, device_key: str) -> dict[str, Any]:
        """Get device schedule."""
        parameters = {"type": "ToD", "ID": device_key}
        data = (
            await self._make_request(self.api.schedule.async_get_schedule, parameters)
        ).get("data", {})
        schedule: dict[str, Any] = data.get("scheduleInfo", {})
        return schedule

    async def async_is_remote_access(self) -> bool:
        """Get Remote access status."""
        ra = (await self._make_request(self.api.remoteaccess.async_get)).get(
            "status", {}
        )
        return ra.get("Enable", False) is True

    async def async_detect_new_dvices(self, devices: dict[str, Any]) -> None:
        """New devices detected."""
        # On the first refresh, platforms create entities from the returned data.
        if self.data is not None:
            for key in devices:
                if key not in self.data.get("devices", {}):
                    self.data["devices"] = devices
                    async_dispatcher_send(self.hass, self.signal_device_new)
                    async_dispatcher_send(self.hass, self.signal_wan_access_new)
                    break

    async def async_get_port_forwarding(self) -> list[dict[str, Any]]:
        """Get port forwarding."""
        port_forwarding = (
            await self._make_request(self.api.firewall.async_get_port_forwarding)
        ).get("status", {})
        ports = []
        for port in port_forwarding.values():
            if not port.get("Enable"):
                continue
            ports.append(
                {
                    "id": port.get("Id"),
                    "WAN Ip": port.get("DestinationIPAddress"),
                    "WAN Port": port.get("ExternalPort"),
                    "Port": port.get("InternalPort"),
                }
            )

        return ports

    async def async_get_dhcp_leases(self) -> dict[str, list[dict[str, Any]]]:
        """Get dhcp leases of the default and guest pools."""
        if self.model == 5656:
            return {"dhcp_leases": [], "guest_dhcp_leases": []}

        pools = (await self._make_request(self.api.dhcp.async_get_dhcp_pool)).get(
            "status", {}
        )
        return {
            "dhcp_leases": await self._async_get_pool_leases(pools, "default"),
            "guest_dhcp_leases": await self._async_get_pool_leases(pools, "guest"),
        }

    async def _async_get_pool_leases(
        self, pools: dict[str, Any], domain: str
    ) -> list[dict[str, Any]]:
        """Get the leases of an enabled dhcp pool."""
        if pools.get(domain, {}).get("Enable", False) is False:
            return []

        data = (
            await self._make_request(self.api.dhcp.async_get_dhcp_leases, None, domain)
        ).get("status", {})
        return [
            {
                "IP Address": item.get("IPAddress"),
                "Mac Address": item.get("MACAddress"),
                "Name": item.get("FriendlyName", "No name"),
                "Time (s)": item.get("LeaseTime"),
                "Enable": item.get("Active"),
                "Reserved": item.get("Reserved"),
            }
            for item in data.get(domain, {}).values()
        ]

    async def async_get_results(self) -> dict[str, Any]:
        """Get interfaces."""
        results = {}

        data = (await self._make_request(self.api.homelan.async_get_interface)).get(
            "status", {}
        )

        interfaces = {
            item["FriendlyName"]: item
            for item in data.values()
            if "Name" in item and "FriendlyName" in item and "vlan" not in item["Name"]
        }

        data = (
            await self._make_request(
                self.api.homelan.async_get_results,
                {"InterfaceName": list(interfaces.keys()), "NumberOfReadings": 1},
            )
        ).get("status", {})

        for key, item in interfaces.items():
            traffic = data.get(key, {}).get("Traffic", [])
            stats = traffic[0] if traffic else {}

            # Rx_Counter and Tx_Counter are bit counters collected over
            # a 30-second window.
            # Convert them to Mbit/s to match the sensor unit declaration.
            bits_to_mbit_per_second = 1 / 30 / 1000000

            results.update(
                {
                    item["Name"]: {
                        "friendly_name": key,
                        "alias": item.get("alias"),
                        "rate_rx": round(
                            stats.get("Rx_Counter", 0) * bits_to_mbit_per_second, 2
                        ),
                        "rate_tx": round(
                            stats.get("Tx_Counter", 0) * bits_to_mbit_per_second, 2
                        ),
                    }
                }
            )
        return results

    @callback
    def async_track_device_traffic(self, device_key: str) -> Callable[[], None]:
        """Poll the traffic of a device until the returned callback is called."""
        self._traffic_devices.add(device_key)

        @callback
        def _untrack() -> None:
            self._traffic_devices.discard(device_key)

        return _untrack

    async def _async_get_devices_traffic_interval(self) -> int:
        """Return the per-device reading interval, 0 if devices are not recorded."""
        if self._devices_traffic_interval is not None:
            return self._devices_traffic_interval
        self._devices_traffic_interval = 0
        try:
            status = await self.api.homelan.async_get_devices_status()
            if not isinstance(status, dict) or status.get("status") is not True:
                return 0
            interval = await self.api.homelan.async_get_devices_reading_interval()
        except AiosysbusException as error:
            _LOGGER.debug("Per-device traffic is not available: %s", error)
            if not _is_object_not_found(error):
                # Transient failure: check again on the next update.
                self._devices_traffic_interval = None
            return 0
        value = interval.get("status") if isinstance(interval, dict) else None
        self._devices_traffic_interval = (
            value if isinstance(value, int) and value > 0 else 30
        )
        return self._devices_traffic_interval

    async def async_get_devices_traffic(
        self, devices: dict[str, Any]
    ) -> dict[str, Any] | None:
        """Get the traffic of devices with an enabled sensor, None if unsupported."""
        if not (interval := await self._async_get_devices_traffic_interval()):
            return None

        # Rx_Counter and Tx_Counter are bits counted over one reading interval,
        # seen from the device: Rx is received by it, Tx is sent by it.
        bits_to_mbit_per_second = 1 / interval / 1000000
        traffic: dict[str, Any] = {}
        for device_key in sorted(self._traffic_devices):
            if (device := devices.get(device_key)) is None:
                continue
            mac = device.get("PhysAddress") or device_key
            data = (
                await self._make_request(
                    self.api.homelan.async_get_devices_results,
                    {"DeviceName": mac, "NumberOfReadings": 1},
                )
            ).get("status", {})
            if not isinstance(data, dict):
                continue
            result: dict[str, Any] = next(
                (
                    value
                    for name, value in data.items()
                    if isinstance(name, str) and name.lower() == mac.lower()
                ),
                {},
            )
            readings = [
                reading
                for reading in (result or {}).get("Traffic", [])
                if isinstance(reading, dict)
            ]
            if not readings:
                continue
            reading = max(readings, key=lambda item: item.get("Timestamp", 0))
            traffic[device_key] = {
                "rate_rx": round(
                    reading.get("Rx_Counter", 0) * bits_to_mbit_per_second, 2
                ),
                "rate_tx": round(
                    reading.get("Tx_Counter", 0) * bits_to_mbit_per_second, 2
                ),
            }
        return traffic

    @property
    def has_ont(self) -> bool:
        """Return True when the gateway embeds the optical termination."""
        return self.model not in MODELS_WITHOUT_ONT

    async def _async_get_optional(self, service: str) -> Any:
        """Return the status of `service:get`, None if the object is missing.

        A missing object is a capability of the model, not a failure, so it is
        only logged at debug level.
        """
        try:
            return (await self.api._auth.post(service, "get", {})).get("status", {})
        except AiosysbusException as error:
            if _is_object_not_found(error):
                _LOGGER.debug("%s is not available: %s", service, error)
                return None
            _LOGGER.error("Error while execute: %s (%s)", service, error)
        return {}

    async def _make_request(
        self, func: Callable[..., Any], *args: Any
    ) -> dict[str, Any]:
        """Execute request."""
        try:
            result: dict[str, Any] = await func(*args)
        except AiosysbusException as error:
            _LOGGER.error("Error while execute: %s (%s)", func.__name__, error)
            return {}
        return result

    @property
    def signal_device_new(self) -> str:
        """Event specific per Livebox entry to signal new device."""
        return f"{DOMAIN}-{self.unique_id}-device-new"

    @property
    def signal_wan_access_new(self) -> str:
        """Event specific per Livebox entry to signal new device."""
        return f"{DOMAIN}-{self.unique_id}-wan-accessnew"
