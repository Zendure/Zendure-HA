"""The 1.x migration renames a device's entities, also where dashboards and helpers use them; an entity of another integration on the target entity_id is never removed for it."""

import asyncio
import json
from types import MappingProxyType, SimpleNamespace

import custom_components.zendure_ha.migration as migration_module
from custom_components.zendure_ha.const import DOMAIN
from custom_components.zendure_ha.migration import DEVICE_KEYS, Migration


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
    migration.removed = []
    migration.taken = []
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
    assert migration.changes == [] and migration.taken == []


def test_a_leftover_of_the_device_on_the_target_id_is_removed(monkeypatch) -> None:
    leftover = entity("sensor.sf800a_power", "SN1_power", DOMAIN, "power")
    own = entity("sensor.old_power", "old_power", DOMAIN, "power")
    registry = Registry(leftover, own)
    migration = migration_with(registry, monkeypatch)

    migration.rename_entities(SimpleNamespace(id="dev"), "sf800a", "SN1", {"power": "power"})

    assert registry.async_get("sensor.old_power") is None
    assert registry.async_get("sensor.sf800a_power").unique_id == "SN1_power"
    assert migration.changes == [("sensor.old_power", "sensor.sf800a_power")]
    assert migration.taken == ["sensor.sf800a_power"], "its history stays apart from that of 1.x, so the id is named"


def test_the_hub_state_sensor_does_not_take_the_name_of_the_switch(monkeypatch) -> None:
    registry = Registry(entity("sensor.old_hub_state", "old_hub_state", DOMAIN, "hub_state"))
    migration = migration_with(registry, monkeypatch)

    migration.rename_entities(SimpleNamespace(id="dev"), "hub1200", "SN1", DEVICE_KEYS)

    assert registry.entries == {} and migration.changes == []


def test_an_entity_without_a_successor_is_removed_and_named(monkeypatch) -> None:
    registry = Registry(entity("sensor.old_switch_count", "old_switch_count", DOMAIN, "switch_count"))
    migration = migration_with(registry, monkeypatch)

    migration.rename_entities(SimpleNamespace(id="dev"), "sf800a", "SN1", {"switch_count": None})

    assert registry.entries == {} and migration.removed == ["sensor.old_switch_count"] and migration.changes == []


def test_the_favorites_and_every_dashboard_get_the_new_id(tmp_path) -> None:
    storage = tmp_path / ".storage"
    storage.mkdir()
    names = ("lovelace", "lovelace.extra", "energy", "frontend.system_data")
    for name in names:
        (storage / name).write_text(json.dumps({"favorite_entities": ["sensor.old_power", "sensor.old_power_2"]}), encoding="utf-8")
    migration = Migration.__new__(Migration)
    migration.hass = SimpleNamespace(config=SimpleNamespace(config_dir=str(tmp_path)))
    migration.changes = [("sensor.old_power", "sensor.sf800a_power")]

    assert migration.rewrite_files()
    for name in names:
        assert json.loads((storage / name).read_text(encoding="utf-8")) == {"favorite_entities": ["sensor.sf800a_power", "sensor.old_power_2"]}, name


def test_a_helper_with_a_list_of_entities_is_stored(monkeypatch) -> None:
    group = SimpleNamespace(entry_id="group", data=MappingProxyType({}), options=MappingProxyType({"entities": ["sensor.old_power"], "nested": {"entity": "sensor.old_power"}}))
    other = SimpleNamespace(entry_id="other", data=MappingProxyType({}), options=MappingProxyType({"entities": ["sensor.kitchen"]}))
    stored: dict[str, dict] = {}

    def update(entry, data, options) -> None:
        # as HA does: only what differs from the entry is stored
        if entry.data != data or entry.options != options:
            stored[entry.entry_id] = options

    reloaded: list[str] = []
    migration = Migration.__new__(Migration)
    migration.entry = SimpleNamespace(entry_id="own")
    migration.changes = [("sensor.old_power", "sensor.sf800a_power")]
    migration.hass = SimpleNamespace(config_entries=SimpleNamespace(async_entries=lambda: [group, other], async_update_entry=update, async_reload=reloaded.append), async_create_task=lambda _task: None)

    migration.rewrite_entries()

    assert stored == {"group": {"entities": ["sensor.sf800a_power"], "nested": {"entity": "sensor.sf800a_power"}}}
    assert reloaded == ["group"]


def notification(monkeypatch, changes: list, removed: list, modified: bool, taken: tuple = ()) -> list[str]:
    # the end of a migration with these results; what the user gets to read
    class Done(Migration):
        def __init__(self, _hass, _entry) -> None:
            self.changes, self.removed, self.taken, self.store = changes, removed, list(taken), {}

        def settings(self) -> dict:
            return {}

        def migrate_devices(self) -> list:
            return []

        def rewrite_entries(self) -> None: ...

        def rewrite_files(self) -> bool:
            return modified

    class Store:
        def __init__(self, *_args, **_kwargs) -> None: ...

        async def async_load(self) -> dict:
            return {}

        async def async_save(self, _data) -> None: ...

        async def async_remove(self) -> None: ...

    async def executor(job):  # noqa: ANN001, ANN202
        return job()

    texts: list[str] = []
    monkeypatch.setattr(migration_module, "Migration", Done)
    monkeypatch.setattr(migration_module, "Store", Store)
    monkeypatch.setattr(migration_module, "ConfigSubentry", lambda **kwargs: SimpleNamespace(**kwargs))
    monkeypatch.setattr(migration_module, "async_create", lambda _hass, message, **_kwargs: texts.append(message))
    entries = SimpleNamespace(async_update_entry=lambda *_args, **_kwargs: None, async_add_subentry=lambda *_args: None)
    asyncio.run(migration_module.async_migrate(SimpleNamespace(config_entries=entries, async_add_executor_job=executor), SimpleNamespace()))
    return texts


def test_the_notification_names_the_removed_entities(monkeypatch) -> None:
    renamed = [("sensor.old_power", "sensor.sf800a_power")]
    both = notification(monkeypatch, renamed, ["sensor.old_switch_count"], modified=True)
    assert len(both) == 1 and "Restart Home Assistant" in both[0] and "- `sensor.old_switch_count`" in both[0]
    only_removed = notification(monkeypatch, renamed, ["sensor.old_switch_count"], modified=False)
    assert len(only_removed) == 1 and "Restart" not in only_removed[0] and "- `sensor.old_switch_count`" in only_removed[0]
    assert notification(monkeypatch, renamed, [], modified=False) == []


def test_the_notification_names_the_ids_that_had_history_already(monkeypatch) -> None:
    texts = notification(monkeypatch, [("sensor.old_power", "sensor.sf800a_power")], [], modified=False, taken=("sensor.sf800a_power",))
    assert len(texts) == 1 and "already in use" in texts[0] and "- `sensor.sf800a_power`" in texts[0]
