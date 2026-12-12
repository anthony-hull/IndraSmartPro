"""Import charging sessions into Home Assistant's long-term statistics.

Each charger gets one external statistic holding the energy it delivered,
so the Energy dashboard and statistics graphs can show charging history
that happened before (or while) Home Assistant was not polling.

A session's energy is put into the hour it started. Indra's per-session
telemetry, when it has any, spreads the energy over the hours in which
power was drawn instead. It is never spread evenly over the session's
duration: a car can stay plugged in for months (one real session lasted
5308 hours) while charging for an hour or two.

Those hours give each day's shape; Indra's daily report gives its total.
Each local day's hours are scaled so they add up to the energy the daily
report says was delivered that day, which also moves the energy of a
session that ran past midnight onto the days it was drawn.

An import covers the hours from its start date on, whichever session the
energy came from, and rewrites every row in that window. The cumulative
sum continues from the last row before the window, so importing again,
from the same or a later start date, writes the same rows a full import
would. It is written a local month at a time, so an error part way keeps
the months already written.
"""

from __future__ import annotations

import logging
import math
from collections import defaultdict
from collections.abc import Iterable, Iterator, Mapping
from datetime import UTC, date, datetime, time, timedelta
from functools import partial
from typing import Any

import voluptuous as vol
from homeassistant.components.recorder.models import (
    StatisticData,
    StatisticMeanType,
    StatisticMetaData,
)
from homeassistant.helpers.recorder import get_instance
from homeassistant.components.recorder.statistics import (
    StatisticsRow,
    async_add_external_statistics,
    statistics_during_period,
)
from homeassistant.const import UnitOfEnergy
from homeassistant.core import HomeAssistant, ServiceCall, SupportsResponse, callback
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import config_validation as cv
from homeassistant.util import dt as dt_util

from .api import IndraApi, IndraApiError, IndraAuthError
from .command_services import async_run_with_token_refresh
from .const import DOMAIN
from .coordinator import MALFORMED_RESPONSE_ERRORS
from .data import IndraConfigEntry
from .entry_lookup import loaded_indra_entry
from .reports import days_between
from .sessions import ChargingSession, IndexMemo

_LOGGER = logging.getLogger(__name__)

SERVICE_IMPORT_STATISTICS = "import_statistics"
ATTR_START_DATE = "start_date"
ATTR_CONFIG_ENTRY_ID = "config_entry_id"

STATISTIC_NAME = "Indra charging energy"
ENERGY_UNIT_CLASS = "energy"

# An import without a start date looks for the account's first session from
# the day Indra Renewable Technologies Ltd was incorporated (Companies House
# 08740976), so it covers any charger's whole history. No limit on Indra's
# retention is known.
INDRA_FOUNDED = date(2013, 10, 21)

# How long before the import window a session may have started and still
# draw power inside it. No session's telemetry has been seen with data yet,
# so this is a judgement: a car left plugged in across a month boundary.
SESSION_LOOKBACK = timedelta(days=31)
# Where to search from for the last row before the import window.
STATISTICS_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
# Where a day's report energy goes when no session put any hours on it.
LOCAL_NOON = time(12)

IMPORT_STATISTICS_SCHEMA = vol.Schema(
    {
        vol.Optional(ATTR_START_DATE): cv.date,
        vol.Optional(ATTR_CONFIG_ENTRY_ID): cv.string,
    }
)


def statistic_id_for(device_uid: str) -> str:
    """The external statistic id holding one charger's charging energy."""
    # Statistic ids must be lowercase; Indra may send uids in either case.
    return f"{DOMAIN}:charging_energy_{device_uid.lower().replace('-', '_')}"


def statistic_metadata(device_uid: str) -> StatisticMetaData:
    """Metadata for a charger's cumulative charging-energy statistic."""
    return StatisticMetaData(
        mean_type=StatisticMeanType.NONE,
        has_sum=True,
        name=STATISTIC_NAME,
        source=DOMAIN,
        statistic_id=statistic_id_for(device_uid),
        unit_class=ENERGY_UNIT_CLASS,
        unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
    )


def _floor_to_hour(moment: datetime) -> datetime:
    return moment.astimezone(UTC).replace(minute=0, second=0, microsecond=0)


