"""Poll Kindle telemetry in one update shared by all entities."""

import logging
import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from time import monotonic

from homeassistant.components.bluetooth import (
    BluetoothScanningMode,
    async_last_service_info,
    async_register_callback,
)
from homeassistant.const import CONF_HOST
from homeassistant.core import callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.device_registry import CONNECTION_BLUETOOTH, DeviceInfo
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util.dt import utcnow

from .api import (
    KindleBleClient,
    KindleClient,
    KindleError,
    KindleSshHostClient,
    KindleState,
    read_key,
)
from .const import (
    CONF_BATTERY_POLL_MINUTES,
    CONF_BLUETOOTH_ADDRESS,
    CONF_BLUETOOTH_KEY_FILE,
    CONF_POWERED_POLL_MINUTES,
    CONF_SSH_CONFIG,
    CONF_SSH_HOST_ENTRY,
    DEFAULT_BATTERY_POLL_MINUTES,
    DEFAULT_POWERED_POLL_MINUTES,
    DOMAIN,
)

BTHOME_UUID = "0000fcd2-0000-1000-8000-00805f9b34fb"
OPENDISPLAY_COMPANY = 0x2446
# External power flags in the last byte of OpenDisplay's dynamic block.
POWER_FLAGS = 10
POWER_REPORTED = 0x80
AWAKE_ADVERTISEMENT_SECONDS = 5
RADIO_TIMEOUT_SECONDS = 90
RADIO_CHECK_INTERVAL = timedelta(seconds=5)
POLL_RETRY_INTERVAL = timedelta(minutes=1)


@dataclass(frozen=True)
class Screen:
    """A frame uploaded to the panel and the orientation it was drawn for."""

    image: bytes
    orientation: str
    updated: datetime


def parse_battery_announcement(data):
    """Decode the unencrypted BTHome fields emitted by this receiver."""
    if len(data) not in (3, 5) or data[:2] != b"\x40\x01" or data[2] > 100:
        return None
    charging = None
    if len(data) == 5:
        if data[3] != 0x16 or data[4] not in (0, 1):
            return None
        charging = bool(data[4])
    return data[2], charging


def parse_power_announcement(data):
    """Decode the receiver's external power flag, or None if not reported."""
    if len(data) <= POWER_FLAGS or not data[POWER_FLAGS] & POWER_REPORTED:
        return None
    return bool(data[POWER_FLAGS] & 1)


def coordinator_for_device(hass, device_id):
    """Find the coordinator for a Kindle or its linked OpenDisplay device."""
    device = dr.async_get(hass).async_get(device_id)
    if not device:
        return None
    addresses = {
        address.upper()
        for connection, address in device.connections
        if connection == dr.CONNECTION_BLUETOOTH
    }
    for entry in hass.config_entries.async_entries(DOMAIN):
        address = entry.data.get(CONF_BLUETOOTH_ADDRESS)
        if address and address.upper() in addresses:
            coordinator = getattr(entry, "runtime_data", None)
            if coordinator and coordinator.ble:
                return coordinator
    return None


def client_for_device(hass, device_id):
    """Find the BLE client for a Kindle or its linked OpenDisplay device."""
    coordinator = coordinator_for_device(hass, device_id)
    return coordinator.client if coordinator else None


def _device_identifiers(info: DeviceInfo) -> set[tuple[str, str]]:
    """Return a DeviceInfo's identifiers (a dataclass since HA 2026.12)."""
    if hasattr(info, "identifiers"):
        return info.identifiers or set()
    return info.get("identifiers", set())


