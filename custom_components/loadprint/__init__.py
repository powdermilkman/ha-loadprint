"""Loadprint: appliance detection from circuit-level power monitoring."""

from __future__ import annotations

import voluptuous as vol

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import device_registry as dr

from .const import DOMAIN
from .entity import hub_device
from .hub import LoadprintHub
from .panel import async_register_panel, async_setup_websocket, async_unregister_panel

PLATFORMS = [Platform.BINARY_SENSOR, Platform.EVENT, Platform.SENSOR]

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)

type LoadprintConfigEntry = ConfigEntry[LoadprintHub]


async def async_setup(hass: HomeAssistant, config: dict) -> bool:
    async def _reset(call: ServiceCall) -> None:
        for entry in hass.config_entries.async_loaded_entries(DOMAIN):
            await entry.runtime_data.async_reset(reseed=call.data["reseed"])

    hass.services.async_register(
        DOMAIN,
        "reset_learning",
        _reset,
        schema=vol.Schema({vol.Optional("reseed", default=True): cv.boolean}),
    )
    async_setup_websocket(hass)
    return True


async def async_setup_entry(hass: HomeAssistant, entry: LoadprintConfigEntry) -> bool:
    hub = LoadprintHub(hass, entry)
    await hub.async_load()
    entry.runtime_data = hub
    # The hub device first: per-appliance devices hang off it.
    dr.async_get(hass).async_get_or_create(config_entry_id=entry.entry_id, **hub_device(hub))
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    await hub.async_start()
    await async_register_panel(hass)
    entry.async_on_unload(entry.add_update_listener(_async_update_listener))
    return True


async def async_unload_entry(hass: HomeAssistant, entry: LoadprintConfigEntry) -> bool:
    await entry.runtime_data.async_stop()
    async_unregister_panel(hass)
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)


async def _async_update_listener(hass: HomeAssistant, entry: LoadprintConfigEntry) -> None:
    await hass.config_entries.async_reload(entry.entry_id)


async def async_remove_config_entry_device(
    hass: HomeAssistant, entry: LoadprintConfigEntry, device: dr.DeviceEntry
) -> bool:
    """Let the user delete a learned appliance from its device page."""
    hub = entry.runtime_data
    for domain, ident in device.identifiers:
        if domain != DOMAIN:
            continue
        prefix = f"{entry.entry_id}_app_"
        if ident.startswith(prefix):
            await hub.async_remove_appliance(ident[len(prefix):])
            return True
    return False