def _sample_power(sample: Any) -> tuple[datetime, float] | None:
    """(hour, kW) from one telemetry sample, or None if it is unusable."""
    if not isinstance(sample, Mapping):
        return None
    power = sample.get("powerKw")
    # bool is an int subclass, but True is never a power reading.
    if isinstance(power, bool) or not isinstance(power, int | float | str):
        return None
    try:
        power_kw = float(power)
    except ValueError:
        return None
    time = sample.get("time")
    parsed = dt_util.parse_datetime(time) if isinstance(time, str) else None
    # A sample without a zone cannot be placed in an hour with confidence.
    if parsed is None or parsed.tzinfo is None or not power_kw > 0:
        return None
    return _floor_to_hour(parsed), power_kw


def _power_by_hour(samples: Iterable[Any]) -> dict[datetime, float]:
    """Total sampled kW per UTC hour, ignoring unusable samples."""
    power: dict[datetime, float] = defaultdict(float)
    for sample in samples:
        if (reading := _sample_power(sample)) is not None:
            hour, power_kw = reading
            power[hour] += power_kw
    return power


def hourly_energy(
    session: ChargingSession, samples: Iterable[Any]
) -> dict[datetime, float]:
    """Split a session's energy (kWh) into UTC hours.

    With usable telemetry, each hour gets a share in proportion to the
    power sampled in it; otherwise everything goes into the start hour.
    """
    power = _power_by_hour(samples)
    total_power = math.fsum(power.values())
    if not total_power > 0:
        return {_floor_to_hour(session.start): session.energy_kwh}
    return {
        hour: session.energy_kwh * hour_power / total_power
        for hour, hour_power in sorted(power.items())
    }


def _local_months(first: date, last: date) -> Iterator[tuple[date, date]]:
    """The first and last day of each local month from ``first`` to ``last``.

    The first and last months are cut short at ``first`` and ``last``.
    """
    month_first = first
    while month_first <= last:
        # Any day 32 days on from the 1st is in the next month.
        next_month = (month_first.replace(day=1) + timedelta(days=32)).replace(day=1)
        yield month_first, min(last, next_month - timedelta(days=1))
        month_first = next_month


def cumulative_rows(
    energy_by_hour: Mapping[datetime, float], starting_sum: float
) -> list[StatisticData]:
    """Hourly statistic rows whose running sum starts at ``starting_sum``."""
    rows: list[StatisticData] = []
    total = starting_sum
    for hour in sorted(energy_by_hour):
        total += energy_by_hour[hour]
        rows.append(StatisticData(start=hour, state=total, sum=total))
    return rows


def _window_start(start_date: date) -> datetime:
    """The UTC hour in which ``start_date`` begins in Home Assistant's zone."""
    return _floor_to_hour(dt_util.start_of_local_day(start_date))


async def _async_hourly_sums(
    hass: HomeAssistant, statistic_id: str, start: datetime, end: datetime | None
) -> list[StatisticsRow]:
    """Stored hourly rows (start and sum) from ``start`` up to ``end``."""
    result = await get_instance(hass).async_add_executor_job(
        statistics_during_period,
        hass,
        start,
        end,
        {statistic_id},
        "hour",
        None,
        {"sum"},
    )
    return result.get(statistic_id, [])


async def _async_sum_before(
    hass: HomeAssistant, statistic_id: str, moment: datetime
) -> float:
    """The cumulative sum of the last row starting before ``moment``, or 0."""
    rows = await _async_hourly_sums(hass, statistic_id, STATISTICS_EPOCH, moment)
    return (rows[-1].get("sum") or 0.0) if rows else 0.0


async def _async_stored_hours(
    hass: HomeAssistant, statistic_id: str, start: datetime, end: datetime
) -> list[datetime]:
    """Hours in [start, end) that already have a row from an earlier import.

    Bounded at ``end`` so that rows this import wrote for earlier months,
    which the recorder may or may not have saved yet, are never read.
    """
    rows = await _async_hourly_sums(hass, statistic_id, start, end)
    return [datetime.fromtimestamp(row["start"], UTC) for row in rows]


async def _async_energy_by_device(
    api: IndraApi,
    sessions: Iterable[ChargingSession],
    start: datetime,
    end: datetime,
) -> dict[str, dict[datetime, float]]:
    """Hourly energy per charger drawn in [start, end)."""
    energy: dict[str, dict[datetime, float]] = defaultdict(lambda: defaultdict(float))
    for session in sessions:
        if session.end is None or session.device_uid is None:
            continue
        samples = await api.get_transaction_telemetry(session.id)
        for hour, kwh in hourly_energy(session, samples).items():
            # Energy drawn earlier belongs to the sum the window continues
            # from; energy drawn later belongs to a later month.
            if start <= hour < end:
                # Keyed lowercase like the statistic id, so a uid the devices
                # list spells in another case still lands on the same rows.
                energy[session.device_uid.lower()][hour] += kwh
    return energy


