"""Sensors: hub status, unmonitored power, run status, appliance power and energy."""

from __future__ import annotations

from datetime import timedelta

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity, SensorStateClass
from homeassistant.const import EntityCategory, UnitOfEnergy, UnitOfPower
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.util import dt as dt_util

from . import LoadprintConfigEntry
from .const import signal_new_appliance, signal_update
from .engine import REMAINDER, Appliance, RunState
from .entity import LoadprintEntity, appliance_device, hub_device, run_device
from .hub import LoadprintHub

ENERGY_REFRESH = timedelta(seconds=30)
REMAINDER_REFRESH = timedelta(seconds=10)


async def async_setup_entry(
    hass: HomeAssistant, entry: LoadprintConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    hub = entry.runtime_data
    entities: list[SensorEntity] = [StatusSensor(hub)]
    if hub.engine.config.mains:
        entities.append(UnmonitoredPowerSensor(hub))
    entities += [RunStatusSensor(hub, c) for c in hub.engine.runs]
    for app in hub.engine.appliances.values():
        entities += [AppliancePowerSensor(hub, app), ApplianceEnergySensor(hub, app)]
    async_add_entities(entities)

    @callback
    def _new(app: Appliance) -> None:
        async_add_entities([AppliancePowerSensor(hub, app), ApplianceEnergySensor(hub, app)])

    entry.async_on_unload(async_dispatcher_connect(hass, signal_new_appliance(entry.entry_id), _new))


class StatusSensor(LoadprintEntity, SensorEntity):
    _attr_translation_key = "status"
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = ["seeding", "learning"]

    def __init__(self, hub: LoadprintHub) -> None:
        super().__init__(hub)
        self._attr_unique_id = f"{hub.entry.entry_id}_status"
        self._attr_device_info = hub_device(hub)

    @property
    def native_value(self) -> str:
        return "seeding" if self.hub.seeding else "learning"

    @property
    def extra_state_attributes(self) -> dict:
        eng = self.hub.engine
        return {
            "seed_progress": self.hub.seed_progress,
            "seed_error": self.hub.seed_error,
            "signatures": len(eng.learner.signatures),
            "candidates_waiting": len(eng.pending_candidates()) if not self.hub.seeding else None,
            "appliances": len(eng.appliances),
            "readings": eng.stats["readings"],
            "steps": eng.stats["steps"],
            "plug_mismatch": [eng.circuits[c].name for c in eng.mismatch],
        }


class UnmonitoredPowerSensor(LoadprintEntity, SensorEntity):
    """Mains minus the sum of the circuits."""

    _attr_translation_key = "unmonitored_power"
    _attr_device_class = SensorDeviceClass.POWER
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = UnitOfPower.WATT
    _attr_suggested_display_precision = 0

    def __init__(self, hub: LoadprintHub) -> None:
        super().__init__(hub)
        self._attr_unique_id = f"{hub.entry.entry_id}_unmonitored_power"
        self._attr_device_info = hub_device(hub)

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.async_on_remove(async_track_time_interval(self.hass, self._refresh, REMAINDER_REFRESH))

    @callback
    def _refresh(self, _now) -> None:
        self.async_write_ha_state()

    @property
    def native_value(self) -> float | None:
        v = self.hub.engine.virtual.get(REMAINDER)
        return None if v is None else round(v, 1)


class RunStatusSensor(LoadprintEntity, SensorEntity):
    _attr_translation_key = "run_status"
    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = [s.value for s in RunState]

    def __init__(self, hub: LoadprintHub, circuit: str) -> None:
        super().__init__(hub, f"{signal_update(hub.entry.entry_id)}_run_{circuit}")
        self._circuit = circuit
        self._attr_unique_id = f"{hub.entry.entry_id}_{circuit}_status"
        self._attr_device_info = run_device(hub, circuit)

    @property
    def native_value(self) -> str:
        return self.hub.engine.runs[self._circuit].state.value

    @property
    def extra_state_attributes(self) -> dict:
        rd = self.hub.engine.runs[self._circuit]
        last = rd.last_run or {}
        attrs = {"appliance_type": rd.appliance_type}
        if last:
            attrs |= {
                "last_run_started": dt_util.utc_from_timestamp(last["start"]).isoformat(),
                "last_run_minutes": round(last["duration_s"] / 60, 1),
                "last_run_kwh": round(last["energy_wh"] / 1000, 3),
                "last_run_peak_w": last.get("peak_w"),
            }
        if rd.finished_at:
            attrs["finished_at"] = dt_util.utc_from_timestamp(rd.finished_at).isoformat()
        return attrs


class _ApplianceSensor(LoadprintEntity, SensorEntity):
    def __init__(self, hub: LoadprintHub, app: Appliance, key: str) -> None:
        super().__init__(hub, f"{signal_update(hub.entry.entry_id)}_app_{app.id}")
        self._app_id = app.id
        self._attr_unique_id = f"{hub.entry.entry_id}_{app.id}_{key}"
        self._attr_device_info = appliance_device(hub, app)

    @property
    def available(self) -> bool:
        return self._app_id in self.hub.engine.appliances

    @property
    def app(self) -> Appliance | None:
        return self.hub.engine.appliances.get(self._app_id)


class AppliancePowerSensor(_ApplianceSensor):
    _attr_translation_key = "appliance_power"
    _attr_device_class = SensorDeviceClass.POWER
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = UnitOfPower.WATT
    _attr_suggested_display_precision = 0

    def __init__(self, hub: LoadprintHub, app: Appliance) -> None:
        super().__init__(hub, app, "power")

    @property
    def native_value(self) -> float | None:
        return self.app.power if self.app else None


class ApplianceEnergySensor(_ApplianceSensor):
    _attr_translation_key = "appliance_energy"
    _attr_device_class = SensorDeviceClass.ENERGY
    _attr_state_class = SensorStateClass.TOTAL_INCREASING
    _attr_native_unit_of_measurement = UnitOfEnergy.KILO_WATT_HOUR
    _attr_suggested_display_precision = 2

    def __init__(self, hub: LoadprintHub, app: Appliance) -> None:
        super().__init__(hub, app, "energy")

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.async_on_remove(
            async_track_time_interval(self.hass, self._refresh, ENERGY_REFRESH)
        )

    @callback
    def _refresh(self, _now) -> None:
        if self.app and self.app.on:
            self.async_write_ha_state()

    @property
    def native_value(self) -> float | None:
        return round(self.app.energy_wh / 1000, 4) if self.app else None
