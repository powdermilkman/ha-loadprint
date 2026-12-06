"""Run and "finished" detection for circuits that feed one appliance.

A washer, dryer, dishwasher, range, EV charger or water heater on its own
circuit does not need learning: the circuit's power *is* the appliance. A run
starts when the power stays above ``on_w`` for ``on_delay_s`` and ends when it
stays below ``off_w`` for ``finish_delay_s`` (long enough to ride through a
washer's soak or a dishwasher's drying pause). Runs shorter than ``min_run_s``
are dropped as blips, such as a dryer's anti-wrinkle tumble.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum


class RunState(StrEnum):
    IDLE = "idle"
    RUNNING = "running"
    FINISHED = "finished"


@dataclass(slots=True, frozen=True)
class RunProfile:
    on_w: float
    off_w: float
    on_delay_s: float
    finish_delay_s: float
    min_run_s: float
    finished_hold_s: float = 3600.0


PROFILES: dict[str, RunProfile] = {
    "washer": RunProfile(on_w=8, off_w=4, on_delay_s=10, finish_delay_s=240, min_run_s=600),
    "dryer": RunProfile(on_w=150, off_w=30, on_delay_s=10, finish_delay_s=120, min_run_s=600),
    "dishwasher": RunProfile(on_w=15, off_w=5, on_delay_s=10, finish_delay_s=900, min_run_s=1200),
    "range": RunProfile(on_w=100, off_w=30, on_delay_s=5, finish_delay_s=600, min_run_s=60),
    "ev_charger": RunProfile(on_w=800, off_w=150, on_delay_s=30, finish_delay_s=300, min_run_s=300),
    "water_heater": RunProfile(on_w=800, off_w=100, on_delay_s=10, finish_delay_s=60, min_run_s=60),
    "generic": RunProfile(on_w=20, off_w=8, on_delay_s=10, finish_delay_s=120, min_run_s=120),
}

APPLIANCE_TYPES = tuple(PROFILES)


@dataclass(slots=True)
class RunEvent:
    channel: str
    kind: str  # "started" or "finished"
    t: float
    run_start: float
    duration_s: float = 0.0
    energy_wh: float = 0.0
    peak_w: float = 0.0


class RunDetector:
    """Follow the runs of a single appliance from its circuit power."""

    def __init__(self, channel: str, appliance_type: str, profile: RunProfile | None = None) -> None:
        self.channel = channel
        self.appliance_type = appliance_type
        self.profile = profile or PROFILES.get(appliance_type, PROFILES["generic"])
        self.state = RunState.IDLE
        self.run_start: float | None = None
        self.finished_at: float | None = None
        self.last_run: dict | None = None
        self._above_since: float | None = None
        self._below_since: float | None = None
        self._energy_wh = 0.0
        self._peak = 0.0
        self._last_t: float | None = None
        self._last_p: float = 0.0

    def update(self, t: float, p: float) -> list[RunEvent]:
        if self._last_t is not None and t < self._last_t:
            return []
        events = self.advance(t)
        self._last_t = t
        self._last_p = p
        self._observe(t, p, events)
        return events

    def advance(self, now: float) -> list[RunEvent]:
        events: list[RunEvent] = []
        if self._last_t is None:
            return events
        if self.state is RunState.RUNNING:
            dt = max(0.0, now - self._last_t)
            self._energy_wh += self._last_p * dt / 3600.0
            self._last_t = now
        else:
            self._last_t = max(self._last_t, now)
        self._check_timers(now, events)
        return events

    @property
    def current_run_energy_wh(self) -> float:
        return self._energy_wh if self.state is RunState.RUNNING else 0.0

    # ---------------------------------------------------------------- internals
    def _observe(self, t: float, p: float, events: list[RunEvent]) -> None:
        prof = self.profile
        if self.state is RunState.RUNNING:
            self._peak = max(self._peak, p)
            if p <= prof.off_w:
                if self._below_since is None:
                    self._below_since = t
            else:
                self._below_since = None
        else:
            if p >= prof.on_w:
                if self._above_since is None:
                    self._above_since = t
            else:
                self._above_since = None
        self._check_timers(t, events)

    def _check_timers(self, now: float, events: list[RunEvent]) -> None:
        prof = self.profile
        if self.state is not RunState.RUNNING:
            if self._above_since is not None and now - self._above_since >= prof.on_delay_s:
                self.state = RunState.RUNNING
                self.run_start = self._above_since
                self._above_since = None
                self._below_since = None
                self._energy_wh = 0.0
                self._peak = self._last_p
                events.append(RunEvent(self.channel, "started", now, self.run_start))
            elif (
                self.state is RunState.FINISHED
                and self.finished_at is not None
                and now - self.finished_at >= prof.finished_hold_s
            ):
                self.state = RunState.IDLE
                events.append(RunEvent(self.channel, "idle", now, self.finished_at))
            return
        if self._below_since is not None and now - self._below_since >= prof.finish_delay_s:
            assert self.run_start is not None
            duration = self._below_since - self.run_start
            run_start = self.run_start
            self.run_start = None
            self._below_since = None
            if duration >= prof.min_run_s:
                self.state = RunState.FINISHED
                self.finished_at = now
                self.last_run = {
                    "start": run_start,
                    "duration_s": round(duration, 1),
                    "energy_wh": round(self._energy_wh, 1),
                    "peak_w": round(self._peak, 1),
                }
                events.append(
                    RunEvent(
                        self.channel,
                        "finished",
                        now,
                        run_start,
                        duration_s=round(duration, 1),
                        energy_wh=round(self._energy_wh, 1),
                        peak_w=round(self._peak, 1),
                    )
                )
            else:
                self.state = RunState.IDLE if self.last_run is None or self.finished_at is None else (
                    RunState.FINISHED
                    if now - self.finished_at < prof.finished_hold_s
                    else RunState.IDLE
                )
                # A short blip is not a run. Report it so the "running" sensor clears.
                events.append(RunEvent(self.channel, "cancelled", now, run_start, duration_s=round(duration, 1)))

    # ------------------------------------------------------------- persistence
    def to_dict(self) -> dict:
        return {"last_run": self.last_run, "finished_at": self.finished_at}

    def load(self, data: dict) -> None:
        self.last_run = data.get("last_run")
        self.finished_at = data.get("finished_at")
