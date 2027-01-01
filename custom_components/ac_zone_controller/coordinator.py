"""Runtime room thermostat and central AC controller."""
from __future__ import annotations

from datetime import timedelta
import json
import logging
from math import expm1
from time import monotonic
from typing import Any

from homeassistant.components.climate.const import HVACMode
from homeassistant.core import Event, HomeAssistant
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.helpers.event import async_call_later, async_track_state_change_event
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .const import *
from .const import is_bedroom

_LOGGER = logging.getLogger(__name__)
CONDITIONING = {HVACMode.HEAT, HVACMode.COOL}
FAN = HVACMode.FAN_ONLY
SOLAR_FAN_SECONDS = 15 * 60
SOLAR_IMPORT_HOLD_SECONDS = 5 * 60
ACTIVE_MEDIA_STATES = {"on", "playing", "paused", "buffering"}


def numeric(state: Any, default: float | None = None) -> float | None:
    """Read a finite numeric entity state."""
    try:
        value = float(state.state)
    except (AttributeError, TypeError, ValueError):
        return default
    return value if value == value and abs(value) != float("inf") else default


class ACZoneCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """Coordinate room thermostats through one manually selected Daikin mode."""

    def __init__(self, hass: HomeAssistant, entry: Any) -> None:
        """Prepare room state, persistent storage, and report scheduling."""
        super().__init__(hass, _LOGGER, config_entry=entry, name=DOMAIN,
                         update_interval=timedelta(seconds=30))
        self.entry = entry
        self.entities = dict(entry.data)
        if outdoor := entry.options.get(CONF_OUTDOOR_TEMPERATURE):
            self.entities[CONF_OUTDOOR_TEMPERATURE] = outdoor
        if battery_soc := entry.options.get(CONF_BATTERY_SOC):
            self.entities[CONF_BATTERY_SOC] = battery_soc
        self.rooms = list(entry.options.get(CONF_ROOMS, []))
        self.bedroom_presence = entry.options.get(CONF_BEDROOM_PRESENCE, False)
        self.settings = dict(DEFAULTS)
        self.settings.update(entry.options.get(CONF_SETTINGS, {}))
        self.settings.setdefault("rooms", {})
        for room in self.rooms:
            heat, cool, gain = ROOM_DEFAULTS.get(room[CONF_ROOM_KEY], (23.5, 22.0, 1.0))
            self.settings["rooms"].setdefault(room[CONF_ROOM_KEY], {
                "target_heat": heat, "target_cool": cool, "gain": gain,
            })
        self._store = Store(hass, 1, f"{DOMAIN}_{entry.entry_id}")
        self._unsubscribers: list[Any] = []
        self._loaded = False
        self._last_mode: str | None = None
        self._pending_mode: str | None = None
        # Keep the conditioning mode across a temporary Fan Only hold. Ownership
        # distinguishes a controller-issued hold from Fan Only selected by the user.
        self.previous_mode: str | None = None
        self.fan_owned = False
        self.target_stable_since: float | None = None
        self.door_hold = False
        self._cancel_door_refresh = None
        self.last_tuned = 0.0
        self.mode_requested_at = 0.0
        self.solar_fan_started: float | None = None
        self.solar_conditioning_mode: HVACMode | None = None
        self.last_solar_tick = 0.0
        self.low_generation_ticks = 0
        self.solar_paused = False
        self.solar_powered_off = False
        self.solar_offset = 0.0
        self.solar_soak_active = False
        # Offset timing is session-local. A restart requires fresh import readings.
        self.solar_import_high: bool | None = None
        self.solar_import_since: float | None = None
        self.solar_offset_baseline: float | None = None
        self.solar_offset_blocked = False
        self.zone_status: dict[str, dict[str, Any]] = {}
        # Stuck-sensor episodes: room key -> {"last_poke", "notified", "fallback"}.
        self.stuck: dict[str, dict[str, Any]] = {}
        self._adjust_states: dict[str, bool] = {}
        # Wait a full interval after startup so loading or reloading the entry
        # does not itself send a status report.
        self.notification_targets = list(
            entry.options.get(CONF_NOTIFICATION_TARGETS, [])
        )
        self.notification_interval = max(
            5,
            int(entry.options.get(
                CONF_NOTIFICATION_INTERVAL, DEFAULT_NOTIFICATION_INTERVAL
            )),
        )
        self._next_notification_at = (
            monotonic() + self.notification_interval * 60
            if self.notification_targets
            else None
        )

    async def async_start(self) -> None:
        """Restore state, watch inputs, and start periodic control."""
        data = await self._store.async_load() or {}
        # Stored runtime tuning wins over setup defaults. Fill in rooms added since the last save.
        self.settings.update(data.get("settings", {}))
        room_settings = self.settings.setdefault("rooms", {})
        for room in self.rooms:
            heat, cool, gain = ROOM_DEFAULTS.get(room[CONF_ROOM_KEY], (23.5, 22.0, 1.0))
            room_settings.setdefault(room[CONF_ROOM_KEY], {
                "target_heat": heat, "target_cool": cool, "gain": gain,
            })
        self.previous_mode = data.get("previous_mode")
        self.fan_owned = bool(data.get("fan_owned", False))
        self.door_hold = bool(data.get("door_hold", False))
        self.last_tuned = float(data.get("last_tuned", 0.0))
        self.solar_paused = bool(data.get("solar_paused", False))
        self.solar_powered_off = bool(data.get("solar_powered_off", False))
        self.low_generation_ticks = int(data.get("low_generation_ticks", 0))
        self._adjust_states = {key: False for key in (CONF_HEAT_ADJUST_UP, CONF_HEAT_ADJUST_DOWN)}
        self._loaded = True
        await self._restore_gain_snapshot()

        watched: set[str] = set()
        # State events can trigger an early refresh. Periodic refreshes also advance timers.
        for value in self.entities.values():
            if isinstance(value, str):
                watched.add(value)
            elif isinstance(value, list):
                watched.update(item for item in value if isinstance(item, str))
        for room in self.rooms:
            watched.update(room.get(key) for key in (
                CONF_ROOM_TEMPERATURE, CONF_ROOM_COVER, CONF_ROOM_ENABLED, CONF_ROOM_GAIN,
                CONF_ROOM_SLEEP_MODE,
            ) if room.get(key))
            watched.update(room.get(CONF_ROOM_PRESENCE, []))
        self._unsubscribers.append(async_track_state_change_event(
            self.hass, list(watched), self._handle_state_change
        ))
        await self.async_config_entry_first_refresh()

    async def async_stop(self) -> None:
        """Remove state and timer listeners."""
        if self._cancel_door_refresh is not None:
            self._cancel_door_refresh()
            self._cancel_door_refresh = None
        for unsubscribe in self._unsubscribers:
            unsubscribe()
        self._unsubscribers.clear()

    async def _handle_state_change(self, event: Event) -> None:
        """Recalculate control and entity state when a watched input changes."""
        await self.async_request_refresh()

    async def _async_update_data(self) -> dict[str, Any]:
        """Run one control cycle and expose the latest coordinator state."""
        if not self._loaded:
            raise UpdateFailed("Controller state has not loaded")
        try:
            await self._control()
            await self._send_status_report_if_due()
            return {
                "rooms": self.zone_status,
                "mode": self.selected_mode(),
                "solar_enabled": bool(self.settings.get("solar_enabled", False)),
                "solar_paused": self.solar_paused,
                "solar_offset": self.solar_offset,
                "solar_soak_active": self.solar_soak_active,
                "external_solar_owner": self.external_solar_owner(),
            }
        except Exception as err:  # noqa: BLE001
            _LOGGER.exception("AC zone control cycle failed")
            raise UpdateFailed(f"AC zone control cycle failed: {err}") from err

    async def _send_status_report_if_due(self) -> None:
        """Send the configured status report on its independent wall-clock interval."""
        if not self.notification_targets or self._next_notification_at is None:
            return
        now = monotonic()
        if now < self._next_notification_at:
            return

        # Advance before calling HA so a transient notify error cannot create a
        # burst of repeated attempts on every 30-second coordinator refresh.
        self._next_notification_at = now + self.notification_interval * 60
        try:
            # Use the modern notify entity action so the configured device
            # entities are explicit recipients instead of an implicit default.
            await self.hass.services.async_call(
                "notify",
                "send_message",
                {
                    "entity_id": self.notification_targets,
                    "title": "AC Zone Controller status",
                    "message": self._build_status_report(),
                },
                blocking=False,
            )
        except Exception:  # noqa: BLE001
            _LOGGER.exception("Could not send the AC status notification")

    def _build_status_report(self) -> str:
        """Format the current system and per-room state for notify entities."""
        house_sensor = self.entities.get(CONF_HOUSE_TEMPERATURE)
        house_state = self.state(house_sensor)
        house_temp = numeric(house_state)
        house_unit = (
            house_state.attributes.get("unit_of_measurement") or "°"
            if house_state
            else "°"
        )
        mode = self.physical_mode() or "unknown"
        lines = [f"Daikin mode: {mode}"]
        if house_temp is not None:
            lines.append(f"House average: {house_temp:.1f}{house_unit}")

        for room in self.rooms:
            key = room[CONF_ROOM_KEY]
            zone = self.zone_status.get(key, {})
            temperature = zone.get("temperature")
            target = zone.get("target")
            temperature_state = self.state(room.get(CONF_ROOM_TEMPERATURE))
            unit = (
                temperature_state.attributes.get("unit_of_measurement") or "°"
                if temperature_state
                else "°"
            )
            temperature_text = (
                f"{temperature:.1f}{unit}" if temperature is not None else "unavailable"
            )
            if zone.get("temperature_status") == "stale":
                temperature_text = "stale (excluded from demand)"
            elif zone.get("temperature_status") == "stuck":
                temperature_text = f"{temperature_text} (frozen, wake poke queued)"
            elif zone.get("temperature_status") == "stuck_fallback":
                temperature_text = f"{temperature_text} (house average fallback)"
            target_text = f"{target:.1f}{unit}" if target is not None else "not active"
            cover_state = self.state(room.get(CONF_ROOM_COVER))
            position = (
                cover_state.attributes.get("current_position")
                if cover_state
                else None
            )
            vent_text = f"{position}%" if position is not None else (
                cover_state.state if cover_state else "unavailable"
            )
            occupied = "yes" if zone.get("occupied") else "no"
            enabled = "yes" if zone.get("enabled") else "no"
            lines.append(
                f"{room[CONF_ROOM_NAME]}: {temperature_text}; target {target_text}; "
                f"occupied {occupied}; enabled {enabled}; vent {vent_text}"
            )
        return "\n".join(lines)

    def state(self, entity_id: str | None) -> Any:
        """Return a live Home Assistant state, if the entity is available."""
        return self.hass.states.get(entity_id) if entity_id else None

    def physical_mode(self) -> str | None:
        """Read the mode currently selected on the physical Daikin entity."""
        state = self.state(self.entities.get(CONF_CLIMATE))
        return str(state.state) if state else None

    def room_temperature(self, room: dict[str, Any]) -> tuple[float | None, str, float | None]:
        """Resolve a room temperature, falling back to the house average when frozen.

        last_reported advances for an unchanged sensor report; last_changed does
        not. Older HA versions fall back to last_updated. The periodic control
        refresh expires silent sensors even when no state-change event arrives.
        """
        state = self.state(room.get(CONF_ROOM_TEMPERATURE))
        value = numeric(state)
        # last_changed only moves when the value itself changes, so a sensor that
        # keeps re-reporting the same reading (or one that went silent and is
        # unavailable) ages out here. The wake poke and alerts are handled by
        # _manage_stuck_sensors(); this read path only decides which value the
        # room runs on: the last known value while the poke is in flight, then
        # the house average until the sensor reports a changed value again.
        changed = getattr(state, "last_changed", None)
        try:
            unchanged = (dt_util.utcnow() - changed).total_seconds()
        except (TypeError, AttributeError):
            unchanged = None
        if unchanged is not None and unchanged >= STUCK_AFTER_SECONDS:
            if unchanged < STUCK_FALLBACK_AFTER_SECONDS:
                return value, "stuck", unchanged
            house = numeric(self.state(self.entities.get(CONF_HOUSE_TEMPERATURE)))
            if house is None:
                return None, "stuck_fallback", unchanged
            return house, "stuck_fallback", unchanged
        if value is None:
            return None, "unavailable", None
        reported = getattr(state, "last_reported", None)
        if reported is None:
            reported = getattr(state, "last_updated", None)
        try:
            age = (dt_util.utcnow() - reported).total_seconds()
        except (TypeError, AttributeError):
            return None, "unknown_age", None
        if age < 0:
            return None, "unknown_age", None
        max_age = self.setting("temperature_max_age", default=120.0) * 60
        if age >= max_age:
            return None, "stale", age
        return value, "fresh", age

    async def _manage_stuck_sensors(self) -> None:
        """Queue wake pokes and alerts for rooms whose sensors stopped responding."""
        now = dt_util.utcnow()
        for room in self.rooms:
            key = room[CONF_ROOM_KEY]
            state = self.state(room.get(CONF_ROOM_TEMPERATURE))
            changed = getattr(state, "last_changed", None)
            try:
                unchanged = (now - changed).total_seconds()
            except (TypeError, AttributeError):
                unchanged = None
            if unchanged is None or unchanged < STUCK_AFTER_SECONDS:
                book = self.stuck.pop(key, None)
                if book and (book.get("notified") or book.get("fallback")):
                    await self._notify_room(
                        key,
                        f"{room[CONF_ROOM_NAME]} temperature sensor is responding "
                        "again; the physical reading is back in control.",
                    )
                continue
            book = self.stuck.setdefault(key, {})
            if unchanged < STUCK_FALLBACK_AFTER_SECONDS and not book.get("notified"):
                book["notified"] = True
                await self._notify_room(
                    key,
                    f"{room[CONF_ROOM_NAME]} temperature has not changed for "
                    f"{int(unchanged // 60)} minutes. A wake signal has been "
                    "queued for the sensor; if it stays silent the house average "
                    "takes over for that room shortly.",
                )
            if unchanged >= STUCK_FALLBACK_AFTER_SECONDS and not book.get("fallback"):
                book["fallback"] = True
                await self._notify_room(
                    key,
                    f"{room[CONF_ROOM_NAME]} temperature sensor is still frozen; "
                    "the house average is now used for that room until the sensor "
                    "reports a changed value.",
                )
            if (
                book.get("last_poke") is None
                or (now - book["last_poke"]).total_seconds() >= STUCK_REPOKE_SECONDS
            ):
                book["last_poke"] = now
                await self._poke_sensor_device(room)

    async def _poke_sensor_device(self, room: dict[str, Any]) -> bool:
        """Queue a wake-up write for the sensor's Zigbee device when one exists."""
        entity_id = room.get(CONF_ROOM_TEMPERATURE)
        ieee = None
        try:
            entry = er.async_get(self.hass).async_get(entity_id)
            if entry is not None and entry.device_id:
                device = dr.async_get(self.hass).async_get(entry.device_id)
                if device is not None:
                    ieee = next(
                        (
                            ident
                            for domain, ident in device.identifiers
                            if domain == "zha"
                        ),
                        None,
                    )
        except Exception:  # noqa: BLE001 - registry lookups must never stall control
            _LOGGER.debug("Could not resolve a device for %s", entity_id, exc_info=True)
        if ieee:
            # An Identify-cluster write wakes most battery devices at their next
            # check-in. Fire and forget: the call can block until the device answers.
            await self.hass.services.async_call(
                "zha",
                "set_zigbee_cluster_attribute",
                {
                    "ieee": ieee,
                    "endpoint_id": 1,
                    "cluster_id": 3,
                    "cluster_type": "in",
                    "attribute": 0,
                    "value": 5,
                },
                blocking=False,
            )
            _LOGGER.info("Queued a Zigbee wake poke for %s", entity_id)
            return True
        # Sensors on other integrations get a generic poll nudge instead.
        await self.hass.services.async_call(
            "homeassistant",
            "update_entity",
            {"entity_id": entity_id},
            blocking=False,
        )
        return False

    async def _notify_room(self, key: str, message: str) -> None:
        """Raise a persistent notification about a room's sensor health."""
        name = next(
            (
                room[CONF_ROOM_NAME]
                for room in self.rooms
                if room[CONF_ROOM_KEY] == key
            ),
            key,
        )
        _LOGGER.warning("AC sensor: %s", message)
        await self.hass.services.async_call(
            "persistent_notification",
            "create",
            {"title": f"AC temperature sensor: {name}", "message": message},
            blocking=False,
        )

    def selected_mode(self) -> str | None:
        """Return the user's heat/cool choice through temporary fan-only periods."""
        mode = self.physical_mode()
        if mode in CONDITIONING:
            return mode
        if mode == FAN:
            return self.previous_mode if self.previous_mode in CONDITIONING else None
        if mode == HVACMode.OFF and self.solar_powered_off:
            return self.previous_mode
        return None

    def setting(self, key: str, room: str | None = None, default: float = 0.0) -> float:
        """Read a global setting or a room-specific setting with a fallback."""
        if room:
            return float(self.settings.setdefault("rooms", {}).setdefault(room, {}).get(key, default))
        return float(self.settings.get(key, default))

    def room_target(self, key: str, mode: str) -> float:
        """Choose the saved heat or cool target for one room."""
        field = "target_heat" if mode == HVACMode.HEAT else "target_cool"
        default = 23.5 if mode == HVACMode.HEAT else 22.0
        return self.setting(field, key, default)

    def gain(self, room: dict[str, Any]) -> float:
        """Read a room gain helper when present, otherwise use the saved gain."""
        entity = room.get(CONF_ROOM_GAIN)
        if entity:
            value = numeric(self.state(entity))
            if value is not None:
                return max(0.1, min(value, 2.0))
        return self.setting("gain", room[CONF_ROOM_KEY], 1.0)

    def enabled(self, room: dict[str, Any]) -> bool:
        """Check the optional room-enable helper; unconfigured rooms stay enabled."""
        entity = room.get(CONF_ROOM_ENABLED)
        if not entity:
            return True
        state = self.state(entity)
        return bool(state and state.state == "on")

    def occupied(self, room: dict[str, Any]) -> bool:
        """Check presence in living areas and bedrooms with presence enabled."""
        # Room opt-out applies everywhere. Bedrooms also have a shared opt-in.
        if not room.get(CONF_ROOM_USE_MEDIA_PRESENCE, True):
            return True
        if is_bedroom(room) and not self.bedroom_presence:
            return True
        players = room.get(CONF_ROOM_PRESENCE, [])
        if not players:
            return True
        return any((state := self.state(entity)) is not None and state.state in ACTIVE_MEDIA_STATES
                   for entity in players)

    def _update_door_hold(self) -> None:
        """Latch after one door stays open, then wait for all doors to stay closed."""
        contacts = [self.state(entity) for entity in self.entities.get(CONF_DOORS, [])]
        now = dt_util.utcnow()
        remaining = None
        if not contacts:
            self.door_hold = False
        elif self.door_hold:
            # An unavailable contact cannot confirm that all doors are closed.
            if all(contact is not None and contact.state == "off" for contact in contacts):
                last_closed = max(contact.last_changed for contact in contacts)
                remaining = self.setting("door_close_delay", default=60.0) - (
                    now - last_closed
                ).total_seconds()
                self.door_hold = remaining > 0
        else:
            opened = [contact.last_changed for contact in contacts
                      if contact is not None and contact.state == "on"]
            if opened:
                # Use each contact's own open edge so different doors cannot share a timer.
                remaining = self.setting("door_open_delay", default=30.0) - (
                    now - min(opened)
                ).total_seconds()
                self.door_hold = remaining <= 0

        if self._cancel_door_refresh is not None:
            self._cancel_door_refresh()
            self._cancel_door_refresh = None
        if remaining is not None and remaining > 0:
            self._cancel_door_refresh = async_call_later(
                self.hass, remaining, self._async_door_timeout
            )

    async def _async_door_timeout(self, _now: Any) -> None:
        """Reevaluate HVAC as soon as an open or closed delay expires."""
        self._cancel_door_refresh = None
        await self.async_request_refresh()

    def external_solar_owner(self) -> bool:
        """Check the external JARVIS flag before issuing solar-related mode changes."""
        entity = self.entities.get(CONF_SOLAR_ACTIVE)
        state = self.state(entity)
        return bool(state and state.state == "on")

    async def _control(self) -> None:
        """Coordinate room demand while preserving the Daikin's manual heat/cool choice."""
        await self._process_heating_adjustments()
        # Sensor health runs even when smart control is off: frozen sensors get
        # wake pokes and alerts regardless of whether the controller acts on them.
        await self._manage_stuck_sensors()
        if not self.smart_control_enabled():
            self.solar_fan_started = None
            self.solar_conditioning_mode = None
            self._reset_solar_offset()
            self.zone_status = self._calculate_zones(self.selected_mode())
            return
        previous_fan_owned = self.fan_owned
        previous_door_hold = self.door_hold
        self._observe_mode(self.physical_mode())
        self._update_door_hold()
        if self.fan_owned != previous_fan_owned or self.door_hold != previous_door_hold:
            await self._save()
        mode = self.selected_mode()
        external_owner = self.external_solar_owner()
        solar_owns_mode = False

        self.zone_status = self._calculate_zones(mode)
        # The configured outdoor sensor selects the automatic solar mode path.
        # Installations without it continue through the legacy solar logic below.
        auto_solar = (
            self.settings.get("solar_enabled")
            and self.entities.get(CONF_OUTDOOR_TEMPERATURE)
            and not external_owner
        )
        if not auto_solar:
            self.solar_fan_started = None
            self.solar_conditioning_mode = None
            self._reset_solar_offset()

        if auto_solar:
            solar_owns_mode = await self._solar_auto_mode(mode)
            # Open enabled room vents for mixing only during the initial fan window.
            if (
                self.physical_mode() == FAN
                and self.fan_owned
                and solar_owns_mode
                and self.solar_fan_started is not None
                and monotonic() - self.solar_fan_started < SOLAR_FAN_SECONDS
                and not self.door_hold
            ):
                for zone in self.zone_status.values():
                    zone["desired_position"] = 100.0 if zone["enabled"] else 0.0
                await self._control_vents(self.zone_status, circulate=True)
            else:
                await self._control_vents(self.zone_status)
            if solar_owns_mode:
                if self.physical_mode() in CONDITIONING and self._pending_mode != FAN:
                    await self._set_central_target(self.zone_status, mode)
                await self._hourly_gain_tune(mode)
                return
        else:
            await self._control_vents(self.zone_status)
        if external_owner:
            # JARVIS owns Daikin mode and setpoint while its flag is on.
            self.target_stable_since = None
        else:
            if self.physical_mode() in CONDITIONING and mode in CONDITIONING:
                await self._set_central_target(self.zone_status, mode)
            pause_required = self._conditioning_pause_required(self.zone_status, mode)
            if pause_required:
                if self.physical_mode() in CONDITIONING:
                    await self._set_mode(FAN, preserve=mode)
                solar_owns_mode = True
            elif mode == HVACMode.COOL and not auto_solar:
                solar_owns_mode = await self._solar_control()
            if not solar_owns_mode:
                await self._control_hvac_mode(self.zone_status, mode)
        await self._hourly_gain_tune(mode)

    def smart_control_enabled(self) -> bool:
        """Check the optional master-enable helper."""
        entity = self.entities.get(CONF_SMART_CONTROL)
        if not entity:
            return True
        state = self.state(entity)
        return bool(state and state.state == "on")

    async def _process_heating_adjustments(self) -> None:
        """Apply momentary half-degree room heating target nudges."""
        for key, direction in ((CONF_HEAT_ADJUST_UP, 1), (CONF_HEAT_ADJUST_DOWN, -1)):
            entity = self.entities.get(key)
            if not entity:
                continue
            state = self.state(entity)
            is_on = bool(state and state.state == "on")
            if is_on and not self._adjust_states.get(key, False):
                step = self.setting("heating_adjust_step", default=0.5)
                for room in self.rooms:
                    room_key = room[CONF_ROOM_KEY]
                    old = self.room_target(room_key, HVACMode.HEAT)
                    self.settings["rooms"][room_key]["target_heat"] = max(16.0, min(30.0, old + direction * step))
                await self.hass.services.async_call(
                    "input_boolean", "turn_off", {"entity_id": entity}, blocking=False
                )
                await self._save()
            self._adjust_states[key] = is_on
    def _observe_mode(self, mode: str | None) -> None:
        """Treat physical heat/cool changes as explicit user choices."""
        # A matching pending mode confirms our service call. An unrelated mode
        # change can invalidate the remembered solar session.
        if mode in CONDITIONING:
            if self._pending_mode == mode:
                self._pending_mode = None
                self.previous_mode = mode
                self.fan_owned = False
            elif mode != self._last_mode:
                self.previous_mode = mode
                self.fan_owned = False
                self.solar_powered_off = False
        elif mode == FAN and mode != self._last_mode:
            if self._pending_mode == FAN:
                self.fan_owned = True
                self._pending_mode = None
            elif self._last_mode is not None:
                self.fan_owned = False
        elif mode == HVACMode.OFF:
            self.fan_owned = False
            self._pending_mode = None
        if mode != self._last_mode and mode != self.solar_conditioning_mode and mode != FAN:
            self.solar_conditioning_mode = None
            self.solar_fan_started = None
        self._last_mode = mode

    def _calculate_zones(self, mode: str | None) -> dict[str, dict[str, Any]]:
        """Build each room's demand and display state from its sensor and target."""
        result: dict[str, dict[str, Any]] = {}
        tolerance = self.setting("temperature_tolerance", default=0.6)
        minimum = self.setting("vent_at_target", default=10.0)
        differential = self.setting(
            "cold_differential" if mode == HVACMode.COOL else "hot_differential",
            default=1.0,
        )
        for room in self.rooms:
            key = room[CONF_ROOM_KEY]
            temp, temperature_status, temperature_age = self.room_temperature(room)
            enabled, occupied = self.enabled(room), self.occupied(room)
            target = self.room_target(key, mode) if mode in CONDITIONING else None
            error = demand = desired = 0.0
            reached = False
            if temp is not None and target is not None and enabled and occupied:
                # Positive error means the room needs more conditioning in either mode.
                error = round(temp - target if mode == HVACMode.COOL else target - temp, 3)
                reached = abs(error) <= tolerance
                if reached:
                    # Near-target airflow is independent of compressor demand.
                    desired = minimum
                if error > tolerance:
                    demand = error
                    progress = min(1.0, (error - tolerance) * self.gain(room) / differential)
                    # Normalise the exponential so full progress always yields 100%.
                    desired = minimum + (100.0 - minimum) * expm1(2.0 * progress) / expm1(2.0)
            # Fixed duct balancing is deliberately separate from learned gain.
            balance = max(0.5, min(1.0, self.setting("airflow_balance", key, 1.0)))
            desired *= balance
            result[key] = {
                "name": room[CONF_ROOM_NAME], "temperature": temp, "target": target,
                "temperature_status": temperature_status,
                "temperature_age_seconds": temperature_age,
                "error": error if temp is not None and target is not None else None,
                "enabled": enabled, "occupied": occupied, "demand": demand,
                "desired_position": desired, "reached": reached, "airflow_balance": balance,
                "sleep_mode": room.get(CONF_ROOM_SLEEP_MODE) if is_bedroom(room) else None,
                "cover": room[CONF_ROOM_COVER], "mode": mode,
            }
        return result

    async def _control_vents(
        self, zones: dict[str, dict[str, Any]], *, circulate: bool = False
    ) -> None:
        """Apply Sleep Mode directly and move toward normal targets in steps."""
        step = self.setting("vent_step", default=10.0)
        fan_only = self.physical_mode() == FAN
        for zone in zones.values():
            sleep_mode = self.state(zone["sleep_mode"]) if fan_only and zone["enabled"] else None
            sleep_airflow = sleep_mode is not None and sleep_mode.state == "on"
            if sleep_airflow:
                # Sleep Mode is a fan-only vent override. It leaves room demand alone.
                zone["desired_position"] = 100.0
            if zone["temperature"] is None and not (circulate or sleep_airflow):
                # Hold the damper's last position while its temperature is missing.
                continue
            desired = (
                zone["desired_position"]
                if zone["enabled"] and (circulate or zone["occupied"] or sleep_airflow)
                else 0.0
            )
            state = self.state(zone["cover"])
            if state is None:
                continue
            current = state.attributes.get("current_position")
            if current is None:
                service = "open_cover" if desired > 0 else "close_cover"
                await self.hass.services.async_call("cover", service,
                                                    {"entity_id": zone["cover"]}, blocking=False)
                continue
            current = float(current)
            if abs(desired - current) < 1:
                continue
            # Sleep Mode opens in one command. Only normal airflow uses stepped movement.
            position = (
                100 if sleep_airflow
                else max(0, min(100, round(current + max(-step, min(step, desired - current)))))
            )
            await self.hass.services.async_call(
                "cover", "set_cover_position",
                {"entity_id": zone["cover"], "position": position}, blocking=False
            )

    async def _set_central_target(self, zones: dict[str, dict[str, Any]], mode: str) -> None:
        """Set one shared Daikin target using the room with the strongest demand."""
        eligible = [z for z in zones.values() if z["enabled"] and z["occupied"]
                    and z["temperature"] is not None and z["target"] is not None]
        if not eligible:
            return
        requesting = [z for z in eligible if z["demand"] > 0]
        # The Daikin accepts one setpoint. Prefer the room asking for the most conditioning.
        chosen = max(requesting or eligible,
                     key=lambda z: z["demand"] if requesting else abs(z["error"] or 0))
        target = float(chosen["target"])
        state = self.state(self.entities.get(CONF_CLIMATE))
        if state is None:
            return
        if mode == HVACMode.COOL and self.settings.get("solar_enabled"):
            current_temperature = state.attributes.get("current_temperature")
            # Drop the offset if the unit may stop cooling while a zone is still warm.
            if (
                requesting
                and self.solar_offset > 0
                and self.solar_conditioning_mode == HVACMode.COOL
                and isinstance(current_temperature, (int, float))
                and current_temperature <= target + self.solar_offset
            ):
                self.solar_offset = 0.0
                self.solar_offset_blocked = True
            target += self.solar_offset
            if self.solar_soak_active:
                # Export soak (battery full, real surplus): pull the shared
                # setpoint to the floor so surplus PV cools the house instead
                # of leaving it. The import rule above still wins if the
                # compressor's draw would tip the house into grid import.
                target = min(target, self.setting("solar_soak_floor", default=23.0))
        try:
            current = float(state.attributes.get("temperature"))
        except (TypeError, ValueError):
            current = None
        if current is None or abs(current - target) >= 0.1:
            await self.hass.services.async_call(
                "climate", "set_temperature",
                {"entity_id": self.entities[CONF_CLIMATE], "temperature": round(target, 1)},
                blocking=False,
            )

    async def _control_hvac_mode(self, zones: dict[str, dict[str, Any]], mode: str | None) -> None:
        """Use fan-only temporarily; never select or switch heat/cool."""
        if mode not in CONDITIONING or self.external_solar_owner():
            self.target_stable_since = None
            return
        if self._conditioning_pause_required(zones, mode):
            if self.physical_mode() in CONDITIONING:
                await self._set_mode(FAN, preserve=mode)
            return
        if self.physical_mode() == FAN and self.fan_owned and self.previous_mode in CONDITIONING:
            await self._set_mode(self.previous_mode)

    def _conditioning_pause_required(self, zones: dict[str, dict[str, Any]], mode: str | None) -> bool:
        """Prioritize open doors and a stable room target over solar cooling."""
        if mode not in CONDITIONING:
            self.target_stable_since = None
            return False
        now = dt_util.utcnow().timestamp()
        active = [z for z in zones.values() if z["enabled"] and z["occupied"]
                  and z["temperature"] is not None]
        # A room on the satisfied side of its target also has zero demand.
        all_reached = bool(active) and all(z["demand"] == 0 for z in active)
        if all_reached:
            self.target_stable_since = self.target_stable_since or now
        else:
            self.target_stable_since = None
        held = (all_reached and self.target_stable_since is not None
                and now - self.target_stable_since >= self.setting("reached_delay", default=5))
        return not active or self.door_hold or held

    def _reset_solar_offset(self) -> None:
        """Clear the power tracking for the current cooling session."""
        self.solar_offset = 0.0
        self.solar_soak_active = False
        self.solar_import_high = None
        self.solar_import_since = None
        self.solar_offset_baseline = None
        self.solar_offset_blocked = False

    def _update_solar_offset(self, grid: float | None, demand: float, now: float) -> None:
        """Adjust the Daikin target after sustained import or recovery."""
        if grid is None or not demand:
            self._reset_solar_offset()
            return

        high = grid > self.setting("solar_grid_limit", default=50)
        # A change in import status restarts the timer in either direction.
        if high != self.solar_import_high or self.solar_import_since is None:
            self.solar_import_high = high
            self.solar_import_since = now

        if self.solar_offset_baseline is not None and demand >= self.solar_offset_baseline + 0.5:
            # Protect room comfort and wait for a power recovery before retrying.
            self.solar_offset = 0.0
            self.solar_offset_blocked = True

        if now - self.solar_import_since < SOLAR_IMPORT_HOLD_SECONDS:
            return
        if not high:
            self.solar_offset = 0.0
            self.solar_offset_baseline = None
            self.solar_offset_blocked = False
        elif not self.solar_offset and not self.solar_offset_blocked:
            self.solar_offset = 1.0
            self.solar_offset_baseline = demand

    async def _solar_auto_mode(self, mode: str | None) -> bool:
        """Keep cooling on demand and use solar availability to trim the setpoint."""
        physical = self.physical_mode()
        now = monotonic()
        if self._pending_mode is not None:
            if now - self.mode_requested_at < 60:
                return True
            self._pending_mode = None

        grid = numeric(self.state(self.entities.get(CONF_GRID_POWER)))
        if physical == HVACMode.COOL:
            # Adopt existing cooling immediately. Solar can adjust effort without a fan cycle.
            self.solar_conditioning_mode = HVACMode.COOL
            self.solar_fan_started = None
            demand = max((zone["demand"] for zone in self.zone_status.values()), default=0.0)
            self._update_solar_offset(grid, demand, now)
            if self._conditioning_pause_required(self.zone_status, HVACMode.COOL):
                await self._set_mode(FAN, preserve=HVACMode.COOL)
            return True

        self._reset_solar_offset()
        cooling_hold = (
            physical == FAN and self.fan_owned and mode == HVACMode.COOL
        )
        if cooling_hold:
            # A door or satisfied-room hold can resume cooling directly when demand returns.
            if not self.door_hold and any(zone["demand"] > 0 for zone in self.zone_status.values()):
                self.solar_fan_started = None
                await self._set_mode(HVACMode.COOL, solar=True)
                return True

        in_cycle = cooling_hold or (
            physical == FAN and self.fan_owned and self.solar_fan_started is not None
        )
        if physical != HVACMode.HEAT and not (physical == FAN and self.fan_owned):
            self.solar_fan_started = None
            return False
        if self.door_hold:
            return in_cycle

        indoor = numeric(self.state(self.entities.get(CONF_HOUSE_TEMPERATURE)))
        outdoor = numeric(self.state(self.entities.get(CONF_OUTDOOR_TEMPERATURE)))
        generation = numeric(self.state(self.entities.get(CONF_SOLAR_GENERATION)))
        load = numeric(self.state(self.entities.get(CONF_SOLAR_LOAD)))
        if (
            generation is None
            or generation < self.setting("solar_resume_generation", default=500)
            or load is None or grid is None
            or grid > self.setting("solar_grid_limit", default=50)
            or indoor is None or outdoor is None
        ):
            # These checks gate a new mode. Keep an existing fan timer while power recovers.
            return in_cycle

        cooling_target = self.setting("solar_cool_temperature", default=26.0)
        heating_target = self.entry.options.get(CONF_SOLAR_HEAT_TARGET, 23.5)
        requested_mode = None
        if outdoor > cooling_target and indoor > cooling_target:
            requested_mode = HVACMode.COOL
        elif outdoor < 15.0 and indoor < heating_target:
            requested_mode = HVACMode.HEAT
        if requested_mode is None or not any(
            zone["demand"] > 0 for zone in self._calculate_zones(requested_mode).values()
        ):
            return in_cycle

        if physical == HVACMode.HEAT:
            if requested_mode == physical:
                return False
            await self._set_mode(FAN, preserve=mode)
            return True
        if self.solar_fan_started is None:
            self.solar_fan_started = now
        if now - self.solar_fan_started >= SOLAR_FAN_SECONDS:
            await self._set_mode(requested_mode, solar=True)
            self.solar_conditioning_mode = requested_mode
            self.solar_fan_started = None
        return True

    async def _solar_control(self) -> bool:
        """Run solar protection only if the user has already selected cool."""
        # Legacy path for installations that have no outdoor temperature sensor.
        if not self.settings.get("solar_enabled") or self.external_solar_owner():
            # Another owner (or nobody) holds the baton: drop the soak flag so
            # a stale soak clamp cannot outlive its solar session.
            self.solar_soak_active = False
            return False
        if not all(self.entities.get(key) for key in (
            CONF_SOLAR_GENERATION, CONF_SOLAR_LOAD, CONF_GRID_POWER
        )):
            return False
        now = dt_util.utcnow().timestamp()
        if now - self.last_solar_tick >= 300:
            self.last_solar_tick = now
            generation = numeric(self.state(self.entities.get(CONF_SOLAR_GENERATION)))
            load = numeric(self.state(self.entities.get(CONF_SOLAR_LOAD)))
            if generation is None or load is None:
                self.solar_soak_active = False
                return False
            if generation < self.setting("solar_low_generation", default=100):
                self.low_generation_ticks += 1
                if self.low_generation_ticks >= 3 and not self.solar_paused:
                    self.solar_paused = True
                    self.solar_soak_active = False
                    if self.settings.get("solar_stop_handback", False):
                        # Gentle handback: leave the unit in fan-only with the
                        # cooling choice preserved so the zone/night routines
                        # keep control; the compressor stops drawing power.
                        if self.physical_mode() == HVACMode.COOL:
                            await self._set_mode(FAN, preserve=HVACMode.COOL)
                    else:
                        power = self.entities.get(CONF_POWER_SWITCH)
                        if power:
                            await self.hass.services.async_call(
                                "switch", "turn_off", {"entity_id": power}, blocking=False
                            )
                        else:
                            await self.hass.services.async_call(
                                "climate", "set_hvac_mode",
                                {"entity_id": self.entities[CONF_CLIMATE], "hvac_mode": HVACMode.OFF},
                                blocking=False,
                            )
                            self.solar_powered_off = True
                    await self._save()
                return True

            self.low_generation_ticks = 0
            if self.solar_paused and generation >= self.setting("solar_resume_generation", default=500):
                self.solar_paused = False
                # With the gentle handback nothing was switched off, so resuming
                # only clears the pause; the normal control loop owns the mode.
                if not self.settings.get("solar_stop_handback", False):
                    power = self.entities.get(CONF_POWER_SWITCH)
                    if power:
                        await self.hass.services.async_call(
                            "switch", "turn_on", {"entity_id": power}, blocking=False
                        )
                    elif self.solar_powered_off and self.previous_mode == HVACMode.COOL:
                        await self.hass.services.async_call(
                            "climate", "set_hvac_mode",
                            {"entity_id": self.entities[CONF_CLIMATE], "hvac_mode": HVACMode.COOL},
                            blocking=False,
                        )
                        self.solar_powered_off = False
                await self._save()

        if self.solar_paused:
            return True
        grid = numeric(self.state(self.entities.get(CONF_GRID_POWER)))
        if grid is None:
            self.solar_soak_active = False
            return False
        if grid > self.setting("solar_grid_limit", default=50):
            if self.physical_mode() == HVACMode.COOL:
                await self._set_mode(FAN, preserve=HVACMode.COOL)
            self.solar_offset = 1.5
            return True

        average = numeric(self.state(self.entities.get(CONF_HOUSE_TEMPERATURE)))
        if average is not None:
            if average < self.setting("solar_fan_temperature", default=24.3):
                if self.physical_mode() == HVACMode.COOL:
                    await self._set_mode(FAN, preserve=HVACMode.COOL)
            elif (average >= self.setting("solar_cool_temperature", default=26.0)
                  and self.physical_mode() == FAN and self.fan_owned
                  and self.previous_mode == HVACMode.COOL):
                await self._set_mode(HVACMode.COOL)

        # Negative grid flow means export; export is available AC headroom.
        export = max(0.0, -grid)
        generation = numeric(self.state(self.entities.get(CONF_SOLAR_GENERATION)))
        load = numeric(self.state(self.entities.get(CONF_SOLAR_LOAD)))
        if generation is not None and load is not None:
            export = min(export, max(0.0, generation - load))
        soc = numeric(self.state(self.entities.get(CONF_BATTERY_SOC)))
        battery_charging = (
            soc is not None
            and soc < self.setting("solar_battery_full_soc", default=99.5)
        )
        if battery_charging:
            # Battery priority: measured grid already nets the battery's
            # charge draw, but a mid-charge battery can sit near 0 W import
            # while quietly eating the PV that cooling would use. Reserve the
            # headroom for the charge so it completes before sunset; the
            # setpoint offset eases to the slowest allowed level.
            export = 0.0
        # Export soak: battery full (or unknown) and real surplus. Surplus
        # that would be exported cools the house instead; the clamp in
        # _set_central_target pulls the shared setpoint to the soak floor.
        self.solar_soak_active = bool(
            not battery_charging
            and export >= self.setting("solar_soak_watts", default=2000.0)
        )
        reference = max(1.0, self.setting("solar_headroom_reference", default=500))
        self.solar_offset = max(-1.5, min(1.5, (reference - export) / reference * 1.5))
        return True

    async def _hourly_gain_tune(self, mode: str | None) -> None:
        """Use the existing script or reproduce its thresholds for internal gains."""
        if mode not in CONDITIONING:
            return
        now = dt_util.utcnow().timestamp()
        if now - self.last_tuned < 3600:
            return
        self.last_tuned = now
        climate = self.state(self.entities.get(CONF_CLIMATE))
        try:
            unit_target = float(climate.attributes.get("temperature"))
        except (AttributeError, TypeError, ValueError):
            unit_target = None
        for room in self.rooms:
            # A silent sensor must not increase gain or call the tuning script.
            # A stuck room riding the house average must not either.
            temp, temperature_status, _ = self.room_temperature(room)
            if temp is None or temperature_status in ("stuck", "stuck_fallback"):
                continue
            gain_entity = room.get(CONF_ROOM_GAIN)
            if gain_entity:
                # A configured helper delegates tuning to the existing Home Assistant script.
                try:
                    await self.hass.services.async_call(
                        "script", "ac_auto_tune_gain",
                        {"room_temp_sensor": room[CONF_ROOM_TEMPERATURE],
                         "gain_input_number": gain_entity},
                        blocking=True,
                    )
                except Exception:  # noqa: BLE001
                    _LOGGER.exception("Gain tuning failed for %s", room[CONF_ROOM_NAME])
                continue
            if temp is None or unit_target is None:
                continue
            diff = abs(temp - unit_target)
            key = room[CONF_ROOM_KEY]
            gain = self.gain(room)
            if diff > 1.5:
                gain = min(gain + 0.1, 2.0)
            elif diff < 0.3:
                gain = max(gain - 0.05, 0.5)
            self.settings["rooms"][key]["gain"] = gain
        await self._save()
        await self._write_gain_snapshot()

    async def _restore_gain_snapshot(self) -> None:
        """Restore configured gain helpers from the optional JSON snapshot."""
        entity = self.entities.get(CONF_GAIN_SNAPSHOT)
        state = self.state(entity)
        if not state or not state.state:
            return
        try:
            snapshot = json.loads(state.state)
        except (TypeError, ValueError):
            _LOGGER.warning("Ignoring invalid AC gain snapshot in %s", entity)
            return
        if not isinstance(snapshot, dict):
            _LOGGER.warning("Ignoring non-object AC gain snapshot in %s", entity)
            return
        for room in self.rooms:
            gain_entity = room.get(CONF_ROOM_GAIN)
            value = snapshot.get(room[CONF_ROOM_KEY])
            try:
                gain = max(0.5, min(2.0, float(value)))
            except (TypeError, ValueError):
                continue
            if gain_entity:
                try:
                    await self.hass.services.async_call(
                        "input_number", "set_value",
                        {"entity_id": gain_entity, "value": gain}, blocking=True,
                    )
                except Exception:  # noqa: BLE001
                    _LOGGER.exception("Could not restore gain for %s", room[CONF_ROOM_NAME])
                    continue
            self.settings["rooms"][room[CONF_ROOM_KEY]]["gain"] = gain
        await self._save()

    async def _write_gain_snapshot(self) -> None:
        """Keep the optional JSON snapshot synchronized with current gains."""
        entity = self.entities.get(CONF_GAIN_SNAPSHOT)
        if not entity:
            return
        snapshot: dict[str, float] = {}
        for room in self.rooms:
            key = room[CONF_ROOM_KEY]
            snapshot[key] = round(self.gain(room), 3)
        await self.hass.services.async_call(
            "input_text", "set_value",
            {"entity_id": entity, "value": json.dumps(snapshot, separators=(",", ":"))},
            blocking=False,
        )

    async def _set_mode(self, mode: str, *, preserve: str | None = None, solar: bool = False) -> None:
        """Set fan temporarily or restore the user's earlier mode."""
        # Track the request before dispatch. The entity reports the new mode asynchronously.
        physical = self.physical_mode()
        if self._pending_mode == mode and monotonic() - self.mode_requested_at < 60:
            return
        if mode == FAN:
            if physical in CONDITIONING:
                self.previous_mode = preserve or physical
                self._pending_mode = FAN
                self.fan_owned = True
            elif physical != FAN:
                return
        elif mode in CONDITIONING:
            if not (physical == FAN and self.fan_owned and (solar or self.previous_mode == mode)):
                return
            self._pending_mode = mode
        else:
            return
        self.mode_requested_at = monotonic()
        await self._save()
        await self.hass.services.async_call(
            "climate", "set_hvac_mode",
            {"entity_id": self.entities[CONF_CLIMATE], "hvac_mode": mode},
            blocking=False,
        )

    async def async_set_setting(self, key: str, value: float, room: str | None = None) -> None:
        """Update and persist one setting."""
        if room:
            self.settings.setdefault("rooms", {}).setdefault(room, {})[key] = float(value)
        else:
            self.settings[key] = float(value)
        await self._save()
        await self.async_request_refresh()

    async def async_set_solar_enabled(self, enabled: bool) -> None:
        """Save the integration's solar-controller enable state."""
        self.settings["solar_enabled"] = enabled
        if not enabled:
            self.solar_paused = False
            self.low_generation_ticks = 0
        await self._save()
        await self.async_request_refresh()

    async def _save(self) -> None:
        """Persist tuned targets, gains, and temporary mode ownership state."""
        await self._store.async_save({
            "settings": self.settings,
            "previous_mode": self.previous_mode,
            "fan_owned": self.fan_owned,
            "door_hold": self.door_hold,
            "last_tuned": self.last_tuned,
            "solar_paused": self.solar_paused,
            "solar_powered_off": self.solar_powered_off,
            "low_generation_ticks": self.low_generation_ticks,
        })

