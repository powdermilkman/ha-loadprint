"""Constants for Loadprint."""

from __future__ import annotations

DOMAIN = "loadprint"
NAME = "Loadprint"

CONF_MAINS = "mains"
CONF_CIRCUITS = "circuits"
CONF_PLUGS = "plugs"
CONF_PLUG_PARENTS = "plug_parents"
CONF_NAMES = "names"
CONF_NO_LEARN = "no_learn"
CONF_APPLIANCES = "appliances"  # circuit entity -> appliance type
CONF_SEED_DAYS = "seed_days"

DEFAULT_SEED_DAYS = 10
MAX_OPEN_CANDIDATES = 5

STORAGE_VERSION = 1
SAVE_INTERVAL_S = 300
CANDIDATE_REFRESH_S = 300
TICK_INTERVAL_S = 1

EVENT_STARTED = "loadprint_appliance_started"
EVENT_FINISHED = "loadprint_appliance_finished"

# Appliance types for single-appliance circuits, with keywords that suggest
# them from a circuit's entity id or name.
APPLIANCE_KEYWORDS: dict[str, tuple[str, ...]] = {
    "washer": ("washer", "washing"),
    "dryer": ("dryer",),
    "dishwasher": ("dishwasher",),
    "range": ("range", "oven", "stove", "cooktop"),
    "ev_charger": ("ev_charger", "ev charger", "evse", "car charger"),
    "water_heater": ("hot_water", "hot water", "water_heater", "water heater"),
}
NO_LEARN_KEYWORDS = ("heat_pump", "heat pump", "mini_split", "minisplit")


def signal_update(entry_id: str) -> str:
    return f"{DOMAIN}_{entry_id}_update"


def signal_new_appliance(entry_id: str) -> str:
    return f"{DOMAIN}_{entry_id}_new_appliance"
