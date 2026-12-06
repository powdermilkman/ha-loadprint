"""Learning appliances from step events.

Per channel, every "on" step is assigned to the nearest existing signature
(cluster) or starts a new one. The match uses the size of the jump and, when
it is known, the change in reactive power, so a 60 W fridge (motor) and a
60 W bank of LED lights can be told apart. Each "off" step is paired with the
open signature it best matches, which closes a *cycle* and teaches the
signature its typical run time, the energy of a cycle, and how often it
repeats.

Across channels, signatures whose "on" steps keep happening together (within
``link_window_s``) are linked into one appliance, for example an electric
furnace's heating element and its blower on another circuit.
"""

from __future__ import annotations

import statistics
from collections import deque
from dataclasses import dataclass, field

from .steps import StepEvent

MAX_HISTORY = 60


@dataclass(slots=True)
class LearnParams:
    match_rel: float = 0.12
    match_abs: float = 10.0
    q_rel: float = 0.25
    q_abs: float = 15.0
    off_slack: float = 1.4
    min_cycles: int = 6
    clean_ratio: float = 0.6
    pair_ratio: float = 0.5
    min_power: float = 20.0
    link_window_s: float = 20.0
    link_min: int = 5
    link_ratio: float = 0.6
    max_clusters_per_channel: int = 40


@dataclass(slots=True)
class Signature:
    """A repeated on/off pattern on one channel: a candidate appliance."""

    id: str
    channel: str
    power: float
    q: float | None = None
    spike: float = 0.0
    n_on: int = 0
    n_cycles: int = 0
    n_clean: int = 0
    first_seen: float = 0.0
    last_seen: float = 0.0
    durations: deque = field(default_factory=lambda: deque(maxlen=MAX_HISTORY))
    starts: deque = field(default_factory=lambda: deque(maxlen=MAX_HISTORY))
    energies: deque = field(default_factory=lambda: deque(maxlen=MAX_HISTORY))
    co: dict[str, int] = field(default_factory=dict)
    # Live state (not persisted)
    open_since: float | None = None
    open_power: float = 0.0
    open_before: float = 0.0

    # ------------------------------------------------------------- statistics
    @property
    def median_duration(self) -> float | None:
        return statistics.median(self.durations) if self.durations else None

    @property
    def median_period(self) -> float | None:
        if len(self.starts) < 3:
            return None
        s = list(self.starts)
        gaps = [b - a for a, b in zip(s, s[1:]) if 0 < b - a < 6 * 3600]
        return statistics.median(gaps) if len(gaps) >= 2 else None

    @property
    def median_energy_wh(self) -> float | None:
        return statistics.median(self.energies) if self.energies else None

    @property
    def is_on(self) -> bool:
        return self.open_since is not None

    def summary(self) -> dict:
        return {
            "id": self.id,
            "channel": self.channel,
            "power_w": round(self.power, 1),
            "reactive_var": None if self.q is None else round(self.q, 1),
            "spike_w": round(self.spike, 1),
            "on_events": self.n_on,
            "cycles": self.n_cycles,
            "clean_cycles": self.n_clean,
            "median_duration_s": _r(self.median_duration),
            "median_period_s": _r(self.median_period),
            "median_energy_wh": _r(self.median_energy_wh),
            "first_seen": self.first_seen,
            "last_seen": self.last_seen,
            "on": self.is_on,
        }

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "channel": self.channel,
            "power": self.power,
            "q": self.q,
            "spike": self.spike,
            "n_on": self.n_on,
            "n_cycles": self.n_cycles,
            "n_clean": self.n_clean,
            "first_seen": self.first_seen,
            "last_seen": self.last_seen,
            "durations": list(self.durations),
            "starts": list(self.starts),
            "energies": list(self.energies),
            "co": dict(self.co),
        }

    @classmethod
    def from_dict(cls, d: dict) -> Signature:
        sig = cls(id=d["id"], channel=d["channel"], power=d["power"])
        sig.q = d.get("q")
        sig.spike = d.get("spike", 0.0)
        sig.n_on = d.get("n_on", 0)
        sig.n_cycles = d.get("n_cycles", 0)
        sig.n_clean = d.get("n_clean", 0)
        sig.first_seen = d.get("first_seen", 0.0)
        sig.last_seen = d.get("last_seen", 0.0)
        sig.durations.extend(d.get("durations", []))
        sig.starts.extend(d.get("starts", []))
        sig.energies.extend(d.get("energies", []))
        sig.co = dict(d.get("co", {}))
        return sig


