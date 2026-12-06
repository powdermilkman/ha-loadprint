from loadprint_engine import (
    REMAINDER,
    LEFTOVER_PREFIX,
    CircuitConfig,
    Engine,
    EngineConfig,
    PlugConfig,
    RunDetector,
    StepDetector,
)

from sim import House, Load, periodic, windows

T0 = 1_760_000_000.0
DAY = 86400


def collect(engine, kind):
    out = []
    engine.listeners.append(lambda k, p: out.append(p) if k == kind else None)
    return out


# --------------------------------------------------------------------- steps
def test_step_up_and_down():
    det = StepDetector("c")
    events = []
    for i in range(600):
        t = T0 + 2 * i
        p = 5.0 + (57.0 if 50 <= i < 250 else 0.0) + (0.5 if i % 2 else -0.5)
        events += det.update(t, p)
    assert [round(e.delta) for e in events] == [57, -57]
    assert events[0].t == T0 + 100


def test_sparse_zero_publishing_settles_with_time():
    det = StepDetector("c")
    events = []
    events += det.update(T0, 0.0)
    events += det.update(T0 + 10, 1000.0)
    events += det.update(T0 + 300, 0.0)  # then silence
    events += det.advance(T0 + 310)
    assert [round(e.delta) for e in events] == [1000, -1000]


def test_start_spike_recorded():
    det = StepDetector("c")
    events = []
    seq = [3] * 10 + [1050] + [56] * 10
    for i, p in enumerate(seq):
        events += det.update(T0 + 2 * i, float(p))
    assert len(events) == 1
    assert round(events[0].delta) == 53
    assert events[0].spike > 900


def test_short_glitch_ignored():
    det = StepDetector("c")
    events = []
    seq = [100] * 10 + [400] + [100] * 10
    for i, p in enumerate(seq):
        events += det.update(T0 + 2 * i, float(p))
    assert events == []


# ---------------------------------------------------------------- learning
def kitchen_engine():
    cfg = EngineConfig(mains=None, circuits=[CircuitConfig("sensor.kitchen", "Kitchen")])
    return Engine(cfg)


def test_fridge_becomes_candidate_with_period():
    eng = kitchen_engine()
    house = House(
        circuits=["sensor.kitchen"],
        mains=None,
        base={"sensor.kitchen": 4.0},
        loads=[
            Load("sensor.kitchen", 57, periodic(17 * 60, 6 * 60), spike=900),
            Load("sensor.kitchen", 1150, windows([(3600 * h + 100, 3600 * h + 220) for h in range(0, 12, 3)])),
        ],
    )
    house.run(eng, T0, 12 * 3600)
    cands = eng.pending_candidates()
    assert cands, eng.diagnostics()["signatures"]
    fridge = cands[0]
    assert 50 < fridge["power_w"] < 64
    assert 300 < fridge["median_duration_s"] < 420
    assert 950 < fridge["median_period_s"] < 1100
    # The microwave is too rare to be a candidate yet, but it has a signature.
    sigs = eng.diagnostics()["signatures"]
    assert any(1000 < s["power_w"] < 1300 for s in sigs)


def test_naming_creates_appliance_that_follows_cycles():
    eng = kitchen_engine()
    house = House(
        circuits=["sensor.kitchen"],
        mains=None,
        base={"sensor.kitchen": 4.0},
        loads=[Load("sensor.kitchen", 57, periodic(17 * 60, 6 * 60))],
    )
    house.run(eng, T0, 6 * 3600)
    cand = eng.pending_candidates()[0]
    app = eng.name_candidate(cand["signatures"], "Fridge")
    changes = collect(eng, "appliance")
    House(
        circuits=["sensor.kitchen"],
        mains=None,
        base={"sensor.kitchen": 4.0},
        loads=[Load("sensor.kitchen", 57, periodic(17 * 60, 6 * 60))],
        seed=7,
    ).run(eng, T0 + 6 * 3600 + 30, 3600)
    ons = [c for c in changes if c["on"]]
    assert len(ons) >= 3
    assert app.energy_wh > 15  # ~57 W for ~21 of 60 min
    assert eng.pending_candidates() == []


