"""A small house simulator that publishes like the real circuit monitor."""

from __future__ import annotations

import random
from dataclasses import dataclass, field
from typing import Callable


@dataclass
class Load:
    """A load drawing ``power`` W while ``schedule(t)`` is true."""

    channel: str
    power: float
    schedule: Callable[[float], bool]
    spike: float = 0.0
    pf: float = 1.0


def periodic(period: float, on_for: float, phase: float = 0.0) -> Callable[[float], bool]:
    return lambda t: ((t + phase) % period) < on_for


def windows(spans: list[tuple[float, float]]) -> Callable[[float], bool]:
    return lambda t: any(a <= t < b for a, b in spans)


@dataclass
class House:
    circuits: list[str]
    mains: str | None = "sensor.main"
    plugs: dict[str, str] = field(default_factory=dict)  # plug entity -> parent circuit
    loads: list[Load] = field(default_factory=list)
    base: dict[str, float] = field(default_factory=dict)
    unmonitored: list[Load] = field(default_factory=list)
    noise: float = 0.6
    seed: int = 1

    def run(self, engine, start: float, seconds: float, dt: float = 2.0) -> None:
        rng = random.Random(self.seed)
        last: dict[str, float] = {}
        prev_on: dict[int, bool] = {}
        t = start
        end = start + seconds
        while t < end:
            values: dict[str, float] = {c: self.base.get(c, 0.0) for c in self.circuits}
            plug_vals: dict[str, float] = {p: self.base.get(p, 0.0) for p in self.plugs}
            unmon = 0.0
            for i, load in enumerate(self.loads + self.unmonitored):
                on = load.schedule(t - start)
                p = load.power
                if on and not prev_on.get(i) and load.spike:
                    p += load.spike
                prev_on[i] = on
                if not on:
                    continue
                if load in self.unmonitored:
                    unmon += p
                elif load.channel in self.plugs:
                    plug_vals[load.channel] += p
                    values[self.plugs[load.channel]] += p
                else:
                    values[load.channel] += p
            for c in self.circuits:
                if values[c] > 0:
                    values[c] = round(max(0.0, values[c] + rng.gauss(0, self.noise)), 2)
            for p in plug_vals:
                if plug_vals[p] > 0:
                    plug_vals[p] = round(plug_vals[p] + rng.gauss(0, 0.3), 1)
            if self.mains:
                values[self.mains] = round(sum(values[c] for c in self.circuits) + unmon + rng.gauss(0, 1.0), 2)
            for eid, v in values.items():
                # Like the real monitor: unchanged values are not republished.
                if last.get(eid) != v:
                    engine.ingest(eid, t, v)
                    last[eid] = v
            for eid, v in plug_vals.items():
                if last.get(eid) != v:
                    engine.ingest(eid, t + 0.7, v)  # Zigbee arrives at its own time
                    last[eid] = v
            t += dt
            engine.tick(t - 0.5)
        engine.tick(end + 60)
