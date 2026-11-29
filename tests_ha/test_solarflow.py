"""ZendureSolarFlow: power and entity_write routing per ConnectionType, hemsEP for the SolarFlows, deviceAutomation for the legacy models."""

import json
import time

from custom_components.zendure_ha.const import DistributionMode
from custom_components.zendure_ha.zendure.device import ConnectionType
from custom_components.zendure_ha.zendure.solarflow import ZendureHub, ZendureLegacy, ZendureSolarFlow


class FakeMqtt:
    def __init__(self) -> None:
        self.published: list[tuple[str, dict]] = []

    def publish(self, topic: str, payload: str) -> None:
        self.published.append((topic, json.loads(payload)))


def make_device(hass, model: str = "Solarflow 2400 AC", cls: type = ZendureSolarFlow, pwr_min: int = -2400) -> ZendureSolarFlow:  # noqa: ANN001
    d = cls(hass, None, None, "SF2400_D9", {"product": model, "sn": "AB3CD9", "device_id": "simdev", "prodkey": "gDa3tb"}, model, 2400, pwr_min)
    d.mqtt = FakeMqtt()
    return d


async def test_learned_ip_is_reported_for_persistence(hass) -> None:  # noqa: ANN001
    d = make_device(hass)
    changed: list = []
    d.on_config_changed = changed.append
    d.update_properties({"ip": "192.168.1.20", "properties": {}}, time.time())
    await hass.async_block_till_done()  # the report lands on the loop, where the coordinator persists
    assert d.ip == "192.168.1.20" and changed == [d]
    assert d.subentry_data() == {"product": "Solarflow 2400 AC", "sn": "AB3CD9", "device_id": "simdev", "prodkey": "gDa3tb", "ip": "192.168.1.20", "blemac": "", "batteries": {}, "allow_control": True}
    d.unload()


async def test_legacy_publishes_device_automation(hass) -> None:  # noqa: ANN001
    d = make_device(hass, "Ace 1500", ZendureLegacy, pwr_min=-900)
    d.connection = ConnectionType.CLOUD
    d.power(600, DistributionMode.MANUAL)
    topic, cmd = d.mqtt.published[0]
    assert topic == "iot/gDa3tb/simdev/function/invoke" and cmd["function"] == "deviceAutomation" and cmd["deviceKey"] == "simdev"
    assert cmd["arguments"] == [{"autoModelProgram": 2, "autoModelValue": {"chargingType": 0, "chargingPower": 0, "freq": 0, "outPower": 600}, "msgType": 1, "autoModel": 8}]
    d.power_since = 0.0  # the hold after the last command has passed
    d.power(-400, DistributionMode.MANUAL)
    _, cmd = d.mqtt.published[1]
    assert cmd["arguments"][0]["autoModelValue"] == {"chargingType": 1, "chargingPower": 400, "freq": 0, "outPower": 0}
    d.power_off()
    _, cmd = d.mqtt.published[2]
    assert cmd["arguments"] == [{"autoModelProgram": 0, "autoModelValue": {"chargingType": 0, "chargingPower": 0, "freq": 0, "outPower": 0}, "msgType": 1, "autoModel": 0}]
    assert len(d.mqtt.published) == 3, "power off leaves a hems flag alone that the device does not report up"
    assert not any(c.get("function") == "hemsEP" for _, c in d.mqtt.published), "a legacy model never takes a hemsEP command"
    d.unload()


async def test_hub_sends_a_bare_number_and_never_charges(hass) -> None:  # noqa: ANN001
    d = make_device(hass, "Hub 1200", ZendureHub, pwr_min=0)
    d.connection = ConnectionType.LOCAL
    d.power(500, DistributionMode.MANUAL)
    _, cmd = d.mqtt.published[0]
    assert cmd["arguments"] == [{"autoModelProgram": 2, "autoModelValue": 500, "msgType": 1, "autoModel": 8}]
    d.power_since = 0.0  # the hold after the last command has passed
    d.power(-300, DistributionMode.MANUAL)  # clamped to the 0 W charge profile: the Hub has no AC input
    _, cmd = d.mqtt.published[1]
    assert cmd["arguments"][0]["autoModelValue"] == 0 and d.power_setpoint == 0
    d.unload()


async def test_limit_sliders_write_the_device_property_and_follow_the_app_limits(hass) -> None:  # noqa: ANN001
    d = make_device(hass)
    d.connection = ConnectionType.LOCAL
    out, inp = d.entities["output_limit"], d.entities["input_limit"]
    assert (out.native_max_value, inp.native_max_value) == (2400, 2400)
    await out.async_set_native_value(600)
    topic, cmd = d.mqtt.published[0]
    assert topic == "iot/gDa3tb/simdev/properties/write" and cmd["properties"] == {"outputLimit": 600}
    assert out.state == 600, "optimistic: the device echoes the property later"
    d.update_properties({"properties": {"inverseMaxPower": 800, "chargeMaxLimit": 1000, "outputLimit": 450}}, time.time())
    assert (out.native_max_value, inp.native_max_value, out.state) == (800, 1000, 450)
    d.unload()


async def test_select_and_switch_without_callback_write_the_device(hass) -> None:  # noqa: ANN001
    d = make_device(hass)
    d.connection = ConnectionType.LOCAL
    d.update_properties({"properties": {"gridReverse": 0, "lampSwitch": 0}}, time.time())
    for key in ("gridReverse", "lampSwitch"):
        d.entities[key].async_write_ha_state = lambda: None  # not on a platform in this test
    try:
        await d.entities["gridReverse"].async_select_option("forbidden")
        await d.entities["lampSwitch"].async_turn_on()
        assert [c["properties"] for _, c in d.mqtt.published] == [{"gridReverse": 2}, {"lampSwitch": 1}]
    finally:
        d.unload()


async def test_bypass_adds_the_pass_through_to_the_absolute_command(hass) -> None:  # noqa: ANN001
    # outputPower is absolute: a device already passing 400 W ignores a 350 W command, so the pass-through goes on top
    d = make_device(hass)
    d.connection = ConnectionType.LOCAL
    d.bypass, d.solar = True, 400
    d.power(350, DistributionMode.MANUAL)
    _, cmd = d.mqtt.published[0]
    assert cmd["properties"]["outputLimit"] == 750
    assert d.power_setpoint == 750, "the published setpoint is what was sent, so the comparison with power_actual holds"
    d.unload()


async def test_bypass_never_lifts_a_charge_command(hass) -> None:  # noqa: ANN001
    d = make_device(hass)
    d.connection = ConnectionType.LOCAL
    d.bypass, d.solar = True, 400
    d.power(-500, DistributionMode.MANUAL)
    _, cmd = d.mqtt.published[0]
    assert cmd["properties"] == {"smartMode": 1, "acMode": 1, "outputLimit": 0, "inputLimit": 500}
    d.unload()


async def test_bypass_command_stays_within_the_rating(hass) -> None:  # noqa: ANN001
    d = make_device(hass)
    d.connection = ConnectionType.LOCAL
    d.bypass, d.solar = True, 800
    d.power(2000, DistributionMode.MANUAL)
    _, cmd = d.mqtt.published[0]
    assert cmd["properties"]["outputLimit"] == 2400, "2000 + 800 would exceed the 2400 W rating"
    d.unload()
