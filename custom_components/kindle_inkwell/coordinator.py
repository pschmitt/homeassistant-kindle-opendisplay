"""Poll Kindle telemetry in one update shared by all entities."""

import logging
import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

from homeassistant.components.bluetooth import (
    BluetoothScanningMode,
    async_register_callback,
    async_track_unavailable,
)
from homeassistant.const import CONF_HOST
from homeassistant.core import callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.device_registry import CONNECTION_BLUETOOTH, DeviceInfo
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util.dt import utcnow

from .api import KindleBleClient, KindleClient, KindleError, KindleState, read_key
from .const import (
    CONF_BLUETOOTH_ADDRESS,
    CONF_BLUETOOTH_KEY_FILE,
    CONF_SSH_CONFIG,
    DOMAIN,
)

BTHOME_UUID = "0000fcd2-0000-1000-8000-00805f9b34fb"
OPENDISPLAY_COMPANY = 0x2446
# External power flags in the last byte of OpenDisplay's dynamic block.
POWER_FLAGS = 10
POWER_REPORTED = 0x80
POWERED_POLL_INTERVAL = timedelta(minutes=1)
BATTERY_POLL_INTERVAL = timedelta(minutes=5)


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


class KindleCoordinator(DataUpdateCoordinator[KindleState]):
    """The Kindle's connection and last complete state."""

    def __init__(self, hass, entry):
        """Set up polling without opening a connection."""
        super().__init__(
            hass,
            logging.getLogger(__name__),
            config_entry=entry,
            name=DOMAIN,
            update_interval=POWERED_POLL_INTERVAL,
        )
        self.ble = CONF_BLUETOOTH_KEY_FILE in entry.data
        self.client = None
        self._wifi_connection_conflict = None
        self.battery_announcement = None
        self.power_announcement = None
        self.last_battery_broadcast = None
        self.last_telemetry_poll = None
        # The last frame sent through kindle_inkwell.upload_image.
        self.screen = None
        self.address = address = entry.data[CONF_BLUETOOTH_ADDRESS]
        self.device_info = DeviceInfo(
            identifiers={(DOMAIN, entry.unique_id or entry.entry_id)},
            connections={(CONNECTION_BLUETOOTH, address)} if address else set(),
            name=entry.title,
            manufacturer="Amazon",
            model=entry.data["model"],
            sw_version=entry.data["firmware"],
        )

    @callback
    def async_set_screen(self, image, orientation):
        """Remember the frame just shown on the panel."""
        self.screen = Screen(image, orientation, utcnow())
        self.async_update_listeners()

    @callback
    def async_listen_for_battery(self, entry):
        """Listen for this Kindle's passive battery readings."""
        if self.ble and self.address:
            entry.async_on_unload(
                async_register_callback(
                    self.hass,
                    self._async_battery_advertisement,
                    {"address": self.address},
                    BluetoothScanningMode.PASSIVE,
                )
            )
            entry.async_on_unload(
                async_track_unavailable(
                    self.hass,
                    self._async_battery_unavailable,
                    self.address,
                    connectable=False,
                )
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
            self._update_poll_interval()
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

    @callback
    def _async_battery_unavailable(self, _info):
        if self.battery_announcement is not None or self.power_announcement is not None:
            self.battery_announcement = None
            self.power_announcement = None
            self.async_update_listeners()

    @callback
    def _update_poll_interval(self, state=None):
        if not self.ble:
            return
        plugged_in = self.power_announcement
        if plugged_in is None:
            state = state or self.data
            if state is not None:
                plugged_in = state.plugged_in
        self.update_interval = (
            BATTERY_POLL_INTERVAL if plugged_in is False else POWERED_POLL_INTERVAL
        )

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
        else:
            self.client = KindleClient(data[CONF_SSH_CONFIG], data[CONF_HOST])

    async def _async_update_data(self) -> KindleState:
        if self.client is None:
            await self._async_init_client()
        try:
            state = await self.client.read()
        except KindleError as err:
            raise UpdateFailed(str(err)) from err
        self._update_poll_interval(state)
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
        identifiers = self.device_info["identifiers"]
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
