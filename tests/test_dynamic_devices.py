"""A charger added to the Indra account gets its entities without a reload."""

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er

from . import fixtures
from .test_stale_devices import (
    BOTH_CHARGERS,
    SECOND_UID,
    _device,
    _entity_ids_of,
    _poll,
    _set_up,
)


def _unique_id_keys(hass: HomeAssistant, entry, uid: str) -> set[str]:
    """The entity keys a charger has, without its uid prefix."""
    return {
        entity.unique_id.removeprefix(f"{uid}_")
        for entity in er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)
        if entity.unique_id.startswith(uid)
    }


def _monthly_report_keys(hass: HomeAssistant, entry) -> set[str]:
    """Keys of the account-wide report sensors, which only one charger carries."""
    first = _unique_id_keys(hass, entry, fixtures.DEVICE_UID)
    return {key for key in first if key.startswith("report_")}


async def test_a_charger_added_to_the_account_gets_entities_on_the_next_poll(
    hass: HomeAssistant, config_entry
) -> None:
    await _set_up(hass, config_entry, fixtures.DEVICES)
    assert _device(hass, SECOND_UID) is None, "control: no second charger yet"

    await _poll(hass, config_entry, BOTH_CHARGERS)

    assert _device(hass, SECOND_UID) is not None
    # Everything the first charger has, bar the account-wide report sensors.
    first_keys = _unique_id_keys(hass, config_entry, fixtures.DEVICE_UID)
    assert _unique_id_keys(hass, config_entry, SECOND_UID) == (
        first_keys - _monthly_report_keys(hass, config_entry)
    )
    for entity_id in _entity_ids_of(hass, config_entry, SECOND_UID):
        assert hass.states.get(entity_id) is not None or (
            er.async_get(hass).async_get(entity_id).disabled
        ), entity_id


async def test_a_charger_that_leaves_and_comes_back_gets_its_entities_again(
    hass: HomeAssistant, config_entry
) -> None:
    await _set_up(hass, config_entry, BOTH_CHARGERS)
    before = _unique_id_keys(hass, config_entry, SECOND_UID)

    await _poll(hass, config_entry, fixtures.DEVICES)
    assert _entity_ids_of(hass, config_entry, SECOND_UID) == [], "control: removed"

    await _poll(hass, config_entry, BOTH_CHARGERS)

    assert _device(hass, SECOND_UID) is not None
    assert _unique_id_keys(hass, config_entry, SECOND_UID) == before


async def test_an_empty_charger_list_does_not_add_chargers_twice(
    hass: HomeAssistant, config_entry, caplog: pytest.LogCaptureFixture
) -> None:
    """The coordinator keeps the devices through an empty list, so the
    entities stay, and adding them again would clash on their unique ids."""
    await _set_up(hass, config_entry, fixtures.DEVICES)
    before = _entity_ids_of(hass, config_entry, fixtures.DEVICE_UID)

    await _poll(hass, config_entry, [])
    await _poll(hass, config_entry, fixtures.DEVICES)

    assert _entity_ids_of(hass, config_entry, fixtures.DEVICE_UID) == before
    assert "already exists" not in caplog.text
