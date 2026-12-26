"""ZendureSolarFlow unit tests: power/entity_write routing per ConnectionType, with a fake MQTT client."""

import asyncio
import json
import logging
import time
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from conftest import fake_hass
import custom_components.zendure_ha.sensor as sensor_module
import custom_components.zendure_ha.zendure.device as device_module
import custom_components.zendure_ha.zendure.solarflow as zendure_module
from custom_components.zendure_ha.binary_sensor import HaBinarySensor
from custom_components.zendure_ha.number import HaNumber
from custom_components.zendure_ha.device import DeviceState
from custom_components.zendure_ha.sensor import HaSensor
from custom_components.zendure_ha.zendure.battery import ZendureBattery
from custom_components.zendure_ha.zendure.device import Command, ConnectionType
from custom_components.zendure_ha.zendure.solarflow import ZendureHub, ZendureHyper, ZendureLegacy, ZendureSolarFlow, _limits
from custom_components.zendure_ha.zendure.driver import ZendureDriver
from custom_components.zendure_ha.distribution import Distribution
from custom_components.zendure_ha.const import DistributionMode

for cls in (HaSensor, HaNumber, HaBinarySensor):
    cls.add = staticmethod(lambda *a, **k: None)  # no HA platform in tests


class FakeMqtt:
    def __init__(self) -> None:
        self.published: list[tuple[str, dict]] = []

    def publish(self, topic: str, payload: str) -> None:
        self.published.append((topic, json.loads(payload)))


class FakeResponse:
    status = 200

    def __init__(self, body: str, delay: float = 0.0) -> None:
        self._body = body
        self._delay = delay

    # the session call is used as `async with`, the way aiohttp hands out a response
    async def __aenter__(self):
        await asyncio.sleep(self._delay)
        return self

    async def __aexit__(self, *exc) -> bool:
        return False

    async def text(self) -> str:
        return self._body


class FakeSession:
    def __init__(self, report: dict) -> None:
        self.report = report
        self.posts: list[tuple[str, str]] = []

    def post(self, url: str, data=None, headers=None, timeout=None) -> FakeResponse:
        self.posts.append((url, data))
        return FakeResponse("{}")

    def get(self, url: str, headers=None, timeout=None, allow_redirects=True) -> FakeResponse:
        return FakeResponse(json.dumps(self.report), delay=0.05)  # keep SENT observable between the post and the report


def make_device(model: str = "SF2400 AC", cls: type = ZendureSolarFlow) -> ZendureSolarFlow:
    d = cls(fake_hass(), None, None, "SF2400_D9", {"prodkey": "gDa3tb", "device_id": "simdev", "sn": "AB3CD9"}, model, 2400, -2400)
    for e in d.entities.values():
        e.hass = None
    d.mqtt = FakeMqtt()
    # a pack between its limits, so both directions are open
    d.soc = 50.0
    return d