def test_ignore_removes_candidate():
    eng = kitchen_engine()
    House(
        circuits=["sensor.kitchen"],
        mains=None,
        base={"sensor.kitchen": 4.0},
        loads=[Load("sensor.kitchen", 57, periodic(17 * 60, 6 * 60))],
    ).run(eng, T0, 6 * 3600)
    eng.ignore_candidate(eng.pending_candidates()[0]["signatures"])
    assert eng.pending_candidates() == []


# ------------------------------------------------------------- cross circuit
def test_furnace_and_pump_link_into_one_candidate():
    cfg = EngineConfig(
        mains=None,
        circuits=[CircuitConfig("sensor.furnace", "Furnace"), CircuitConfig("sensor.pump", "Furnace pump")],
    )
    eng = Engine(cfg)
    sched = periodic(40 * 60, 12 * 60)
    House(
        circuits=["sensor.furnace", "sensor.pump"],
        mains=None,
        loads=[Load("sensor.furnace", 4800, sched), Load("sensor.pump", 120, sched)],
    ).run(eng, T0, 10 * 3600)
    cands = eng.pending_candidates()
    assert len(cands) == 1, cands
    assert sorted(cands[0]["channels"]) == ["Furnace", "Furnace pump"]
    assert 4800 < cands[0]["power_w"] < 5050


def test_unrelated_loads_do_not_link():
    cfg = EngineConfig(
        mains=None,
        circuits=[CircuitConfig("sensor.kitchen", "Kitchen"), CircuitConfig("sensor.garage", "Garage")],
    )
    eng = Engine(cfg)
    House(
        circuits=["sensor.kitchen", "sensor.garage"],
        mains=None,
        loads=[
            Load("sensor.kitchen", 57, periodic(17 * 60, 6 * 60)),
            Load("sensor.garage", 53, periodic(23 * 60, 9 * 60, phase=300)),
        ],
    ).run(eng, T0, 12 * 3600)
    cands = eng.pending_candidates()
    assert len(cands) == 2
    assert all(len(c["signatures"]) == 1 for c in cands)


def test_unmonitored_remainder_is_learned():
    cfg = EngineConfig(mains="sensor.main", circuits=[CircuitConfig("sensor.kitchen", "Kitchen")])
    eng = Engine(cfg)
    House(
        circuits=["sensor.kitchen"],
        base={"sensor.kitchen": 30.0},
        loads=[Load("sensor.kitchen", 57, periodic(17 * 60, 6 * 60))],
        unmonitored=[Load("x", 150, periodic(30 * 60, 10 * 60, phase=200))],
    ).run(eng, T0, 8 * 3600)
    cands = {c["channels"][0]: c for c in eng.pending_candidates()}
    rem = cands["Unmonitored (mains minus circuits)"]
    assert 140 < rem["power_w"] < 160
    assert REMAINDER in eng.virtual


def test_plug_leftover_hides_plug_load():
    cfg = EngineConfig(
        mains=None,
        circuits=[CircuitConfig("sensor.lights", "Lights")],
        plugs=[PlugConfig("sensor.tv", "TV area", parent="sensor.lights")],
    )
    eng = Engine(cfg)
    House(
        circuits=["sensor.lights"],
        mains=None,
        plugs={"sensor.tv": "sensor.lights"},
        base={"sensor.lights": 20.0},
        loads=[
            Load("sensor.tv", 85, periodic(45 * 60, 20 * 60)),
            Load("sensor.lights", 60, periodic(31 * 60, 8 * 60, phase=500)),
        ],
    ).run(eng, T0, 10 * 3600)
    by_channel = {}
    for c in eng.pending_candidates():
        by_channel.setdefault(c["channels"][0], []).append(c)
    assert "TV area" in by_channel
    assert by_channel["TV area"][0]["suggested_name"] == "TV area"
    left = by_channel["Lights (without TV area)"]
    assert len(left) == 1 and 50 < left[0]["power_w"] < 70
    assert LEFTOVER_PREFIX + "sensor.lights" in eng.learning_channels()


