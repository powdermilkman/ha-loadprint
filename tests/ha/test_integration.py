"""Tests that run the integration inside a real Home Assistant test instance."""

from __future__ import annotations

from datetime import timedelta
from unittest.mock import patch

import pytest
from homeassistant import config_entries, data_entry_flow
from homeassistant.components.repairs import repairs_flow_manager
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry, async_fire_time_changed

from custom_components.loadprint.const import (
    CONF_APPLIANCES,
    CONF_CIRCUITS,
    CONF_MAINS,
    CONF_NAMES,
    CONF_NO_LEARN,
    CONF_PLUG_PARENTS,
    CONF_PLUGS,
    CONF_SEED_DAYS,
    DOMAIN,
    EVENT_FINISHED,
)

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from sim import House, Load, periodic, windows  # noqa: E402

LAYOUT = {
    "mains": "sensor.main_circuit_active_power",
    "circuits": [
        "sensor.11_kitchen_active_power",
        "sensor.10_dryer_active_power",
        "sensor.2_heat_pump_active_power",
        "sensor.living_room_kitchen_lights_active_power",
    ],
    "plugs": ["sensor.tv_area_power"],
    "plug_parents": {"sensor.tv_area_power": "sensor.living_room_kitchen_lights_active_power"},
    "names": {"sensor.10_dryer_active_power": "Clothes Dryer"},
}


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(recorder_mock, enable_custom_integrations):
    yield


def _set_states(hass: HomeAssistant) -> None:
    for eid in [LAYOUT["mains"], *LAYOUT["circuits"], *LAYOUT["plugs"]]:
        hass.states.async_set(eid, "0", {"device_class": "power", "unit_of_measurement": "W"})
    hass.states.async_set("sensor.11_kitchen_current", "0.1")
    hass.states.async_set("sensor.11_kitchen_voltage", "121.5")
    hass.states.async_set("sensor.tv_area_power_factor", "89")


def _entry_data() -> dict:
    return {
        CONF_MAINS: LAYOUT["mains"],
        CONF_CIRCUITS: LAYOUT["circuits"],
        CONF_PLUGS: LAYOUT["plugs"],
        CONF_PLUG_PARENTS: LAYOUT["plug_parents"],
        CONF_NAMES: LAYOUT["names"],
        CONF_NO_LEARN: ["sensor.2_heat_pump_active_power"],
        CONF_SEED_DAYS: 0,
        CONF_APPLIANCES: {"sensor.10_dryer_active_power": "dryer"},
    }


async def _setup(hass: HomeAssistant) -> MockConfigEntry:
    _set_states(hass)
    entry = MockConfigEntry(domain=DOMAIN, data=_entry_data(), title="Loadprint")
    entry.add_to_hass(hass)
    with patch("custom_components.loadprint.hub.get_instance"):
        assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


async def test_config_flow_prefills_from_energy(hass: HomeAssistant) -> None:
    _set_states(hass)
    with patch("custom_components.loadprint.config_flow.async_energy_layout", return_value=dict(LAYOUT)):
        result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": config_entries.SOURCE_USER})
        assert result["type"] is data_entry_flow.FlowResultType.FORM
        assert result["description_placeholders"] == {"found": "4", "plugs": "1"}
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {
                CONF_MAINS: LAYOUT["mains"],
                CONF_CIRCUITS: LAYOUT["circuits"],
                CONF_PLUGS: LAYOUT["plugs"],
                CONF_NO_LEARN: ["sensor.2_heat_pump_active_power"],
                CONF_SEED_DAYS: 0,
            },
        )
        assert result["step_id"] == "appliances"
        with patch("custom_components.loadprint.hub.get_instance"):
            result = await hass.config_entries.flow.async_configure(
                result["flow_id"], {"dryer": "sensor.10_dryer_active_power"}
            )
            await hass.async_block_till_done()
    assert result["type"] is data_entry_flow.FlowResultType.CREATE_ENTRY
    data = result["data"]
    assert data[CONF_APPLIANCES] == {"sensor.10_dryer_active_power": "dryer"}
    assert data[CONF_PLUG_PARENTS] == LAYOUT["plug_parents"]


