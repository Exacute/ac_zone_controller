"""Constants for AC Zone Controller."""
from __future__ import annotations
from typing import Final

DOMAIN: Final = "ac_zone_controller"
PLATFORMS: Final = ("climate", "number", "sensor", "switch")

CONF_NAME: Final = "name"
# These strings are persisted as configuration keys. Changing them requires a migration.
CONF_CLIMATE: Final = "climate"
CONF_POWER_SWITCH: Final = "power_switch"
CONF_HOUSE_TEMPERATURE: Final = "house_temperature"
CONF_OUTDOOR_TEMPERATURE: Final = "outdoor_temperature"
CONF_SOLAR_HEAT_TARGET: Final = "solar_heat_target"
CONF_DOORS: Final = "doors"
CONF_SOLAR_GENERATION: Final = "solar_generation"
CONF_SOLAR_LOAD: Final = "solar_load"
CONF_GRID_POWER: Final = "grid_power"
CONF_BATTERY_SOC: Final = "battery_soc"
CONF_SOLAR_ACTIVE: Final = "solar_active"
CONF_GAIN_SNAPSHOT: Final = "gain_snapshot"
CONF_SMART_CONTROL: Final = "smart_control"
CONF_HEAT_ADJUST_UP: Final = "heat_adjust_up"
CONF_HEAT_ADJUST_DOWN: Final = "heat_adjust_down"
CONF_ROOMS: Final = "rooms"
CONF_BEDROOM_PRESENCE: Final = "bedroom_presence"
CONF_ROOM_BEDROOM: Final = "bedroom"
CONF_ROOM_KEY: Final = "key"
CONF_ROOM_NAME: Final = "name"
CONF_ROOM_TEMPERATURE: Final = "temperature_sensor"
CONF_ROOM_COVER: Final = "cover"
CONF_ROOM_ENABLED: Final = "enabled_entity"
CONF_ROOM_PRESENCE: Final = "presence_entities"
CONF_ROOM_USE_MEDIA_PRESENCE: Final = "use_media_presence"
CONF_ROOM_SLEEP_MODE: Final = "sleep_mode_entity"
CONF_ROOM_GAIN: Final = "gain_entity"
CONF_SETTINGS: Final = "settings"
CONF_GLOBAL: Final = "global"
CONF_NOTIFICATION_INTERVAL: Final = "notification_interval"
CONF_NOTIFICATION_TARGETS: Final = "notification_targets"


def is_bedroom(room: dict) -> bool:
    """Identify bedrooms in both current and pre-classification configurations."""
    # An explicit checkbox takes precedence over the fallback for older room records.
    if CONF_ROOM_BEDROOM in room:
        return bool(room[CONF_ROOM_BEDROOM])
    key = room.get(CONF_ROOM_KEY, "")
    return "bedroom" in room.get(CONF_ROOM_NAME, "").casefold() or key in {
        "zoey_bedroom", "zoeys_room", "harrison_bedroom", "harrisons_room",
    }

DEFAULT_NOTIFICATION_INTERVAL: Final = 60

# Frozen-sensor recovery. A value unchanged for this long counts as stuck even
# when the sensor keeps re-reporting it. The first detection queues a wake poke;
# the house average takes over after the poke's grace period and recovery ends
# the episode as soon as the sensor reports a changed value.
STUCK_AFTER_SECONDS: Final = 60 * 60
STUCK_FALLBACK_AFTER_SECONDS: Final = 70 * 60
STUCK_REPOKE_SECONDS: Final = 30 * 60

# Defaults apply when a setting is absent. Existing installations may have saved overrides.
DEFAULTS: Final = {
    "temperature_max_age": 120.0,
    "temperature_tolerance": 0.6,
    "reached_delay": 5.0,
    "door_open_delay": 30.0,
    "door_close_delay": 60.0,
    "vent_step": 10.0,
    "vent_at_target": 10.0,
    "hot_differential": 1.0,
    "cold_differential": 1.0,
    "heating_adjust_step": 0.5,
    "solar_fan_temperature": 24.3,
    "solar_cool_temperature": 26.0,
    "solar_low_generation": 100.0,
    "solar_resume_generation": 500.0,
    "solar_grid_limit": 50.0,
    "solar_headroom_reference": 500.0,
    # Battery-aware cooling (v0.2.0). While the battery sits below the full
    # SOC the integration reserves all solar headroom for charging: the
    # setpoint offset eases cooling to the slowest allowed level. Once the
    # battery is full, sustained export above solar_soak_watts engages the
    # export soak: the shared Daikin setpoint is pulled down to
    # solar_soak_floor so surplus PV cools the house instead of leaving it.
    "solar_battery_full_soc": 99.5,
    "solar_soak_watts": 2000.0,
    "solar_soak_floor": 23.0,
}

# Per-room tuples are ordered as heating target, cooling target, then damper gain.
ROOM_DEFAULTS: Final = {
    "main_living": (23.5, 22.0, 0.62),
    "formal_lounge": (23.5, 22.0, 0.84),
    "home_theatre": (23.5, 22.0, 0.96),
    "master_bedroom": (23.5, 22.0, 0.90),
    "zoey_bedroom": (23.5, 22.0, 1.51),
    "harrison_bedroom": (23.5, 22.0, 1.35),
}

