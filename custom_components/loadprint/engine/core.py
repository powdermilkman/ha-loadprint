"""The detection engine: channels, batching, learning and appliances.

This module has no Home Assistant imports so it can be tested and replayed
offline. The Home Assistant side feeds it readings with :meth:`Engine.ingest`
and calls :meth:`Engine.tick` every few seconds. The same code path is used
to seed the engine from recorder history.

Channels
--------
* each circuit: its own power, plus reactive power worked out from its
  voltage and current when those sensors exist;
* each smart plug: its own power (reactive power from its power factor);
* ``leftover:<circuit>``: a circuit minus the plugs inside it, so the plugs'
  loads do not get learned twice and what is left is easier to split;
* ``remainder``: mains minus the sum of all circuits (the unmonitored part).

The circuit monitor publishes all circuits together about every 2 s, so
readings that arrive within ``batch_gap_s`` of each other are treated as one
snapshot before the virtual channels are worked out.
"""

from __future__ import annotations

import math
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Callable

from .learn import Learner, LearnParams, Signature, SignatureChange
from .runs import RunDetector, RunEvent
from .steps import StepDetector, StepEvent, StepParams

REMAINDER = "remainder"
LEFTOVER_PREFIX = "leftover:"


@dataclass(slots=True)
class CircuitConfig:
    entity_id: str
    name: str
    current_entity: str | None = None
    voltage_entity: str | None = None
    appliance_type: str | None = None
    # False for circuits whose loads can't be split into steps (variable-speed
    # heat pumps): they still count toward the unmonitored remainder.
    learn: bool = True


@dataclass(slots=True)
class PlugConfig:
    entity_id: str
    name: str
    parent: str | None = None
    pf_entity: str | None = None


@dataclass(slots=True)
class EngineConfig:
    mains: str | None
    circuits: list[CircuitConfig]
    plugs: list[PlugConfig] = field(default_factory=list)
    batch_gap_s: float = 1.0
    circuit_steps: StepParams = field(default_factory=StepParams)
    plug_steps: StepParams = field(default_factory=lambda: StepParams(min_step=8.0, abs_tol=3.0))
    virtual_steps: StepParams = field(
        default_factory=lambda: StepParams(min_step=30.0, abs_tol=12.0, rel_tol=0.04, settle_s=6.0)
    )
    learn: LearnParams = field(default_factory=LearnParams)
    mismatch_margin_w: float = 20.0
    mismatch_min_samples: int = 300
    mismatch_ratio: float = 0.5


@dataclass(slots=True)
class Appliance:
    """A named appliance: one or more linked signatures."""

    id: str
    name: str
    signatures: set[str]
    energy_wh: float = 0.0
    on: bool = False
    power: float = 0.0
    last_on: float | None = None
    last_off: float | None = None

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "name": self.name,
            "signatures": sorted(self.signatures),
            "energy_wh": self.energy_wh,
            "last_on": self.last_on,
            "last_off": self.last_off,
        }

    @classmethod
    def from_dict(cls, d: dict) -> Appliance:
        return cls(
            id=d["id"],
            name=d["name"],
            signatures=set(d.get("signatures", [])),
            energy_wh=d.get("energy_wh", 0.0),
            last_on=d.get("last_on"),
            last_off=d.get("last_off"),
        )


Listener = Callable[[str, dict[str, Any]], None]