async def test_energy_layout_reads_prefs(hass: HomeAssistant) -> None:
    from custom_components.loadprint.discovery import async_energy_layout

    prefs = {
        "energy_sources": [
            {"type": "grid", "flow_from": [], "flow_to": [], "power": [{"stat_rate": "sensor.main"}]}
        ],
        "device_consumption": [
            {"stat_consumption": "sensor.c17_energy", "stat_rate": "sensor.c17_power", "name": "Back bedroom"},
            {"stat_consumption": "sensor.plug_energy", "stat_rate": "sensor.plug_power", "included_in_stat": "sensor.c17_energy"},
            {"stat_consumption": "sensor.nopower_energy"},
        ],
    }

    class FakeManager:
        data = prefs

    with patch("homeassistant.components.energy.data.async_get_manager", return_value=FakeManager()):
        layout = await async_energy_layout(hass)
    assert layout["mains"] == "sensor.main"
    assert layout["circuits"] == ["sensor.c17_power"]
    assert layout["plugs"] == ["sensor.plug_power"]
    assert layout["plug_parents"] == {"sensor.plug_power": "sensor.c17_power"}
    assert layout["names"] == {"sensor.c17_power": "Back bedroom"}


async def test_dryer_run_entities_and_finished_event(hass: HomeAssistant) -> None:
    entry = await _setup(hass)
    ent_reg = er.async_get(hass)
    running = ent_reg.async_get_entity_id("binary_sensor", DOMAIN, f"{entry.entry_id}_sensor.10_dryer_active_power_running")
    status = ent_reg.async_get_entity_id("sensor", DOMAIN, f"{entry.entry_id}_sensor.10_dryer_active_power_status")
    event_ent = ent_reg.async_get_entity_id("event", DOMAIN, f"{entry.entry_id}_sensor.10_dryer_active_power_run_event")
    assert running and status and event_ent
    assert hass.states.get(running).state == "off"

    finished = []
    hass.bus.async_listen(EVENT_FINISHED, lambda e: finished.append(e.data))

    hub = entry.runtime_data
    # Drive the engine through a 50-minute dryer run using engine time.
    t0 = dt_util.utcnow().timestamp()
    eng = hub.engine
    House(
        circuits=["sensor.10_dryer_active_power"],
        mains=None,
        loads=[Load("sensor.10_dryer_active_power", 5200, windows([(60, 3060)]))],
    ).run(eng, t0, 3400)
    await hass.async_block_till_done()
    assert hass.states.get(running).state == "off"
    assert hass.states.get(status).state == "finished"
    assert hass.states.get(event_ent).attributes["event_type"] == "finished"
    assert finished and finished[0]["name"] == "Clothes Dryer"
    assert 49 < finished[0]["duration_min"] < 51


async def test_candidate_repair_names_appliance(hass: HomeAssistant) -> None:
    assert await async_setup_component(hass, "repairs", {})
    entry = await _setup(hass)
    hub = entry.runtime_data
    t0 = dt_util.utcnow().timestamp()
    House(
        circuits=["sensor.11_kitchen_active_power"],
        mains=None,
        base={"sensor.11_kitchen_active_power": 4.0},
        loads=[Load("sensor.11_kitchen_active_power", 57, periodic(17 * 60, 6 * 60), spike=900)],
    ).run(hub.engine, t0, 6 * 3600)
    hub.async_refresh_candidates()
    await hass.async_block_till_done()

    issues = [i for (d, i) in ir.async_get(hass).issues if d == DOMAIN and i.startswith("candidate_")]
    assert len(issues) == 1
    issue = ir.async_get(hass).async_get_issue(DOMAIN, issues[0])
    assert issue.translation_placeholders["power"] == "57"
    assert issue.translation_placeholders["duration"] == "6 min"
    assert issue.translation_placeholders["period"] == "about every 17 min"

    manager = repairs_flow_manager(hass)
    flow = await manager.async_init(DOMAIN, data={"issue_id": issues[0]})
    assert flow["type"] is data_entry_flow.FlowResultType.FORM
    flow = await manager.async_configure(flow["flow_id"], {"action": "name", "name": "Fridge"})
    assert flow["type"] is data_entry_flow.FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()

    assert ir.async_get(hass).async_get_issue(DOMAIN, issues[0]) is None
    ent_reg = er.async_get(hass)
    app_id = next(iter(hub.engine.appliances))
    power = ent_reg.async_get_entity_id("sensor", DOMAIN, f"{entry.entry_id}_{app_id}_power")
    energy = ent_reg.async_get_entity_id("sensor", DOMAIN, f"{entry.entry_id}_{app_id}_energy")
    onoff = ent_reg.async_get_entity_id("binary_sensor", DOMAIN, f"{entry.entry_id}_{app_id}_on")
    assert power and energy and onoff
    assert hass.states.get(energy).attributes["unit_of_measurement"] == "kWh"
    assert hass.states.get(energy).attributes["state_class"] == "total_increasing"

    # The fridge now cycles on live: the on/off sensor follows it.
    t1 = t0 + 6 * 3600 + 10
    House(
        circuits=["sensor.11_kitchen_active_power"],
        mains=None,
        base={"sensor.11_kitchen_active_power": 4.0},
        loads=[Load("sensor.11_kitchen_active_power", 57, periodic(17 * 60, 6 * 60, phase=17 * 60 - 120))],
        seed=5,
    ).run(hub.engine, t1, 300)
    await hass.async_block_till_done()
    assert hass.states.get(onoff).state == "on"
    assert 50 < float(hass.states.get(power).state) < 64

    # Persisted across a reload.
    with patch("custom_components.loadprint.hub.get_instance"):
        assert await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()
    assert next(iter(entry.runtime_data.engine.appliances.values())).name == "Fridge"


