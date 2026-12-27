"""Regressions for frozen temperature sensors: wake pokes and house-average fallback.

Executes the production coordinator with small HA boundary adapters, the same
isolation approach as test_temperature_freshness.py. The entity and device
registries are stubbed so the Zigbee poke resolution can be exercised without
a runtime.
"""
import asyncio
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


# Entity/device registry stubs the poke path resolves through. Tests mutate
# these dicts to attach sensors to devices with or without a ZHA identifier.
ENTRIES = {}
DEVICES = {}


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
               timedelta=timedelta, expm1=expm1, _LOGGER=logging.getLogger(__name__),
               er=SimpleNamespace(async_get=lambda hass: SimpleNamespace(async_get=ENTRIES.get)),
               dr=SimpleNamespace(async_get=lambda hass: SimpleNamespace(async_get=DEVICES.get)))
    exec(compile(ast.fix_missing_locations(ast.Module(body=nodes, type_ignores=[])),
                 str(ROOT / "coordinator.py"), "exec"), env)
    return env["ACZoneCoordinator"]


Coordinator = load_coordinator()


def state(value, changed_age=0, reported_age=0, **attrs):
    return SimpleNamespace(state=str(value), attributes=attrs,
                           last_changed=NOW - timedelta(seconds=changed_age),
                           last_reported=NOW - timedelta(seconds=reported_age),
                           last_updated=NOW - timedelta(seconds=reported_age))


class StuckSensorTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        ENTRIES.clear()
        DEVICES.clear()
        self.states = {"climate.unit": state("cool", temperature=24),
                       "sensor.room": state(26),
                       "sensor.house": state(23.5),
                       "cover.room": state("open", current_position=50)}
        self.room = {"key": "room", "name": "Room", "temperature_sensor": "sensor.room",
                     "cover": "cover.room", "use_media_presence": False}
        self.services = SimpleNamespace(async_call=AsyncMock())
        hass = SimpleNamespace(states=SimpleNamespace(get=self.states.get), services=self.services)
        entry = SimpleNamespace(data={"climate": "climate.unit",
                                      "house_temperature": "sensor.house"},
                                options={"rooms": [self.room]}, entry_id="test")
        self.c = Coordinator(hass, entry)
        self.c.settings["rooms"]["room"]["target_cool"] = 24
        self.c.settings["rooms"]["room"]["target_heat"] = 24
        self.c.settings["reached_delay"] = 0
        self.c._save = AsyncMock()
        self.c._write_gain_snapshot = AsyncMock()

    def zones(self, mode=Mode.COOL):
        return self.c._calculate_zones(mode)

    def calls_to(self, domain):
        return [c for c in self.services.async_call.call_args_list if c.args[0] == domain]

    # --- read path ---------------------------------------------------------

    def test_just_under_threshold_stays_fresh(self):
        self.states["sensor.room"] = state(26, changed_age=1799, reported_age=0)
        zone = self.zones()["room"]
        self.assertEqual(zone["temperature_status"], "fresh")
        self.assertEqual(zone["temperature"], 26)

    def test_exactly_thirty_minutes_unchanged_is_stuck(self):
        # The sensor keeps re-reporting the same value (reported_age 0), so the
        # freshness path would call it fresh; the value-change clock decides.
        self.states["sensor.room"] = state(26, changed_age=1800, reported_age=0)
        zone = self.zones()["room"]
        self.assertEqual(zone["temperature_status"], "stuck")
        self.assertEqual(zone["temperature"], 26)
        self.assertGreater(zone["demand"], 0)

    def test_frozen_value_falls_back_to_house_average(self):
        self.states["sensor.room"] = state(26, changed_age=2400, reported_age=2400)
        zone = self.zones()["room"]
        self.assertEqual(zone["temperature_status"], "stuck_fallback")
        self.assertEqual(zone["temperature"], 23.5)
        self.assertEqual(zone["demand"], 0)

    def test_fallback_house_average_can_demand_cooling(self):
        self.states["sensor.room"] = state(26, changed_age=2400, reported_age=2400)
        self.states["sensor.house"] = state(26.5)
        zone = self.zones()["room"]
        self.assertEqual(zone["temperature_status"], "stuck_fallback")
        self.assertGreater(zone["demand"], 0)

    def test_frozen_without_house_average_reports_unknown(self):
        self.states["sensor.room"] = state(26, changed_age=2400, reported_age=2400)
        del self.c.entities["house_temperature"]
        zone = self.zones()["room"]
        self.assertEqual(zone["temperature_status"], "stuck_fallback")
        self.assertIsNone(zone["temperature"])

    def test_unavailable_sensor_falls_back_to_house_average(self):
        self.states["sensor.room"] = state("unavailable", changed_age=2400)
        zone = self.zones()["room"]
        self.assertEqual(zone["temperature_status"], "stuck_fallback")
        self.assertEqual(zone["temperature"], 23.5)

    def test_unavailable_sensor_within_threshold_stays_unavailable(self):
        self.states["sensor.room"] = state("unavailable", changed_age=1800)
        zone = self.zones()["room"]
        self.assertEqual(zone["temperature_status"], "stuck")
        self.assertIsNone(zone["temperature"])

    def test_changed_value_ends_the_fallback(self):
        self.states["sensor.room"] = state(26, changed_age=2400, reported_age=2400)
        self.assertEqual(self.zones()["room"]["temperature_status"], "stuck_fallback")
        self.states["sensor.room"] = state(25, changed_age=10, reported_age=10)
        zone = self.zones()["room"]
        self.assertEqual(zone["temperature_status"], "fresh")
        self.assertEqual(zone["temperature"], 25)

    # --- episode management ------------------------------------------------

    def test_first_detection_pokes_and_notifies_once(self):
        ENTRIES["sensor.room"] = SimpleNamespace(device_id="dev1")
        DEVICES["dev1"] = SimpleNamespace(identifiers=(("zha", "aa:bb:cc"),))
        self.states["sensor.room"] = state(26, changed_age=1800, reported_age=0)
        asyncio.run(self.c._manage_stuck_sensors())
        pokes = self.calls_to("zha")
        self.assertEqual(len(pokes), 1)
        self.assertEqual(pokes[0].args[1], "set_zigbee_cluster_attribute")
        self.assertEqual(pokes[0].args[2]["ieee"], "aa:bb:cc")
        self.assertEqual(pokes[0].args[2]["cluster_id"], 3)
        self.assertEqual(pokes[0].args[2]["value"], 5)
        self.assertIs(pokes[0].kwargs.get("blocking"), False)
        notes = self.calls_to("persistent_notification")
        self.assertEqual(len(notes), 1)
        book = self.c.stuck["room"]
        self.assertTrue(book["notified"])
        self.assertEqual(book["last_poke"], NOW)

    def test_repeat_cycle_does_not_repoke_or_renotify(self):
        self.states["sensor.room"] = state(26, changed_age=1800, reported_age=0)
        asyncio.run(self.c._manage_stuck_sensors())
        self.services.async_call.reset_mock()
        asyncio.run(self.c._manage_stuck_sensors())
        self.assertEqual(self.calls_to("zha"), [])
        self.assertEqual(self.calls_to("persistent_notification"), [])

    def test_stuck_sensor_is_repoked_every_thirty_minutes(self):
        # No registry entry: the poke lands on the generic nudge path, whose
        # call count still proves the re-poke cadence.
        self.states["sensor.room"] = state(26, changed_age=1800, reported_age=0)
        asyncio.run(self.c._manage_stuck_sensors())
        self.c.stuck["room"]["last_poke"] = NOW - timedelta(seconds=1800)
        asyncio.run(self.c._manage_stuck_sensors())
        self.assertEqual(len(self.calls_to("homeassistant")), 2)

    def test_fallback_engagement_notifies_once_and_pokes(self):
        self.states["sensor.room"] = state(26, changed_age=2400, reported_age=2400)
        asyncio.run(self.c._manage_stuck_sensors())
        notes = self.calls_to("persistent_notification")
        self.assertEqual(len(notes), 1)
        self.assertIn("house average", notes[0].args[2]["message"])
        self.assertTrue(self.c.stuck["room"]["fallback"])

    def test_recovery_clears_the_episode_and_notifies(self):
        self.c.stuck["room"] = {"notified": True, "fallback": True,
                                "last_poke": NOW - timedelta(seconds=600)}
        self.states["sensor.room"] = state(25.5, changed_age=30, reported_age=30)
        asyncio.run(self.c._manage_stuck_sensors())
        notes = self.calls_to("persistent_notification")
        self.assertEqual(len(notes), 1)
        self.assertIn("responding again", notes[0].args[2]["message"])
        self.assertNotIn("room", self.c.stuck)

    def test_healthy_sensor_is_untouched(self):
        asyncio.run(self.c._manage_stuck_sensors())
        self.services.async_call.assert_not_called()
        self.assertEqual(self.c.stuck, {})

    def test_non_zha_sensor_gets_a_generic_poll_nudge(self):
        ENTRIES["sensor.room"] = SimpleNamespace(device_id="dev1")
        DEVICES["dev1"] = SimpleNamespace(identifiers=(("mqtt", "sensor"),))
        self.states["sensor.room"] = state(26, changed_age=1800, reported_age=0)
        asyncio.run(self.c._manage_stuck_sensors())
        self.assertEqual(self.calls_to("zha"), [])
        nudges = self.calls_to("homeassistant")
        self.assertEqual(len(nudges), 1)
        self.assertEqual(nudges[0].args[1], "update_entity")

    def test_sensor_without_device_entry_still_gets_a_nudge(self):
        self.states["sensor.room"] = state(26, changed_age=1800, reported_age=0)
        asyncio.run(self.c._manage_stuck_sensors())
        self.assertEqual(self.calls_to("zha"), [])
        self.assertEqual(len(self.calls_to("homeassistant")), 1)

    # --- interactions with other subsystems --------------------------------

    async def test_stuck_room_is_excluded_from_internal_gain_tuning(self):
        self.states["sensor.room"] = state(26, changed_age=2400, reported_age=2400)
        before = self.c.settings["rooms"]["room"]["gain"]
        await self.c._hourly_gain_tune(Mode.COOL)
        self.assertEqual(self.c.settings["rooms"]["room"]["gain"], before)

    async def test_stuck_room_does_not_call_the_tuning_script(self):
        self.room["gain_entity"] = "input_number.gain"
        self.states["sensor.room"] = state(26, changed_age=2400, reported_age=2400)
        await self.c._hourly_gain_tune(Mode.COOL)
        self.assertEqual(self.calls_to("script"), [])

    async def test_status_report_marks_stuck_rooms(self):
        self.states["sensor.room"] = state(26, changed_age=2400, reported_age=2400)
        self.c.zone_status = self.zones()
        report = self.c._build_status_report()
        self.assertIn("house average fallback", report)

    async def test_stuck_fallback_room_keeps_conditioning_on(self):
        # A room on the house average is still an active room: it can keep the
        # Daikin cooling and restart it after a controller-owned fan hold.
        self.states["sensor.room"] = state(26, changed_age=2400, reported_age=2400)
        self.states["sensor.house"] = state(26.5)
        await self.c._control_hvac_mode(self.zones(), Mode.COOL)
        self.services.async_call.assert_not_called()


if __name__ == "__main__":
    unittest.main()
