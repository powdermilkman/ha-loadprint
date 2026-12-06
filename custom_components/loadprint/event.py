"""Event entities for single-appliance circuits: started and finished."""

from __future__ import annotations

from homeassistant.components.event import EventEntity
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import LoadprintConfigEntry
from .const import signal_update
from .engine import RunEvent
from .entity import LoadprintEntity, run_device
from .hub import LoadprintHub


async def async_setup_entry(
    hass: HomeAssistant, entry: LoadprintConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    hub = entry.runtime_data
    async_add_entities(RunEventEntity(hub, c) for c in hub.engine.runs)


class RunEventEntity(LoadprintEntity, EventEntity):
    _attr_event_types = ["started", "finished"]
    _attr_translation_key = "run"

    def __init__(self, hub: LoadprintHub, circuit: str) -> None:
        super().__init__(hub, f"{signal_update(hub.entry.entry_id)}_run_{circuit}")
        self._attr_unique_id = f"{hub.entry.entry_id}_{circuit}_run_event"
        self._attr_device_info = run_device(hub, circuit)

    @callback
    def _handle_update(self, ev: RunEvent | None = None, *_args) -> None:
        if ev is None or ev.kind not in self._attr_event_types:
            return
        self._trigger_event(
            ev.kind,
            {
                "duration_min": round(ev.duration_s / 60, 1),
                "energy_kwh": round(ev.energy_wh / 1000, 3),
            },
        )
        self.async_write_ha_state()
