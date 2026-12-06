"""Shared entity helpers."""

from __future__ import annotations

from homeassistant.core import callback
from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity import Entity

from .const import DOMAIN, NAME, signal_update
from .engine import Appliance
from .hub import LoadprintHub


def hub_device(hub: LoadprintHub) -> DeviceInfo:
    return DeviceInfo(
        identifiers={(DOMAIN, f"{hub.entry.entry_id}_hub")},
        name=NAME,
        entry_type=DeviceEntryType.SERVICE,
        manufacturer="Loadprint",
        model="Appliance detection",
    )


def run_device(hub: LoadprintHub, circuit: str) -> DeviceInfo:
    c = hub.engine.circuits[circuit]
    return DeviceInfo(
        identifiers={(DOMAIN, f"{hub.entry.entry_id}_run_{circuit}")},
        name=c.name,
        manufacturer="Loadprint",
        model=f"Single-appliance circuit ({c.appliance_type})",
    )


def appliance_device(hub: LoadprintHub, app: Appliance) -> DeviceInfo:
    channels = sorted({hub.engine.learner.signatures[s].channel for s in app.signatures if s in hub.engine.learner.signatures})
    return DeviceInfo(
        identifiers={(DOMAIN, f"{hub.entry.entry_id}_app_{app.id}")},
        name=app.name,
        manufacturer="Loadprint",
        model="Learned appliance",
        hw_version=", ".join(hub.engine.channel_name(c) for c in channels)[:100] or None,
    )


class LoadprintEntity(Entity):
    _attr_has_entity_name = True
    _attr_should_poll = False

    def __init__(self, hub: LoadprintHub, signal: str | None = None) -> None:
        self.hub = hub
        self._signal = signal or signal_update(hub.entry.entry_id)

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.async_on_remove(async_dispatcher_connect(self.hass, self._signal, self._handle_update))

    @callback
    def _handle_update(self, *_args) -> None:
        self.async_write_ha_state()
