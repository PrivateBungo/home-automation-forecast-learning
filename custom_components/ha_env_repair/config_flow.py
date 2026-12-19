"""Config flow for HA Env Repair."""

from __future__ import annotations

import voluptuous as vol

from homeassistant import config_entries

from .const import DOMAIN


class HaEnvRepairConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Handle a config flow for HA Env Repair."""

    VERSION = 1

    async def async_step_user(self, user_input: dict | None = None):
        """Handle the initial step: run the repair immediately."""
        if user_input is not None:
            await self.async_set_unique_id(DOMAIN)
            self._abort_if_unique_id_configured()
            return self.async_create_entry(title="HA Env Repair", data={})
        return self.async_show_form(step_id="user", data_schema=vol.Schema({}))
