# AC Zone Controller

A Home Assistant custom integration that gives each room an independent thermostat target and coordinates the rooms through one Daikin heat-pump.

## Behavior

- Add rooms in the integration UI and assign a room temperature sensor, vent cover, optional room-enable helper, optional media-player presence sources, and optional gain helper.
- Each room gets a climate entity with an independent target for heating and cooling. The physical Daikin climate entity shows the current heat or cool mode. Optional solar mode selection switches through fan-only.
- Doors and stable target conditions may temporarily put the Daikin in fan-only mode. The integration remembers the selected heat/cool mode and restores that same mode when the temporary condition ends.
- Media players count as presence signals. A room is occupied when any configured player is on, playing, paused, or buffering. This is not used as a direct TV-to-vent command.
- Enabled occupied rooms request airflow based on their own temperature error. Covers are moved in configured steps.
- Hourly gain tuning can call the existing `script.ac_auto_tune_gain` with the room sensor and configured `input_number` gain helper.
- If configured, `input_text.ac_gain_snapshot` restores gains on integration startup and is refreshed after the hourly tuning pass.
- The optional solar controller is off by default. It reads (but never writes) `input_boolean.solar_cooling_active`. Disable the JARVIS solar jobs and clear their ownership flag before enabling the integration controller.
- The integration can send a recurring AC status report to selected Home Assistant notify entities. Set the interval and recipients under the integration's **Configure** options; no report is sent until at least one recipient is selected.

## Setup

