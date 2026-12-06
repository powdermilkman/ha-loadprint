"""Config and options flow.

The first step is filled in from the Energy dashboard: the grid power sensor
becomes the mains, each individual device with a power sensor becomes a
circuit, and devices that are "included in" another become plugs inside it.
"""

from __future__ import annotations

from typing import Any

import voluptuous as vol

from homeassistant.config_entries import ConfigEntry, ConfigFlow, ConfigFlowResult, OptionsFlow
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import selector

from .const import (
    APPLIANCE_KEYWORDS,
    CONF_APPLIANCES,
    CONF_CIRCUITS,
    CONF_MAINS,
    CONF_NAMES,
    CONF_NO_LEARN,
    CONF_PLUG_PARENTS,
    CONF_PLUGS,
    CONF_SEED_DAYS,
    DEFAULT_SEED_DAYS,
    DOMAIN,
    NAME,
)
from .discovery import async_energy_layout, friendly_name, guess_appliance, guess_no_learn

POWER_SENSOR = selector.EntitySelector(selector.EntitySelectorConfig(domain="sensor", device_class="power"))
POWER_SENSORS = selector.EntitySelector(
    selector.EntitySelectorConfig(domain="sensor", device_class="power", multiple=True)
)


def _sources_schema(defaults: dict[str, Any]) -> vol.Schema:
    mains = defaults.get(CONF_MAINS)
    return vol.Schema(
        {
            vol.Optional(CONF_MAINS, **({"default": mains} if mains else {})): POWER_SENSOR,
            vol.Required(CONF_CIRCUITS, default=defaults.get(CONF_CIRCUITS, [])): POWER_SENSORS,
            vol.Optional(CONF_PLUGS, default=defaults.get(CONF_PLUGS, [])): POWER_SENSORS,
            vol.Optional(CONF_NO_LEARN, default=defaults.get(CONF_NO_LEARN, [])): POWER_SENSORS,
            vol.Required(CONF_SEED_DAYS, default=defaults.get(CONF_SEED_DAYS, DEFAULT_SEED_DAYS)): selector.NumberSelector(
                selector.NumberSelectorConfig(min=0, max=30, step=1, mode=selector.NumberSelectorMode.BOX)
            ),
        }
    )


def _appliance_schema(circuits: list[str], current: dict[str, str]) -> vol.Schema:
    pick = selector.EntitySelector(selector.EntitySelectorConfig(include_entities=circuits))
    by_type = {t: e for e, t in current.items() if e in circuits}
    fields: dict[Any, Any] = {}
    for appliance_type in APPLIANCE_KEYWORDS:
        default = by_type.get(appliance_type)
        key = vol.Optional(appliance_type, **({"description": {"suggested_value": default}} if default else {}))
        fields[key] = pick
    return vol.Schema(fields)


def _appliances_from_input(user_input: dict[str, Any]) -> dict[str, str]:
    return {eid: t for t, eid in user_input.items() if t in APPLIANCE_KEYWORDS and eid}


def _guess_appliances(hass: HomeAssistant, circuits: list[str], names: dict[str, str]) -> dict[str, str]:
    out: dict[str, str] = {}
    taken: set[str] = set()
    for eid in circuits:
        t = guess_appliance(eid, friendly_name(hass, eid, names))
        if t and t not in taken:
            out[eid] = t
            taken.add(t)
    return out


class LoadprintConfigFlow(ConfigFlow, domain=DOMAIN):
    VERSION = 1

    def __init__(self) -> None:
        self._data: dict[str, Any] = {}
        self._layout: dict[str, Any] = {}

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        return LoadprintOptionsFlow()

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if not self._layout:
            self._layout = await async_energy_layout(self.hass)
        layout = self._layout
        if user_input is not None:
            if not user_input.get(CONF_CIRCUITS):
                errors[CONF_CIRCUITS] = "no_circuits"
            else:
                self._data = _finish_sources(user_input, layout)
                return await self.async_step_appliances()
        names = layout["names"]
        defaults = {
            CONF_MAINS: layout["mains"],
            CONF_CIRCUITS: layout["circuits"],
            CONF_PLUGS: layout["plugs"],
            CONF_NO_LEARN: [e for e in layout["circuits"] if guess_no_learn(e, friendly_name(self.hass, e, names))],
        }
        return self.async_show_form(
            step_id="user",
            data_schema=_sources_schema(user_input or defaults),
            errors=errors,
            description_placeholders={
                "found": str(len(layout["circuits"])),
                "plugs": str(len(layout["plugs"])),
            },
        )

    async def async_step_appliances(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        circuits = self._data[CONF_CIRCUITS]
        if user_input is not None:
            self._data[CONF_APPLIANCES] = _appliances_from_input(user_input)
            return self.async_create_entry(title=NAME, data=self._data)
        guess = _guess_appliances(self.hass, circuits, self._data.get(CONF_NAMES, {}))
        return self.async_show_form(step_id="appliances", data_schema=_appliance_schema(circuits, guess))


def _finish_sources(user_input: dict[str, Any], layout: dict[str, Any]) -> dict[str, Any]:
    circuits = list(user_input[CONF_CIRCUITS])
    plugs = [p for p in user_input.get(CONF_PLUGS, []) if p not in circuits]
    parents = {p: c for p, c in layout.get("plug_parents", {}).items() if p in plugs and c in circuits}
    return {
        CONF_MAINS: user_input.get(CONF_MAINS),
        CONF_CIRCUITS: circuits,
        CONF_PLUGS: plugs,
        CONF_PLUG_PARENTS: parents,
        CONF_NAMES: {k: v for k, v in layout.get("names", {}).items() if k in circuits or k in plugs},
        CONF_NO_LEARN: [e for e in user_input.get(CONF_NO_LEARN, []) if e in circuits],
        CONF_SEED_DAYS: int(user_input.get(CONF_SEED_DAYS, DEFAULT_SEED_DAYS)),
    }


class LoadprintOptionsFlow(OptionsFlow):
    def __init__(self) -> None:
        self._data: dict[str, Any] = {}

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        current = {**self.config_entry.data, **self.config_entry.options}
        errors: dict[str, str] = {}
        if user_input is not None:
            if not user_input.get(CONF_CIRCUITS):
                errors[CONF_CIRCUITS] = "no_circuits"
            else:
                layout = await async_energy_layout(self.hass)
                layout["plug_parents"] = {**current.get(CONF_PLUG_PARENTS, {}), **layout["plug_parents"]}
                layout["names"] = {**current.get(CONF_NAMES, {}), **layout["names"]}
                self._data = _finish_sources(user_input, layout)
                return await self.async_step_appliances()
        return self.async_show_form(step_id="init", data_schema=_sources_schema(user_input or current), errors=errors)

    async def async_step_appliances(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        current = {**self.config_entry.data, **self.config_entry.options}
        circuits = self._data[CONF_CIRCUITS]
        if user_input is not None:
            self._data[CONF_APPLIANCES] = _appliances_from_input(user_input)
            return self.async_create_entry(data=self._data)
        return self.async_show_form(
            step_id="appliances", data_schema=_appliance_schema(circuits, current.get(CONF_APPLIANCES, {}))
        )
