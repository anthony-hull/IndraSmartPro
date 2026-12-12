"""Base entity shared by every Indra platform."""

from collections.abc import Callable, Iterable
from typing import Any

from homeassistant.core import callback
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity import Entity
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN
from .coordinator import IndraDataUpdateCoordinator
from .data import IndraConfigEntry

MANUFACTURER = "Indra"
DEFAULT_MODEL_NAME = "Smart PRO"
DEFAULT_CAPACITY_KW = 7


def build_device_info(device_uid: str, device: dict[str, Any]) -> DeviceInfo:
    """Describe one charger for the device registry from its API record."""
    model = device.get("deviceModel", {})
    return DeviceInfo(
        identifiers={(DOMAIN, device_uid)},
        name=f"Indra {model.get('deviceModel', 'Charger')}",
        manufacturer=MANUFACTURER,
        model=(
            f"{model.get('deviceModel', DEFAULT_MODEL_NAME)} "
            f"{model.get('deviceCapacity', DEFAULT_CAPACITY_KW)}kW"
        ),
        sw_version=device.get("firmwareVersion"),
    )


@callback
def async_add_charger_entities(
    entry: IndraConfigEntry,
    async_add_entities: AddEntitiesCallback,
    entities_for: Callable[[str], Iterable[Entity]],
) -> None:
    """Add each charger's entities now, and a new charger's when it appears.

    A charger added to the account shows up on the next poll without a
    reload. One that left and comes back is added again: the coordinator
    removed its device, and with it its entities. An empty charger list
    changes nothing, as the coordinator keeps the devices then too.
    """
    coordinator = entry.runtime_data.coordinator
    known: set[str] = set()

    @callback
    def _async_add_new_chargers() -> None:
        current: list[str] = list(coordinator.data.get("devices", {}))
        if not current:
            return
        known.intersection_update(current)
        new = [uid for uid in current if uid not in known]
        if not new:
            return
        known.update(new)
        async_add_entities(entity for uid in new for entity in entities_for(uid))

    _async_add_new_chargers()
    entry.async_on_unload(coordinator.async_add_listener(_async_add_new_chargers))


class IndraEntity(CoordinatorEntity[IndraDataUpdateCoordinator]):
    """An entity belonging to one Indra charger."""

    _attr_has_entity_name = True

    def __init__(
        self, coordinator: IndraDataUpdateCoordinator, device_uid: str, key: str
    ) -> None:
        """Attach the entity to a charger; ``key`` makes its unique id."""
        super().__init__(coordinator)
        self._device_uid = device_uid
        self._attr_unique_id = f"{device_uid}_{key}"
        # The name (strings.json) and icon (icons.json) are looked up by the
        # same key that makes the unique id, so the three cannot drift apart.
        self._attr_translation_key = key
        device = self.device_data.get("device_info", {})
        self._attr_device_info = build_device_info(device_uid, device)

    @property
    def device_data(self) -> dict[str, Any]:
        """This charger's slice of the latest coordinator data."""
        device_data: dict[str, Any] = self.coordinator.data.get("devices", {}).get(
            self._device_uid, {}
        )
        return device_data