This repository follows the HACS custom integration layout for [Exacute/ac_zone_controller](https://github.com/Exacute/ac_zone_controller). For local testing, copy `custom_components/ac_zone_controller` into the Home Assistant `custom_components` directory, restart Home Assistant, then add **AC Zone Controller** from Devices & services. The repository includes its HACS icon and manifest links.

## Controls

Global tuning values and per-room targets/gains are exposed as integration number entities. Use the integration options page to add, edit, or remove rooms.

**Door open delay before fan** defaults to 30 seconds. A configured contact must stay open for that long to pause conditioning. **Doors closed delay before resume** defaults to 60 seconds. After a door hold, all configured contacts must report closed for that long before the controller can resume the previous mode if rooms still need it. Set either value to 0 for an immediate response at that stage.

Turn off **Use media presence** in any room to let its thermostat call for airflow even when its media players are idle. Configured players are kept for when you turn the checkbox back on. Bedrooms also require the integration-wide bedroom presence option before their media players affect airflow.

**Vent opening near target** defaults to 10% for enabled rooms that qualify for airflow and are within the temperature tolerance. The vent closes if the room goes beyond tolerance on the side where it no longer needs conditioning. On the demand side, the target opening rises exponentially up to 100%. The heating or cooling differential controls the width of that ramp, and the room gain adjusts how quickly that room opens. Vent step size still limits each physical movement. The near-target opening alone does not count as a heating or cooling request.

The room climate entities expose target temperature for the Daikin's currently selected heat/cool mode. Change heat versus cool on the physical Daikin climate entity; the room climate entities do not select the global mode.

To use a bedroom Sleep Mode switch, select its input boolean under **Configure → Edit a room → Sleep Mode switch**. While the switch is on and the Daikin is in Fan Only, the enabled bedroom requests 100% vent opening. When the Daikin returns to heating or cooling, the vent follows room temperature and the usual presence settings again.

## Silent room sensors

**Maximum room temperature age** defaults to 120 minutes and can be adjusted
from 5 minutes to 24 hours to suit the sensors' reporting interval. A numeric
reading is excluded from heating/cooling demand and gain tuning once its most
recent Home Assistant report expires. The controller checks on each periodic
refresh, even when the sensor never changes to `unavailable`. A fresh report
automatically restores normal operation.

Room thermostat attributes expose `temperature_status` (`fresh`, `stuck`,
`stuck_fallback`, `stale`, `unavailable`, or `unknown_age`) and
`temperature_age_seconds`. Stale rooms follow the existing missing-sensor
airflow policy: hold the last damper position, except for explicit
sleep/circulation overrides. They cannot keep conditioning on or restart it.
If no usable occupied enabled rooms remain, the normal controller switches to
fan-only. Door and manual-mode ownership rules still apply.

This protects against reports that stop reaching Home Assistant, and the
value-republication caveat on Home Assistant startup still applies: a value
restored at startup counts as changed until its next real update.

## Frozen temperature sensors

Applies to every configured room. A sensor whose value has not changed — or
that has been `unavailable` — for **1 hour** is treated as stuck. The
controller queues a wake signal for its Zigbee device (an Identify-cluster
write through ZHA, delivered at the device's next check-in) and raises a
persistent notification. The last known reading stays in control for a
10-minute grace period; after **70 minutes** the room runs on the configured
house-average sensor instead. The controller re-pokes the frozen device every
30 minutes while the episode lasts, and the physical reading resumes
automatically the moment the sensor reports a changed value (a recovery
notification ends the episode). Sensors without a ZHA device receive a generic
`homeassistant.update_entity` poll nudge instead. Stuck rooms are excluded
from hourly gain tuning, and zone climates report the `stuck` /
`stuck_fallback` status in `temperature_status`.

Run the isolated coordinator regressions with `python -m unittest discover -s tests`.

## Status notifications

Open **Settings → Devices & services → AC Zone Controller → Configure → AC status notifications** to choose a report interval from 5 minutes to 24 hours and one or more notification devices. The report includes the Daikin mode, house average when configured, and each room's temperature, current target, presence, enabled state, and vent position. The first report is sent after one full interval following startup. Leave the recipient list empty to disable reports.

Once the integration report is configured and verified, disable the separate JARVIS hourly report to avoid duplicate messages. The integration does not change JARVIS jobs.

## Solar settings

Under **Configure → Solar heating and cooling**, select an outdoor temperature sensor, optionally the battery state-of-charge sensor, and set the house heating target (default 23.5°C). Configure a house-average temperature sensor as well. Both temperature sensors must report in °C. When solar control starts a conditioning mode, it uses a 15-minute fan-only cycle before selecting the mode. Mode selection requires adequate solar power, room demand, and qualifying indoor and outdoor temperatures. Cooling requires both temperatures to exceed the house cooling target (default 26°C). Heating requires outdoor temperature below 15°C and indoor temperature below the house heating target.

Five continuous minutes above the grid import limit raises the Daikin's cooling setpoint by 1°C. The controller clears the offset after five minutes within the limit, or earlier if room demand worsens by 0.5°C or the Daikin reaches the adjusted setpoint while a room still needs cooling. Individual room targets stay the same. Without an outdoor sensor, the legacy cooling-only solar rules apply.

## Battery priority and export soak

Select the battery state-of-charge sensor under **Configure → Solar heating and cooling** to make the cooling-only solar rules battery-aware. While the battery is below the **Battery full SOC** number (default 99.5%), the controller treats the battery's charge as the first claim on solar power: the cooling setpoint offset eases to the slowest allowed level so the battery finishes charging before sunset. The grid-import rule is unchanged — the compressor never cools on imported power.

Once the battery is full, sustained grid export above the **Export soak threshold** number (default 2000 W) engages the export soak: the shared Daikin setpoint is pulled down to the **Export soak setpoint floor** number (default 23°C), so surplus solar cools the house instead of leaving it. The clamp releases as soon as export falls back below the threshold, and the import rule still wins if the compressor's draw would tip the house into importing. The **Solar controller status** sensor reports `soaking_export` while the soak is active.

Without a battery sensor the controller keeps the previous behavior, plus the export soak based on export alone.

**Gentle solar-stop handback** is opt-in via the `solar_stop_handback` setting. When enabled, three consecutive low-generation ticks no longer turn the Daikin power switch (or the HVAC entity) off. The unit is handed back in fan-only with the cooling choice preserved — air keeps moving and the zone/night routines stay in charge — and the next sunny day's resume only clears the pause. The default remains the legacy off-at-sunset behavior.

If the Daikin is already cooling, room demand keeps it in Cool. An open door or satisfied rooms can still cause a Fan Only hold. When a room needs cooling again and the doors are closed, the controller resumes Cool without another circulation cycle.

## Current limitations

- Presence is inferred from configured media-player states; use binary occupancy sensors as additional future inputs if they are needed.
- Gain tuning delegates to the existing script so its current thresholds and gain bounds remain authoritative.
- Selected notify entities receive the recurring report through Home Assistant's notification action.

## Releases and updates

Each release increments the version in `custom_components/ac_zone_controller/manifest.json` and publishes a matching GitHub tag and release. HACS can then show the integration update and release notes. Install the update through HACS and restart Home Assistant when prompted; custom integration code is loaded at startup.


## Fixed airflow balancing

Each room has an **airflow balance** number, from 0.5 to 1.0 (default 1.0).
It multiplies the calculated damper position independently of automatic gain tuning.
For example, 0.7 changes a requested 50% opening to 35%, and 100% to 70%.
This is a damper-position multiplier, not a measured airflow percentage.
Heating/cooling demand and thermostat targets are unchanged. Bedroom Sleep Mode
fan-only overrides retain their existing behavior.

All rooms retain 1.0 until adjusted. Confirm system minimum-airflow requirements
and adequate open zones before reducing a room's setting. Outlet count and duct
length alone do not determine the correct value. Observe room temperatures and
airflow/noise when commissioning adjustments.

## Control-logic tests

Run `python3 -m unittest discover -s tests -v` from the repository root.
These tests execute production coordinator methods with mocked Home Assistant
boundaries; they do not replace testing in Home Assistant or on HVAC hardware.
