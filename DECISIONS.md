# Architectural Decisions Log

Decisions that must not be unknowingly regressed. Newest first.

## 2026-12-06: statistics import window and default start date

**The import window is a set of hours, not a set of sessions.** `indra.import_statistics`
writes every hour from its start date on and nothing before it, whichever session the
energy came from. It reads sessions that started up to 31 days before the start date
(`SESSION_LOOKBACK`), because their telemetry can put energy inside the window. It
rewrites every stored row in the window, including hours that no longer have energy.

Why: when it worked by session, a re-import from a later date dropped energy that an
earlier session drew inside the window and left the old row in place, so the total fell
short. Energy drawn before the window was moved into its first hour, so it was counted
twice. `tests/test_statistics.py` checks that a later re-import gives the same rows as a
full import.

The 31 days is a judgement, not a measurement. No session's telemetry has been seen with
data yet.

**The default start is not found by walking back through the index.** The original brief
asked for a walk back that stops after 3 empty months. The real session fixture has gaps
of 8 months (2025-02 to 2025-09) and 7 months (2026-05 to 2026-11), so that rule would
have imported one session out of 197. The default is the first day of the month 35
months back, but never before 2024-01-01. The import reads every month's index in the
window either way, so walking back would only repeat those calls.

## 2026-12-06: one config-entry lookup for account-wide actions

`get_sessions` and `import_statistics` both choose a config entry through
`entry_lookup.loaded_indra_entry`. Its exception keys are `no_loaded_entries`,
`multiple_entries`, `entry_not_found` and `entry_not_loaded`. The history branch
originally had its own three keys with the same meanings. They were dropped, and the
history tests changed to match, so there is one message per case.

## 2026-12-06: recorder is a dependency; most tests mark it loaded

`manifest.json` depends on `recorder` because the statistics import writes external
statistics. Tests that do not request `recorder_mock` add `recorder` to
`hass.config.components` (`tests/conftest.py`, `recorder_counted_as_loaded`) rather than
starting a database. Home Assistant's own tests do the same. Statistics tests use a real
in-memory recorder.

`hacs.json` requires Home Assistant 2026.8.0. The statistics module uses
`StatisticMeanType` and `unit_class`, and `services.py` imports it at load time, so older
releases cannot load the integration.
