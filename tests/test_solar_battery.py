"""Battery-priority, export-soak, and solar-stop regression tests.

Same boundary-adapter approach as the temperature test modules: the real
coordinator class runs against a stub Home Assistant, and the assertions
check the decisions the controller would apply in this house's Alpha ESS
+ Daikin setup. A controllable clock advances the coordinator's 5-minute
solar tick gate between calls.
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
NOW = datetime(2027, 1, 1, 8, tzinfo=timezone.utc)
# Mutable so the dt_util stub below can advance between test calls.
CLOCK = [0]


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
    nodes = [ast.ImportFrom(module="__future__", names=[ast.alias(name="annotations")], level=0)]
    nodes += [n for n in tree.body if isinstance(n, (ast.ClassDef, ast.FunctionDef))]
    env = runpy.run_path(str(ROOT / "const.py"))
    env.update(
        Any=Any, HVACMode=Mode, CONDITIONING={Mode.COOL, Mode.HEAT}, FAN=Mode.FAN_ONLY,
        ACTIVE_MEDIA_STATES={"on", "playing", "paused", "buffering"},
        DataUpdateCoordinator=Base, Store=lambda *args: None,
        dt_util=SimpleNamespace(utcnow=lambda: NOW + timedelta(seconds=CLOCK[0])),
        monotonic=monotonic, timedelta=timedelta, expm1=expm1,
        _LOGGER=logging.getLogger(__name__),
    )
    exec(compile(ast.fix_missing_locations(ast.Module(body=nodes, type_ignores=[])),
                 str(ROOT / "coordinator.py"), "exec"), env)
    return env["ACZoneCoordinator"]


Coordinator = load_coordinator()


def state(value, **attrs):
    return SimpleNamespace(state=str(value), attributes=attrs)


class SolarBatteryTests(unittest.IsolatedAsyncioTestCase):
    """Drive _solar_control and _set_central_target with Alpha ESS-style inputs."""

    def setUp(self):
        CLOCK[0] = 0
        self.states = {
            "climate.unit": state("cool", temperature=24.0),
            "sensor.house": state(26.5),
        }
        self.services = SimpleNamespace(async_call=AsyncMock())
        hass = SimpleNamespace(states=SimpleNamespace(get=self.states.get), services=self.services)
        entry = SimpleNamespace(
            data={
                "climate": "climate.unit",
                "house_temperature": "sensor.house",
                "solar_generation": "sensor.gen",
                "solar_load": "sensor.load",
                "grid_power": "sensor.grid",
            },
            options={"rooms": []}, entry_id="test",
        )
        self.c = Coordinator(hass, entry)
        self.c.settings["solar_enabled"] = True
        self.c._save = AsyncMock()
        self.c._write_gain_snapshot = AsyncMock()
        self.c.last_solar_tick = 0.0
        self.c.solar_paused = False

    def tick(self):
        """Advance the stub clock past the 5-minute solar gate and run one cycle."""
        CLOCK[0] += 301
        return self.c._solar_control()

    def set_power(self, generation, load, grid, soc=None):
        self.states["sensor.gen"] = state(generation)
        self.states["sensor.load"] = state(load)
        self.states["sensor.grid"] = state(grid)
        if soc is None:
            self.c.entities.pop("battery_soc", None)
        else:
            self.c.entities["battery_soc"] = "sensor.batt"
            self.states["sensor.batt"] = state(soc)

    async def test_battery_charging_reserves_all_headroom(self):
        # Mid-charge battery at ~0 W import: measured grid says "no export"
        # anyway, but the reservation must hold the offset at max ease.
        self.set_power(6500, 2300, 0, soc=84.4)
        self.assertTrue(await self.tick())
        self.assertEqual(self.c.solar_offset, 1.5)
        self.assertFalse(self.c.solar_soak_active)

    async def test_battery_charging_overrides_measured_export(self):
        # A tapering battery can show export while still below full SOC.
        # The battery's charge need outranks cooling until it is full.
        self.set_power(6500, 2300, -3000, soc=97.0)
        self.assertTrue(await self.tick())
        self.assertEqual(self.c.solar_offset, 1.5)
        self.assertFalse(self.c.solar_soak_active)

    async def test_full_battery_with_big_export_engages_soak(self):
        self.set_power(6500, 2300, -3000, soc=100.0)
        self.assertTrue(await self.tick())
        self.assertTrue(self.c.solar_soak_active)
        self.assertEqual(self.c.solar_offset, -1.5)

    async def test_full_battery_small_export_keeps_soak_off(self):
        self.set_power(6500, 2300, -500, soc=100.0)
        self.assertTrue(await self.tick())
        self.assertFalse(self.c.solar_soak_active)
        # (500 - 500) / 500 * 1.5 = 0: no export, no offset.
        self.assertEqual(self.c.solar_offset, 0.0)

    async def test_missing_battery_sensor_soaks_on_export_alone(self):
        self.set_power(6500, 2300, -3000, soc=None)
        self.assertTrue(await self.tick())
        self.assertTrue(self.c.solar_soak_active)

    async def test_soak_clamps_shared_setpoint_to_floor(self):
        # The floor bites when the room target is hot enough that the offset
        # alone would still leave the setpoint above it: 25.0 - 1.5 = 23.5.
        self.c.solar_soak_active = True
        self.c.solar_offset = -1.5
        zones = {"room": {"enabled": True, "occupied": True, "temperature": 26.5,
                          "target": 25.0, "demand": 1.5, "error": 1.5}}
        await self.c._set_central_target(zones, Mode.COOL)
        self.assertEqual(self.services.async_call.call_args.args[2]["temperature"], 23.0)

    async def test_no_soak_leaves_offset_only_setpoint(self):
        self.c.solar_soak_active = False
        self.c.solar_offset = -1.5
        zones = {"room": {"enabled": True, "occupied": True, "temperature": 25.5,
                          "target": 24.0, "demand": 1.5, "error": 1.5}}
        await self.c._set_central_target(zones, Mode.COOL)
        self.assertEqual(self.services.async_call.call_args.args[2]["temperature"], 22.5)

    async def test_gentle_handback_keeps_unit_in_fan(self):
        self.c.settings["solar_stop_handback"] = True
        self.c.entities["power_switch"] = "switch.daikin_power"
        self.set_power(50, 2000, 300, soc=100.0)
        for _ in range(3):
            await self.tick()
        self.assertTrue(self.c.solar_paused)
        # The power switch must NOT be switched off; the unit is handed back
        # in fan-only with the cooling choice preserved.
        for call in self.services.async_call.call_args_list:
            self.assertNotEqual(call.args[:2], ("switch", "turn_off"))
        self.services.async_call.assert_any_call(
            "climate", "set_hvac_mode",
            {"entity_id": "climate.unit", "hvac_mode": Mode.FAN_ONLY}, blocking=False,
        )
        self.assertFalse(self.c.solar_powered_off)
        # Resume on the next sunny day only clears the pause.
        self.set_power(2000, 2000, 0, soc=100.0)
        await self.tick()
        self.assertFalse(self.c.solar_paused)
        for call in self.services.async_call.call_args_list:
            self.assertNotEqual(call.args[:2], ("switch", "turn_on"))

    async def test_legacy_stop_still_powers_off(self):
        self.c.settings["solar_stop_handback"] = False
        self.set_power(50, 2000, 300, soc=100.0)
        for _ in range(3):
            await self.tick()
        self.assertTrue(self.c.solar_paused)
        self.services.async_call.assert_any_call(
            "climate", "set_hvac_mode",
            {"entity_id": "climate.unit", "hvac_mode": Mode.OFF}, blocking=False,
        )


if __name__ == "__main__":
    unittest.main()