class Engine:
    def __init__(self, config: EngineConfig) -> None:
        self.config = config
        self.learner = Learner(config.learn)
        self.circuits = {c.entity_id: c for c in config.circuits}
        self.plugs = {p.entity_id: p for p in config.plugs}
        self.plugs_by_parent: dict[str, list[str]] = {}
        for p in config.plugs:
            if p.parent in self.circuits:
                self.plugs_by_parent.setdefault(p.parent, []).append(p.entity_id)

        self.detectors: dict[str, StepDetector] = {}
        self.runs: dict[str, RunDetector] = {}
        for c in config.circuits:
            if c.appliance_type:
                self.runs[c.entity_id] = RunDetector(c.entity_id, c.appliance_type)
        self.mismatch: set[str] = set()
        self._learning: set[str] | None = None
        self._mismatch_n: dict[str, list[int]] = {}

        self.appliances: dict[str, Appliance] = {}
        self.ignored: set[str] = set()
        self.listeners: list[Listener] = []
        self.replaying = False

        self.latest: dict[str, float] = {}
        self.virtual: dict[str, float] = {}
        self._changed: set[str] = set()
        self._batch_t: float | None = None
        self._last_tick: float | None = None
        self.recent_steps: deque[StepEvent] = deque(maxlen=300)
        self.stats = {"readings": 0, "batches": 0, "steps": 0}

        # Which inputs affect which channel.
        self._inputs: dict[str, set[str]] = {}
        for c in config.circuits:
            self._inputs[c.entity_id] = {c.entity_id} | {e for e in (c.current_entity, c.voltage_entity) if e}
            if c.entity_id in self.plugs_by_parent:
                self._inputs[LEFTOVER_PREFIX + c.entity_id] = {c.entity_id, *self.plugs_by_parent[c.entity_id]}
        for p in config.plugs:
            self._inputs[p.entity_id] = {p.entity_id} | ({p.pf_entity} if p.pf_entity else set())
        if config.mains:
            self._inputs[REMAINDER] = {config.mains, *self.circuits}

    # ----------------------------------------------------------------- setup
    @property
    def watched_entities(self) -> set[str]:
        out: set[str] = set()
        for ins in self._inputs.values():
            out |= ins
        return out

    def channel_name(self, channel: str) -> str:
        if channel == REMAINDER:
            return "Unmonitored (mains minus circuits)"
        if channel.startswith(LEFTOVER_PREFIX):
            c = self.circuits.get(channel[len(LEFTOVER_PREFIX):])
            plugs = [self.plugs[p].name for p in self.plugs_by_parent.get(c.entity_id, [])] if c else []
            base = c.name if c else channel
            return f"{base} (without {', '.join(plugs)})" if plugs else base
        if channel in self.circuits:
            return self.circuits[channel].name
        if channel in self.plugs:
            return self.plugs[channel].name
        return channel

    def learning_channels(self) -> list[str]:
        """Channels whose steps are learned into signatures."""
        out = []
        for c in self.config.circuits:
            if c.appliance_type or not c.learn:
                continue
            if c.entity_id in self.plugs_by_parent and c.entity_id not in self.mismatch:
                out.append(LEFTOVER_PREFIX + c.entity_id)
            else:
                out.append(c.entity_id)
        out.extend(self.plugs)
        if self.config.mains:
            out.append(REMAINDER)
        return out

    def _detector(self, channel: str) -> StepDetector:
        det = self.detectors.get(channel)
        if det is None:
            if channel in self.plugs:
                params = self.config.plug_steps
            elif channel == REMAINDER or channel.startswith(LEFTOVER_PREFIX):
                params = self.config.virtual_steps
            else:
                params = self.config.circuit_steps
            det = self.detectors[channel] = StepDetector(channel, params)
        return det

    def _emit(self, kind: str, payload: dict[str, Any]) -> None:
        payload["replay"] = self.replaying
        for cb in list(self.listeners):
            cb(kind, payload)

    # --------------------------------------------------------------- ingest
    def ingest(self, entity_id: str, t: float, value: float | None) -> None:
        """Record one reading. ``None`` marks the sensor unavailable."""
        if self._batch_t is not None and t - self._batch_t > self.config.batch_gap_s:
            self._finalize()
        if value is None or (isinstance(value, float) and math.isnan(value)):
            self.latest.pop(entity_id, None)
            return
        self.stats["readings"] += 1
        if self._batch_t is None:
            self._batch_t = t
        self.latest[entity_id] = value
        self._changed.add(entity_id)

    def tick(self, now: float) -> None:
        """Let time pass: close a pending batch, settle steps, expire cycles."""
        if self._batch_t is not None and now - self._batch_t > self.config.batch_gap_s:
            self._finalize()
        self._advance(now)

    def flush(self) -> None:
        if self._batch_t is not None:
            self._finalize()

    def _advance(self, now: float) -> None:
        for det in self.detectors.values():
            for ev in det.advance(now):
                self._on_step(ev)
        for rd in self.runs.values():
            for rev in rd.advance(now):
                self._on_run(rd, rev)
        for ch in self.learner.expire(now):
            self._on_signature(ch)
        if self._last_tick is not None and not self.replaying:
            dt = max(0.0, now - self._last_tick)
            for app in self.appliances.values():
                if app.on:
                    app.energy_wh += app.power * dt / 3600.0
        self._last_tick = now if self._last_tick is None else max(self._last_tick, now)

    # ------------------------------------------------------------- batches
    def _q_circuit(self, c: CircuitConfig, p: float) -> float | None:
        if not (c.current_entity and c.voltage_entity):
            return None
        i = self.latest.get(c.current_entity)
        v = self.latest.get(c.voltage_entity)
        if i is None or v is None:
            return None
        s = v * i
        return math.sqrt(max(s * s - p * p, 0.0))

    def _q_plug(self, pl: PlugConfig, p: float) -> float | None:
        if not pl.pf_entity:
            return None
        pf = self.latest.get(pl.pf_entity)
        if pf is None:
            return None
        pf = pf / 100.0 if pf > 1.0 else pf
        if pf <= 0.05 or pf > 1.0:
            return None
        return p * math.tan(math.acos(pf))

    def _finalize(self) -> None:
        t = self._batch_t
        changed = self._changed
        self._batch_t = None
        self._changed = set()
        if t is None:
            return
        self.stats["batches"] += 1
        self._advance(t)
        lat = self.latest

        for eid, c in self.circuits.items():
            if not (self._inputs[eid] & changed) or eid not in lat:
                continue
            p = lat[eid]
            if eid in self.runs:
                for rev in self.runs[eid].update(t, p):
                    self._on_run(self.runs[eid], rev)
            if not c.appliance_type and (eid not in self.plugs_by_parent or eid in self.mismatch):
                self._feed(eid, t, p, self._q_circuit(c, p))

        for eid, pl in self.plugs.items():
            if self._inputs[eid] & changed and eid in lat:
                p = lat[eid]
                self._feed(eid, t, p, self._q_plug(pl, p))

        for cid, plug_ids in self.plugs_by_parent.items():
            ch = LEFTOVER_PREFIX + cid
            if not (self._inputs[ch] & changed):
                continue
            if cid not in lat:
                continue
            plug_sum = sum(lat.get(p, 0.0) for p in plug_ids)
            self._check_mismatch(cid, lat[cid], plug_sum)
            val = max(0.0, lat[cid] - plug_sum)
            self.virtual[ch] = val
            if cid not in self.mismatch and not self.circuits[cid].appliance_type:
                self._feed(ch, t, val, None)

        if self.config.mains and self._inputs[REMAINDER] & changed:
            mains = lat.get(self.config.mains)
            if mains is not None and all(c in lat for c in self.circuits):
                val = max(0.0, mains - sum(lat[c] for c in self.circuits))
                self.virtual[REMAINDER] = val
                self._feed(REMAINDER, t, val, None)

    def _check_mismatch(self, circuit: str, circuit_p: float, plug_sum: float) -> None:
        if circuit in self.mismatch:
            return
        counts = self._mismatch_n.setdefault(circuit, [0, 0])
        counts[0] += 1
        if plug_sum > circuit_p + self.config.mismatch_margin_w:
            counts[1] += 1
        if counts[0] >= self.config.mismatch_min_samples:
            if counts[1] / counts[0] >= self.config.mismatch_ratio:
                self.mismatch.add(circuit)
                self._learning = None
                self.detectors.pop(LEFTOVER_PREFIX + circuit, None)
                self._emit(
                    "plug_mismatch",
                    {
                        "circuit": circuit,
                        "circuit_name": self.circuits[circuit].name,
                        "plugs": [self.plugs[p].name for p in self.plugs_by_parent[circuit]],
                    },
                )
            self._mismatch_n[circuit] = [0, 0]

    def _feed(self, channel: str, t: float, p: float, q: float | None) -> None:
        for ev in self._detector(channel).update(t, p, q):
            self._on_step(ev)

    # -------------------------------------------------------------- events
    def _on_step(self, ev: StepEvent) -> None:
        self.stats["steps"] += 1
        self.recent_steps.append(ev)
        self._emit("step", {"event": ev})
        if self._learning is None:
            self._learning = set(self.learning_channels())
        if ev.channel not in self._learning:
            return
        for ch in self.learner.process(ev):
            self._on_signature(ch)

    def _on_run(self, rd: RunDetector, rev: RunEvent) -> None:
        self._emit("run", {"event": rev, "name": self.circuits[rd.channel].name, "type": rd.appliance_type})

    def _on_signature(self, ch: SignatureChange) -> None:
        self._emit("signature", {"signature": ch.sig, "on": ch.on, "t": ch.t})
        for app in self.appliances.values():
            if ch.sig.id in app.signatures:
                self._refresh_appliance(app, ch.t)

    def _refresh_appliance(self, app: Appliance, t: float) -> None:
        sigs = [self.learner.signatures[s] for s in app.signatures if s in self.learner.signatures]
        on_sigs = [s for s in sigs if s.is_on]
        was_on = app.on
        app.on = bool(on_sigs)
        app.power = round(sum(s.power for s in on_sigs), 1)
        if app.on and not was_on:
            app.last_on = t
        elif was_on and not app.on:
            app.last_off = t
        self._emit("appliance", {"appliance": app, "on": app.on, "power": app.power, "t": t})

    # ---------------------------------------------------------- candidates
    def pending_candidates(self) -> list[dict]:
        """Signature groups ready to be named, most active first."""
        named = {s for a in self.appliances.values() for s in a.signatures}
        out = []
        for group in self.learner.groups():
            if group & named:
                self._adopt(group, named)
                continue
            if group & self.ignored:
                continue
            sigs = [self.learner.signatures[s] for s in group]
            if not any(self.learner.is_candidate(s) for s in sigs):
                continue
            sigs.sort(key=lambda s: s.n_cycles, reverse=True)
            lead = sigs[0]
            out.append(
                {
                    "id": lead.id,
                    "signatures": [s.id for s in sigs],
                    "channels": [self.channel_name(s.channel) for s in sigs],
                    "power_w": round(sum(s.power for s in sigs), 1),
                    "cycles": lead.n_cycles,
                    "median_duration_s": lead.median_duration,
                    "median_period_s": lead.median_period,
                    "spike_w": round(lead.spike, 1),
                    "suggested_name": self.suggest_name(lead),
                    "detail": [s.summary() for s in sigs],
                }
            )
        out.sort(key=lambda c: c["cycles"], reverse=True)
        return out

    def _adopt(self, group: set[str], named: set[str]) -> None:
        """A named appliance's signature got linked to new ones: add them."""
        owners = [a for a in self.appliances.values() if a.signatures & group]
        if len(owners) != 1:
            return
        new = group - named - self.ignored
        if new:
            owners[0].signatures |= new
            self.learner.protected |= new

    def suggest_name(self, sig: Signature) -> str | None:
        if sig.channel in self.plugs:
            return self.plugs[sig.channel].name
        return None

    def name_candidate(self, signature_ids: list[str], name: str, appliance_id: str | None = None) -> Appliance:
        sids = {s for s in signature_ids if s in self.learner.signatures}
        if not sids:
            raise KeyError("unknown signatures")
        app_id = appliance_id or min(sids).replace("#", "_").replace(":", "_").replace(".", "_")
        app = Appliance(id=app_id, name=name, signatures=sids)
        self.appliances[app_id] = app
        self.learner.protected |= sids
        self.ignored -= sids
        if self._last_tick is not None:
            self._refresh_appliance(app, self._last_tick)
        return app

    def ignore_candidate(self, signature_ids: list[str]) -> None:
        self.ignored |= {s for s in signature_ids if s in self.learner.signatures}

    def remove_appliance(self, appliance_id: str) -> None:
        app = self.appliances.pop(appliance_id, None)
        if app:
            self.learner.protected -= app.signatures

    # -------------------------------------------------------- persistence
    def to_dict(self) -> dict:
        return {
            "learner": self.learner.to_dict(),
            "appliances": [a.to_dict() for a in self.appliances.values()],
            "ignored": sorted(self.ignored),
            "mismatch": sorted(self.mismatch),
            "runs": {k: v.to_dict() for k, v in self.runs.items()},
        }

    def load(self, data: dict | None) -> None:
        if not data:
            return
        self.learner.load(data.get("learner", {}))
        for d in data.get("appliances", []):
            app = Appliance.from_dict(d)
            self.appliances[app.id] = app
            self.learner.protected |= app.signatures
        self.ignored = set(data.get("ignored", []))
        self.mismatch = {m for m in data.get("mismatch", []) if m in self.circuits}
        self._learning = None
        for k, v in data.get("runs", {}).items():
            if k in self.runs:
                self.runs[k].load(v)

    def diagnostics(self) -> dict:
        return {
            "stats": dict(self.stats),
            "learning_channels": self.learning_channels(),
            "mismatch": sorted(self.mismatch),
            "virtual": {k: round(v, 1) for k, v in self.virtual.items()},
            "signatures": [
                s.summary() | {"channel_name": self.channel_name(s.channel), "linked": sorted(self.learner.linked(s))}
                for s in sorted(self.learner.signatures.values(), key=lambda s: -s.n_cycles)
            ],
            "appliances": [a.to_dict() | {"on": a.on, "power": a.power} for a in self.appliances.values()],
            "runs": {
                k: {"state": v.state.value, "last_run": v.last_run} for k, v in self.runs.items()
            },
            "recent_steps": [e.as_dict() for e in list(self.recent_steps)[-100:]],
        }
