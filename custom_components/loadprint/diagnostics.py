"""Diagnostics download: everything the engine has learned."""

from __future__ import annotations

from typing import Any

from homeassistant.core import HomeAssistant

from . import LoadprintConfigEntry


async def async_get_config_entry_diagnostics(hass: HomeAssistant, entry: LoadprintConfigEntry) -> dict[str, Any]:
    hub = entry.runtime_data
    return {
        "config": {**entry.data, **entry.options},
        "seeded": hub.seeded,
        "seeding": hub.seeding,
        "seed_error": hub.seed_error,
        "candidates": hub.engine.pending_candidates() if not hub.seeding else None,
        "engine": hub.engine.diagnostics(),
    }
