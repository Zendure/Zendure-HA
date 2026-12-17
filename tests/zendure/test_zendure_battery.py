"""ZendureBattery: sn prefix -> model/capacity mapping."""

from types import SimpleNamespace

import pytest

from conftest import fake_hass
from custom_components.zendure_ha.sensor import HaSensor
from custom_components.zendure_ha.zendure.battery import ZendureBattery

HaSensor.add = staticmethod(lambda *a, **k: None)  # no HA platform in tests


@pytest.mark.parametrize(
    ("sn", "model", "kwh"),
    [
        ("AO13456789", "AIO2400", 2.4),
        ("AO10456789", "AB1000", 0.96),
        ("BO10456789", "AB1000S", 0.96),
        ("CO1F456789", "AB2000S", 1.92),
        ("CO1E456789", "AB2000X", 1.92),
        ("CO10456789", "AB2000", 1.92),
        ("FO10456789", "AB3000", 2.88),
        ("GO10456789", "AB3000L", 2.88),
        ("JO2A456789", "I2400", 2.4),
        ("XO10456789", "Unknown", 0.0),
    ],
)
def test_battery_model_mapping(sn: str, model: str, kwh: float) -> None:
    bat = ZendureBattery(fake_hass(), sn, SimpleNamespace(device_id="parent", driver=None, subentry_id=None, battery_names={}))
    assert bat.model == model
    assert bat.kWh == kwh
    assert bat.device_id == f"{model}_{sn[-8:]}"
    ZendureBattery._registry.clear()


@pytest.mark.parametrize(("product", "model", "kwh"), [("solarFlow800", "AB1000S", 0.96), ("SolarFlow 4000 Mix AC+", "I8000", 8.0), ("solarflow3000mixac+", "I8000", 8.0)])
def test_pack_type_70_is_the_internal_pack_only_under_an_sf4000(product: str, model: str, kwh: float) -> None:
    bat = ZendureBattery(fake_hass(), "BO10456789", SimpleNamespace(device_id="parent", driver=None, subentry_id=None, battery_names={}, model=product), 70)
    assert (bat.model, bat.kWh) == (model, kwh)
    ZendureBattery._registry.clear()


def test_an_unknown_pack_property_becomes_a_diagnostic_sensor() -> None:
    # packType is read when the pack is created and makes no sensor; an unknown scalar does
    bat = ZendureBattery(fake_hass(), "CO1F456789", SimpleNamespace(device_id="parent", driver=None, subentry_id=None, battery_names={}))
    bat.update_properties({"packType": 70, "cellCount": 16}, 0.0)
    assert bat.entities["packType"] is None
    assert isinstance(sensor := bat.entities["cellCount"], HaSensor) and sensor.state == 16 and sensor.entity_description.entity_category.__name__ == "DIAGNOSTIC"
    ZendureBattery._registry.clear()


def test_pack_state_is_only_made_when_a_pack_reports_it() -> None:
    # #1845: the packs report their state in state; packState gets a sensor only when a pack does report it
    bat = ZendureBattery(fake_hass(), "CO1F456789", SimpleNamespace(device_id="parent", driver=None, subentry_id=None, battery_names={}))
    bat.update_properties({"state": 1}, 0.0)
    assert "packState" not in bat.entities and bat.entities["state"].state == 1
    bat.update_properties({"packState": 2}, 0.0)
    assert bat.entities["packState"].state == 2 and bat.entities["packState"].entity_description.entity_category.__name__ == "DIAGNOSTIC"
    ZendureBattery._registry.clear()
