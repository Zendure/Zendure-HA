"""Base entity and device classes for the integration."""

from __future__ import annotations

import dataclasses
import inspect
import logging
import re
import unicodedata
from collections.abc import Callable
from typing import Any

from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity import Entity

from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)


def snakecase(value: str) -> str:
    """Convert to snake_case with only HA-valid chars (a-z, 0-9, _)."""
    value = unicodedata.normalize("NFKD", value).encode("ascii", "ignore").decode("ascii").replace("+", "plus")
    value = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", value)
    value = re.sub(r"[^a-z0-9]", "_", value.lower())
    return re.sub(r"_+", "_", value).strip("_")


def device_by_identifier(hass: HomeAssistant, identifier: str) -> dr.DeviceEntry | None:
    # entry-scoped lookup where the core has it (HA >= 2026.8 deprecates async_get_device), else the registry-wide one
    registry = dr.async_get(hass)
    if (entries := hass.config_entries.async_entries(DOMAIN)) and hasattr(registry, "async_get_device_by_identifier"):
        return registry.async_get_device_by_identifier((DOMAIN, identifier), entries[0].entry_id)
    return registry.async_get_device(identifiers={(DOMAIN, identifier)})


def via_device(hass: HomeAssistant, identifier: str) -> dict[str, Any]:
    # the link to a parent device: via_device_id from HA 2026.8 on, which deprecates the via_device identifier; a newer HA has DeviceInfo as a dataclass
    keys = {f.name for f in dataclasses.fields(DeviceInfo)} if dataclasses.is_dataclass(DeviceInfo) else DeviceInfo.__optional_keys__
    if "via_device_id" not in keys:
        return {"via_device": (DOMAIN, identifier)}
    return {"via_device_id": p.id} if (p := device_by_identifier(hass, identifier)) is not None else {}


def migrate_unique_ids(hass: HomeAssistant, entry_id: str) -> None:
    # the unique_id of every entity moves from the device name to the device identity: {device_id}_{translation_key}; the entity_id stays
    registry = er.async_get(hass)
    for device in dr.async_entries_for_config_entry(dr.async_get(hass), entry_id):
        if (device_id := next((i for d, i in device.identifiers if d == DOMAIN), None)) is None:
            continue
        for e in er.async_entries_for_device(registry, device.id, include_disabled_entities=True):
            if e.platform != DOMAIN or not e.translation_key or e.unique_id == (unique_id := f"{device_id}_{e.translation_key}"):
                continue
            # a refused update (the new id already taken) leaves this entity as it was, the rest still moves
            try:
                registry.async_update_entity(e.entity_id, new_unique_id=unique_id)
            except ValueError as err:
                _LOGGER.warning("unique_id %s not moved to %s: %s", e.unique_id, unique_id, err)


def unique_name(family: str, sn: str, taken: set[str]) -> str:
    # the shortest serial tail (from 2 characters) that is free in the fleet; a newcomer never renames an existing device
    return next((f"{family}_{sn[-i:]}" for i in range(2, len(sn) + 1) if f"{family}_{sn[-i:]}" not in taken), f"{family}_{sn}")


class HaEntity(Entity):
    """Base for all entities."""

    _attr_has_entity_name = True
    _attr_should_poll = False

    def __init__(self, device: EntityDevice, key: str, vendor_id: str | None, disabled: bool = False) -> None:
        self._attr_entity_registry_enabled_default = not disabled  # must be set before the platform adds us, or HA registers us enabled
        self.vendor_id = vendor_id or key
        device.entities[key] = self  # reachable by display key and by vendor id
        device.entities[self.vendor_id] = self
        self.attr = key  # resolved lazily in set_attr: the device fields are created after entity_create()
        self.device = device
        # the unique_id follows the device identity (the serial), the entity_id the name, which is computed once at creation
        self._attr_unique_id = f"{device.device_id}_{snakecase(key)}"
        self.internal_integration_suggested_object_id = snakecase(f"{device.name}_{key}")
        self._attr_translation_key = snakecase(key)

    @property
    def device_info(self) -> DeviceInfo | None:
        return self.device.device_info

    @property
    def state(self) -> Any:
        return None

    def update_value(self, value: Any, restore: bool = False) -> bool:
        """Update entity state. Called when new data arrives."""
        try:
            if not self.set_state(value, restore):
                return False
            if self.hass and self.hass.loop.is_running():
                self.schedule_update_ha_state()
            return True
        except Exception as err:
            _LOGGER.error("Error updating %s: %s", self._attr_unique_id, err)
            return False

    def set_attr(self, value: Any) -> None:
        if self.attr and hasattr(self.device, self.attr):
            setattr(self.device, self.attr, value)

    def set_state(self, value: Any, restore: bool = False) -> bool:
        """Convert, compare, assign. Return True if changed. Override per platform."""
        return False

    async def _invoke(self, callback: Callable | None, *args: Any) -> None:
        """Invoke sync or async callback."""
        if callback is not None:
            if inspect.iscoroutinefunction(callback):
                await callback(*args)
            else:
                callback(*args)