async def test_live_state_changes_feed_engine(hass: HomeAssistant) -> None:
    entry = await _setup(hass)
    hub = entry.runtime_data
    now = dt_util.utcnow()
    for i in range(10):
        hass.states.async_set(LAYOUT["mains"], str(500 + i % 2), {"device_class": "power"})
        hass.states.async_set("sensor.11_kitchen_active_power", str(100 + i % 2), {"device_class": "power"})
        async_fire_time_changed(hass, now + timedelta(seconds=2 * i + 1.5))
        await hass.async_block_till_done()
    assert hub.engine.stats["readings"] >= 20
    assert hub.engine.virtual.get("remainder") is not None


async def test_seed_from_recorder(hass: HomeAssistant) -> None:
    """Seeding replays recorder history through the engine."""
    from pytest_homeassistant_custom_component.components.recorder.common import async_wait_recording_done

    _set_states(hass)
    for v in ("100", "160", "100", "160"):
        hass.states.async_set("sensor.11_kitchen_active_power", v, {"device_class": "power"})
        await hass.async_block_till_done()
    await async_wait_recording_done(hass)
    data = _entry_data() | {CONF_SEED_DAYS: 1}
    entry = MockConfigEntry(domain=DOMAIN, data=data, title="Loadprint")
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    hub = entry.runtime_data
    assert hub.seeded and not hub.seeding
    assert hub.seed_error is None
    assert hub.seed_progress == 100.0
    assert hub.engine.stats["readings"] >= 8


async def test_panel_and_live_snapshot(hass: HomeAssistant, hass_ws_client) -> None:
    from homeassistant.components.frontend import DATA_PANELS

    entry = await _setup(hass)
    hub = entry.runtime_data
    assert "loadprint" in hass.data[DATA_PANELS]

    t0 = dt_util.utcnow().timestamp()
    House(
        circuits=["sensor.11_kitchen_active_power"],
        mains=None,
        base={"sensor.11_kitchen_active_power": 4.0},
        loads=[Load("sensor.11_kitchen_active_power", 57, periodic(17 * 60, 6 * 60))],
    ).run(hub.engine, t0, 6 * 3600)
    cand = hub.engine.pending_candidates()[0]
    await hub.async_name_candidate(cand, "Fridge")
    House(
        circuits=["sensor.11_kitchen_active_power"],
        mains=None,
        base={"sensor.11_kitchen_active_power": 4.0},
        loads=[Load("sensor.11_kitchen_active_power", 57, periodic(17 * 60, 6 * 60, phase=17 * 60 - 120))],
        seed=5,
    ).run(hub.engine, t0 + 6 * 3600 + 10, 300)
    hub.engine.ingest(LAYOUT["mains"], t0 + 6 * 3600 + 400, 900.0)
    hub.engine.flush()

    client = await hass_ws_client(hass)
    await client.send_json({"id": 1, "type": "loadprint/subscribe"})
    msg = await client.receive_json()
    assert msg["success"]
    msg = await client.receive_json()
    snap = msg["event"]
    assert snap["mains"] == 900.0
    names = {b["name"]: b for b in snap["bubbles"]}
    assert 50 < names["Fridge"]["power"] < 64
    assert round(sum(b["power"] for b in snap["bubbles"])) == 900
    assert snap["events"][0]["name"] == "Fridge" and snap["events"][0]["kind"] == "on"

    with patch("custom_components.loadprint.hub.get_instance"):
        assert await hass.config_entries.async_unload(entry.entry_id)
    assert "loadprint" not in hass.data[DATA_PANELS]


async def test_panel_js_is_served(hass: HomeAssistant, hass_client) -> None:
    await _setup(hass)
    client = await hass_client()
    resp = await client.get("/loadprint_static/loadprint-panel.js")
    assert resp.status == 200
    assert "customElements.define(\"loadprint-panel\"" in await resp.text()