def _local_day(hour: datetime) -> date:
    return dt_util.as_local(hour).date()


def _local_noon(day: date) -> datetime:
    """The UTC hour holding noon of ``day`` in Home Assistant's zone."""
    return _floor_to_hour(datetime.combine(day, LOCAL_NOON, dt_util.get_default_time_zone()))


def _session_days(
    sessions: Iterable[ChargingSession], first: date, last: date
) -> list[date]:
    """Local days in [first, last] that a finished session overlapped.

    A report counts energy on the day it was delivered, so a session that
    ran past midnight needs every day it ran on. Days no session touched
    are not read: their report energy has no session to place it.
    """
    days: set[date] = set()
    for session in sessions:
        if session.end is not None:
            span_first = max(first, session.local_start_date())
            span_last = min(last, _local_day(session.end))
            days.update(days_between(span_first, span_last))
    return sorted(days)


def _energy_by_local_day(
    energy: Mapping[str, Mapping[datetime, float]],
) -> dict[date, float]:
    totals: dict[date, float] = defaultdict(float)
    for energy_by_hour in energy.values():
        for hour, kwh in energy_by_hour.items():
            totals[_local_day(hour)] += kwh
    return totals


def _add_report_only_days(
    scaled: dict[str, dict[datetime, float]],
    reports: Mapping[date, float | None],
    day_totals: Mapping[date, float],
    charger_uid: str | None,
) -> None:
    """Put report energy for days with no session hours at local noon."""
    if charger_uid is None:
        return
    for day, report_kwh in reports.items():
        if report_kwh and not day_totals.get(day, 0.0) > 0:
            energy_by_hour = scaled.setdefault(charger_uid, {})
            noon = _local_noon(day)
            energy_by_hour[noon] = energy_by_hour.get(noon, 0.0) + report_kwh


def scale_to_daily_reports(
    energy: Mapping[str, Mapping[datetime, float]],
    reports: Mapping[date, float | None],
    charger_uid: str | None,
) -> dict[str, dict[datetime, float]]:
    """Make each local day's hours add up to that day's report energy.

    Every hour of a reported day, on every charger, is scaled by the same
    factor, so the within-day shape is kept. A day without a report (None)
    is left as it is. Report energy on a day with no session hours goes to
    local noon on ``charger_uid``; with no single charger to give it to, it
    is left out.
    """
    day_totals = _energy_by_local_day(energy)
    factors = {
        day: report_kwh / day_totals[day]
        for day, report_kwh in reports.items()
        if report_kwh is not None and day_totals.get(day, 0.0) > 0
    }
    scaled = {
        device_uid: {
            hour: kwh * factors.get(_local_day(hour), 1.0)
            for hour, kwh in energy_by_hour.items()
        }
        for device_uid, energy_by_hour in energy.items()
    }
    _add_report_only_days(scaled, reports, day_totals, charger_uid)
    return scaled


def _only_charger(entry: IndraConfigEntry) -> str | None:
    """The account's charger in lowercase, if it has exactly one."""
    devices = (entry.runtime_data.coordinator.data or {}).get("devices", {})
    return next(iter(devices)).lower() if len(devices) == 1 else None


