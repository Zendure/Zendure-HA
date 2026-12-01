"""Regression tests for the SolarFlow 3000 MIX AC+ device report."""

import pytest
from homeassistant.core import HomeAssistant

from custom_components.zendure_ha.api import Api


async def test_solarflow3000_report(
    hass: HomeAssistant, device_definition: dict[str, str]
) -> None:
    """Discover the cloud model and apply the limits and pack from a zenSDK report."""
    model = "SolarFlow 3000 MIX AC+"
    device_definition.update(productModel=model, productKey="g0wyvD")
    factory = Api.createdevice[model.lower().replace(" ", "")]
    device = factory(hass, "device-1", model, device_definition)
    assert (device.charge_limit, device.discharge_limit) == (-800, 800)

    await device.mqttProperties(
        {
            "product": "solarFlow3000MixAC+",
            "properties": {
                "inverseMaxPower": 3000,
                "chargeMaxLimit": 3000,
                "electricLevel": 9,
                "gridOffPower": 0,
            },
            "packData": [{"sn": "BEAATEST1", "packType": 70, "socLevel": 9}],
        }
    )

    assert (device.charge_limit, device.discharge_limit) == (-3000, 3000)
    assert (device.limitInput.device_max, device.limitOutput.device_max) == (3000, 3000)
    assert device.batteries["BEAATEST1"].attr_device_info["model"] == "I8000"
    assert device.kWh == 8.0


@pytest.mark.parametrize(
    ("model", "pack_model"),
    [("solarflow800", "AB1000S"), ("solarflow4000ac+", "I8000")],
)
async def test_existing_type_70_packs(
    hass: HomeAssistant, device_definition: dict[str, str], model: str, pack_model: str
) -> None:
    """Keep the original pack classification for other devices reporting type 70."""
    device_definition["productModel"] = model
    device = Api.createdevice[model](hass, "device-1", model, device_definition)
    await device.mqttProperties({"packData": [{"sn": "BEAATEST1", "packType": 70}]})

    assert device.batteries["BEAATEST1"].attr_device_info["model"] == pack_model
