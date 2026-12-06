"""Binary sensors: single-appliance runs and learned appliances."""

from __future__ import annotations

from homeassistant.components.binary_sensor import BinarySensorDeviceClass, BinarySensorEntity
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import LoadprintConfigEntry
from .const import signal_new_appliance, signal_update
from .engine import Appliance, RunState
from .entity import LoadprintEntity, appliance_device, run_device
from .hub import LoadprintHub


async def async_setup_entry(
    hass: HomeAssistant, entry: LoadprintConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    hub = entry.runtime_data
    entities: list[BinarySensorEntity] = [RunningBinarySensor(hub, c) for c in hub.engine.runs]
    entities += [AppliancePowerBinarySensor(hub, a) for a in hub.engine.appliances.values()]
    async_add_entities(entities)

    @callback
    def _new(app: Appliance) -> None:
        async_add_entities([AppliancePowerBinarySensor(hub, app)])

    entry.async_on_unload(async_dispatcher_connect(hass, signal_new_appliance(entry.entry_id), _new))


class RunningBinarySensor(LoadprintEntity, BinarySensorEntity):
    _attr_device_class = BinarySensorDeviceClass.RUNNING
    _attr_translation_key = "running"

    def __init__(self, hub: LoadprintHub, circuit: str) -> None:
        super().__init__(hub, f"{signal_update(hub.entry.entry_id)}_run_{circuit}")
        self._circuit = circuit
        self._attr_unique_id = f"{hub.entry.entry_id}_{circuit}_running"
        self._attr_device_info = run_device(hub, circuit)

    @property
    def is_on(self) -> bool:
        return self.hub.engine.runs[self._circuit].state is RunState.RUNNING

    @property
    def extra_state_attributes(self) -> dict:
        rd = self.hub.engine.runs[self._circuit]
        return {"run_started": rd.run_start, "energy_this_run_kwh": round(rd.current_run_energy_wh / 1000, 3)}


class AppliancePowerBinarySensor(LoadprintEntity, BinarySensorEntity):
    _attr_device_class = BinarySensorDeviceClass.POWER
    _attr_translation_key = "appliance_on"

    def __init__(self, hub: LoadprintHub, app: Appliance) -> None:
        super().__init__(hub, f"{signal_update(hub.entry.entry_id)}_app_{app.id}")
        self._app_id = app.id
        self._attr_unique_id = f"{hub.entry.entry_id}_{app.id}_on"
        self._attr_device_info = appliance_device(hub, app)

    @property
    def available(self) -> bool:
        return self._app_id in self.hub.engine.appliances

    @property
    def is_on(self) -> bool | None:
        app = self.hub.engine.appliances.get(self._app_id)
        return app.on if app else None

    @property
    def extra_state_attributes(self) -> dict:
        app = self.hub.engine.appliances.get(self._app_id)
        if not app:
            return {}
        sigs = [self.hub.engine.learner.signatures[s] for s in app.signatures if s in self.hub.engine.learner.signatures]
        return {
            "signatures": [s.summary() | {"channel_name": self.hub.engine.channel_name(s.channel)} for s in sigs],
        }
