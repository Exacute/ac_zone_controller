"""Execute production coordinator methods with small HA boundary adapters.

No HA runtime is needed. The source class and constants are loaded unchanged;
only HA's clock, service bus, storage and coordinator base are replaced.
These are control-logic regressions, not a hardware or full HA integration test.
"""
import ast
from datetime import datetime, timedelta, timezone
from enum import StrEnum
import logging
from math import expm1
from pathlib import Path
import runpy
from time import monotonic
from types import SimpleNamespace
from typing import Any
import unittest
from unittest.mock import AsyncMock

ROOT = Path(__file__).resolve().parents[1] / "custom_components/ac_zone_controller"
NOW = datetime(2026, 1, 1, 12, tzinfo=timezone.utc)


class Mode(StrEnum):
    COOL = "cool"
    HEAT = "heat"
    FAN_ONLY = "fan_only"
    OFF = "off"


class Base:
    def __class_getitem__(cls, _):
        return cls

    def __init__(self, hass, *args, **kwargs):
        self.hass = hass
        self.data = None


def load_coordinator():
    tree = ast.parse((ROOT / "coordinator.py").read_text())
    # Keep the actual production class and numeric parser, without HA imports.
    nodes = [ast.ImportFrom(module="__future__", names=[ast.alias(name="annotations")], level=0)]
    nodes += [n for n in tree.body if isinstance(n, (ast.ClassDef, ast.FunctionDef))]
    env = runpy.run_path(str(ROOT / "const.py"))
    env.update(Any=Any, HVACMode=Mode, CONDITIONING={Mode.COOL, Mode.HEAT}, FAN=Mode.FAN_ONLY,
               ACTIVE_MEDIA_STATES={"on", "playing", "paused", "buffering"},
               DataUpdateCoordinator=Base, Store=lambda *args: None,
               dt_util=SimpleNamespace(utcnow=lambda: NOW), monotonic=monotonic,
               timedelta=timedelta, expm1=expm1, _LOGGER=logging.getLogger(__name__))
    exec(compile(ast.fix_missing_locations(ast.Module(body=nodes, type_ignores=[])),
                 str(ROOT / "coordinator.py"), "exec"), env)
    return env["ACZoneCoordinator"]


Coordinator = load_coordinator()


def state(value, age=0, **attrs):
    return SimpleNamespace(state=str(value), attributes=attrs,
                           last_reported=NOW - timedelta(seconds=age),
                           last_updated=NOW - timedelta(seconds=age))


class FreshnessTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.states = {"climate.unit": state("cool", temperature=24),
                       "sensor.room": state(26),
                       "cover.room": state("open", current_position=50)}
        self.room = {"key": "room", "name": "Room", "temperature_sensor": "sensor.room",
                     "cover": "cover.room", "use_media_presence": False}
        self.services = SimpleNamespace(async_call=AsyncMock())
        hass = SimpleNamespace(states=SimpleNamespace(get=self.states.get), services=self.services)
        entry = SimpleNamespace(data={"climate": "climate.unit"},
                                options={"rooms": [self.room]}, entry_id="test")
        self.c = Coordinator(hass, entry)
        self.c.settings["rooms"]["room"]["target_cool"] = 24
        self.c.settings["rooms"]["room"]["target_heat"] = 24
        self.c.settings["reached_delay"] = 0
        self.c._save = AsyncMock()
        self.c._write_gain_snapshot = AsyncMock()

    def zones(self, mode=Mode.COOL):
        return self.c._calculate_zones(mode)

    def test_balance_scales_airflow_without_suppressing_demand(self):
        before = self.zones()["room"]
        self.c.settings["rooms"]["room"]["airflow_balance"] = 0.7
        after = self.zones()["room"]
        self.assertAlmostEqual(after["desired_position"], before["desired_position"] * 0.7)
        self.assertEqual(after["demand"], before["demand"])
        self.states["sensor.room"] = state(24)
        self.assertAlmostEqual(self.zones()["room"]["desired_position"], self.c.setting("vent_at_target") * 0.7)

    async def test_autotuning_preserves_airflow_balance(self):
        self.c.settings["rooms"]["room"]["airflow_balance"] = 0.7
        await self.c._hourly_gain_tune(Mode.COOL)
        self.assertEqual(self.c.setting("airflow_balance", "room"), 0.7)

    async def test_silent_hot_sensor_cannot_hold_cooling(self):
        self.states["sensor.room"] = state(26, age=4 * 86400)
        zones = self.zones()
        self.assertEqual(zones["room"]["demand"], 0)
        self.assertIsNone(zones["room"]["temperature"])
        self.assertEqual(zones["room"]["temperature_status"], "stale")
        await self.c._control_hvac_mode(zones, Mode.COOL)
        self.assertEqual(self.services.async_call.call_args.args[2]["hvac_mode"], Mode.FAN_ONLY)

    async def test_stale_room_cannot_restart_but_fresh_report_can(self):
        self.states["climate.unit"].state = "fan_only"
        self.c.previous_mode, self.c.fan_owned = Mode.COOL, True
        self.states["sensor.room"] = state(26, age=7200)
        await self.c._control_hvac_mode(self.zones(), Mode.COOL)
        self.services.async_call.assert_not_called()
        self.states["sensor.room"] = state(26)
        await self.c._control_hvac_mode(self.zones(), Mode.COOL)
        self.assertEqual(self.services.async_call.call_args.args[2]["hvac_mode"], Mode.COOL)

    def test_repeated_unchanged_reports_are_fresh(self):
        self.states["sensor.room"].last_updated = NOW - timedelta(days=4)
        self.assertGreater(self.zones()["room"]["demand"], 0)

    def test_expires_at_boundary_without_state_event(self):
        self.states["sensor.room"] = state(26, age=7199)
        self.assertGreater(self.zones()["room"]["demand"], 0)
        self.states["sensor.room"].last_reported -= timedelta(seconds=1)
        self.assertEqual(self.zones()["room"]["demand"], 0)

    def test_configured_maximum_age(self):
        self.c.settings["temperature_max_age"] = 10
        self.states["sensor.room"] = state(26, age=600)
        self.assertEqual(self.zones()["room"]["demand"], 0)

    def test_fallback_and_unknown_timestamps(self):
        del self.states["sensor.room"].last_reported
        self.assertGreater(self.zones()["room"]["demand"], 0)
        self.states["sensor.room"].last_updated = None
        self.assertEqual(self.zones()["room"]["temperature_status"], "unknown_age")
        self.assertEqual(self.zones()["room"]["demand"], 0)

    def test_unavailable_and_nonfinite_values(self):
        for value in ("unknown", "unavailable", "nan", "inf", "-inf"):
            with self.subTest(value=value):
                self.states["sensor.room"] = state(value)
                self.assertEqual(self.zones()["room"]["demand"], 0)

    async def test_stale_vent_position_is_preserved(self):
        self.states["sensor.room"] = state(26, age=7200)
        await self.c._control_vents(self.zones())
        self.services.async_call.assert_not_called()

    async def test_stale_sensor_does_not_tune_external_gain(self):
        self.room["gain_entity"] = "input_number.gain"
        self.states["sensor.room"] = state(26, age=7200)
        await self.c._hourly_gain_tune(Mode.COOL)
        self.services.async_call.assert_not_called()

    async def test_stale_sensor_does_not_tune_internal_gain(self):
        self.states["sensor.room"] = state(26, age=7200)
        before = self.c.settings["rooms"]["room"]["gain"]
        await self.c._hourly_gain_tune(Mode.COOL)
        self.assertEqual(self.c.settings["rooms"]["room"]["gain"], before)

    async def test_stale_hot_room_does_not_override_satisfied_fresh_room(self):
        self.c.rooms.append({**self.room, "key": "fresh", "temperature_sensor": "sensor.fresh"})
        self.c.settings["rooms"]["fresh"] = {"target_cool": 24, "gain": 1}
        self.states["sensor.fresh"] = state(23)
        self.states["sensor.room"] = state(26, age=7200)
        await self.c._control_hvac_mode(self.zones(), Mode.COOL)
        self.assertEqual(self.services.async_call.call_args.args[2]["hvac_mode"], Mode.FAN_ONLY)

    async def test_manual_fan_and_door_hold_remain_respected(self):
        self.states["climate.unit"].state = "fan_only"
        self.c.previous_mode = Mode.COOL
        await self.c._control_hvac_mode(self.zones(), Mode.COOL)
        self.services.async_call.assert_not_called()
        self.c.fan_owned = True
        self.c.door_hold = True
        await self.c._control_hvac_mode(self.zones(), Mode.COOL)
        self.services.async_call.assert_not_called()

    def test_stale_cold_sensor_cannot_demand_heating(self):
        self.states["sensor.room"] = state(18, age=7200)
        self.assertEqual(self.zones(Mode.HEAT)["room"]["demand"], 0)


if __name__ == "__main__":
    unittest.main()
