"""Each charging session's energy by hour, with a local cache of final ones.

A session's energy is put into the hour it started. Indra's per-session
telemetry, when it has any, spreads the energy over the hours in which
power was drawn instead. Working that out takes one telemetry call per
session, so the hours of a session that can no longer change (see
ChargingSession.is_final) are kept in a Home Assistant Store and not
worked out again.
"""

from __future__ import annotations

import asyncio
import logging
import math
from collections import defaultdict
from collections.abc import Iterable, Mapping
from datetime import UTC, datetime
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .api import IndraApi
from .sessions import ChargingSession

_LOGGER = logging.getLogger(__name__)

STORAGE_KEY = "indra_session_energy"
STORAGE_VERSION = 1


def floor_to_hour(moment: datetime) -> datetime:
    """The UTC hour ``moment`` falls in."""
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
    return floor_to_hour(parsed), power_kw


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
        return {floor_to_hour(session.start): session.energy_kwh}
    return {
        hour: session.energy_kwh * hour_power / total_power
        for hour, hour_power in sorted(power.items())
    }


def _stored_hours(value: Any) -> dict[datetime, float] | None:
    """A session's hours as saved, or None if they are unreadable."""
    if not isinstance(value, dict):
        return None
    hours: dict[datetime, float] = {}
    for hour, kwh in value.items():
        parsed = dt_util.parse_datetime(hour) if isinstance(hour, str) else None
        # bool is an int subclass, but True is never an amount of energy.
        if parsed is None or isinstance(kwh, bool) or not isinstance(kwh, int | float):
            return None
        hours[parsed.astimezone(UTC)] = kwh
    return hours


def _as_stored(hours: Mapping[datetime, float]) -> dict[str, float]:
    return {hour.isoformat(): kwh for hour, kwh in hours.items()}


class SessionEnergy:
    """Works out sessions' hourly energy, caching the ones that are final."""

    def __init__(
        self, hass: HomeAssistant, api: IndraApi, store: Store[dict[str, Any]]
    ) -> None:
        """Use ``api`` to fetch telemetry and ``store`` to keep final sessions' hours."""
        self._hass = hass
        self._api = api
        self._store = store
        self._sessions: dict[str, dict[datetime, float]] | None = None
        self._load_lock = asyncio.Lock()

    async def async_hourly_energy(
        self, sessions: Iterable[ChargingSession]
    ) -> dict[str, dict[datetime, float]]:
        """Each session's energy (kWh) by UTC hour, keyed by session id.

        Lets IndraApiError from the API propagate. Sessions worked out
        before a failure stay cached.
        """
        cache = await self._async_load()
        now = dt_util.utcnow()
        energy: dict[str, dict[datetime, float]] = {}
        added = False
        try:
            for session in sessions:
                hours = cache.get(session.id)
                if hours is None:
                    samples = await self._api.get_transaction_telemetry(session.id)
                    hours = hourly_energy(session, samples)
                    if session.is_final(now):
                        cache[session.id] = hours
                        added = True
                energy[session.id] = hours
        finally:
            if added:
                await self._async_save(cache)
        return energy

    async def _async_save(self, cache: Mapping[str, Mapping[datetime, float]]) -> None:
        sessions = {session_id: _as_stored(hours) for session_id, hours in cache.items()}
        await self._store.async_save({"sessions": sessions})

    async def _async_load(self) -> dict[str, dict[datetime, float]]:
        """Read cached sessions once; an unreadable one is dropped and worked out again.

        The lock makes a second reader wait for the first load rather than
        start its own, whose save would drop what the first had cached.
        """
        async with self._load_lock:
            if self._sessions is None:
                stored = await self._store.async_load() or {}
                self._sessions = {}
                for session_id, value in stored.get("sessions", {}).items():
                    if (hours := _stored_hours(value)) is not None:
                        self._sessions[session_id] = hours
                    else:
                        _LOGGER.debug("Cached hours of session %s are unreadable", session_id)
        return self._sessions