async def wait_for(predicate, timeout: float = 2.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        await asyncio.sleep(0.01)
    return False


def test_power_local_publishes_the_limits() -> None:
    async def scenario() -> None:
        d = make_device()
        d.connection = ConnectionType.LOCAL

        # a SolarFlow takes the limits as one property write, no hemsEP
        d.power(700, DistributionMode.MANUAL)
        topic, cmd = d.mqtt.published[0]
        assert topic == "iot/gDa3tb/simdev/properties/write"
        assert cmd["properties"] == {"acMode": 2, "outputLimit": 700, "inputLimit": 0}

        d.power_since = 0.0  # the hold after the last command has passed
        d.power(-500, DistributionMode.MANUAL)
        _, cmd = d.mqtt.published[1]
        assert cmd["properties"] == {"acMode": 1, "outputLimit": 0, "inputLimit": 500}

        d.power_since = 0.0
        d.power(0, DistributionMode.MANUAL)
        _, cmd = d.mqtt.published[2]
        assert cmd["properties"] == {"acMode": 2, "outputLimit": 0, "inputLimit": 0}
        d.unload()

    asyncio.run(scenario())


def test_power_waits_for_the_measured_power_of_the_last_command() -> None:
    # #1844: the echo of the limits or 2 s are not enough, the next command waits until the measured power shows the last one, POWER_MAX_TIME at most
    async def scenario() -> None:
        for connection in (ConnectionType.ZENSDK, ConnectionType.LOCAL):
            d = make_device()
            d.connection = connection
            sent = lambda: d.device_queue.qsize() if connection == ConnectionType.ZENSDK else len(d.mqtt.published)
            d.power(700, DistributionMode.MANUAL)
            d.input_limit, d.output_limit = 0, 700  # the echo is in
            d.power_since = d.state_since = time.time() - 2.5
            d.power(300, DistributionMode.MANUAL)
            assert sent() == 1  # the measured power still shows the previous command
            d.power_actual = 700
            d.power(300, DistributionMode.MANUAL)
            assert sent() == 2  # in: the next command goes
            d.power_since = d.state_since = time.time() - d.POWER_MAX_TIME - 0.5
            d.power(500, DistributionMode.MANUAL)
            assert sent() == 3  # not in after POWER_MAX_TIME: the next command goes all the same
            d.unload()

    asyncio.run(scenario())


def test_hems_state_is_disabled_by_default() -> None:
    # #1845: the devices do not report hemsState back; the entity stays for the writes of the flag
    async def scenario() -> None:
        d = make_device()
        assert d.entities["hemsState"]._attr_entity_registry_enabled_default is False
        d.unload()

    asyncio.run(scenario())


def test_power_hyper_publishes_hemsep() -> None:
    # the Hyper is steered over hemsEP behind hemsState 1: RAM on the device, the flag is written once and stays up
    async def scenario() -> None:
        d = make_device(model="Hyper2000", cls=ZendureHyper)
        d.connection = ConnectionType.LOCAL

        d.power(600, DistributionMode.MANUAL)
        topic, cmd = d.mqtt.published[0]
        assert topic == "iot/gDa3tb/simdev/properties/write" and cmd["properties"] == {"hemsState": 1}  # raised once
        _, cmd = d.mqtt.published[1]
        assert cmd["properties"] == {"socSet": int(d.soc_max * 10), "minSoc": int(d.soc_min * 10)}  # the SoC limits once, behind the flag
        topic, cmd = d.mqtt.published[2]
        assert topic == "iot/gDa3tb/simdev/function/invoke" and cmd["function"] == "hemsEP" and cmd["arguments"]["outputPower"] == 600 and not {"socSet", "minSoc"} & set(cmd["arguments"])

        d.power_since = 0.0  # the hold after the last command has passed
        d.power(-400, DistributionMode.MANUAL)
        _, cmd = d.mqtt.published[3]
        assert cmd["function"] == "hemsEP" and cmd["arguments"]["chargePower"] == 400 and not {"socSet", "minSoc"} & set(cmd["arguments"])  # no second hemsState write

        # stopping is 0 W over hemsEP, the flag stays up
        d.power_off()
        _, cmd = d.mqtt.published[4]
        assert cmd["function"] == "hemsEP" and (cmd["arguments"]["outputPower"], cmd["arguments"]["chargePower"]) == (0, 0)
        assert len(d.mqtt.published) == 5 and d.hems_state
        d.unload()

    asyncio.run(scenario())


def test_a_broker_command_asks_for_the_measured_power() -> None:
    # over the broker the device reports on its own clock: after a command the two powers are asked by name, every second until the power is in
    async def scenario() -> None:
        d = make_device()
        d.connection = ConnectionType.LOCAL
        later = []
        d.hass.loop.call_later = lambda delay, callback: later.append((delay, callback))

        d.power(500, DistributionMode.MANUAL)
        assert d.reading and later == [(1, d.mqtt_read)]
        d.power_since = 0.0  # the hold after the last command has passed
        d.power(600, DistributionMode.MANUAL)
        assert len(later) == 1  # one chain, however many commands

        # not there yet: the read goes out and the next one is planned
        d.mqtt_read()
        topic, cmd = d.mqtt.published[-1]
        assert topic == "iot/gDa3tb/simdev/properties/read" and cmd["properties"] == ["outputHomePower", "gridInputPower"] and len(later) == 2

        # the power is in: one last read and the chain ends
        d.power_actual = 600
        d.mqtt_read()
        assert not d.reading and len(later) == 2
        d.unload()

    asyncio.run(scenario())


def test_hyper_sets_auto_model_back_to_0() -> None:
    # an autoModel other than 0 overrules the limits on a Hyper: written back to 0 as it comes in, nothing for 0 or a device that only reports
    async def scenario() -> None:
        d = make_device(model="Hyper2000", cls=ZendureHyper)
        d.connection = ConnectionType.LOCAL
        d.update_properties({"properties": {"autoModel": 8}}, time.time())
        topic, cmd = d.mqtt.published[0]
        assert topic == "iot/gDa3tb/simdev/properties/write" and cmd["properties"] == {"autoModel": 0}

        d.update_properties({"properties": {"autoModel": 0}}, time.time())
        d.allow_control = False
        d.update_properties({"properties": {"autoModel": 9}}, time.time())
        assert len(d.mqtt.published) == 1
        d.unload()

    asyncio.run(scenario())


def test_power_off_publishes_off_command() -> None:
    async def scenario() -> None:
        d = make_device()
        d.connection = ConnectionType.LOCAL
        d.power_off()
        topic, cmd = d.mqtt.published[0]
        assert topic == "iot/gDa3tb/simdev/properties/write" and cmd["properties"] == {"acMode": 2, "outputLimit": 0, "inputLimit": 0}  # 0 W first
        assert len(d.mqtt.published) == 1  # no hemsState write while the device does not report it up

        # a raised hems flag goes down on its own write after the 0 W
        d.hems_state = True
        d.power_off()
        topic, cmd = d.mqtt.published[2]
        assert topic == "iot/gDa3tb/simdev/properties/write" and cmd["properties"] == {"hemsState": 0}
        d.unload()

    asyncio.run(scenario())


def test_power_returns_power_actual() -> None:
    async def scenario() -> None:
        d = make_device()
        d.connection = ConnectionType.LOCAL
        assert d.power(700, DistributionMode.MANUAL) == 0  # nothing measured yet
        d.power_actual = 650
        assert d.power(700, DistributionMode.MANUAL) == 650
        d.unload()

    asyncio.run(scenario())


def test_mqtt_envelope() -> None:
    async def scenario() -> None:
        d = make_device()
        d.connection = ConnectionType.LOCAL
        d.power(100, DistributionMode.MANUAL)
        d.power_since = 0.0  # the hold after the last command has passed
        d.power(200, DistributionMode.MANUAL)
        (_, first), (_, second) = d.mqtt.published  # two property writes
        assert first["messageId"] == 100001 and second["messageId"] == 100002
        assert first["deviceId"] == "simdev" and "timestamp" in first
        d.unload()

    asyncio.run(scenario())


def test_power_offline_does_nothing() -> None:
    async def scenario() -> None:
        d = make_device()
        d.unload()  # stop the loop so the queue stays inspectable
        d.connection = ConnectionType.OFFLINE
        assert d.power(500, DistributionMode.MANUAL) == 0
        d.power_off()
        assert d.mqtt.published == [] and d.device_queue.empty()

    asyncio.run(scenario())


def test_an_offline_device_is_not_steered_and_stays_offline() -> None:
    # state OFFLINE on a BLE link that still connects: no command, no setpoint change, and power_off leaves it offline
    async def scenario() -> None:
        d = make_device()
        d.unload()  # stop the loop so the queue stays inspectable
        d.connection = ConnectionType.BLE
        d.set_state(DeviceState.OFFLINE)
        d.power(1200, DistributionMode.INDIVIDUAL)
        assert d.device_queue.empty() and d.power_setpoint == 0 and d.state == DeviceState.OFFLINE
        d.power_off()
        assert d.state == DeviceState.OFFLINE

    asyncio.run(scenario())


def test_power_zensdk_and_ble_queue_http_payloads() -> None:
    async def scenario() -> None:
        d = make_device()
        d.unload()  # stop the loop so the queue stays inspectable
        for connection in (ConnectionType.ZENSDK, ConnectionType.BLE):
            d.connection = connection
            for watts in (700, -500, 0):
                d.power_since = 0.0  # the hold after the last command has passed
                d.power(watts, DistributionMode.MANUAL)
            assert d.device_queue.get_nowait() == (Command.POWER, _limits(700))
            assert d.device_queue.get_nowait() == (Command.POWER, _limits(-500))
            assert d.device_queue.get_nowait() == (Command.POWER, _limits(0))
        assert d.mqtt.published == []

    asyncio.run(scenario())


def test_entity_write_local_publishes_properties() -> None:
    async def scenario() -> None:
        d = make_device()
        d.connection = ConnectionType.LOCAL
        d.entity_write(d.entities["minSoc"], 150)
        topic, cmd = d.mqtt.published[0]
        assert topic == "iot/gDa3tb/simdev/properties/write"
        assert cmd["properties"] == {"minSoc": 150}
        d.unload()

    asyncio.run(scenario())


def test_entity_write_zensdk_queues_properties() -> None:
    async def scenario() -> None:
        d = make_device()
        d.unload()  # stop the loop so the queue stays inspectable
        d.connection = ConnectionType.ZENSDK
        d.entity_write(d.entities["minSoc"], 150)
        assert d.device_queue.get_nowait() == (Command.WRITE, {"properties": {"minSoc": 150}})

    asyncio.run(scenario())


def smart_mode_writes(d: ZendureSolarFlow) -> list[int]:
    # the smartMode values the device got over the broker, in order
    return [cmd["properties"]["smartMode"] for _, cmd in d.mqtt.published if "smartMode" in cmd["properties"]]


def steer(d: ZendureSolarFlow, watts: int, mode: DistributionMode) -> None:
    d.power_since = 0.0  # the hold after the last command has passed
    d.power(watts, mode)


def test_no_setpoint_payload_carries_smart_mode() -> None:
    # every write of smartMode is a flash write, so the setpoint never carries it
    for watts in (700, -500, 0):
        assert "smartMode" not in _limits(watts)["properties"]


def test_smart_mode_is_written_once_per_change_of_the_wanted_value() -> None:
    # socket on: the smart modes want 1, the charging modes 0; one write per change, none while the report still shows the old value
    async def scenario() -> None:
        d = make_device()
        d.connection = ConnectionType.LOCAL
        d.update_properties({"properties": {"gridOffMode": 0, "smartMode": 0}}, time.time())
        for i in range(10):
            steer(d, 500 + i * 50, DistributionMode.SMART if i % 2 else DistributionMode.SMART_DISCHARGING)
        assert smart_mode_writes(d) == [1]
        assert "smartMode" not in d.mqtt.published[1][1]["properties"]  # its own write, apart from the setpoint
        d.update_properties({"properties": {"smartMode": 1}}, time.time())  # the device took it
        for i in range(10):
            steer(d, -500 - i * 50, DistributionMode.SMART_CHARGING if i % 2 else DistributionMode.STORE_SOLAR)
        assert smart_mode_writes(d) == [1, 0]
        d.unload()

    asyncio.run(scenario())


def test_smart_mode_is_not_written_when_the_device_reports_the_wanted_value() -> None:
    async def scenario() -> None:
        d = make_device()
        d.connection = ConnectionType.LOCAL
        d.update_properties({"properties": {"gridOffMode": 1, "smartMode": 1}}, time.time())
        for watts in (300, 600, 900):
            steer(d, watts, DistributionMode.SMART)
        assert smart_mode_writes(d) == []
        d.unload()

    asyncio.run(scenario())


def test_smart_mode_follows_the_sign_in_manual_and_individual() -> None:
    # charging wants 0, delivering 1, a setpoint of 0 W changes nothing
    async def scenario() -> None:
        d = make_device()
        d.connection = ConnectionType.LOCAL
        d.update_properties({"properties": {"gridOffMode": 1, "smartMode": 1}}, time.time())
        for watts, mode in ((0, DistributionMode.MANUAL), (-500, DistributionMode.MANUAL), (0, DistributionMode.MANUAL), (-300, DistributionMode.INDIVIDUAL), (0, DistributionMode.INDIVIDUAL)):
            steer(d, watts, mode)
        assert smart_mode_writes(d) == [0]
        d.update_properties({"properties": {"smartMode": 0}}, time.time())  # the device took it
        for watts, mode in ((500, DistributionMode.INDIVIDUAL), (0, DistributionMode.MANUAL), (700, DistributionMode.MANUAL)):
            steer(d, watts, mode)
        assert smart_mode_writes(d) == [0, 1]
        d.unload()

    asyncio.run(scenario())


def test_smart_mode_is_never_written_in_off_or_without_the_socket_on() -> None:
    # OFF writes nothing; a device without gridOffMode, or with it off (2), is not managed
    async def scenario() -> None:
        off, plain, socket_off = make_device(), make_device(), make_device()
        socket_off.update_properties({"properties": {"gridOffMode": 2}}, time.time())
        off.update_properties({"properties": {"gridOffMode": 0}}, time.time())
        for d, mode in ((off, DistributionMode.OFF), (plain, DistributionMode.SMART), (socket_off, DistributionMode.SMART_DISCHARGING)):
            d.connection = ConnectionType.LOCAL
            for watts in (500, 0, -500):
                steer(d, watts, mode)
            assert smart_mode_writes(d) == []
            d.unload()

    asyncio.run(scenario())


def test_smart_mode_goes_over_the_zensdk_queue_as_its_own_write() -> None:
    async def scenario() -> None:
        d = make_device()
        d.unload()  # stop the loop so the queue stays inspectable
        d.connection = ConnectionType.ZENSDK
        d.update_properties({"properties": {"gridOffMode": 0}}, time.time())
        d.power(700, DistributionMode.SMART)
        assert d.device_queue.get_nowait() == (Command.WRITE, {"properties": {"smartMode": 1}})
        assert d.device_queue.get_nowait() == (Command.POWER, _limits(700))

    asyncio.run(scenario())


def test_the_reported_smart_mode_lands_on_the_device() -> None:
    async def scenario() -> None:
        d = make_device()
        d.update_properties({"properties": {"smartMode": 1}}, time.time())
        assert d.smart_mode == 1
        d.update_properties({"properties": {"smartMode": 0}}, time.time())
        assert d.smart_mode == 0
        d.unload()

    asyncio.run(scenario())


def test_an_unknown_property_becomes_a_diagnostic_sensor() -> None:
    # a scalar without a definition is shown under its own key and follows later reports; a dict or list, a key the device reads itself and a known key make none
    async def scenario() -> None:
        d = make_device()
        d.update_properties({"properties": {"newThing": 3, "nested": {"a": 1}, "listed": [1, 2], "chargeLimit": 900, "acOutputPower": 120}}, time.time())
        assert isinstance(sensor := d.entities["newThing"], HaSensor) and sensor.state == 3
        assert sensor.entity_description.entity_category.__name__ == "DIAGNOSTIC" and sensor._attr_unique_id == "AB3CD9_new_thing"
        d.update_properties({"properties": {"newThing": 4}}, time.time())
        assert d.entities["newThing"] is sensor and sensor.state == 4
        assert d.entities["nested"] is None and d.entities["listed"] is None and d.entities["chargeLimit"] is None
        assert (known := d.entities["acOutputPower"]).entity_description.entity_category is None and known.state == 120 and known._attr_unique_id == "AB3CD9_ac_output_power"
        d.unload()

    asyncio.run(scenario())


@pytest.mark.parametrize("product", ["SolarFlow 4000 Mix AC+", "SolarFlow 3000 Mix AC+"])
def test_a_pack_known_only_by_its_pack_type_waits_for_it(product: str) -> None:
    # a delta report right after a reload leaves packType out: the B serial under an SF4000 is the I8000 or an AB1000S, so the pack waits for the full report instead of landing as a 0.96 kWh AB1000S
    async def scenario() -> None:
        sn, model, kwh = "BO4X12345678", "I8000", 8.0
        d = make_device(product)
        d.on_invalidate = lambda: None  # the distribution sets it in a running integration
        d.update_properties({"packData": [{"sn": sn, "socLevel": 40}]}, time.time())
        assert sn not in d.batteries and sn not in ZendureBattery._registry and d.kwh == 0.0
        d.update_properties({"packData": [{"sn": sn, "packType": 70, "socLevel": 40}]}, time.time())
        assert (d.batteries[sn].model, d.batteries[sn].kWh, d.kwh) == (model, kwh, kwh)
        d.update_properties({"packData": [{"sn": sn, "socLevel": 41}]}, time.time())  # once created, later deltas without packType keep it
        assert (d.batteries[sn].model, d.kwh) == (model, kwh)
        d.unload()
        ZendureBattery._registry.clear()

    asyncio.run(scenario())


@pytest.mark.parametrize(("product", "sn", "model", "kwh"), [("solarFlow800", "BO1X12345678", "AB1000S", 0.96), ("SolarFlow 4000 Mix AC+", "FO4X12345678", "AB3000", 2.88)])
def test_a_pack_known_by_its_serial_is_created_without_pack_type(product: str, sn: str, model: str, kwh: float) -> None:
    # only the B serial under an SF4000 or SF3000 Mix waits; elsewhere the serial alone tells the model
    async def scenario() -> None:
        d = make_device(product)
        d.on_invalidate = lambda: None  # the distribution sets it in a running integration
        d.update_properties({"packData": [{"sn": sn, "socLevel": 40}]}, time.time())
        assert (d.batteries[sn].model, d.kwh) == (model, kwh)
        d.unload()
        ZendureBattery._registry.clear()

    asyncio.run(scenario())


def test_battery_heating_does_not_count_as_charged_energy(monkeypatch) -> None:
    # 180 s per report: the kWh counter grows before and after the heating, not over it nor afterwards for it; the power sensor shows what the device reports
    async def scenario() -> None:
        clock = [1000.0]
        monkeypatch.setattr(sensor_module.time, "monotonic", lambda: clock[0])
        d = make_device()
        power, aggr = d.entities["battery_input"], d.entities["battery_input_aggr"]
        for payload, kwh in (({"outputPackPower": 1000}, None), ({"outputPackPower": 1000}, 0.05), ({"heatState": 1, "outputPackPower": 300}, 0.10), ({"outputPackPower": 300}, 0.10), ({"heatState": 0, "outputPackPower": 800}, 0.10), ({"outputPackPower": 800}, 0.14)):
            d.update_properties({"properties": payload}, time.time())
            assert aggr.state == (kwh if kwh is None else pytest.approx(kwh)) and power.state == payload["outputPackPower"]
            clock[0] += 180.0
        d.unload()

    asyncio.run(scenario())


def test_the_individual_setpoint_set_in_ha_stays_out_of_the_device() -> None:
    # EM's own setpoint: set by hand in HA it lands on the attribute, and nothing reaches the device over MQTT or zenSDK
    async def scenario() -> None:
        d = make_device()
        d.unload()  # stop the loop so the queue stays inspectable
        for connection in (ConnectionType.LOCAL, ConnectionType.ZENSDK):
            d.connection = connection
            await d.entities["individual"].async_set_native_value(-1500)
        assert d.individual == -1500
        assert d.mqtt.published == [] and d.device_queue.empty()

    asyncio.run(scenario())


def test_a_silent_streaming_device_goes_offline_within_three_minutes(monkeypatch) -> None:
    # Wi-Fi gone, BLE still connects but reports nothing: offline after STREAM_TIMEOUT; a quiet broker device keeps OFFLINE_TIMEOUT for its bursts
    async def scenario() -> None:
        async def ble_up(self) -> bool:
            return True

        monkeypatch.setattr(ZendureSolarFlow, "_ble_connect", ble_up)
        ble, broker = make_device(), make_device()
        for d, connection in ((ble, ConnectionType.BLE), (broker, ConnectionType.LOCAL)):
            d.connection = connection
            d.set_state(DeviceState.ACTIVE)
            d._msg_update = time.time() - 181
        assert await wait_for(lambda: ble.state == DeviceState.OFFLINE, timeout=3.0)
        assert ble.power_actual == 0
        assert broker.state == DeviceState.ACTIVE
        ble.unload()
        broker.unload()

    asyncio.run(scenario())


def test_an_empty_reply_is_no_sign_of_life(monkeypatch) -> None:
    # {} over HTTP or the broker refreshes nothing and puts no device on zenSDK; a reply with data does both
    async def scenario() -> None:
        async def ble_down(self, read: bool = True) -> bool:
            return False

        monkeypatch.setattr(ZendureSolarFlow, "_ble_connect", ble_down)
        session = FakeSession({})
        monkeypatch.setattr(zendure_module, "async_get_clientsession", lambda hass: session)
        d = make_device()
        d.unload()  # the rounds are driven by hand
        d.ip = "1.2.3.4"
        d.update_properties({}, time.time())
        await d.cmd_recover()
        assert d.connection == ConnectionType.OFFLINE and d._msg_update == 0.0
        d.connection = ConnectionType.LOCAL
        await d.cmd_zensdk(None)
        assert d.connection == ConnectionType.LOCAL and d._msg_update == 0.0
        session.report = {"properties": {"electricLevel": 55}}
        await d.cmd_zensdk(None)
        assert d.connection == ConnectionType.ZENSDK and d._msg_update > 0.0
        d.connection, d._msg_update = ConnectionType.OFFLINE, 0.0
        await d.cmd_recover()
        assert d.connection == ConnectionType.ZENSDK and d._msg_update > 0.0

    asyncio.run(scenario())


@pytest.mark.asyncio
async def test_failed_zensdk_reports_do_not_refresh_telemetry(monkeypatch) -> None:
    d = make_device(model="SF2400AC+")
    d.unload()
    d.ip = "192.0.2.1"
    d.connection = ConnectionType.ZENSDK
    d._msg_update = 123.0
    d.power_actual = 500
    report = {"properties": {"outputHomePower": 0, "gridInputPower": 0, "electricLevel": 55}}

    class Session:
        def get(self, *args, **kwargs):
            response = FakeResponse(json.dumps(report))
            response.status = 503
            return response

    async def pause(seconds):
        pass

    monkeypatch.setattr(zendure_module, "async_get_clientsession", lambda hass: Session())
    monkeypatch.setattr(zendure_module.asyncio, "sleep", pause)

    for _ in range(zendure_module.OFFLINE_POLLS):
        await d.cmd_zensdk(None)

    assert d._msg_update == 123.0
    assert d.power_actual == 500 and d.soc == 50.0
    assert d.connection == ConnectionType.OFFLINE


@pytest.mark.parametrize("recover", [False, True])
async def test_zensdk_does_not_follow_a_redirect_to_a_report(monkeypatch, recover) -> None:
    d = make_device(model="SF2400AC+")
    d.unload()
    d.ip, d.ble_name = "192.0.2.1", None
    d.connection = ConnectionType.OFFLINE if recover else ConnectionType.ZENSDK
    d._silent = zendure_module.OFFLINE_POLLS - 1
    d._msg_update = 123.0
    redirects = []

    def get(url, *, allow_redirects=True, **kwargs):
        redirects.append(allow_redirects)
        # The redirect target can return plausible stored data for the same serial.
        response = FakeResponse(json.dumps({"sn": d.sn, "properties": {"electricLevel": 94}}))
        response.status = 200 if allow_redirects else 302
        return response

    monkeypatch.setattr(zendure_module, "async_get_clientsession", lambda hass: SimpleNamespace(get=get))
    if recover:
        await d.cmd_recover()
    else:
        await d.cmd_zensdk(None)
    assert redirects == [False]
    assert d.connection == ConnectionType.OFFLINE and d.soc == 50.0 and d._msg_update == 123.0


@pytest.mark.asyncio
async def test_zensdk_recovery_waits_for_successful_report(monkeypatch) -> None:
    d = make_device(model="SF2400AC+")
    d.unload()
    d.ip, d.ble_name = "192.0.2.1", None
    d.connection = ConnectionType.OFFLINE
    response = FakeResponse(json.dumps({"properties": {"electricLevel": 55}}))
    session = SimpleNamespace(get=lambda *args, **kwargs: response)
    monkeypatch.setattr(zendure_module, "async_get_clientsession", lambda hass: session)

    response.status = 503
    await d.cmd_recover()
    assert d.connection == ConnectionType.OFFLINE and d.soc == 50.0

    response.status = 200
    await d.cmd_recover()
    assert d.connection == ConnectionType.ZENSDK and d.soc == 55


@pytest.mark.parametrize("connection", [ConnectionType.LOCAL, ConnectionType.OFFLINE, ConnectionType.ZENSDK])
async def test_zensdk_rejects_a_different_serial(monkeypatch, connection: ConnectionType) -> None:
    # A stale address now answers for a second unit, even with the same serial suffix.
    d = make_broker_device(0x3015)
    d.unload()
    d.ble_name = None
    d.connection = connection
    if connection == ConnectionType.ZENSDK:
        d._silent = zendure_module.OFFLINE_POLLS - 1
    elif connection == ConnectionType.LOCAL:
        d.mqtt = FakeMqtt()
    d.update_properties({"properties": {"outputHomePower": 500}}, 1.0)
    d.set_state(DeviceState.SENT)
    session = FakeSession({"sn": "XB3CD9", "properties": {"outputHomePower": 0, "gridInputPower": 0}})
    monkeypatch.setattr(zendure_module, "async_get_clientsession", lambda hass: session)

    if connection == ConnectionType.OFFLINE:
        await d.cmd_recover()
    else:
        await d.cmd_zensdk(None)
    assert d.power_actual == 500 and d.state == DeviceState.SENT
    assert d._msg_update == 1.0
    assert d.connection == (ConnectionType.LOCAL if connection == ConnectionType.LOCAL else ConnectionType.OFFLINE)
    assert session.posts == []

    # Once the right unit answers, the normal recovery path works again.
    session.report["sn"] = d.sn
    await d.cmd_recover()
    assert d.connection == ConnectionType.ZENSDK and d._msg_update > 1.0
    assert d.power_actual == 0 and d.state == DeviceState.ACTIVE


def test_a_device_that_only_answers_empty_goes_offline(monkeypatch) -> None:
    # on zenSDK, polled every 2 s with {} as the answer: the stream timeout takes it offline and the recovery does not bring it back
    async def scenario() -> None:
        session = FakeSession({})
        monkeypatch.setattr(zendure_module, "async_get_clientsession", lambda hass: session)
        d = make_device()
        d.ip, d.ble_name = "1.2.3.4", None
        d.connection = ConnectionType.ZENSDK
        d.set_state(DeviceState.ACTIVE)
        d._msg_update = time.time() - 177  # a poll comes before the timeout, the next round is past it
        assert await wait_for(lambda: d.state == DeviceState.OFFLINE, timeout=6.0)
        await asyncio.sleep(0.2)  # the recovery of the same round has answered
        assert d.connection == ConnectionType.OFFLINE and d.power_actual == 0
        d.unload()

    asyncio.run(scenario())


def test_a_device_goes_offline_after_five_failed_rounds_with_a_pause_between_them(monkeypatch) -> None:
    # the local API does not answer: four rounds each end in a pause that gives the device time to recover, the fifth takes it offline
    async def scenario() -> None:
        class Dead:
            def get(self, url: str, headers=None, timeout=None, allow_redirects=True):
                raise OSError("no route")

        pauses = []

        async def pause(seconds: float) -> None:
            pauses.append(seconds)

        monkeypatch.setattr(zendure_module, "async_get_clientsession", lambda hass: Dead())
        monkeypatch.setattr(zendure_module.asyncio, "sleep", pause)
        d = make_device()
        d.unload()  # the rounds are driven by hand
        d.ip, d.connection = "1.2.3.4", ConnectionType.ZENSDK
        for _ in range(4):
            await d.cmd_zensdk(None)
        assert d.connection == ConnectionType.ZENSDK and pauses == [zendure_module.RETRY_S] * 4
        await d.cmd_zensdk(None)
        assert d.connection == ConnectionType.OFFLINE and len(pauses) == 4

    asyncio.run(scenario())


async def test_mixed_zensdk_failures_count_towards_the_same_offline_threshold(monkeypatch) -> None:
    d = make_device(model="SF2400AC+")
    d.unload()
    d.ip, d.ble_name = "192.0.2.1", None
    d.connection = ConnectionType.ZENSDK
    d._silent = zendure_module.OFFLINE_POLLS - 2
    d._msg_update = 123.0
    props = {"electricLevel": 55}
    response = FakeResponse(json.dumps({"sn": d.sn, "properties": props}))
    response.status = 503
    session = SimpleNamespace(get=lambda *args, **kwargs: response)
    monkeypatch.setattr(zendure_module, "async_get_clientsession", lambda hass: session)
    monkeypatch.setattr(zendure_module, "RETRY_S", 0)

    # An HTTP error from this unit, then a successful response from its neighbour.
    await d.cmd_zensdk(None)
    assert d.connection == ConnectionType.ZENSDK
    assert d._silent == zendure_module.OFFLINE_POLLS - 1
    response = FakeResponse(json.dumps({"sn": "XB3CD9", "properties": props}))
    await d.cmd_zensdk(None)
    assert d.connection == ConnectionType.OFFLINE
    assert d._msg_update == 123.0 and d.soc == 50.0

    response = FakeResponse(json.dumps({"sn": d.sn, "properties": props}))
    await d.cmd_recover()
    assert d.connection == ConnectionType.ZENSDK and d.soc == 55


def make_broker_device(esp: int) -> ZendureSolarFlow:
    # a device with a driver that runs its own broker, so _to_own_broker has something to point at
    hass = fake_hass()
    driver = ZendureDriver(hass, "entry", [], Distribution(hass, "entry"))
    driver.broker_host = "192.168.1.250"
    driver.broker.server = object()  # the own broker is running
    d = ZendureSolarFlow(hass, driver, None, "SF2400_D9", {"prodkey": "gDa3tb", "device_id": "simdev", "sn": "AB3CD9"}, "SF2400 AC", 2400, -2400)
    for e in d.entities.values():
        e.hass = None
    d.ip = "1.2.3.4"
    d.esp_version = esp
    d.mqtt = None
    return d


@pytest.mark.parametrize("report", [
    {},
    {"properties": {}, "packData": []},
    {"properties": {"getAll": 1}},
    {"properties": ["getAll"]},
    {"properties": {"heatState": None}},
    {"packData": [{}]},
    {"packData": [{"sn": "BO1X12345678"}]},
    {"packData": [{"sn": "BO1X12345678", "socLevel": None}]},
    {"packData": [None], "properties": {"electricLevel": 75}},
])
async def test_empty_zen_polls_release_a_device_still_reporting_over_mqtt(monkeypatch, report: dict) -> None:
    d = make_broker_device(0x3015)
    d.unload()
    d.driver.devices[d.sn] = d
    d.connection = ConnectionType.ZENSDK
    d.on_invalidate = lambda: None
    monkeypatch.setattr(ZendureBattery, "_registry", {})
    client = FakeMqtt()
    session = FakeSession(report)
    monkeypatch.setattr(zendure_module, "async_get_clientsession", lambda hass: session)
    monkeypatch.setattr(zendure_module, "RETRY_S", 0)

    def broker_report() -> None:
        d.driver._on_device_message(client, ConnectionType.LOCAL, "/gDa3tb/simdev/properties/report", "gDa3tb", "simdev", "properties/report", {"properties": {"electricLevel": 55}})

    for _ in range(zendure_module.OFFLINE_POLLS):
        broker_report()
        assert d.connection == ConnectionType.ZENSDK
        last_report = d._msg_update
        await d.cmd_zensdk(None)
        assert d._msg_update == last_report and d.soc == 55
    assert d.connection == ConnectionType.OFFLINE
    broker_report()
    assert d.connection == ConnectionType.LOCAL and d.mqtt is client


@pytest.mark.parametrize("key, attribute, value", [("gridState", "grid_state", 0), ("heatState", "heat_state", False)])
async def test_real_zero_or_false_resets_the_zen_misses(monkeypatch, key: str, attribute: str, value: int | bool) -> None:
    d = make_device()
    d.unload()
    d.ip, d.connection = "192.0.2.1", ConnectionType.ZENSDK
    d.grid_state, d.heat_state = 1, True
    d._silent = zendure_module.OFFLINE_POLLS - 1
    session = FakeSession({"properties": {"electricLevel": None, key: value}})
    monkeypatch.setattr(zendure_module, "async_get_clientsession", lambda hass: session)
    monkeypatch.setattr(zendure_module, "RETRY_S", 0)
    await d.cmd_zensdk(None)
    assert getattr(d, attribute) == value and d.soc == 50
    assert d._silent == 0
    session.report = {}
    await d.cmd_zensdk(None)
    assert d.connection == ConnectionType.ZENSDK and d._silent == 1


async def test_empty_zen_poll_cannot_move_a_device_to_the_own_broker(monkeypatch) -> None:
    d = make_broker_device(0x3015)
    d.unload()
    d.connection = ConnectionType.LOCAL
    session = FakeSession({})
    monkeypatch.setattr(zendure_module, "async_get_clientsession", lambda hass: session)
    await d.cmd_zensdk(None)
    assert session.posts == [] and not d._own_broker_set
    session.report = {"properties": {"electricLevel": 50}}
    await d.cmd_zensdk(None)
    assert len(session.posts) == 1 and d.connection == ConnectionType.ZENSDK


async def test_zen_recovery_needs_its_own_report_and_resets_the_misses(monkeypatch) -> None:
    d = make_device()
    d.unload()
    d.ip, d.ble_name = "192.0.2.1", None
    d._silent = zendure_module.OFFLINE_POLLS - 1
    d._msg_update = 123.0  # A broker report in the same clock tick must not count for HTTP.
    monkeypatch.setattr(zendure_module, "time", SimpleNamespace(time=lambda: 123.0))
    session = FakeSession({})
    monkeypatch.setattr(zendure_module, "async_get_clientsession", lambda hass: session)
    await d.cmd_recover()
    assert d.connection == ConnectionType.OFFLINE

    d.on_invalidate = lambda: None
    serial = "BO1X12345678"
    session.report = {"packData": [{"sn": serial, "socLevel": 0}]}
    try:
        await d.cmd_recover()
        assert d.connection == ConnectionType.ZENSDK and d._silent == 0
        assert d.batteries[serial].entities["soc"].state == 0
    finally:
        ZendureBattery._registry.pop(serial, None)


def test_the_answer_to_a_read_by_name_is_handled_like_a_report() -> None:
    # the two powers come in on properties/read/reply; the echo of getAll makes no entity
    async def scenario() -> None:
        d = make_broker_device(3)
        d.driver.devices[d.sn] = d
        d.driver._on_device_message(None, ConnectionType.LOCAL, "/gDa3tb/simdev/properties/read/reply", "gDa3tb", "simdev", "properties/read/reply", {"properties": {"outputHomePower": 450, "gridInputPower": 0, "getAll": 1}})
        assert d.power_actual == 450 and d.entities["getAll"] is None
        d.unload()

    asyncio.run(scenario())


def test_zensdk3_device_is_moved_to_the_own_broker_once() -> None:
    async def scenario() -> None:
        d = make_broker_device(0x3015)
        session = FakeSession({})
        await d._to_own_broker(session)
        assert session.posts == [("http://1.2.3.4/rpc", json.dumps({"id": 1, "src": "em", "method": "Mqtt.SetConfig", "sn": "AB3CD9", "params": {"config": {"server": "192.168.1.250"}}}))]
        # it reboots the device, so it is not sent again
        await d._to_own_broker(session)
        assert len(session.posts) == 1
        d.unload()

    asyncio.run(scenario())


def test_move_to_own_broker_is_skipped_when_not_applicable() -> None:
    async def scenario() -> None:
        # zenSDK 2 has no Mqtt.SetConfig
        d = make_broker_device(0)
        session = FakeSession({})
        await d._to_own_broker(session)
        assert session.posts == []
        # already on the own broker
        d2 = make_broker_device(0x3015)
        d2.mqtt = FakeMqtt()
        await d2._to_own_broker(session)
        assert session.posts == []
        # no own broker running
        d3 = make_broker_device(0x3015)
        d3.driver.broker.server = None
        await d3._to_own_broker(session)
        assert session.posts == []
        for d in (d, d2, d3):
            d.unload()

    asyncio.run(scenario())


def test_zensdk_full_path(monkeypatch) -> None:
    async def scenario() -> None:
        d = make_device()
        d.connection = ConnectionType.ZENSDK
        d.ip = "1.2.3.4"
        d._msg_update = time.time()
        session = FakeSession({"properties": {"outputHomePower": 700, "gridInputPower": 0, "electricLevel": 55}})
        monkeypatch.setattr(zendure_module, "async_get_clientsession", lambda hass: session)

        d.power(700, DistributionMode.MANUAL)
        assert await wait_for(lambda: d.state == DeviceState.SENT)
        assert await wait_for(lambda: d.state == DeviceState.ACTIVE)
        assert d.power_actual == 700 and d.power_setpoint == 700
        assert session.posts[0] == ("http://1.2.3.4/properties/write", json.dumps({**_limits(700), "sn": d.sn, "id": d._msg_id}))
        assert d.soc == 55
        d.unload()

    asyncio.run(scenario())


class FakeBle:
    """A Bluetooth link that greets like a device, names its id on deviceInfo, and keeps what is written and paired."""

    def __init__(self, device_id: str = "simdev") -> None:
        self.device_id = device_id
        self.is_connected = True
        self.written: list[dict] = []
        self.notify = None

    async def start_notify(self, char: str, callback) -> None:
        self.notify = callback
        callback(None, bytearray(b'{"method": "BLESPP"}'))

    async def write_gatt_char(self, char: str, data: bytes, response: bool = False) -> None:
        self.written.append(message := json.loads(data))
        if message.get("method") == "deviceInfo" and self.device_id:
            self.notify(None, bytearray(json.dumps({"messageId": 101, "deviceId": self.device_id}).encode()))

    async def disconnect(self) -> None:
        self.is_connected = False


class ProvisionError(Exception):
    pass


def provision_device(monkeypatch, ble: FakeBle, own_broker: bool = True) -> ZendureSolarFlow:
    # a device with a Bluetooth address on a driver with the own or a configured broker; the waits of the sequence are zero
    for name in ("PROVISION_STEP_S", "PROVISION_SWITCH_S", "PROVISION_POLL_S", "BLE_RETRY_S"):
        monkeypatch.setattr(device_module, name, 0)
    monkeypatch.setattr(device_module, "PROVISION_DEADLINE_S", 0.2)
    monkeypatch.setattr(device_module, "HomeAssistantError", ProvisionError)
    monkeypatch.setattr(device_module.bluetooth, "async_ble_device_from_address", lambda hass, address, connectable: object(), raising=False)

    async def connect(client_class, device, name):
        return ble

    monkeypatch.setattr(device_module, "establish_connection", connect)
    d = make_broker_device(0)
    d.unload()  # stop the loop, so only the provisioning talks over Bluetooth
    d.hass.async_create_task = lambda coro: asyncio.get_running_loop().create_task(coro)
    d.blemac = "AA:BB:CC:DD:EE:FF"
    if not own_broker:
        d.driver.broker.server = None
        d.driver.mqtt_host = d.driver.broker_host = "10.0.0.5"
    d.driver.broker.pair = lambda device_id: ble.written.append({"pair": device_id})
    return d


def test_provision_sends_the_panel_sequence(monkeypatch, caplog) -> None:
    # the greeting acked, deviceInfo, the pairing window, token with the broker and a fresh token, station; nothing secret in the log
    async def scenario() -> list[str]:
        tokens = []
        for _ in range(2):
            d = provision_device(monkeypatch, ble := FakeBle())
            await d.provision("home", "s3cret-wifi")
            assert ble.written == [
                {"method": "BLESPP_OK"},
                {"messageId": 101, "method": "deviceInfo", "slaveSN": "jump", "timeZone": "GMT+08:00"},
                {"pair": "simdev"},
                {"AM": 3, "homeId": 64847, "iotUrl": "192.168.1.250", "messageId": 1002, "method": "token", "password": "s3cret-wifi", "ssid": "home", "timeZone": "GMT+08:00", "token": ble.written[3]["token"]},
                {"messageId": 1003, "method": "station"},
                {"pair": "simdev"},
            ]
            await asyncio.sleep(0)  # the link is closed in a task of its own
            assert not ble.is_connected
            tokens.append(ble.written[3]["token"])
        return tokens

    caplog.set_level(logging.DEBUG)
    first, second = asyncio.run(scenario())
    assert len(first) == 16 and first.isalnum() and first.isascii() and first != second
    assert any(record.getMessage().startswith("BLE -> ") and '"deviceInfo"' in record.getMessage() for record in caplog.records)  # an ordinary command is logged
    assert any(record.getMessage().endswith(": network message") for record in caplog.records)  # the token message is named, its content is not logged
    assert not any(secret in record.getMessage() or '"token"' in record.getMessage() for record in caplog.records for secret in ("s3cret-wifi", first, second))


def test_provision_opens_no_window_on_a_configured_broker(monkeypatch) -> None:
    async def scenario() -> None:
        d = provision_device(monkeypatch, ble := FakeBle(), own_broker=False)
        await d.provision("home", "pw")
        assert [m.get("method", m.get("pair")) for m in ble.written] == ["BLESPP_OK", "deviceInfo", "token", "station"]
        assert ble.written[2]["iotUrl"] == "10.0.0.5"

    asyncio.run(scenario())


def test_provision_fails_without_an_address_or_an_answer(monkeypatch) -> None:
    async def scenario() -> None:
        d = provision_device(monkeypatch, ble := FakeBle())
        d.blemac = ""
        with pytest.raises(ProvisionError, match="no Bluetooth address known"):
            await d.provision("home", "pw")
        assert ble.written == []
        # the device never names its id: asked with getInfo until the deadline, then no answer
        d = provision_device(monkeypatch, ble := FakeBle(device_id=""))
        with pytest.raises(ProvisionError, match="no answer over Bluetooth"):
            await d.provision("home", "pw")
        assert {"messageId": "1", "method": "getInfo"}.items() <= ble.written[-1].items()

    asyncio.run(scenario())


@pytest.mark.parametrize(("mode", "wanted"), [(DistributionMode.SMART_PASSTHROUGH, 600), (DistributionMode.SMART_DISCHARGING, 200)])
def test_passthrough_delivers_at_least_the_own_solar(mode: DistributionMode, wanted: int) -> None:
    # passthrough stores no solar: a share under the own solar is raised to it; smart discharging keeps the share
    async def scenario() -> None:
        d = make_device()
        d.connection = ConnectionType.LOCAL
        d.solar = 600
        d.power(200, mode)
        assert d.mqtt.published[-1][1]["properties"]["outputLimit"] == wanted
        d.unload()

    asyncio.run(scenario())


def test_an_ace_gives_the_hub_a_negative_charge_path() -> None:
    # the ACE's charge power becomes the Hub's charge side: negative, so its floor keeps the direction of charging
    async def scenario() -> None:
        hub, ace = make_device("Hub 2000", ZendureHub), make_device("Ace 1500", ZendureLegacy)
        ace.allow_control = False
        ace.driver = SimpleNamespace(devices={"HUB1": hub}, distribution=SimpleNamespace(devices=[]))
        ace.update_properties({"bindSn": "HUB1"}, time.time())
        assert hub.ace is ace
        assert hub.power_profile[1].power == -ace.charge_max_power and hub.power_profile[1].floor < 0
        hub.unload()
        ace.unload()

    asyncio.run(scenario())


def test_next_calibration_follows_the_last_100_percent(monkeypatch) -> None:
    # 30 days after the last full pack, to the hour: from the recorder at the start, then live; no 100 % leaves it empty
    day, utc = 86400, lambda ts: datetime.fromtimestamp(ts, timezone.utc)
    monkeypatch.setattr(zendure_module, "dt_util", SimpleNamespace(utc_from_timestamp=utc, now=lambda: datetime.now(timezone.utc)))
    monkeypatch.setattr(zendure_module, "statistics_during_period", lambda *a: {next(iter(a[3])): [{"start": 1000 * day, "max": 100}, {"start": 1001 * day, "max": 99}]})

    async def scenario() -> None:
        d, empty = make_device(), make_device()
        d.full(d.full_read())
        assert d.full_at == 1000 * day and d.entities["next_calibration"]._attr_native_value == utc(1030 * day)
        d.update_properties({"properties": {"electricLevel": 100}}, 1500 * day + 1234)
        assert d.full_at == 1500 * day + 1234 and d.entities["next_calibration"]._attr_native_value == utc(1530 * day)
        empty.full(0.0)
        assert empty.entities["next_calibration"]._attr_native_value is None

    asyncio.run(scenario())


@pytest.mark.parametrize(("mode", "kwh", "soc", "soc_limit", "asked"), [
    (DistributionMode.SMART, 5.76, 50.0, 0, 300),  # room in the pack: the bypass follows our own setpoint
    (DistributionMode.SMART, 5.76, 50.0, 1, 390),  # full by the device's own verdict: the solar flows on its own, the setpoint goes on top
    (DistributionMode.SMART, 5.76, 90.0, 0, 390),  # full by soc_max, for a device that does not report the verdict
    (DistributionMode.SMART, 0.0, 50.0, 0, 390),  # no pack, the same
    (DistributionMode.SMART_PASSTHROUGH, 5.76, 50.0, 0, 300),
    (DistributionMode.INDIVIDUAL, 5.76, 50.0, 1, 300),  # the setpoint is the whole output
    (DistributionMode.MANUAL, 5.76, 50.0, 1, 300),
])
def test_bypassed_solar_counts_apart_only_past_a_full_or_missing_pack(mode: DistributionMode, kwh: float, soc: float, soc_limit: int, asked: int) -> None:
    async def scenario() -> None:
        d = make_device()
        d.unload()
        d.connection = ConnectionType.LOCAL
        d.bypass, d.solar, d.kwh, d.soc, d.soc_max, d.soc_limit = True, 90, kwh, soc, 90.0, soc_limit
        d.power(300, mode)
        assert d.mqtt.published[0][1]["properties"] == {"acMode": 2, "outputLimit": asked, "inputLimit": 0}

    asyncio.run(scenario())


def test_passthrough_holds_its_own_solar_while_a_pack_with_room_is_bypassed() -> None:
    async def scenario() -> None:
        d = make_device()
        d.unload()
        d.connection = ConnectionType.LOCAL
        d.bypass, d.solar, d.kwh = True, 90, 5.76
        d.power(0, DistributionMode.SMART_PASSTHROUGH)
        assert d.power_setpoint == 90, "a drop to 0 would end the bypass and start it again"

    asyncio.run(scenario())
