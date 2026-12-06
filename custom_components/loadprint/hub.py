"""Connects the engine to Home Assistant."""

from __future__ import annotations

import heapq
import logging
from collections import deque
from datetime import datetime, timedelta
from typing import Any, Callable

from homeassistant.components.recorder import get_instance, history
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EVENT_HOMEASSISTANT_STOP, STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import CALLBACK_TYPE, Event, EventStateChangedData, HomeAssistant, State, callback
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.event import async_track_state_change_event, async_track_time_interval
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .const import (
    CANDIDATE_REFRESH_S,
    CONF_APPLIANCES,
    CONF_CIRCUITS,
    CONF_MAINS,
    CONF_NAMES,
    CONF_NO_LEARN,
    CONF_PLUG_PARENTS,
    CONF_PLUGS,
    CONF_SEED_DAYS,
    DEFAULT_SEED_DAYS,
    DOMAIN,
    EVENT_FINISHED,
    EVENT_STARTED,
    MAX_OPEN_CANDIDATES,
    SAVE_INTERVAL_S,
    STORAGE_VERSION,
    TICK_INTERVAL_S,
    signal_new_appliance,
    signal_update,
)
from .discovery import friendly_name, plug_pf_entity, sibling
from .engine import REMAINDER, Appliance, CircuitConfig, Engine, EngineConfig, PlugConfig, RunState

_LOGGER = logging.getLogger(__name__)

SEED_CHUNK = timedelta(hours=2)


def parse_state(state: State | None) -> float | None:
    if state is None or state.state in (STATE_UNKNOWN, STATE_UNAVAILABLE, ""):
        return None
    try:
        return float(state.state)
    except (TypeError, ValueError):
        return None


def build_engine_config(hass: HomeAssistant, conf: dict[str, Any]) -> EngineConfig:
    names = conf.get(CONF_NAMES, {})
    appliances = conf.get(CONF_APPLIANCES, {})
    no_learn = set(conf.get(CONF_NO_LEARN, []))
    circuits = [
        CircuitConfig(
            entity_id=eid,
            name=friendly_name(hass, eid, names),
            current_entity=sibling(hass, eid, "_current"),
            voltage_entity=sibling(hass, eid, "_voltage"),
            appliance_type=appliances.get(eid),
            learn=eid not in no_learn,
        )
        for eid in conf.get(CONF_CIRCUITS, [])
    ]
    parents = conf.get(CONF_PLUG_PARENTS, {})
    plugs = [
        PlugConfig(
            entity_id=eid,
            name=friendly_name(hass, eid, names),
            parent=parents.get(eid),
            pf_entity=plug_pf_entity(hass, eid),
        )
        for eid in conf.get(CONF_PLUGS, [])
    ]
    return EngineConfig(mains=conf.get(CONF_MAINS) or None, circuits=circuits, plugs=plugs)


