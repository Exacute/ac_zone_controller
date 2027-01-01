"""Config and options flows for AC Zone Controller."""

from __future__ import annotations

import re
from typing import Any

import voluptuous as vol

from homeassistant import config_entries
from homeassistant.helpers import selector

from .const import (
    CONF_BATTERY_SOC,
    CONF_BEDROOM_PRESENCE,
    CONF_CLIMATE,
    CONF_DOORS,
    CONF_GLOBAL,
    CONF_HOUSE_TEMPERATURE,
    CONF_NAME,
    CONF_NOTIFICATION_INTERVAL,
    CONF_NOTIFICATION_TARGETS,
    CONF_POWER_SWITCH,
    CONF_ROOM_COVER,
    CONF_ROOM_BEDROOM,
    CONF_ROOM_ENABLED,
    CONF_ROOM_GAIN,
    CONF_ROOM_KEY,
    CONF_ROOM_NAME,
    CONF_ROOM_PRESENCE,
    CONF_ROOM_USE_MEDIA_PRESENCE,
    CONF_ROOM_SLEEP_MODE,
    CONF_ROOM_TEMPERATURE,
    CONF_ROOMS,
    CONF_SETTINGS,
    CONF_OUTDOOR_TEMPERATURE,
    CONF_SOLAR_HEAT_TARGET,
    CONF_SOLAR_ACTIVE,
    CONF_SOLAR_GENERATION,
    CONF_SOLAR_LOAD,
    CONF_GRID_POWER,
    CONF_GAIN_SNAPSHOT,
    CONF_SMART_CONTROL,
    CONF_HEAT_ADJUST_UP,
    CONF_HEAT_ADJUST_DOWN,
    DEFAULTS,
    DEFAULT_NOTIFICATION_INTERVAL,
    DOMAIN,
    is_bedroom,
)


def _entity(domain: str | list[str], *, multiple: bool = False) -> selector.EntitySelector:
    """Create an entity selector restricted to the requested Home Assistant domain."""
    return selector.EntitySelector(
        selector.EntitySelectorConfig(domain=domain, multiple=multiple)
    )


def _slug(value: str) -> str:
    """Turn a user-facing room name into a stable lowercase key."""
    # The key also identifies saved settings and the room's Home Assistant entities.
    return re.sub(r"[^a-z0-9]+", "_", value.strip().lower()).strip("_")


def _room_schema(room: dict[str, Any] | None = None) -> vol.Schema:
    """Build the add/edit form with current values when editing a room."""
    room = room or {}
    schema: dict[Any, Any] = {
        vol.Required(CONF_ROOM_NAME, default=room.get(CONF_ROOM_NAME, "")): str,
        vol.Required(CONF_ROOM_BEDROOM, default=is_bedroom(room)): selector.BooleanSelector(),
        vol.Required(
            CONF_ROOM_TEMPERATURE,
            default=room.get(CONF_ROOM_TEMPERATURE, ""),
        ): _entity("sensor"),
        vol.Required(CONF_ROOM_COVER, default=room.get(CONF_ROOM_COVER, "")): _entity(
            "cover"
        ),
        vol.Optional(
            CONF_ROOM_ENABLED,
            default=room.get(CONF_ROOM_ENABLED),
        ): _entity("input_boolean"),
        vol.Optional(
            CONF_ROOM_USE_MEDIA_PRESENCE,
            default=room.get(CONF_ROOM_USE_MEDIA_PRESENCE, True),
        ): selector.BooleanSelector(),
        vol.Optional(
            CONF_ROOM_PRESENCE,
            default=room.get(CONF_ROOM_PRESENCE, []),
        ): _entity("media_player", multiple=True),
        vol.Optional(
            CONF_ROOM_GAIN,
            default=room.get(CONF_ROOM_GAIN),
        ): _entity("input_number"),
    }
    if sleep_mode := room.get(CONF_ROOM_SLEEP_MODE):
        schema[vol.Optional(CONF_ROOM_SLEEP_MODE, description={"suggested_value": sleep_mode})] = _entity("input_boolean")
    else:
        schema[vol.Optional(CONF_ROOM_SLEEP_MODE)] = _entity("input_boolean")
    return vol.Schema(schema)


