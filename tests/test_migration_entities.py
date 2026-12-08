"""The 1.x migration renames a device's entities; an entity of another integration on the target entity_id is never removed for it."""

from types import SimpleNamespace

import custom_components.zendure_ha.migration as migration_module
from custom_components.zendure_ha.const import DOMAIN
from custom_components.zendure_ha.migration import Migration


class Registry:
    def __init__(self, *entries) -> None:
        self.entries = {e.entity_id: e for e in entries}

    def async_get(self, entity_id: str):
        return self.entries.get(entity_id)

    def async_remove(self, entity_id: str) -> None:
        self.entries.pop(entity_id, None)

    def async_update_entity(self, entity_id: str, **changes) -> None:
        new_id = changes.get("new_entity_id", entity_id)
        if new_id != entity_id and new_id in self.entries:
            raise ValueError(f"Entity id '{new_id}' is already in use")
        entry = self.entries.pop(entity_id)
        self.entries[new_id] = SimpleNamespace(**{**vars(entry), "entity_id": new_id, "unique_id": changes.get("new_unique_id", entry.unique_id)})


def entity(entity_id: str, unique_id: str, platform: str, key: str | None) -> SimpleNamespace:
    return SimpleNamespace(entity_id=entity_id, domain=entity_id.split(".")[0], unique_id=unique_id, platform=platform, translation_key=key)


def migration_with(registry: Registry, monkeypatch) -> Migration:
    device_entries = list(registry.entries.values())
    monkeypatch.setattr(migration_module.er, "async_entries_for_device", lambda _registry, _device_id, include_disabled_entities: list(device_entries))
    migration = Migration.__new__(Migration)
    migration.entities = registry
    migration.stored_state = lambda _entity_id: None
    migration.changes = []
    migration.store = {}
    return migration


def test_a_foreign_entity_on_the_target_id_is_kept(monkeypatch) -> None:
    foreign = entity("sensor.sf800a_power", "dsmr_power", "dsmr", None)
    own = entity("sensor.old_power", "old_power", DOMAIN, "power")
    registry = Registry(own, foreign)
    migration = migration_with(registry, monkeypatch)

    migration.rename_entities(SimpleNamespace(id="dev"), "sf800a", "SN1", {"power": "power"})

    assert registry.async_get("sensor.sf800a_power") is foreign and foreign.unique_id == "dsmr_power"
    assert registry.async_get("sensor.old_power").unique_id == "old_power", "the rename is refused, the entity stays as it was"
    assert migration.changes == []


def test_a_leftover_of_the_device_on_the_target_id_is_removed(monkeypatch) -> None:
    leftover = entity("sensor.sf800a_power", "SN1_power", DOMAIN, "power")
    own = entity("sensor.old_power", "old_power", DOMAIN, "power")
    registry = Registry(leftover, own)
    migration = migration_with(registry, monkeypatch)

    migration.rename_entities(SimpleNamespace(id="dev"), "sf800a", "SN1", {"power": "power"})

    assert registry.async_get("sensor.old_power") is None
    assert registry.async_get("sensor.sf800a_power").unique_id == "SN1_power"
    assert migration.changes == [("sensor.old_power", "sensor.sf800a_power")]
