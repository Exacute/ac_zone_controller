# Changelog

## 0.1.10

- Frozen-sensor handling now waits 1 hour before treating a sensor as stuck: the wake poke and persistent notification fire at 60 minutes (previously 30), and the house-average fallback engages after 70 minutes (previously 40). The 30-minute re-poke cadence is unchanged.

## 0.1.9


- Detect frozen room temperature sensors in every room: a value unchanged (or unavailable) for 30 minutes queues a Zigbee wake poke (Identify cluster write) and raises a persistent notification.
- Fall back to the configured house-average sensor per room after a 10-minute grace period, until the sensor reports a changed value again; recovery notifications end the episode.
- Re-poke a frozen sensor every 30 minutes while it stays silent; non-Zigbee sensors receive a generic update_entity nudge instead.
- Report `stuck` / `stuck_fallback` temperature status on zone climates and status notifications, and exclude stuck rooms from automatic gain tuning.

## 0.1.8

- Exclude stale or invalid room temperatures from conditioning demand and gain tuning.
- Add configurable maximum room temperature age and temperature-status diagnostics.
- Add fixed per-room airflow balancing independent of automatic gain tuning; default 1.0 preserves existing positions.
- Add 15 control-logic regression tests.

## 0.1.7

- Open enabled bedroom dampers directly to 100% in Fan Only when Sleep Mode is on.
- Resume stepped, temperature-based damper control when the Daikin returns to Cool.

## 0.1.6

- Add configurable door-open and all-doors-closed delays, defaulting to 30 and 60 seconds.
- Restore cooling demand after a controller-owned Fan Only hold, including after reloading the integration.

## 0.1.5

- Keep active cooling while rooms need it and adjust the Daikin setpoint after sustained grid import.
- Resume cooling after a door hold without repeating the solar fan cycle.
- Add a per-room checkbox that allows thermostat demand without media-player presence.

## 0.1.4

- Add a configurable bedroom Sleep Mode switch that requests 100% vent opening in Fan Only and returns to temperature-based airflow in heating or cooling.
- Add exponential damper opening above demand and a configurable opening near target, defaulting to 10%.

## 0.1.3

- Make bedroom presence detection optional and off by default.
- Keep configured presence detection active in living areas.
- Add a Bedroom checkbox for rooms that need explicit classification.

## 0.1.2

- Add an optional 15-minute fan-only cycle before selecting a solar heating or cooling mode.
- Use current indoor and outdoor temperatures to select the mode while enforcing the solar power and door checks.
- Add an outdoor temperature sensor and house heating target under Solar heating and cooling.

## 0.1.1

- Add configurable recurring AC status notifications with selectable notify-device recipients.
- Add a notification interval setting from 5 minutes to 24 hours; reports default to hourly and remain disabled until recipients are selected.
- Improve code comments around notification timing and failure handling.
- Publish matching `v0.1.1` HACS release metadata so Home Assistant can present the update and restart requirement.