def _r(v: float | None) -> float | None:
    return None if v is None else round(v, 1)


@dataclass(slots=True)
class SignatureChange:
    sig: Signature
    on: bool
    t: float


class Learner:
    """Holds every channel's signatures and the links between them."""

    def __init__(self, params: LearnParams | None = None) -> None:
        self.params = params or LearnParams()
        self.signatures: dict[str, Signature] = {}
        self._seq: dict[str, int] = {}
        self._recent_on: deque[tuple[float, str]] = deque()
        # Signatures that belong to a named appliance; never pruned.
        self.protected: set[str] = set()

    # ---------------------------------------------------------------- matching
    def _distance(self, sig: Signature, magnitude: float, dq: float | None, slack: float = 1.0) -> float:
        p = self.params
        d = abs(magnitude - sig.power) / ((p.match_rel * sig.power + p.match_abs) * slack)
        if dq is not None and sig.q is not None:
            dq_d = abs(abs(dq) - sig.q) / ((p.q_rel * sig.power + p.q_abs) * slack)
            d = max(d, dq_d)
        return d

    def channel_signatures(self, channel: str) -> list[Signature]:
        return [s for s in self.signatures.values() if s.channel == channel]

    def _new_signature(self, ev: StepEvent) -> Signature:
        n = self._seq.get(ev.channel, 0) + 1
        self._seq[ev.channel] = n
        sig = Signature(
            id=f"{ev.channel}#{n}",
            channel=ev.channel,
            power=ev.magnitude,
            q=None if ev.dq is None else abs(ev.dq),
            spike=ev.spike,
            first_seen=ev.t,
        )
        self.signatures[sig.id] = sig
        self._prune(ev.channel)
        return sig

    def _prune(self, channel: str) -> None:
        sigs = self.channel_signatures(channel)
        excess = len(sigs) - self.params.max_clusters_per_channel
        if excess <= 0:
            return
        sigs.sort(key=lambda s: (s.n_cycles, s.last_seen))
        for s in sigs[:excess]:
            if not s.is_on and s.id not in self.protected:
                self.signatures.pop(s.id, None)

    # --------------------------------------------------------------- ingestion
    def process(self, ev: StepEvent) -> list[SignatureChange]:
        """Learn from one step. Returns the signatures that switched on or off."""
        if ev.magnitude < self.params.min_power:
            return []
        if ev.is_on:
            return self._on(ev)
        return self._off(ev)

    def _on(self, ev: StepEvent) -> list[SignatureChange]:
        changes: list[SignatureChange] = []
        best, best_d = None, 1.0
        for sig in self.channel_signatures(ev.channel):
            d = self._distance(sig, ev.magnitude, ev.dq)
            if d <= best_d:
                best, best_d = sig, d
        sig = best or self._new_signature(ev)
        w = 1.0 / min(sig.n_on + 1, 30)
        sig.power += w * (ev.magnitude - sig.power)
        if ev.dq is not None:
            sig.q = abs(ev.dq) if sig.q is None else sig.q + w * (abs(ev.dq) - sig.q)
        sig.spike += w * (ev.spike - sig.spike)
        sig.n_on += 1
        sig.last_seen = ev.t
        sig.starts.append(ev.t)
        if sig.is_on:
            # Missed the off step; restart the cycle.
            changes.append(SignatureChange(sig, False, ev.t))
        sig.open_since = ev.t
        sig.open_power = ev.magnitude
        sig.open_before = ev.before
        changes.append(SignatureChange(sig, True, ev.t))
        self._co_occurrence(ev.t, sig)
        return changes

    def _off(self, ev: StepEvent) -> list[SignatureChange]:
        best, best_d = None, 1.0
        for sig in self.channel_signatures(ev.channel):
            if not sig.is_on:
                continue
            d = self._distance(sig, ev.magnitude, ev.dq, slack=self.params.off_slack)
            if d <= best_d:
                best, best_d = sig, d
        if best is None:
            return []
        duration = ev.t - (best.open_since or ev.t)
        best.durations.append(round(duration, 1))
        best.energies.append(round(best.power * duration / 3600.0, 2))
        best.n_cycles += 1
        # A clean cycle returns the channel to where it was before the on step,
        # which a real appliance does and a wandering variable load rarely does.
        if abs(ev.after - best.open_before) <= max(12.0, 0.12 * best.power):
            best.n_clean += 1
        best.last_seen = ev.t
        best.open_since = None
        return [SignatureChange(best, False, ev.t)]

    def expire(self, now: float) -> list[SignatureChange]:
        """Close signatures that have been on far longer than they ever run."""
        changes = []
        for sig in self.signatures.values():
            if sig.open_since is None:
                continue
            med = sig.median_duration
            limit = max(3 * med, med + 600) if med is not None and len(sig.durations) >= 3 else 12 * 3600
            if now - sig.open_since > limit:
                sig.open_since = None
                changes.append(SignatureChange(sig, False, now))
        return changes

    # ------------------------------------------------------------ cross links
    def _co_occurrence(self, t: float, sig: Signature) -> None:
        win = self.params.link_window_s
        while self._recent_on and t - self._recent_on[0][0] > win:
            self._recent_on.popleft()
        seen: set[str] = set()
        for t2, other_id in self._recent_on:
            other = self.signatures.get(other_id)
            if other is None or other.channel == sig.channel or other_id in seen:
                continue
            seen.add(other_id)
            sig.co[other_id] = sig.co.get(other_id, 0) + 1
            other.co[sig.id] = other.co.get(sig.id, 0) + 1
        self._recent_on.append((t, sig.id))

    def linked(self, sig: Signature) -> set[str]:
        p = self.params
        out = set()
        for other_id, n in sig.co.items():
            other = self.signatures.get(other_id)
            if other is None or n < p.link_min:
                continue
            if n / max(sig.n_on, 1) >= p.link_ratio and n / max(other.n_on, 1) >= p.link_ratio:
                out.add(other_id)
        return out

    def groups(self) -> list[set[str]]:
        """Union-find over cross-channel links."""
        parent: dict[str, str] = {sid: sid for sid in self.signatures}

        def find(x: str) -> str:
            while parent[x] != x:
                parent[x] = parent[parent[x]]
                x = parent[x]
            return x

        for sig in self.signatures.values():
            for other in self.linked(sig):
                a, b = find(sig.id), find(other)
                if a != b:
                    parent[a] = b
        out: dict[str, set[str]] = {}
        for sid in self.signatures:
            out.setdefault(find(sid), set()).add(sid)
        return list(out.values())

    def is_candidate(self, sig: Signature) -> bool:
        p = self.params
        return (
            sig.n_clean >= p.min_cycles
            and sig.n_clean >= p.clean_ratio * sig.n_cycles
            and sig.n_cycles >= p.pair_ratio * sig.n_on
            and sig.power >= p.min_power
        )

    # ------------------------------------------------------------- persistence
    def to_dict(self) -> dict:
        return {"seq": dict(self._seq), "signatures": [s.to_dict() for s in self.signatures.values()]}

    def load(self, data: dict) -> None:
        self._seq = dict(data.get("seq", {}))
        for d in data.get("signatures", []):
            sig = Signature.from_dict(d)
            self.signatures[sig.id] = sig