class LoadprintHub:
    """Owns the engine, feeds it live states and turns its events into HA things."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        self.hass = hass
        self.entry = entry
        self.conf = {**entry.data, **entry.options}
        self.engine = Engine(build_engine_config(hass, self.conf))
        self.store: Store = Store(hass, STORAGE_VERSION, f"{DOMAIN}.{entry.entry_id}")
        self.seeded = False
        self.seeding = False
        self.seed_progress = 0.0
        self.seed_error: str | None = None
        self.candidates: dict[str, dict] = {}
        self._buffer: list[tuple[str, float, float | None]] = []
        self._unsubs: list[CALLBACK_TYPE] = []
        # For the live view: recent on/off events and per-minute mains means
        # (the low end of a day of those is the "always on" baseline).
        self.events: deque[dict] = deque(maxlen=200)
        self.minute_means: deque[float] = deque(maxlen=1440)
        self._minute: tuple[int, float, int] | None = None
        self.engine.listeners.append(self._on_engine_event)

    # ------------------------------------------------------------- lifecycle
    async def async_load(self) -> None:
        data = await self.store.async_load() or {}
        self.engine.load(data.get("engine"))
        self.seeded = data.get("seeded", False)
        self.minute_means.extend(data.get("minute_means", []))
        self.events.extend(data.get("events", []))

    async def async_start(self) -> None:
        watched = sorted(self.engine.watched_entities)
        seed_days = int(self.conf.get(CONF_SEED_DAYS, DEFAULT_SEED_DAYS))
        must_seed = not self.seeded and seed_days > 0
        if must_seed:
            self.seeding = True
        else:
            now = dt_util.utcnow().timestamp()
            for eid in watched:
                st = self.hass.states.get(eid)
                if st is not None:
                    self.engine.ingest(eid, min(st.last_updated.timestamp(), now), parse_state(st))
            self.engine.flush()

        self._unsubs.append(async_track_state_change_event(self.hass, watched, self._on_state))
        self._unsubs.append(
            async_track_time_interval(self.hass, self._on_tick, timedelta(seconds=TICK_INTERVAL_S))
        )
        self._unsubs.append(
            async_track_time_interval(self.hass, self._on_save_timer, timedelta(seconds=SAVE_INTERVAL_S))
        )
        self._unsubs.append(
            async_track_time_interval(
                self.hass, self._on_candidate_timer, timedelta(seconds=CANDIDATE_REFRESH_S)
            )
        )
        self._unsubs.append(self.hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, self._on_stop))
        if must_seed:
            self.entry.async_create_background_task(
                self.hass, self._async_seed(seed_days), f"{DOMAIN}_seed"
            )
        else:
            self.async_refresh_candidates()

    async def async_stop(self) -> None:
        for unsub in self._unsubs:
            unsub()
        self._unsubs.clear()
        if not self.seeding:
            await self.async_save()

    async def _on_stop(self, _event: Event) -> None:
        if not self.seeding:
            await self.async_save()

    async def async_save(self) -> None:
        await self.store.async_save(
            {
                "engine": self.engine.to_dict(),
                "seeded": self.seeded,
                "minute_means": list(self.minute_means),
                "events": list(self.events),
            }
        )

    async def async_reset(self, reseed: bool = True) -> None:
        """Forget everything learned (named appliances included) and start over."""
        await self.store.async_save({"engine": None, "seeded": not reseed})
        await self.hass.config_entries.async_reload(self.entry.entry_id)

    # ----------------------------------------------------------------- live
    @callback
    def _on_state(self, event: Event[EventStateChangedData]) -> None:
        new = event.data["new_state"]
        if new is None:
            return
        item = (new.entity_id, new.last_updated.timestamp(), parse_state(new))
        if self.seeding:
            self._buffer.append(item)
        else:
            self.engine.ingest(*item)

    @callback
    def _on_tick(self, now: datetime) -> None:
        if self.seeding:
            return
        self.engine.tick(now.timestamp())
        self._track_mains(now.timestamp())

    async def _on_save_timer(self, _now: datetime) -> None:
        if not self.seeding:
            await self.async_save()

    @callback
    def _on_candidate_timer(self, _now: datetime) -> None:
        if not self.seeding:
            self.async_refresh_candidates()

    # ------------------------------------------------------------- seeding
    def _fetch(self, start: datetime, end: datetime, entity_ids: list[str], first: bool) -> list:
        rows: list[list[tuple[float, str, float | None]]] = []
        for eid in entity_ids:
            states = history.state_changes_during_period(
                self.hass, start, end, entity_id=eid, no_attributes=True, include_start_time_state=first
            ).get(eid, [])
            rows.append([(s.last_updated.timestamp(), eid, parse_state(s)) for s in states])
        return list(heapq.merge(*rows))

    def _replay(self, rows: list[tuple[float, str, float | None]]) -> None:
        eng = self.engine
        for t, eid, value in rows:
            eng.ingest(eid, t, value)
        if rows:
            eng.tick(rows[-1][0])

    async def _async_seed(self, days: int) -> None:
        end = dt_util.utcnow()
        start = end - timedelta(days=days)
        entity_ids = sorted(self.engine.watched_entities)
        recorder = get_instance(self.hass)
        total = (end - start).total_seconds()
        _LOGGER.info("Seeding from %s days of recorder history", days)
        self.engine.replaying = True
        cur, first = start, True
        try:
            while cur < end:
                nxt = min(cur + SEED_CHUNK, end)
                rows = await recorder.async_add_executor_job(self._fetch, cur, nxt, entity_ids, first)
                await self.hass.async_add_executor_job(self._replay, rows)
                first = False
                cur = nxt
                self.seed_progress = round(100 * (cur - start).total_seconds() / total, 1)
                async_dispatcher_send(self.hass, signal_update(self.entry.entry_id))
        except Exception as err:  # noqa: BLE001 - never leave the hub stuck in seeding
            _LOGGER.exception("Seeding from history failed")
            self.seed_error = str(err)
        finally:
            self.engine.replaying = False
            buffered, self._buffer = self._buffer, []
            for item in buffered:
                if item[1] >= cur.timestamp():
                    self.engine.ingest(*item)
            self.engine.tick(dt_util.utcnow().timestamp())
            self.seeding = False
            self.seeded = True
            self.seed_progress = 100.0
        await self.async_save()
        stats = self.engine.stats
        _LOGGER.info(
            "Seeding done: %s readings, %s steps, %s signatures",
            stats["readings"],
            stats["steps"],
            len(self.engine.learner.signatures),
        )
        self.async_refresh_candidates()
        async_dispatcher_send(self.hass, signal_update(self.entry.entry_id))

    # ------------------------------------------------------- engine events
    def _on_engine_event(self, kind: str, payload: dict[str, Any]) -> None:
        # During seeding this runs in an executor thread: touch nothing in HA.
        if payload.get("replay"):
            return
        entry_id = self.entry.entry_id
        if kind == "run":
            ev = payload["event"]
            if ev.kind in ("started", "finished"):
                self._log_event(
                    payload["name"],
                    ev.kind,
                    ev.t,
                    circuit=ev.channel,
                    duration_s=ev.duration_s if ev.kind == "finished" else None,
                    energy_wh=ev.energy_wh if ev.kind == "finished" else None,
                )
                self.hass.bus.async_fire(
                    EVENT_STARTED if ev.kind == "started" else EVENT_FINISHED,
                    {
                        "circuit": ev.channel,
                        "name": payload["name"],
                        "appliance_type": payload["type"],
                        "duration_min": round(ev.duration_s / 60, 1),
                        "energy_kwh": round(ev.energy_wh / 1000, 3),
                    },
                )
            async_dispatcher_send(self.hass, f"{signal_update(entry_id)}_run_{ev.channel}", ev)
        elif kind == "appliance":
            app = payload["appliance"]
            if payload["on"]:
                self._log_event(app.name, "on", payload["t"], appliance=app.id, power=payload["power"])
            else:
                dur = None
                if app.last_on is not None:
                    dur = payload["t"] - app.last_on
                self._log_event(app.name, "off", payload["t"], appliance=app.id, duration_s=dur)
            async_dispatcher_send(self.hass, f"{signal_update(entry_id)}_app_{payload['appliance'].id}")
        elif kind == "plug_mismatch":
            ir.async_create_issue(
                self.hass,
                DOMAIN,
                f"plug_mismatch_{payload['circuit']}",
                is_fixable=False,
                severity=ir.IssueSeverity.WARNING,
                translation_key="plug_mismatch",
                translation_placeholders={
                    "circuit": payload["circuit_name"],
                    "plugs": ", ".join(payload["plugs"]),
                },
            )

    # ------------------------------------------------------------ live view
    def _log_event(self, name: str, kind: str, t: float, **extra: Any) -> None:
        if self.events:
            last = self.events[-1]
            if last["name"] == name and last["kind"] == kind and abs(last["t"] - t) < 5:
                return
        self.events.append(
            {"t": round(t, 1), "name": name, "kind": kind}
            | {k: (round(v, 1) if isinstance(v, float) else v) for k, v in extra.items() if v is not None}
        )

    def _track_mains(self, now: float) -> None:
        mains = self.engine.config.mains
        value = self.engine.latest.get(mains) if mains else None
        if value is None:
            return
        minute = int(now // 60)
        if self._minute is None or self._minute[0] != minute:
            if self._minute is not None and self._minute[2]:
                self.minute_means.append(round(self._minute[1] / self._minute[2], 1))
            self._minute = (minute, 0.0, 0)
        m, total, n = self._minute
        self._minute = (m, total + value, n + 1)

    @property
    def always_on(self) -> float | None:
        """The house's floor: the 2nd percentile of a day of minute averages."""
        if len(self.minute_means) < 30:
            return None
        vals = sorted(self.minute_means)
        return vals[int(len(vals) * 0.02)]

    def snapshot(self) -> dict[str, Any]:
        """Everything the live view shows. The bubbles add up to the mains."""
        eng = self.engine
        bubbles: list[dict[str, Any]] = []
        for app in eng.appliances.values():
            if app.on and app.power > 0:
                bubbles.append(
                    {"id": f"app:{app.id}", "name": app.name, "power": app.power, "kind": "appliance", "since": app.last_on}
                )
        for cid, rd in eng.runs.items():
            if rd.state is RunState.RUNNING:
                p = eng.latest.get(cid, 0.0)
                if p > 0:
                    bubbles.append(
                        {"id": f"run:{cid}", "name": eng.circuits[cid].name, "power": round(p, 1), "kind": "run", "since": rd.run_start}
                    )
        mains = eng.latest.get(eng.config.mains) if eng.config.mains else None
        known = sum(b["power"] for b in bubbles)
        always_on = unmonitored = other = None
        if mains is not None:
            rest = max(0.0, mains - known)
            base = self.always_on
            always_on = min(base, rest) if base is not None else 0.0
            remaining = rest - always_on
            unmonitored = min(eng.virtual.get(REMAINDER, 0.0), remaining)
            other = remaining - unmonitored
            for key, name, value in (
                ("always_on", "Always on", always_on),
                ("other", "Other", other),
                ("unmonitored", "Unmonitored", unmonitored),
            ):
                if value and value >= 1:
                    bubbles.append({"id": key, "name": name, "power": round(value, 1), "kind": key})
        return {
            "t": dt_util.utcnow().timestamp(),
            "mains": None if mains is None else round(mains, 1),
            "always_on": None if always_on is None else round(always_on, 1),
            "bubbles": sorted(bubbles, key=lambda b: -b["power"]),
            "events": list(self.events)[-60:][::-1],
            "status": "seeding" if self.seeding else "learning",
            "seed_progress": self.seed_progress,
            "candidates": len(self.candidates),
            "appliances": [
                {"id": a.id, "name": a.name, "on": a.on, "power": a.power, "energy_kwh": round(a.energy_wh / 1000, 3)}
                for a in eng.appliances.values()
            ],
        }

    # ---------------------------------------------------------- candidates
    @callback
    def async_refresh_candidates(self) -> None:
        pending = self.engine.pending_candidates()[:MAX_OPEN_CANDIDATES]
        wanted = {_issue_id(c["id"]): c for c in pending}
        for issue_id in set(self.candidates) - set(wanted):
            ir.async_delete_issue(self.hass, DOMAIN, issue_id)
        for issue_id, cand in wanted.items():
            ir.async_create_issue(
                self.hass,
                DOMAIN,
                issue_id,
                data={"entry_id": self.entry.entry_id, "candidate_id": cand["id"]},
                is_fixable=True,
                severity=ir.IssueSeverity.WARNING,
                translation_key="new_appliance",
                translation_placeholders=candidate_placeholders(cand),
            )
        self.candidates = wanted
        async_dispatcher_send(self.hass, signal_update(self.entry.entry_id))

    def find_candidate(self, candidate_id: str) -> dict | None:
        for cand in self.engine.pending_candidates():
            if cand["id"] == candidate_id:
                return cand
        return None

    async def async_name_candidate(self, cand: dict, name: str) -> Appliance:
        app = self.engine.name_candidate(cand["signatures"], name)
        async_dispatcher_send(self.hass, signal_new_appliance(self.entry.entry_id), app)
        self.async_refresh_candidates()
        await self.async_save()
        return app

    async def async_ignore_candidate(self, cand: dict) -> None:
        self.engine.ignore_candidate(cand["signatures"])
        self.async_refresh_candidates()
        await self.async_save()

    async def async_remove_appliance(self, appliance_id: str) -> None:
        self.engine.remove_appliance(appliance_id)
        await self.async_save()


def _issue_id(candidate_id: str) -> str:
    return "candidate_" + "".join(ch if ch.isalnum() else "_" for ch in candidate_id)


def _minutes(seconds: float | None) -> str:
    if seconds is None:
        return "?"
    if seconds < 90:
        return f"{round(seconds)} s"
    if seconds < 5400:
        return f"{round(seconds / 60)} min"
    return f"{seconds / 3600:.1f} h"


def candidate_placeholders(cand: dict) -> dict[str, str]:
    period = cand.get("median_period_s")
    return {
        "channels": " + ".join(cand["channels"]),
        "power": f"{round(cand['power_w'])}",
        "duration": _minutes(cand.get("median_duration_s")),
        "period": f"about every {_minutes(period)}" if period else "at irregular times",
        "cycles": str(cand["cycles"]),
        "spike": f", with a start-up spike of about {round(cand['spike_w'])} W" if cand.get("spike_w", 0) > 50 else "",
    }
