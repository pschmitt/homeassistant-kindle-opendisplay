"""Set up authenticated Bluetooth control of a Kindle."""

import re
from pathlib import Path

import voluptuous as vol
from homeassistant import config_entries
from homeassistant.const import CONF_HOST
from homeassistant.core import callback
from homeassistant.data_entry_flow import section
from homeassistant.helpers.selector import (
    ConfigEntrySelector,
    ConfigEntrySelectorConfig,
)

from .api import (
    KindleBleClient,
    KindleClient,
    KindleError,
    KindleSshHostClient,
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

SECTION_SSH_MANUAL = "ssh_manual"


class KindleConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Validate a Kindle before creating or updating an entry."""

    VERSION = 1

    @staticmethod
    @callback
    def async_get_options_flow(config_entry):
        """Open telemetry options for this Kindle."""
        return KindleOptionsFlow()

    async def async_step_user(self, user_input=None):
        """Choose the transport; Bluetooth comes first and is the default."""
        return self.async_show_menu(step_id="user", menu_options=["bluetooth", "ssh"])

    async def async_step_bluetooth(self, user_input=None):
        """Set up a Kindle over Bluetooth."""
        return await self._async_configure("bluetooth", user_input)

    async def async_step_ssh(self, user_input=None):
        """Set up a Kindle over SSH."""
        return await self._async_configure_ssh("ssh", user_input)

    async def async_step_reconfigure(self, user_input=None):
        """Choose the transport of an existing entry, keeping its entities."""
        return self.async_show_menu(
            step_id="reconfigure",
            menu_options=["reconfigure_bluetooth", "reconfigure_ssh"],
        )

    async def async_step_reconfigure_bluetooth(self, user_input=None):
        """Move an existing entry to Bluetooth."""
        return await self._async_configure(
            "reconfigure_bluetooth", user_input, self._get_reconfigure_entry()
        )

    async def async_step_reconfigure_ssh(self, user_input=None):
        """Move an existing entry to SSH."""
        return await self._async_configure_ssh(
            "reconfigure_ssh", user_input, self._get_reconfigure_entry()
        )

    async def _async_configure_ssh(self, step, user_input, entry=None):
        """Validate the SSH transport: an SSH Host device or an OpenSSH config."""
        defaults = dict(entry.data) if entry else {}
        defaults.setdefault(CONF_SSH_CONFIG, "")
        schema = vol.Schema(
            {
                vol.Optional(CONF_SSH_HOST_ENTRY): ConfigEntrySelector(
                    ConfigEntrySelectorConfig(integration="ssh_host")
                ),
                # Without an SSH Host device; collapsed because most setups pick one.
                vol.Required(SECTION_SSH_MANUAL): section(
                    vol.Schema(
                        {
                            vol.Optional(CONF_HOST): str,
                            vol.Optional(CONF_SSH_CONFIG): str,
                        }
                    ),
                    {"collapsed": True},
                ),
            }
        )
        errors = {}
        if user_input is not None:
            manual = user_input.get(SECTION_SSH_MANUAL) or {}
            ssh_host_entry = user_input.get(CONF_SSH_HOST_ENTRY) or ""
            host = (manual.get(CONF_HOST) or "").strip()
            ssh_config = (manual.get(CONF_SSH_CONFIG) or "").strip()
            if ssh_host_entry:
                client = KindleSshHostClient(self.hass, ssh_host_entry)
            elif host and ssh_config:
                client = KindleClient(ssh_config, host)
            else:
                errors["base"] = "ssh_required"
            if not errors:
                try:
                    state = await client.read()
                except KindleError:
                    errors["base"] = "cannot_connect_ssh"
                else:
                    data = {
                        "model": state.model,
                        "firmware": state.firmware,
                    }
                    if ssh_host_entry:
                        data[CONF_SSH_HOST_ENTRY] = ssh_host_entry
                    else:
                        data.update({CONF_HOST: host, CONF_SSH_CONFIG: ssh_config})
                    if entry is not None:
                        # Keep the Bluetooth address: it names the device.
                        if entry.data.get(CONF_BLUETOOTH_ADDRESS):
                            data[CONF_BLUETOOTH_ADDRESS] = entry.data[
                                CONF_BLUETOOTH_ADDRESS
                            ]
                        return self.async_update_reload_and_abort(entry, data=data)
                    await self.async_set_unique_id(f"ssh:{ssh_host_entry or host}")
                    self._abort_if_unique_id_configured()
                    return self.async_create_entry(title=state.model, data=data)
        suggested = {
            CONF_SSH_HOST_ENTRY: defaults.get(CONF_SSH_HOST_ENTRY),
            SECTION_SSH_MANUAL: {
                CONF_HOST: defaults.get(CONF_HOST),
                CONF_SSH_CONFIG: defaults.get(CONF_SSH_CONFIG),
            },
        }
        return self.async_show_form(
            step_id=step,
            data_schema=self.add_suggested_values_to_schema(
                schema, user_input or suggested
            ),
            errors=errors,
        )

    async def _async_configure(self, step, user_input, entry=None):
        defaults = entry.data if entry else {}
        schema = vol.Schema(
            {
                vol.Required(CONF_BLUETOOTH_ADDRESS): str,
                vol.Required(
                    CONF_BLUETOOTH_KEY_FILE, default="/config/.ssh/kindle_ble.key"
                ): str,
            }
        )
        errors = {}
        if user_input is not None:
            address = user_input[CONF_BLUETOOTH_ADDRESS].strip().upper()
            path = Path(user_input[CONF_BLUETOOTH_KEY_FILE].strip())
            if (
                not re.fullmatch(r"(?:[0-9A-F]{2}:){5}[0-9A-F]{2}", address)
                or entry is not None
                and defaults.get(CONF_BLUETOOTH_ADDRESS) not in ("", None, address)
            ):
                errors[CONF_BLUETOOTH_ADDRESS] = "invalid_address"
            else:
                try:
                    key = await self.hass.async_add_executor_job(read_key, path)
                except (OSError, ValueError):
                    errors[CONF_BLUETOOTH_KEY_FILE] = "invalid_key"
                else:
                    try:
                        state = await KindleBleClient(self.hass, address, key).read()
                    except KindleError:
                        errors["base"] = "cannot_connect"
                    else:
                        data = {
                            CONF_BLUETOOTH_ADDRESS: address,
                            CONF_BLUETOOTH_KEY_FILE: str(path),
                            "model": state.model,
                            "firmware": state.firmware,
                        }
                        if entry is not None:
                            return self.async_update_reload_and_abort(entry, data=data)
                        await self.async_set_unique_id(address)
                        self._abort_if_unique_id_configured()
                        return self.async_create_entry(title=state.model, data=data)
        return self.async_show_form(
            step_id=step,
            data_schema=self.add_suggested_values_to_schema(
                schema, user_input or defaults
            ),
            errors=errors,
        )


class KindleOptionsFlow(config_entries.OptionsFlowWithReload):
    """Configure active telemetry intervals in minutes."""

    async def async_step_init(self, user_input=None):
        """Show and save the polling intervals."""
        options = self.config_entry.options
        if user_input is not None:
            return self.async_create_entry(title="", data={**options, **user_input})

        intervals = {CONF_POWERED_POLL_MINUTES: DEFAULT_POWERED_POLL_MINUTES}
        if CONF_BLUETOOTH_KEY_FILE in self.config_entry.data:
            intervals[CONF_BATTERY_POLL_MINUTES] = DEFAULT_BATTERY_POLL_MINUTES
        return self.async_show_form(
            step_id="init",
            data_schema=vol.Schema(
                {
                    vol.Required(key, default=options.get(key, default)): vol.All(
                        vol.Coerce(int), vol.Range(min=1, max=1440)
                    )
                    for key, default in intervals.items()
                }
            ),
        )
