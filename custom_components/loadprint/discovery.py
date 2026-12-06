"""Work out circuits, plugs and the mains sensor from what HA already knows."""

from __future__ import annotations

import logging
import re
from typing import Any

from homeassistant.core import HomeAssistant

from .const import APPLIANCE_KEYWORDS, NO_LEARN_KEYWORDS

_LOGGER = logging.getLogger(__name__)

_SUFFIX = re.compile(r"\s*(active\s+)?power$", re.IGNORECASE)


async def async_energy_layout(hass: HomeAssistant) -> dict[str, Any]:
    """Read the Energy dashboard: mains power, circuits, plugs and their parents.

    Circuits are the individual devices that have a power sensor and are not
    inside another device; plugs are those with ``included_in_stat``.
    """
    out: dict[str, Any] = {"mains": None, "circuits": [], "plugs": [], "plug_parents": {}, "names": {}}
    try:
        from homeassistant.components.energy.data import async_get_manager

        manager = await async_get_manager(hass)
        data = manager.data or {}
    except Exception:  # noqa: BLE001 - energy may not be set up
        _LOGGER.debug("Energy preferences unavailable", exc_info=True)
        return out

    for source in data.get("energy_sources", []):
        if source.get("type") == "grid":
            rates = list(_find_key(source, "stat_rate"))
            if rates:
                out["mains"] = rates[0]
                break

    devices = data.get("device_consumption", [])
    energy_to_rate = {d.get("stat_consumption"): d.get("stat_rate") for d in devices}
    for d in devices:
        rate = d.get("stat_rate")
        if not rate:
            continue
        if d.get("name"):
            out["names"][rate] = d["name"]
        parent_energy = d.get("included_in_stat")
        if parent_energy:
            out["plugs"].append(rate)
            parent = energy_to_rate.get(parent_energy)
            if parent:
                out["plug_parents"][rate] = parent
        else:
            out["circuits"].append(rate)
    return out


def _find_key(obj: Any, key: str):
    if isinstance(obj, dict):
        for k, v in obj.items():
            if k == key and isinstance(v, str):
                yield v
            else:
                yield from _find_key(v, key)
    elif isinstance(obj, list):
        for v in obj:
            yield from _find_key(v, key)


def friendly_name(hass: HomeAssistant, entity_id: str, names: dict[str, str] | None = None) -> str:
    if names and names.get(entity_id):
        return names[entity_id]
    state = hass.states.get(entity_id)
    name = state.name if state else entity_id.split(".", 1)[-1].replace("_", " ")
    return _SUFFIX.sub("", name).strip() or name


def sibling(hass: HomeAssistant, power_entity: str, suffix: str) -> str | None:
    """``sensor.7_washer_active_power`` -> ``sensor.7_washer_current`` if it exists."""
    for tail in ("_active_power", "_power"):
        if power_entity.endswith(tail):
            cand = power_entity[: -len(tail)] + suffix
            if hass.states.get(cand) is not None:
                return cand
    return None


def plug_pf_entity(hass: HomeAssistant, plug_entity: str) -> str | None:
    """``sensor.tv_area_power`` -> ``sensor.tv_area_power_factor`` if it exists."""
    cand = plug_entity + "_factor"
    return cand if hass.states.get(cand) is not None else None


def guess_appliance(entity_id: str, name: str) -> str | None:
    hay = f"{entity_id} {name}".lower()
    for appliance_type, words in APPLIANCE_KEYWORDS.items():
        if appliance_type == "washer" and "dishwasher" in hay:
            continue
        if any(w in hay for w in words):
            return appliance_type
    return None


def guess_no_learn(entity_id: str, name: str) -> bool:
    hay = f"{entity_id} {name}".lower()
    return any(w in hay for w in NO_LEARN_KEYWORDS)
