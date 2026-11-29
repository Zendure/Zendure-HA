"""The entry moves from 2.1 to 2.2 once: the settings follow the shared lists, the unique_ids move to the device identity."""

import asyncio
from types import MappingProxyType, SimpleNamespace

import custom_components.zendure_ha as integration


def test_the_unique_ids_move_to_the_device_identity(monkeypatch, caplog) -> None:
    # name-based unique_ids become {device_id}_{translation_key}; the entity_id is never passed, a moved one and a foreign one are left alone, a refusal is logged
    import custom_components.zendure_ha.entity as entity_module

    updates = []

    def update(entity_id, **kw) -> None:
        if kw["new_unique_id"] == "SN2_soc":
            raise ValueError("Unique id 'SN2_soc' is already in use")
        updates.append((entity_id, kw))

    devices = [SimpleNamespace(id="d1", identifiers={("zendure_ha", "SN1")}), SimpleNamespace(id="d2", identifiers={("zendure_ha", "SN2")}), SimpleNamespace(id="d3", identifiers={("other", "x")})]
    entities = {"d1": [SimpleNamespace(entity_id="sensor.sf800_a1_soc", unique_id="sf800_a1_soc", platform="zendure_ha", translation_key="soc"), SimpleNamespace(entity_id="sensor.sf800_a1_power", unique_id="SN1_power", platform="zendure_ha", translation_key="power"), SimpleNamespace(entity_id="sensor.foreign", unique_id="foreign", platform="other", translation_key="soc")], "d2": [SimpleNamespace(entity_id="sensor.sf800_b2_soc", unique_id="sf800_b2_soc", platform="zendure_ha", translation_key="soc"), SimpleNamespace(entity_id="sensor.sf800_b2_temp", unique_id="sf800_b2_temp", platform="zendure_ha", translation_key="temp")], "d3": [SimpleNamespace(entity_id="sensor.x_soc", unique_id="x_soc", platform="zendure_ha", translation_key="soc")]}
    monkeypatch.setattr(entity_module.er, "async_get", lambda hass: SimpleNamespace(async_update_entity=update))
    monkeypatch.setattr(entity_module.er, "async_entries_for_device", lambda registry, device_id, include_disabled_entities: entities[device_id] if include_disabled_entities else [])
    monkeypatch.setattr(entity_module.dr, "async_entries_for_config_entry", lambda registry, entry_id: devices if entry_id == "entry" else [])
    entity_module.migrate_unique_ids(SimpleNamespace(), "entry")
    assert updates == [("sensor.sf800_a1_soc", {"new_unique_id": "SN1_soc"}), ("sensor.sf800_b2_temp", {"new_unique_id": "SN2_temp"})]
    assert "sf800_b2_soc" in caplog.text and "SN2_soc" in caplog.text, "the refused one is logged with both ids, the rest still moved"


def test_the_settings_follow_the_shared_lists() -> None:
    # mqtt_log moves from the distribution to the driver; wifi, the cloud url and the mDNS seed leave
    data = {"distribution": {"max_kw": 17.0, "mqtt_log": True, "p1_device": ""}, "zendure": {"apptoken": "t", "cloud_url": "u", "wifi_ssid": "s", "wifi_psw": "p", "mqtt_port": 1883}, "zeroconf": {"SN": "10.0.0.5"}}
    assert integration.settings_2_2(data) == {"distribution": {"max_kw": 17.0, "p1_device": ""}, "zendure": {"apptoken": "t", "mqtt_port": 1883, "mqtt_log": True}}
    assert integration.settings_2_2({"distribution": {"max_kw": 11.0}, "zendure": {}}) == {"distribution": {"max_kw": 11.0}, "zendure": {}}, "nothing to move, nothing changes"


def test_the_migration_runs_once_from_2_1(monkeypatch) -> None:
    # a 2.1 entry is converted and goes to 2.2; a 2.2 entry and a newer one (a downgrade) are left alone
    calls, updates = [], []
    monkeypatch.setattr(integration, "migrate_unique_ids", lambda hass, entry_id: calls.append(entry_id))
    hass = SimpleNamespace(config_entries=SimpleNamespace(async_update_entry=lambda entry, **kw: updates.append((entry.entry_id, kw))))
    data = MappingProxyType({"distribution": {"max_kw": 17.0, "mqtt_log": True}, "zendure": {"wifi_ssid": "s"}})
    for minor in (1, 2, 3):
        assert asyncio.run(integration.async_migrate_entry(hass, SimpleNamespace(entry_id=f"e{minor}", version=2, minor_version=minor, data=data))) is True
    assert calls == ["e1"] and updates == [("e1", {"data": {"distribution": {"max_kw": 17.0}, "zendure": {"mqtt_log": True}}, "minor_version": 2})]