def _clean_room(data: dict[str, Any]) -> dict[str, Any]:
    """Normalize form data before storing a room in config-entry options."""
    # Setup and both room-edit paths share this shape so the coordinator can read them alike.
    name = data[CONF_ROOM_NAME].strip()
    room = {
        CONF_ROOM_KEY: _slug(name),
        CONF_ROOM_NAME: name,
        CONF_ROOM_BEDROOM: data[CONF_ROOM_BEDROOM],
        CONF_ROOM_TEMPERATURE: data[CONF_ROOM_TEMPERATURE],
        CONF_ROOM_COVER: data[CONF_ROOM_COVER],
        CONF_ROOM_PRESENCE: data.get(CONF_ROOM_PRESENCE, []),
        CONF_ROOM_USE_MEDIA_PRESENCE: data.get(CONF_ROOM_USE_MEDIA_PRESENCE, True),
    }
    for key in (CONF_ROOM_ENABLED, CONF_ROOM_GAIN, CONF_ROOM_SLEEP_MODE):
        if data.get(key):
            room[key] = data[key]
    return room


class ACZoneConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Set up the integration."""

    VERSION = 1

    def __init__(self) -> None:
        """Initialize the temporary values collected by the setup flow."""
        self._global: dict[str, Any] = {}
        self._rooms: list[dict[str, Any]] = []

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        """Collect shared entities."""
        await self.async_set_unique_id(DOMAIN)
        self._abort_if_unique_id_configured()

        if user_input is not None:
            self._global = {
                key: value
                for key, value in user_input.items()
                if value not in (None, "", [])
            }
            return await self.async_step_room()

        schema = vol.Schema(
            {
                vol.Required(CONF_NAME, default="AC Zone Controller"): str,
                vol.Required(CONF_CLIMATE): _entity("climate"),
                vol.Required(CONF_BEDROOM_PRESENCE, default=False): selector.BooleanSelector(),
                vol.Optional(CONF_POWER_SWITCH): _entity("switch"),
                vol.Optional(CONF_HOUSE_TEMPERATURE): _entity("sensor"),
                vol.Optional(CONF_DOORS): _entity("binary_sensor", multiple=True),
                vol.Optional(CONF_SOLAR_GENERATION): _entity("sensor"),
                vol.Optional(CONF_SOLAR_LOAD): _entity("sensor"),
                vol.Optional(CONF_GRID_POWER): _entity("sensor"),
                vol.Optional(CONF_BATTERY_SOC): _entity("sensor"),
                vol.Optional(CONF_SOLAR_ACTIVE): _entity("input_boolean"),
                vol.Optional(CONF_GAIN_SNAPSHOT): _entity("input_text"),
                vol.Optional(CONF_SMART_CONTROL): _entity("input_boolean"),
                vol.Optional(CONF_HEAT_ADJUST_UP): _entity("input_boolean"),
                vol.Optional(CONF_HEAT_ADJUST_DOWN): _entity("input_boolean"),
            }
        )
        return self.async_show_form(step_id="user", data_schema=schema)

    async def async_step_room(
        self, user_input: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        """Add a room."""
        errors: dict[str, str] = {}
        if user_input is not None:
            room = _clean_room(user_input)
            if not room[CONF_ROOM_KEY]:
                errors["base"] = "invalid_room_name"
            elif any(existing[CONF_ROOM_KEY] == room[CONF_ROOM_KEY] for existing in self._rooms):
                errors["base"] = "duplicate_room"
            else:
                self._rooms.append(room)
                return await self.async_step_more_rooms()

        return self.async_show_form(
            step_id="room",
            data_schema=_room_schema(),
            errors=errors,
        )

    async def async_step_more_rooms(
        self, user_input: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        """Choose whether to add another room."""
        return self.async_show_menu(
            step_id="more_rooms",
            menu_options=["room", "finish"],
        )

    async def async_step_finish(
        self, user_input: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        """Create the config entry."""
        if not self._rooms:
            return await self.async_step_room()

        title = self._global.pop(CONF_NAME, "AC Zone Controller")
        # Store the editable bedroom policy in options alongside the room definitions.
        bedroom_presence = self._global.pop(CONF_BEDROOM_PRESENCE, False)
        return self.async_create_entry(
            title=title,
            data=self._global,
            options={
                CONF_ROOMS: self._rooms,
                CONF_BEDROOM_PRESENCE: bedroom_presence,
                CONF_SETTINGS: dict(DEFAULTS),
                CONF_GLOBAL: {},
            },
        )
    @staticmethod
    def async_get_options_flow(config_entry: config_entries.ConfigEntry) -> "ACZoneOptionsFlow":
        """Get the options flow."""
        return ACZoneOptionsFlow()

class ACZoneOptionsFlow(config_entries.OptionsFlowWithReload):
    """Add, edit, or remove configured rooms."""

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        """Show options menu."""
        return self.async_show_menu(
            step_id="init",
            menu_options=[
                "add_room", "edit_room", "remove_room", "presence", "notifications", "solar_mode",
            ],
        )

    async def async_step_presence(
        self, user_input: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        """Choose whether bedrooms use their configured presence signals."""
        options = self.config_entry.options
        if user_input is not None:
            return self.async_create_entry(title="", data={**options, **user_input})
        return self.async_show_form(
            step_id="presence",
            data_schema=vol.Schema({
                vol.Required(
                    CONF_BEDROOM_PRESENCE, default=options.get(CONF_BEDROOM_PRESENCE, False)
                ): selector.BooleanSelector(),
            }),
        )

    async def async_step_solar_mode(
        self, user_input: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        """Configure the outdoor sensor, battery SOC sensor, and heat target."""
        current = self.config_entry.options
        if user_input is not None:
            options = dict(current)
            # Absent optional entity fields clear the saved entity.
            options.pop(CONF_OUTDOOR_TEMPERATURE, None)
            options.pop(CONF_BATTERY_SOC, None)
            return self.async_create_entry(title="", data={**options, **user_input})

        schema = vol.Schema({
            vol.Optional(CONF_OUTDOOR_TEMPERATURE): _entity("sensor"),
            # Battery awareness: while the battery is below the full-SOC
            # setting the controller reserves solar headroom for charging;
            # once full, sustained export engages the export soak.
            vol.Optional(CONF_BATTERY_SOC): _entity("sensor"),
            vol.Required(
                CONF_SOLAR_HEAT_TARGET,
                default=current.get(CONF_SOLAR_HEAT_TARGET, 23.5),
            ): vol.All(vol.Coerce(float), vol.Range(min=16, max=30)),
        })
        # The battery SOC sensor may live in entry data (initial setup) or in
        # options (saved here); suggest whichever is set.
        suggestions = {**self.config_entry.data, **current}
        return self.async_show_form(
            step_id="solar_mode",
            data_schema=self.add_suggested_values_to_schema(schema, suggestions),
        )

    async def async_step_notifications(
        self, user_input: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        """Configure the recurring AC status report and its recipients."""
        if user_input is not None:
            # An empty target list intentionally disables reports without removing settings.
            return self.async_create_entry(
                title="",
                data={**self.config_entry.options, **user_input},
            )

        current_interval = self.config_entry.options.get(
            CONF_NOTIFICATION_INTERVAL, DEFAULT_NOTIFICATION_INTERVAL
        )
        current_targets = self.config_entry.options.get(CONF_NOTIFICATION_TARGETS, [])
        return self.async_show_form(
            step_id="notifications",
            data_schema=vol.Schema(
                {
                    vol.Required(
                        CONF_NOTIFICATION_INTERVAL, default=current_interval
                    ): selector.NumberSelector(
                        selector.NumberSelectorConfig(
                            min=5,
                            max=1440,
                            step=5,
                            mode=selector.NumberSelectorMode.BOX,
                            unit_of_measurement="minutes",
                        )
                    ),
                    # Required lets users save an empty list to clear old recipients.
                    vol.Required(
                        CONF_NOTIFICATION_TARGETS, default=current_targets
                    ): _entity("notify", multiple=True),
                }
            ),
        )

    async def async_step_add_room(
        self, user_input: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        """Add a room after initial setup."""
        errors: dict[str, str] = {}
        if user_input is not None:
            room = _clean_room(user_input)
            rooms = list(self.config_entry.options.get(CONF_ROOMS, []))
            if not room[CONF_ROOM_KEY]:
                errors["base"] = "invalid_room_name"
            elif any(existing[CONF_ROOM_KEY] == room[CONF_ROOM_KEY] for existing in rooms):
                errors["base"] = "duplicate_room"
            else:
                rooms.append(room)
                return self.async_create_entry(
                    title="",
                    data={**self.config_entry.options, CONF_ROOMS: rooms},
                )
        return self.async_show_form(
            step_id="add_room",
            data_schema=_room_schema(),
            errors=errors,
        )

    async def async_step_edit_room(
        self, user_input: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        """Select a room to edit."""
        rooms = list(self.config_entry.options.get(CONF_ROOMS, []))
        if not rooms:
            return self.async_abort(reason="no_rooms")
        if user_input is not None:
            self._edit_key = user_input[CONF_ROOM_KEY]
            return await self.async_step_edit_details()
        return self.async_show_form(
            step_id="edit_room",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_ROOM_KEY): selector.SelectSelector(
                        selector.SelectSelectorConfig(
                            options=[
                                {
                                    "value": room[CONF_ROOM_KEY],
                                    "label": room[CONF_ROOM_NAME],
                                }
                                for room in rooms
                            ],
                            mode=selector.SelectSelectorMode.DROPDOWN,
                        )
                    )
                }
            ),
        )

    async def async_step_edit_details(
        self, user_input: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        """Edit selected room details."""
        rooms = list(self.config_entry.options.get(CONF_ROOMS, []))
        current = next(room for room in rooms if room[CONF_ROOM_KEY] == self._edit_key)
        if user_input is not None:
            updated = _clean_room(user_input)
            if updated[CONF_ROOM_KEY] != self._edit_key and any(
                room[CONF_ROOM_KEY] == updated[CONF_ROOM_KEY] for room in rooms
            ):
                return self.async_show_form(
                    step_id="edit_details",
                    data_schema=_room_schema(current),
                    errors={"base": "duplicate_room"},
                )
            rooms[rooms.index(current)] = updated
            # OptionsFlowWithReload rebuilds subscriptions from the saved room definitions.
            return self.async_create_entry(
                title="",
                data={**self.config_entry.options, CONF_ROOMS: rooms},
            )
        return self.async_show_form(
            step_id="edit_details",
            data_schema=_room_schema(current),
        )

    async def async_step_remove_room(
        self, user_input: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        """Remove a configured room."""
        rooms = list(self.config_entry.options.get(CONF_ROOMS, []))
        if not rooms:
            return self.async_abort(reason="no_rooms")
        if user_input is not None:
            remaining = [
                room
                for room in rooms
                if room[CONF_ROOM_KEY] != user_input[CONF_ROOM_KEY]
            ]
            return self.async_create_entry(
                title="",
                data={**self.config_entry.options, CONF_ROOMS: remaining},
            )
        return self.async_show_form(
            step_id="remove_room",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_ROOM_KEY): selector.SelectSelector(
                        selector.SelectSelectorConfig(
                            options=[
                                {
                                    "value": room[CONF_ROOM_KEY],
                                    "label": room[CONF_ROOM_NAME],
                                }
                                for room in rooms
                            ],
                            mode=selector.SelectSelectorMode.DROPDOWN,
                        )
                    )
                }
            ),
        )