class EntityDevice:
    """Base device that manages entities and state persistence."""

    SENSORS: dict[str, tuple[type[HaEntity], str, dict[str, Any]]] = {}
    DIAGNOSTIC: type[HaEntity] | None = None  # the entity an unknown reported key becomes, in the diagnostic category; None drops the key
    HANDLED: tuple[str, ...] = ()  # reported keys the device reads itself without an entity: never a diagnostic entity

    def __init__(self, hass: HomeAssistant, device_id: str, name: str | None = None, subentry_id: str | None = None) -> None:
        """Build on an existing HA registry entry; everything descriptive lives there, not here."""
        self.hass = hass
        self.device_id = device_id
        self.name = name or device_id  # the stable name every unique_id and entity_id is built on
        self.title = self.name  # the name shown, follows a rename; name itself never changes
        self.subentry_id = subentry_id  # set for a device that belongs to a config subentry: its entities are filed there too
        self.device_info = DeviceInfo(identifiers={(DOMAIN, device_id)})
        self.entities: dict[str, HaEntity | None] = {}
        self._restore: list[HaEntity] = []
        self.on_config_changed: Callable | None = None  # the coordinator: persist subentry_data() after the device learned something its subentry keeps
        self.entity_create()
        if (device := device_by_identifier(self.hass, self.device_id)) is not None:
            names = {f"{self.device_id}_{snakecase(name)}": key for key, (_, name, _) in self.SENSORS.items()}
            for entry in er.async_entries_for_device(er.async_get(self.hass), device.id, include_disabled_entities=True):
                if (key := names.get(entry.unique_id)) and key not in self.entities:
                    cls, name, kwargs = self.SENSORS[key]
                    cls(self, name, vendor_id=key, **kwargs)

    def unload(self) -> None:
        """Override to unload if necessary."""

    def subentry_data(self) -> dict[str, Any]:
        """The fields a subentry-backed device keeps in its subentry; the coordinator persists them when they change."""
        return {}

    def config_changed(self) -> None:
        # an address, a pack name or a mode to hand back was learned; the coordinator persists it
        if self.on_config_changed is not None:
            self.on_config_changed(self)

    def add_entity(self, entity: HaEntity) -> None:
        # hand a new entity to its HA platform; on a subentry-backed device it is filed under that subentry
        if self.subentry_id:
            entity.add([entity], config_subentry_id=self.subentry_id)
        else:
            entity.add([entity])

    def entity_create(self) -> None:
        """Override to create the entities: HaXxx(self, "<telemetry id>", "<value attribute>", ...)."""

    def device_load(self, store: dict[str, Any]) -> None:
        """Apply the persisted section; the payload is already in memory, so this is sync."""
        for entity in self._restore:
            if (value := store.get(entity.internal_integration_suggested_object_id)) is not None:
                entity.update_value(value, restore=True)

    def device_save(self, store: dict[str, Any]) -> None:
        """Persist restorable entity states to Store; subclasses pass their own attributes via extra."""
        for entity in self._restore:
            if (s := entity.state) is not None:
                store[entity.internal_integration_suggested_object_id] = s

    def entity_update(self, key: str, value: Any) -> bool | None:
        """Route incoming data to the correct entity; None when there is no entity for the key."""
        if entity := self.entities.get(key):
            return entity.update_value(value)

        # an unknown scalar the device does not read itself becomes a diagnostic entity named by its key, on a device that has a class for it
        if (row := self.SENSORS.get(key)) is None:
            if self.DIAGNOSTIC is None or key in self.HANDLED or isinstance(value, (dict, list)):
                self.entities[key] = None
                return False
            row = (self.DIAGNOSTIC, key, {"category": EntityCategory.DIAGNOSTIC})

        # Sensors contains all information to create the correct HaEntity
        cls, name, kwargs = row

        # a property the vendor spells more than one way shares the entity the first spelling created
        if (entity := self.entities.get(name)) is not None:
            self.entities[key] = entity
            return entity.update_value(value)

        entity = cls(self, name, vendor_id=key, **kwargs)
        return entity.update_value(value) if entity else False

    def entity_write(self, entity: HaEntity, value: Any) -> None:
        """Write value to hardware. Override in device subclasses."""