def test_plug_bigger_than_circuit_is_flagged():
    cfg = EngineConfig(
        mains=None,
        circuits=[CircuitConfig("sensor.c17", "Back bedroom")],
        plugs=[PlugConfig("sensor.server", "Server closet", parent="sensor.c17")],
    )
    eng = Engine(cfg)
    flagged = collect(eng, "plug_mismatch")
    for i in range(400):
        t = T0 + 2 * i
        eng.ingest("sensor.c17", t, 137.0 + (i % 3))
        eng.ingest("sensor.server", t + 0.5, 361.0 + (i % 2))
        eng.tick(t + 1.6)
    assert flagged and flagged[0]["circuit"] == "sensor.c17"
    assert "sensor.c17" in eng.learning_channels()


# -------------------------------------------------------------------- runs
def test_washer_run_with_pauses_finishes_once():
    rd = RunDetector("w", "washer")
    events = []
    t = T0
    profile = [(0, 60), (350, 600), (0, 120), (300, 900), (0, 90), (500, 400), (0, 1200)]
    for p, dur in profile:
        end = t + dur
        while t < end:
            events += rd.update(t, float(p))
            t += 2
    kinds = [e.kind for e in events]
    assert kinds == ["started", "finished"], kinds
    fin = events[-1]
    assert 2000 < fin.duration_s < 2300
    assert fin.energy_wh > 100
    assert rd.state.value == "finished"


def test_dryer_wrinkle_tumble_is_not_a_run():
    rd = RunDetector("d", "dryer")
    events = []
    t = T0
    for p, dur in [(0, 60), (5000, 3000), (0, 900), (250, 40), (0, 600)]:
        end = t + dur
        while t < end:
            events += rd.update(t, float(p))
            t += 2
    assert [e.kind for e in events] == ["started", "finished", "started", "cancelled"]
    assert rd.state.value == "finished"


def test_run_finishes_on_silence():
    rd = RunDetector("d", "dryer")
    events = rd.update(T0, 0.0)
    events += rd.update(T0 + 10, 5000.0)
    events += rd.update(T0 + 1800, 0.0)
    events += rd.advance(T0 + 1800 + 130)
    assert [e.kind for e in events] == ["started", "finished"]


def test_engine_runs_single_appliance_circuit():
    cfg = EngineConfig(mains=None, circuits=[CircuitConfig("sensor.dryer", "Dryer", appliance_type="dryer")])
    eng = Engine(cfg)
    runs = collect(eng, "run")
    House(
        circuits=["sensor.dryer"],
        mains=None,
        loads=[Load("sensor.dryer", 5200, windows([(600, 3600)]))],
    ).run(eng, T0, 2 * 3600)
    assert [r["event"].kind for r in runs] == ["started", "finished"]
    assert "sensor.dryer" not in eng.learning_channels()


# -------------------------------------------------------------- persistence
def test_save_and_restore():
    eng = kitchen_engine()
    House(
        circuits=["sensor.kitchen"],
        mains=None,
        base={"sensor.kitchen": 4.0},
        loads=[Load("sensor.kitchen", 57, periodic(17 * 60, 6 * 60))],
    ).run(eng, T0, 6 * 3600)
    cand = eng.pending_candidates()[0]
    eng.name_candidate(cand["signatures"], "Fridge")
    data = eng.to_dict()
    eng2 = kitchen_engine()
    eng2.load(data)
    assert list(eng2.appliances.values())[0].name == "Fridge"
    assert eng2.pending_candidates() == []
    assert eng2.diagnostics()["signatures"][0]["cycles"] == eng.diagnostics()["signatures"][0]["cycles"]


def test_variable_speed_load_makes_few_candidates():
    import random

    rng = random.Random(3)
    cfg = EngineConfig(mains=None, circuits=[CircuitConfig("sensor.hp", "Heat pump")])
    eng = Engine(cfg)
    level, t, end = 600.0, T0, T0 + DAY
    nxt = t
    while t < end:
        if t >= nxt:
            level = min(2600.0, max(150.0, level + rng.uniform(-300, 300)))
            nxt = t + rng.uniform(20, 400)
        eng.ingest("sensor.hp", t, round(level + rng.gauss(0, 5), 1))
        t += 2
        eng.tick(t - 0.5)
    assert len(eng.pending_candidates()) <= 1