class _MonthlyImport:
    """One import, written a local month at a time.

    Each charger's running sum is carried here from one month to the next:
    the recorder saves rows in the background, so the rows this import
    wrote for earlier months cannot be relied on to be readable yet.
    """

    def __init__(self, hass: HomeAssistant, entry: IndraConfigEntry, today: date) -> None:
        """Import for ``entry``; ``today``'s report is never read."""
        self._hass = hass
        self._runtime = entry.runtime_data
        self._only_charger = _only_charger(entry)
        devices = (self._runtime.coordinator.data or {}).get("devices", {})
        self._chargers = {uid.lower() for uid in devices}
        self._last_reported_day = today - timedelta(days=1)
        self._sums: dict[str, float] = {}
        self._index_memo: IndexMemo = {}

    async def async_import_month(self, first: date, last: date) -> None:
        """Rewrite every charger's rows for the local days [first, last]."""
        start, end = _window_start(first), _window_start(last + timedelta(days=1))
        sessions = await self._runtime.history.async_get_sessions(
            first - SESSION_LOOKBACK, last, self._index_memo
        )
        energy = await _async_energy_by_device(
            self._runtime.coordinator.api, sessions, start, end
        )
        reports = await self._runtime.reports.async_daily_energy(
            _session_days(sessions, first, min(last, self._last_reported_day))
        )
        energy = scale_to_daily_reports(energy, reports, self._only_charger)
        for device_uid in sorted(self._devices(energy, sessions)):
            await self._async_write_device(device_uid, energy.get(device_uid, {}), start, end)

    def _devices(
        self, energy: Mapping[str, object], sessions: Iterable[ChargingSession]
    ) -> set[str]:
        """Chargers that may have energy, or rows from an earlier import, this month."""
        devices = set(energy) | set(self._sums) | self._chargers
        devices.update(s.device_uid.lower() for s in sessions if s.device_uid)
        return devices

    async def _async_write_device(
        self,
        device_uid: str,
        energy_by_hour: dict[datetime, float],
        start: datetime,
        end: datetime,
    ) -> None:
        """Replace one charger's rows in [start, end) with freshly computed ones."""
        metadata = statistic_metadata(device_uid)
        statistic_id = metadata["statistic_id"]
        # Rewrite hours an earlier import filled but that now have no energy
        # (e.g. telemetry arrived since), so they stop showing it.
        for hour in await _async_stored_hours(self._hass, statistic_id, start, end):
            energy_by_hour.setdefault(hour, 0.0)
        if not energy_by_hour:
            return
        if device_uid not in self._sums:
            self._sums[device_uid] = await _async_sum_before(self._hass, statistic_id, start)
        rows = cumulative_rows(energy_by_hour, self._sums[device_uid])
        self._sums[device_uid] = rows[-1]["sum"]
        async_add_external_statistics(self._hass, metadata, rows)
        _LOGGER.debug("Imported %d hourly charging-energy rows", len(rows))


async def async_import_statistics(
    hass: HomeAssistant, entry: IndraConfigEntry, start_date: date | None
) -> None:
    """Import the energy the entry's finished sessions drew from ``start_date`` on.

    Without a start date, the import starts where the account's first
    session can have. Each month is written before the next is read, so an
    error keeps the months before it. Sessions that started up to
    SESSION_LOOKBACK before a month are read too, since their telemetry can
    put energy inside it.

    Raises IndraApiError for API failures, and one of MALFORMED_RESPONSE_ERRORS
    for a response that could not be read.
    """
    today = dt_util.now().date()
    if start_date is None:
        start_date = await entry.runtime_data.history.async_earliest_session_day(
            INDRA_FOUNDED, today
        )
    run = _MonthlyImport(hass, entry, today)
    for first, last in _local_months(start_date, today):
        await run.async_import_month(first, last)


def _validation_error(key: str) -> ServiceValidationError:
    return ServiceValidationError(translation_domain=DOMAIN, translation_key=key)


async def _async_handle_import(call: ServiceCall) -> None:
    """Run indra.import_statistics."""
    hass = call.hass
    entry = loaded_indra_entry(hass, call.data.get(ATTR_CONFIG_ENTRY_ID))
    today = dt_util.now().date()
    start_date: date | None = call.data.get(ATTR_START_DATE)
    if start_date is not None and start_date > today:
        raise _validation_error("import_start_in_future")
    try:
        # A whole import is safe to repeat: it rewrites the same rows.
        await async_run_with_token_refresh(
            entry, partial(async_import_statistics, hass, entry, start_date)
        )
    except IndraAuthError as err:
        entry.async_start_reauth(hass)
        raise HomeAssistantError(
            translation_domain=DOMAIN, translation_key="statistics_auth_failed"
        ) from err
    except IndraApiError as err:
        raise HomeAssistantError(
            translation_domain=DOMAIN, translation_key="statistics_api_error"
        ) from err
    except MALFORMED_RESPONSE_ERRORS as err:
        raise HomeAssistantError(
            translation_domain=DOMAIN,
            translation_key="statistics_malformed_response",
        ) from err


@callback
def async_register_statistics_services(hass: HomeAssistant) -> None:
    """Register the indra.import_statistics action."""
    hass.services.async_register(
        DOMAIN,
        SERVICE_IMPORT_STATISTICS,
        _async_handle_import,
        schema=IMPORT_STATISTICS_SCHEMA,
        supports_response=SupportsResponse.NONE,
    )
