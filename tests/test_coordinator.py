"""Tests for how the coordinator treats failures while polling."""

import logging

import pytest
import requests
from homeassistant.const import STATE_UNAVAILABLE
from homeassistant.core import HomeAssistant

from .conftest import mock_api

VOLTAGE = "sensor.indra_smart_pro_voltage"


async def _setup(hass: HomeAssistant, entry) -> None:
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()


@pytest.mark.parametrize(
    "error",
    [
        requests.exceptions.JSONDecodeError("Expecting value", "<html>", 0),
        AttributeError("'str' object has no attribute 'get'"),
    ],
    ids=["body-not-json", "unexpected-shape"],
)
async def test_malformed_response_is_a_failed_update(
    hass: HomeAssistant, config_entry, caplog, error
) -> None:
    """A response Indra garbled is an ordinary failed poll, not a crash."""
    with mock_api() as mocks:
        await _setup(hass, config_entry)
        coordinator = config_entry.runtime_data.coordinator
        mocks["get_device_telemetry"].side_effect = error
        caplog.clear()
        with caplog.at_level(logging.ERROR):
            await coordinator.async_refresh()
        await hass.async_block_till_done()

    assert coordinator.last_update_success is False
    assert hass.states.get(VOLTAGE).state == STATE_UNAVAILABLE
    assert "Unexpected error fetching" not in caplog.text


async def test_programming_error_is_not_disguised_as_failed_update(
    hass: HomeAssistant, config_entry, caplog
) -> None:
    """A bug must reach the log with its traceback, not as a one-line UpdateFailed."""
    with mock_api() as mocks:
        await _setup(hass, config_entry)
        coordinator = config_entry.runtime_data.coordinator
        mocks["get_device_telemetry"].side_effect = RuntimeError("bug")
        caplog.clear()
        with caplog.at_level(logging.ERROR):
            await coordinator.async_refresh()
        await hass.async_block_till_done()

    assert coordinator.last_update_success is False
    assert "Unexpected error fetching" in caplog.text
    assert "RuntimeError: bug" in caplog.text
