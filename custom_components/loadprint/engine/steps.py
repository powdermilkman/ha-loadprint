"""Step-change detection for a single power channel.

The detector treats the incoming readings as sample-and-hold: a value stays in
force until the next reading arrives. This matters because the circuit monitor
only republishes a circuit when its value changes (a circuit sitting at 0 W
can go silent for hours), so "the value held for 4 s" is evidence of a stable
level even when no new reading arrived. Call :meth:`StepDetector.advance` (or
feed any reading) to let time pass.

A *step* is a change from one stable level to another. Each step records the
size of the jump, the highest reading seen while the power was moving (a
start-up spike, when the 2 s sampling catches it), how long the change took,
and the change in reactive power when it is known.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field


@dataclass(slots=True)
class StepEvent:
    """A change between two stable power levels on one channel."""

    channel: str
    t: float
    t_settled: float
    before: float
    after: float
    delta: float
    peak: float
    spike: float
    dq: float | None = None

    @property
    def is_on(self) -> bool:
        return self.delta > 0

    @property
    def magnitude(self) -> float:
        return abs(self.delta)

    def as_dict(self) -> dict:
        return asdict(self)


@dataclass(slots=True)
class StepParams:
    """Tuning for :class:`StepDetector`."""

    min_step: float = 15.0
    abs_tol: float = 6.0
    rel_tol: float = 0.03
    settle_s: float = 4.0
    max_transition_s: float = 90.0
    level_alpha: float = 0.1


@dataclass(slots=True)
class _Transition:
    t0: float
    before: float
    before_q: float | None
    max_p: float
    min_p: float
    run: list[tuple[float, float, float | None]] = field(default_factory=list)


class StepDetector:
    """Detect step changes in one channel's power readings."""

    def __init__(self, channel: str, params: StepParams | None = None) -> None:
        self.channel = channel
        self.params = params or StepParams()
        self.level: float | None = None
        self.level_q: float | None = None
        self._trans: _Transition | None = None
        self.last_t: float | None = None
        self.last_p: float | None = None

    # ------------------------------------------------------------------ helpers
    def _tol(self, level: float) -> float:
        return max(self.params.abs_tol, self.params.rel_tol * abs(level))

    @property
    def in_transition(self) -> bool:
        return self._trans is not None

    @staticmethod
    def _run_mean(run: list[tuple[float, float, float | None]]) -> float:
        return sum(s[1] for s in run) / len(run)

    @staticmethod
    def _run_q(run: list[tuple[float, float, float | None]]) -> float | None:
        qs = [s[2] for s in run if s[2] is not None]
        return sum(qs) / len(qs) if qs else None

    # -------------------------------------------------------------- public API
    def update(self, t: float, p: float, q: float | None = None) -> list[StepEvent]:
        """Feed one reading. Returns the steps completed by it (0 or 1, rarely 2)."""
        if self.last_t is not None and t < self.last_t:
            # Out-of-order reading: ignore rather than corrupt the timeline.
            return []
        events = self.advance(t)
        self._sample(t, p, q, events)
        self.last_t = t
        self.last_p = p
        return events

    def advance(self, now: float) -> list[StepEvent]:
        """Let time pass with the last reading held. May complete a step."""
        trans = self._trans
        if trans is None or not trans.run:
            return []
        events: list[StepEvent] = []
        run = trans.run
        if now - run[0][0] >= self.params.settle_s:
            self._settle(run[0][0], now, events)
        elif now - trans.t0 > self.params.max_transition_s:
            # A load that never settles (variable speed, ramping). Follow it.
            self.level = self.last_p
            self.level_q = run[-1][2]
            self._trans = None
        return events

    # ---------------------------------------------------------------- internals
    def _sample(self, t: float, p: float, q: float | None, events: list[StepEvent]) -> None:
        if self.level is None:
            self.level = p
            self.level_q = q
            return
        trans = self._trans
        if trans is None:
            if abs(p - self.level) <= self._tol(self.level):
                a = self.params.level_alpha
                self.level += a * (p - self.level)
                if q is not None:
                    self.level_q = q if self.level_q is None else self.level_q + a * (q - self.level_q)
                return
            self._trans = _Transition(
                t0=t, before=self.level, before_q=self.level_q, max_p=p, min_p=p, run=[(t, p, q)]
            )
            return
        trans.max_p = max(trans.max_p, p)
        trans.min_p = min(trans.min_p, p)
        mean = self._run_mean(trans.run)
        if abs(p - mean) <= self._tol(mean):
            trans.run.append((t, p, q))
        else:
            trans.run = [(t, p, q)]

    def _settle(self, t_run: float, now: float, events: list[StepEvent]) -> None:
        trans = self._trans
        assert trans is not None
        after = self._run_mean(trans.run)
        after_q = self._run_q(trans.run)
        before = trans.before
        delta = after - before
        self._trans = None
        self.level = after
        self.level_q = after_q
        if abs(delta) < max(self.params.min_step, self._tol(before)):
            return
        if delta > 0:
            peak = trans.max_p
            spike = max(0.0, peak - after - self._tol(after))
        else:
            peak = trans.min_p
            spike = 0.0
        dq = None
        if after_q is not None and trans.before_q is not None:
            dq = after_q - trans.before_q
        events.append(
            StepEvent(
                channel=self.channel,
                t=trans.t0,
                t_settled=t_run,
                before=round(before, 2),
                after=round(after, 2),
                delta=round(delta, 2),
                peak=round(peak, 2),
                spike=round(spike, 2),
                dq=None if dq is None else round(dq, 2),
            )
        )