class KindleCoordinator(DataUpdateCoordinator[KindleState]):
    """The Kindle's connection and last complete state."""

    def __init__(self, hass, entry):
        """Set up polling without opening a connection."""
        self.ble = CONF_BLUETOOTH_KEY_FILE in entry.data
        self._powered_interval = timedelta(
            minutes=entry.options.get(
                CONF_POWERED_POLL_MINUTES, DEFAULT_POWERED_POLL_MINUTES
            )
        )
        self._battery_interval = timedelta(
            minutes=entry.options.get(
                CONF_BATTERY_POLL_MINUTES, DEFAULT_BATTERY_POLL_MINUTES
            )
        )
        super().__init__(
            hass,
            logging.getLogger(__name__),
            config_entry=entry,
            name=DOMAIN,
            update_interval=None if self.ble else self._powered_interval,
        )
        self.client = None
        self.radio_available = False
        self._poll_task = None
        self._last_poll_attempt = None
        self._wifi_connection_conflict = None
        # Keep the last advertisement while the radio is asleep.
        self.battery_announcement = None
        self.power_announcement = None
        self.last_battery_broadcast = None
        self.last_telemetry_poll = None
        # The last frame sent through kindle_inkwell.upload_image.
        self.screen = None
        self.address = address = entry.data.get(CONF_BLUETOOTH_ADDRESS) or ""
        self.device_info = DeviceInfo(
            identifiers={(DOMAIN, entry.unique_id or entry.entry_id)},
            connections={(CONNECTION_BLUETOOTH, address)} if address else set(),
            name=entry.title,
            manufacturer="Amazon",
            model=entry.data["model"],
            sw_version=entry.data["firmware"],
            **_ssh_host_via_device(hass, entry.data.get(CONF_SSH_HOST_ENTRY)),
        )

    @callback
    def async_set_screen(self, image, orientation):
        """Remember the frame just shown on the panel."""
        self.screen = Screen(image, orientation, utcnow())
        self.async_update_listeners()

    async def async_start(self, entry):
        """Initialize controls and start advertisement-gated BLE telemetry."""
        if not self.ble:
            await self.async_refresh()
            return
        try:
            await self._async_init_client()
        except UpdateFailed as error:
            self.logger.error("%s", error)
            return
        entry.async_on_unload(
            async_register_callback(
                self.hass,
                self._async_battery_advertisement,
                {"address": self.address},
                BluetoothScanningMode.PASSIVE,
            )
        )
        entry.async_on_unload(
            async_track_time_interval(
                self.hass, self._async_check_radio, RADIO_CHECK_INTERVAL
            )
        )
        self._async_check_radio()

    @callback
    def async_radio_awake(self, max_age=AWAKE_ADVERTISEMENT_SECONDS):
        """Check the age of an actual connectable advertisement."""
        info = async_last_service_info(self.hass, self.address, connectable=True)
        return info is not None and monotonic() - info.time <= max_age

    @callback
    def _async_check_radio(self, _now=None):
        available = self.async_radio_awake(RADIO_TIMEOUT_SECONDS)
        if available != self.radio_available:
            self.radio_available = available
            self.async_update_listeners()
        if not available or not self.async_radio_awake():
            return
        if self._poll_task is not None and not self._poll_task.done():
            return

        plugged_in = self.power_announcement
        if plugged_in is None and self.data is not None:
            plugged_in = self.data.plugged_in
        interval = (
            self._powered_interval if plugged_in is True else self._battery_interval
        )
        now = utcnow()
        if (
            self.last_telemetry_poll is not None
            and now - self.last_telemetry_poll < interval
        ):
            return
        if (
            self._last_poll_attempt is not None
            and now - self._last_poll_attempt < POLL_RETRY_INTERVAL
        ):
            return

        self._last_poll_attempt = now
        self._poll_task = self.config_entry.async_create_background_task(
            self.hass, self.async_refresh(), "kindle_inkwell_poll"
        )

    @callback
    def _async_battery_advertisement(self, info, _change):
        announcement = parse_battery_announcement(
            info.service_data.get(BTHOME_UUID, b"")
        )
        changed = announcement != self.battery_announcement
        self.battery_announcement = announcement
        power = parse_power_announcement(
            info.manufacturer_data.get(OPENDISPLAY_COMPANY, b"")
        )
        if power != self.power_announcement:
            self.power_announcement = power
            changed = True
        if announcement is not None:
            now = utcnow()
            if (
                self.last_battery_broadcast is None
                or now - self.last_battery_broadcast >= timedelta(minutes=1)
            ):
                self.last_battery_broadcast = now
                changed = True
        if changed:
            self.async_update_listeners()

        self._async_check_radio()

    async def _async_init_client(self):
        data = self.config_entry.data
        if self.ble:
            try:
                key = await self.hass.async_add_executor_job(
                    read_key, Path(data[CONF_BLUETOOTH_KEY_FILE])
                )
            except (OSError, ValueError) as err:
                raise UpdateFailed("Could not read the Kindle BLE key file") from err
            self.client = KindleBleClient(self.hass, data[CONF_BLUETOOTH_ADDRESS], key)
        elif data.get(CONF_SSH_HOST_ENTRY):
            self.client = KindleSshHostClient(self.hass, data[CONF_SSH_HOST_ENTRY])
        else:
            self.client = KindleClient(data[CONF_SSH_CONFIG], data[CONF_HOST])

    async def _async_update_data(self) -> KindleState:
        if self.client is None:
            await self._async_init_client()
        try:
            if self.ble:
                state = await self.client.read(can_connect=self.async_radio_awake)
            else:
                state = await self.client.read()
        except KindleError as err:
            raise UpdateFailed(str(err)) from err
        self.last_telemetry_poll = utcnow()
        self._async_register_wifi_mac(state.wifi_mac)
        return state

    @callback
    def _async_register_wifi_mac(self, address):
        """Publish the Wi-Fi NIC address for device-registry integrations."""
        if not isinstance(address, str) or not re.fullmatch(
            r"(?:[0-9a-fA-F]{2}:){5}[0-9a-fA-F]{2}", address
        ):
            return
        address = dr.format_mac(address)
        if address == "00:00:00:00:00:00" or int(address[:2], 16) & 1:
            return
        connection = (dr.CONNECTION_NETWORK_MAC, address)
        registry = dr.async_get(self.hass)
        identifiers = _device_identifiers(self.device_info)
        if hasattr(registry, "async_get_device_by_identifier"):
            entry_id = self.config_entry.entry_id
            device = registry.async_get_device_by_identifier(
                next(iter(identifiers)), entry_id
            )
            existing = registry.async_get_device_by_connection(connection, entry_id)
        else:
            device = registry.async_get_device(identifiers=identifiers)
            existing = registry.async_get_device(connections={connection})
        if device is None or connection in device.connections:
            return
        if existing is not None and existing.id != device.id:
            if self._wifi_connection_conflict != existing.id:
                self.logger.warning(
                    "Kindle Wi-Fi MAC is registered to another HA device"
                )
                self._wifi_connection_conflict = existing.id
            return
        registry.async_update_device(
            device.id, new_connections=device.connections | {connection}
        )


def _ssh_host_via_device(hass, entry_id):
    """Return DeviceInfo keys linking to the SSH Host device the Kindle is reached through."""
    if not entry_id:
        return {}
    registry = dr.async_get(hass)
    identifier = ("ssh_host", entry_id)
    if hasattr(registry, "async_get_device_by_identifier"):  # HA 2026.12+
        device = registry.async_get_device_by_identifier(identifier, entry_id)
    else:
        device = registry.async_get_device(identifiers={identifier})
    if device is None:
        return {}
    # HA 2026.12 links by device id; older versions take the identifier.
    if "via_device_id" in DeviceInfo.__annotations__:
        return {"via_device_id": device.id}
    return {"via_device": identifier}
