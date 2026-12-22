"""Tests for the cache of each final session's hourly energy."""

from datetime import UTC, datetime
from unittest.mock import MagicMock

import pytest
from freezegun.api import FrozenDateTimeFactory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store

from custom_components.indra.api import IndraApi
from custom_components.indra.session_energy import (
    STORAGE_KEY,
    STORAGE_VERSION,
    SessionEnergy,
)
from custom_components.indra.sessions import ChargingSession

NOW = datetime(2026, 12, 6, 12, 0, tzinfo=UTC)
SESSION_ID = "3f1c2a9e-0000-4000-8000-000000000001"
SESSION = ChargingSession.from_api(
    {
        "id": SESSION_ID,
        "deviceUId": "3f1c2a9e-0000-4000-8000-00000000d001",
        "start": "2026-12-01T20:10:00Z",
        "end": "2026-12-01T22:00:00Z",
        "totals": {
            "energyKwh": 5,
            "energyImportedKwh": 5,
            "energyExportedKwh": 0,
            "rangeMiles": 15,
        },
    }
)


@pytest.fixture
def frozen(hass: HomeAssistant, freezer: FrozenDateTimeFactory) -> HomeAssistant:
    freezer.move_to(NOW)
    return hass


def _energy(hass: HomeAssistant, api: MagicMock) -> SessionEnergy:
    return SessionEnergy(hass, api, Store(hass, STORAGE_VERSION, STORAGE_KEY))


@pytest.mark.parametrize(
    "stored",
    [{"later": 5}, {"2026-12-01T20:00:00+00:00": "lots"}, ["not", "hours"]],
    ids=["bad-hour", "bad-energy", "not-a-dict"],
)
async def test_unreadable_cached_hours_are_worked_out_again(
    frozen, hass_storage, stored
) -> None:
    hass_storage[STORAGE_KEY] = {
        "version": STORAGE_VERSION,
        "key": STORAGE_KEY,
        "data": {"sessions": {SESSION_ID: stored}},
    }
    api = MagicMock(spec=IndraApi)
    api.get_transaction_telemetry.return_value = []

    energy = await _energy(frozen, api).async_hourly_energy([SESSION])

    assert energy == {SESSION_ID: {datetime(2026, 12, 1, 20, tzinfo=UTC): 5}}
    api.get_transaction_telemetry.assert_awaited_once_with(SESSION_ID)
