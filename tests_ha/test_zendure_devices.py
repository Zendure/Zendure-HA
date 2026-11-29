"""Smart meter telemetry parsing and the battery pack table."""

from types import SimpleNamespace

import pytest

from custom_components.zendure_ha.zendure.battery import ZendureBattery, battery_type
from custom_components.zendure_ha.zendure.smartmeter import ZendureSmartMeter

async def test_smartmeter_properties_and_circuits(hass) -> None:  # noqa: ANN001
    d = ZendureSmartMeter(hass, None, None, "MeterP1_D9", {"prodkey": "q331b1", "device_id": "meterdev", "sn": "SM3CD9"}, "SmartMeter P1")
    d.update_properties({"properties": {"totalPower": 2345, "totalActiveEnergy": 12345, "totalReverseEnergy": 6789, "rssi": -60}}, 0.0)
    assert d.totalPower == 2345
    assert d.entities["totalImport"].state == pytest.approx(12.345)  # Wh -> kWh
    assert d.entities["totalExport"].state == pytest.approx(6.789)
    assert d.entities["rssi"].state == -60
    assert d.entities["totalPower"].unique_id == "SM3CD9_total_power"

    d.update_properties({"circuits": [{"phase": 1, "p": 100, "i": 150, "u": 23012}, {"phase": 2, "p": -50, "i": 25, "u": 22990}, {"phase": 3}, {}]}, 0.0)
    assert d.phase1_power == 100
    assert d.phase1_current == pytest.approx(1.5)  # amps*100 -> A
    assert d.phase1_voltage == pytest.approx(230.12)  # volts*100 -> V
    assert d.phase2_power == -50
    assert d.phase3_power == 0.0
    assert d.ble_name == "ZenS3C_9", "smart meters use the SolarFlow shape"
    d.unload()


@pytest.mark.parametrize(
    ("sn", "pack_type", "model", "kwh"),
    [
        ("AO13456789", None, "AIO2400", 2.4),
        ("AO10456789", None, "AB1000", 0.96),
        ("BO10456789", None, "AB1000S", 0.96),
        ("BO10456789", 70, "I8000", 8.0),
        ("CO1F456789", None, "AB2000S", 1.92),
        ("CO1E456789", None, "AB2000X", 1.92),
        ("CO10456789", None, "AB2000", 1.92),
        ("FO10456789", None, "AB3000", 2.88),
        ("GO10456789", None, "AB3000L", 2.88),
        ("JO2A456789", None, "I2400", 2.4),
        ("XO10456789", None, "Unknown", 0.0),
    ],
)
def test_battery_table(sn: str, pack_type: int | None, model: str, kwh: float) -> None:
    assert battery_type(sn, pack_type) == (model, kwh)


async def test_battery_names_are_fixed_in_the_parent(hass) -> None:  # noqa: ANN001
    changed: list = []
    parent = SimpleNamespace(driver=None, subentry_id=None, device_id="parent", battery_names={}, config_changed=lambda: changed.append(1))
    first = ZendureBattery(hass, "CO1F45678912", parent)
    second = ZendureBattery(hass, "CO1F45678812", parent)  # same two-character tail: the newcomer grows to three
    assert (first.name, second.name) == ("AB2000S_12", "AB2000S_812")
    assert parent.battery_names == {"CO1F45678912": "AB2000S_12", "CO1F45678812": "AB2000S_812"} and len(changed) == 2
    assert first.device_id == "AB2000S_45678912" and first.entities["soc"].unique_id == "AB2000S_45678912_soc"
    ZendureBattery._registry.clear()
    again = ZendureBattery(hass, "CO1F45678812", parent)
    assert again.name == "AB2000S_812", "a known pack keeps the name the parent remembers"
    ZendureBattery._registry.clear()
