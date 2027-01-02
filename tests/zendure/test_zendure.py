"""ZendureSolarFlow unit tests: power/entity_write routing per ConnectionType, with a fake MQTT client."""

import asyncio
import json
import logging
import os
import time
from contextlib import nullcontext
from datetime import datetime, timezone
from types import SimpleNamespace

import numpy as np
import pytest
from aiohttp import ClientConnectionError

from conftest import fake_hass
import custom_components.zendure_ha.distribution as distribution_module
import custom_components.zendure_ha.sensor as sensor_module
import custom_components.zendure_ha.zendure.device as device_module
import custom_components.zendure_ha.zendure.solarflow as zendure_module
from custom_components.zendure_ha.binary_sensor import HaBinarySensor
from custom_components.zendure_ha.number import HaNumber
from custom_components.zendure_ha.device import DeviceState
from custom_components.zendure_ha.sensor import HaSensor
from custom_components.zendure_ha.switch import HaSwitch
from custom_components.zendure_ha.zendure.battery import ZendureBattery
from custom_components.zendure_ha.zendure.device import Command, ConnectionType
from custom_components.zendure_ha.zendure.solarflow import LINE_AHEAD_S, ZendureHub, ZendureHyper, ZendureLegacy, ZendureSolarFlow, _limits
from custom_components.zendure_ha.zendure.driver import ZendureDriver, find_product
from custom_components.zendure_ha.distribution import Distribution
from custom_components.zendure_ha.const import DistributionMode

for cls in (HaSensor, HaNumber, HaBinarySensor, HaSwitch):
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

    def get(self, url: str, headers=None, timeout=None) -> FakeResponse:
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
            d.connection, d._silent = connection, 1  # over zenSDK only after a failed reading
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


def test_power_hyper_writes_limits() -> None:
    # the Hyper takes the limits as one property write; a hems flag that is up overrules them and goes down first, once
    async def scenario() -> None:
        d = make_device(model="Hyper2000", cls=ZendureHyper)
        d.connection, d.hems_state = ConnectionType.CLOUD, True
        d.power(600, DistributionMode.SMART)
        d.power(300, DistributionMode.SMART)  # a change goes out at once, as over zenSDK
        d.power(-400, DistributionMode.SMART)
        d.power_off()
        assert [cmd["properties"] for topic, cmd in d.mqtt.published] == [{"hemsState": 0}, {"acMode": 2, "outputLimit": 600, "inputLimit": 0}, {"acMode": 2, "outputLimit": 300, "inputLimit": 0}, {"acMode": 1, "outputLimit": 0, "inputLimit": 400}, {"acMode": 2, "outputLimit": 0, "inputLimit": 0}]
        d.unload()

    asyncio.run(scenario())


def test_hyper_is_never_asked_for_its_power() -> None:
    # it reports its measured power every second by itself: a command plans no reading and none goes out
    async def scenario() -> None:
        d = make_device(model="Hyper2000", cls=ZendureHyper)
        d.connection, later = ConnectionType.LOCAL, []
        d.hass.loop.call_later = lambda delay, callback: later.append(delay)
        d.power(500, DistributionMode.SMART)
        d.power(300, DistributionMode.SMART)
        assert not later and not d.reading and all(topic.endswith("properties/write") for topic, cmd in d.mqtt.published)
        d.unload()

    asyncio.run(scenario())


def test_hyper_counts_for_the_second_of_the_meter(monkeypatch) -> None:
    # the readings run ahead of the meter: a value that is 1 s old is compared with what the Hyper delivered then
    async def scenario() -> None:
        d = make_device(model="Hyper2000", cls=ZendureHyper)
        d.connection, now = ConnectionType.LOCAL, [1000.0]
        monkeypatch.setattr("custom_components.zendure_ha.zendure.solarflow.time.time", lambda: now[0])
        for watts in (300, 300, 300, 600):
            d.update_properties({"properties": {"outputHomePower": watts}}, now[0])
            now[0] += 1
        now[0] -= 0.9
        assert d.power_actual == 600 and d.power_metered(LINE_AHEAD_S + 1.0) == 300
        now[0] += 2
        assert d.power_metered(LINE_AHEAD_S + 1.0) == 600
        d.unload()

    asyncio.run(scenario())


def test_a_steered_device_gets_every_setpoint() -> None:
    # the last command is still under way: a change from 20 W goes out all the same, a smaller one, a failed reading or individual waits
    async def scenario() -> None:
        d = make_device()
        d.connection = ConnectionType.ZENSDK
        for watts, silent, setpoint in ((700, 0, 700), (300, 0, 300), (319, 0, 300), (281, 0, 300), (320, 0, 320), (900, 1, 320), (0, 0, 0), (0, 0, 0), (60, 0, 60)):
            d._silent = silent
            d.power(watts, DistributionMode.SMART)
            assert d.power_setpoint == setpoint
        d.power(900, DistributionMode.INDIVIDUAL)
        assert d.power_setpoint == 60
        assert d.device_queue.qsize() == 5
        # the power has not followed after POWER_MAX_TIME: the same one goes again
        d.power_since = 0.0
        d.power(60, DistributionMode.SMART)
        assert d.device_queue.qsize() == 6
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


@pytest.mark.parametrize(("mode", "kwh", "soc_limit", "asked"), [
    (DistributionMode.SMART, 5.76, 0, 300),  # room in the pack: the bypass follows our own setpoint
    (DistributionMode.SMART, 5.76, 1, 390),  # full: the solar flows on its own, the setpoint goes on top
    (DistributionMode.SMART, 0.0, 0, 390),  # no pack, the same
    (DistributionMode.SMART_PASSTHROUGH, 5.76, 0, 300),
    (DistributionMode.INDIVIDUAL, 5.76, 1, 300),  # the plan's setpoint is the whole output
    (DistributionMode.MANUAL, 5.76, 1, 300),
])
def test_bypassed_solar_goes_on_top_only_past_a_full_or_missing_pack(mode: DistributionMode, kwh: float, soc_limit: int, asked: int) -> None:
    async def scenario() -> None:
        d = make_device()
        d.unload()
        d.connection = ConnectionType.LOCAL
        d.bypass, d.solar, d.kwh, d.soc_limit = True, 90, kwh, soc_limit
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


def test_the_automatic_shutdown_of_a_hub_is_a_switch() -> None:
    async def scenario() -> None:
        d = make_device("Hub 1200", ZendureHub)
        d.connection = ConnectionType.LOCAL
        d.entity_update("hubState", 1)
        switch = d.entities["auto_shutdown"]
        switch.async_write_ha_state = lambda: None
        assert isinstance(switch, HaSwitch) and switch._attr_is_on

        await switch.async_turn_off()
        await switch.async_turn_on()
        assert [(topic, cmd["properties"]) for topic, cmd in d.mqtt.published] == [("iot/gDa3tb/simdev/properties/write", {"hubState": 0}), ("iot/gDa3tb/simdev/properties/write", {"hubState": 1})]
        d.unload()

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


def quick_start_device() -> ZendureSolarFlow:
    # an SF2400 AC in the fleet over zenSDK, its loop stopped so the queue stays inspectable
    d, row = make_device(), find_product("solarFlow2400AC")
    d.unload()
    d.reacts(row.wait, row.cold, row.cold_smart, row.speed)
    d.connection, d.state = ConnectionType.ZENSDK, DeviceState.ACTIVE
    return d


def test_smart_mode_stays_1_for_20_minutes_after_a_stop(monkeypatch) -> None:
    # written once after the stop and once after 20 minutes at rest; a start in between writes nothing, and the setpoint always goes first
    async def scenario() -> None:
        now = [10000.0]
        monkeypatch.setattr(zendure_module.time, "time", lambda: now[0])
        d = quick_start_device()

        def round_at(at: float) -> list[dict]:
            now[0] = at
            d.smart_mode_hold(at)
            out = []
            while not d.device_queue.empty():
                out.append(d.device_queue.get_nowait()[1]["properties"])
                d.smart_mode = out[-1].get("smartMode", d.smart_mode)
            return out

        def setpoint(at: float, watts: int) -> None:
            now[0] = at
            d.power(watts, DistributionMode.SMART)
            d.update_properties({"properties": {"outputHomePower": watts}}, at)

        # at rest since the start of HA, and while it runs: nothing
        assert round_at(10000.0) == []
        setpoint(10010.0, 500)
        assert round_at(10011.0) == [_limits(500)["properties"]] and round_at(10012.0) == []

        # the stop waits in the queue: smartMode only after it is gone
        setpoint(10100.0, 0)
        assert round_at(10100.1) == [_limits(0)["properties"]]
        assert round_at(10100.2) == [{"smartMode": 1}] and round_at(10102.0) == []

        # a start within 20 minutes and the next stop write nothing, and the 20 minutes start again
        setpoint(11000.0, 500)
        assert round_at(11001.0) == [_limits(500)["properties"]] and round_at(12900.0) == []
        setpoint(13000.0, 0)
        assert round_at(13001.0) == [_limits(0)["properties"]] and round_at(14199.0) == []
        assert round_at(14200.0) == [{"smartMode": 0}] and round_at(14300.0) == []

    asyncio.run(scenario())


def test_smart_mode_is_not_held_out_of_the_fleet_with_the_socket_on_or_unmeasured(monkeypatch) -> None:
    async def scenario() -> None:
        now = [10000.0]
        monkeypatch.setattr(zendure_module.time, "time", lambda: now[0])

        # out of the fleet it goes back to 0 at once; offline nothing is written
        d = quick_start_device()
        d.power_since = 9990.0
        d.smart_mode_hold(now[0])
        assert d.device_queue.get_nowait() == (Command.WRITE, {"properties": {"smartMode": 1}})
        d.smart_mode, d.state = 1, DeviceState.OFFLINE
        d.smart_mode_hold(now[0])
        assert d.device_queue.empty()
        d.state = DeviceState.EXTERNAL
        d.smart_mode_hold(now[0])
        assert d.device_queue.get_nowait() == (Command.WRITE, {"properties": {"smartMode": 0}})

        # the off-grid socket on, or a model without a measured quick start: left alone
        socket, other = quick_start_device(), quick_start_device()
        socket.update_properties({"properties": {"gridOffMode": 0}}, now[0])
        other.cold_smart = 0.0
        for d in (socket, other):
            d.state, d.power_since = DeviceState.ACTIVE, 9990.0
            d.smart_mode_hold(now[0])
            assert d.device_queue.empty()

    asyncio.run(scenario())


def test_the_loop_holds_smart_mode_after_the_stop(monkeypatch) -> None:
    # through the real loop: the 0 W is on its way before smartMode is written, and smartMode is written once
    async def scenario() -> None:
        session = FakeSession({"properties": {"outputHomePower": 0}})
        monkeypatch.setattr(zendure_module, "async_get_clientsession", lambda hass: session)
        d, row = make_device(), find_product("solarFlow2400AC")
        d.reacts(row.wait, row.cold, row.cold_smart, row.speed)
        d.ip, d.connection, d._msg_update = "1.2.3.4", ConnectionType.ZENSDK, time.time()
        d.set_state(DeviceState.ACTIVE)
        d.power(500, DistributionMode.SMART)
        d.power(0, DistributionMode.SMART)
        assert await wait_for(lambda: any("smartMode" in str(p) for p in session.posts), timeout=5.0)
        await asyncio.sleep(1.0)
        posts = [str(p) for p in session.posts]
        d.unload()
        assert sum("smartMode" in p for p in posts) == 1 and "smartMode" in posts[-1] and len(posts) == 3, posts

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


def test_a_ble_link_without_data_is_asked_again_and_is_not_online(monkeypatch) -> None:
    # after a restart the link comes up but the first request got no answer: every recovery asks again, and only a report puts the device online
    async def scenario() -> None:
        async def ble_up(self, read: bool = True) -> bool:
            return True

        async def command(self, command: dict, method: str | None = None) -> bool:
            asked.append(command)
            if len(asked) == 2:
                self.update_properties({"properties": {"electricLevel": 55}}, time.time())
            return True

        asked: list[dict] = []
        monkeypatch.setattr(zendure_module, "BLE_REPORT_S", 0)
        monkeypatch.setattr(ZendureSolarFlow, "_ble_connect", ble_up)
        monkeypatch.setattr(ZendureSolarFlow, "_ble_command", command)
        d = make_device()
        d.unload()  # the rounds are driven by hand
        d.ip, d.ble_name = "", "Zen1"
        await d.cmd_recover()
        assert d.connection == ConnectionType.OFFLINE and asked == [{"properties": ["getAll"], "method": "read"}]
        await d.cmd_recover()
        assert d.connection == ConnectionType.BLE and len(asked) == 2
        # back on the broker during the wait: it stays there
        async def on_broker(self, command: dict, method: str | None = None) -> bool:
            self.connection, self._msg_update = ConnectionType.LOCAL, time.time()
            return True

        monkeypatch.setattr(ZendureSolarFlow, "_ble_command", on_broker)
        d.connection, d._msg_update = ConnectionType.OFFLINE, 0.0
        await d.cmd_recover()
        assert d.connection == ConnectionType.LOCAL

    asyncio.run(scenario())


def test_at_zero_watts_the_output_is_no_more_than_solar_and_packs_give() -> None:
    # seen on a stopped SolarFlow 2400: its packs charging from its own solar, and still repeating the 549 W of before
    async def scenario() -> None:
        d = make_device()
        d.unload()
        d.connection = ConnectionType.ZENSDK

        def report(output: int, solar: int, from_pack: int, to_pack: int) -> None:
            d.update_properties({"properties": {"packInputPower": from_pack, "outputPackPower": to_pack, "outputHomePower": output, "solarInputPower": solar}}, time.time())

        d.power_setpoint = 550
        report(549, 60, 489, 0)
        assert d.home_output == d.power_actual == 549
        d.power_setpoint = 0
        report(549, 60, 0, 60)
        assert d.home_output == d.power_actual == 0
        # the short energy report on the broker repeats it as well
        d.update_properties({"properties": {"outputHomePower": 549}}, time.time())
        assert d.home_output == 0
        # still running out after the stop, and full with its solar going on to the house: both are real
        report(400, 60, 340, 0)
        assert d.home_output == 400
        report(298, 300, 0, 0)
        report(298, 300, 0, 0)
        assert d.home_output == 298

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


def test_a_device_goes_offline_after_five_failed_rounds_with_a_pause_between_them(monkeypatch, caplog) -> None:
    # the local API does not answer: four rounds in a row leave it on zenSDK, the fifth takes it offline
    async def scenario() -> None:
        class Dead:
            def get(self, url: str, headers=None, timeout=None):
                raise OSError("no route")

        monkeypatch.setattr(zendure_module, "async_get_clientsession", lambda hass: Dead())
        d = make_device()
        d.unload()  # the rounds are driven by hand
        d.ip, d.connection = "1.2.3.4", ConnectionType.ZENSDK
        for _ in range(4):
            await d.cmd_zensdk(None)
        assert d.connection == ConnectionType.ZENSDK and d._silent == 4
        await d.cmd_zensdk(None)
        assert d.connection == ConnectionType.OFFLINE

    asyncio.run(scenario())


def test_a_new_address_is_an_event(caplog) -> None:
    # the address a device is reached on changed: that shows on the Diagnostics tab; the same address again does not
    async def scenario() -> ZendureSolarFlow:
        d = make_device()
        d.unload()
        d.config_changed = lambda: None
        for ip in ("192.168.2.24", "192.168.2.24", "192.168.2.80"):
            d.set_ip(ip)
        return d

    with caplog.at_level(logging.INFO):
        d = asyncio.run(scenario())
    assert [r.getMessage() for r in caplog.records if "address" in r.getMessage()] == ["SF2400_D9 address: none -> 192.168.2.24", "SF2400_D9 address: 192.168.2.24 -> 192.168.2.80"]
    assert d.ip == "192.168.2.80"


def test_the_watch_logs_an_offline_device_the_first_hour_every_quarter_and_then_every_hour(caplog) -> None:
    # the quarter tick calls watch: an offline device is logged with its rounds, the line its loop waits on and its address
    async def scenario() -> list[int]:
        d = make_device()
        d.ip = "1.2.3.4"
        assert await wait_for(lambda: d.rounds > 0)  # the real loop counts its rounds
        d.set_state(DeviceState.OFFLINE)
        logged = []
        for quarter in range(13):
            d.state_since, d.rounds, before = time.time() - quarter * 900 - 1, 3, sum("rounds" in r.getMessage() for r in caplog.records)
            d.watch()
            logged += [quarter] * (sum("rounds" in r.getMessage() for r in caplog.records) - before)
        assert d.rounds == 0
        d.unload()
        return logged

    with caplog.at_level(logging.INFO, logger="custom_components.zendure_ha.event"):
        assert asyncio.run(scenario()) == [0, 1, 2, 3, 4, 8, 12]
    first = next(m for r in caplog.records if "rounds" in (m := r.getMessage()))
    line = int(first.split("loop at ")[1].split(",")[0])  # a line of device_loop, not "ended"
    assert first == f"SF2400_D9 offline: 3 rounds, loop at {line}, ip 1.2.3.4"


def test_the_watch_logs_a_loop_without_a_round_and_keeps_quiet_about_a_running_one(caplog) -> None:
    async def scenario() -> None:
        d = make_device()
        d.unload()
        await asyncio.sleep(0)  # the cancelled loop has ended
        d.set_state(DeviceState.ACTIVE)
        d.rounds = 5
        d.watch()
        assert caplog.records == []
        d.watch()
        assert [r.getMessage() for r in caplog.records] == ["SF2400_D9 active: 0 rounds, loop at ended, ip None"]

    with caplog.at_level(logging.INFO, logger="custom_components.zendure_ha.event"):
        asyncio.run(scenario())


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


@pytest.mark.parametrize("connection", [ConnectionType.ZENSDK, ConnectionType.OFFLINE])
def test_a_report_of_another_serial_is_not_ours_and_mdns_is_asked(monkeypatch, connection: ConnectionType) -> None:
    # the saved address went to another SolarFlow: its report is refused while polling and while recovering, and the device is asked for on mDNS
    async def scenario() -> None:
        d = make_device()
        d.connection, d.ip, d.soc, asked = connection, "1.2.3.4", 50.0, []

        async def find_address(device) -> None:
            asked.append(device)

        d.driver = SimpleNamespace(find_address=find_address)
        session = FakeSession({"sn": "OTHER1", "properties": {"electricLevel": 94}})
        monkeypatch.setattr(zendure_module, "async_get_clientsession", lambda hass: session)
        await (d.cmd_zensdk(None) if connection == ConnectionType.ZENSDK else d.cmd_recover())
        assert d.soc == 50.0 and asked == [d] and d.connection == connection
        # its own report, with or without the serial, counts again
        for report in ({"sn": d.sn, "properties": {"electricLevel": 60}}, {"properties": {"electricLevel": 61}}):
            session.report = report
            await (d.cmd_zensdk(None) if connection == ConnectionType.ZENSDK else d.cmd_recover())
            assert d.soc == report["properties"]["electricLevel"] and d.connection == ConnectionType.ZENSDK and len(asked) == 1
        d.unload()

    asyncio.run(scenario())


@pytest.mark.parametrize("error", [TimeoutError(), ClientConnectionError()])
def test_no_answer_while_recovering_asks_mdns_for_the_address(monkeypatch, error: Exception) -> None:
    # nothing answers at the saved address: mDNS is asked, and the next round comes back on the address it gave
    async def scenario() -> None:
        async def ble_down(self, read: bool = True) -> bool:
            return False

        async def find_address(device) -> None:
            asked.append(device)
            device.ip = "1.2.3.5"

        class MovedSession(FakeSession):
            def get(self, url, *args, **kwargs):
                if "1.2.3.5" not in url:
                    raise error
                return super().get(url, *args, **kwargs)

        monkeypatch.setattr(ZendureSolarFlow, "_ble_connect", ble_down)
        session = MovedSession({"properties": {"electricLevel": 55}})
        monkeypatch.setattr(zendure_module, "async_get_clientsession", lambda hass: session)
        d = make_device()
        d.unload()  # the rounds are driven by hand
        d.ip, asked = "1.2.3.4", []
        d.driver = SimpleNamespace(find_address=find_address)
        await d.cmd_recover()
        assert asked == [d] and d.connection == ConnectionType.OFFLINE
        await d.cmd_recover()
        assert asked == [d] and d.connection == ConnectionType.ZENSDK and d.soc == 55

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
    """A Bluetooth link that greets like a device, names its id on deviceInfo, reports on the broker after station, and keeps what is written and paired."""

    def __init__(self, device_id: str = "simdev") -> None:
        self.device_id = device_id
        self.is_connected = True
        self.written: list[dict] = []
        self.notify = None
        self.on_station = lambda: None

    async def start_notify(self, char: str, callback) -> None:
        self.notify = callback
        callback(None, bytearray(b'{"method": "BLESPP"}'))

    async def write_gatt_char(self, char: str, data: bytes, response: bool = False) -> None:
        self.written.append(message := json.loads(data))
        if message.get("method") == "deviceInfo" and self.device_id:
            self.notify(None, bytearray(json.dumps({"messageId": 101, "deviceId": self.device_id}).encode()))
        if message.get("method") == "station":
            asyncio.get_running_loop().call_later(0.01, self.on_station)

    async def disconnect(self) -> None:
        self.is_connected = False


class ProvisionError(Exception):
    pass


def provision_device(monkeypatch, ble: FakeBle, own_broker: bool = True) -> ZendureSolarFlow:
    # a device with a Bluetooth address on a driver with the own or a configured broker; the waits of the sequence are zero
    for name in ("PROVISION_STEP_S", "PROVISION_SWITCH_S", "BLE_RETRY_S"):
        monkeypatch.setattr(device_module, name, 0)
    monkeypatch.setattr(device_module, "PROVISION_POLL_S", 0.05)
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
        d.driver.broker.login = login("")
    d.driver.broker.pair = lambda device_id: ble.written.append({"pair": device_id})
    d.driver.devices[d.sn] = d
    ble.on_station = lambda: d.driver._on_device_message(object(), ConnectionType.LOCAL, "", "gDa3tb", "simdev", "properties/report", {})
    return d


def no_step(name: str, value: int) -> None:
    pass


def login(stage: str):
    # a configured broker that stops the device's login at this step, "" when it lets it in
    async def answer(host: str, prodkey: str, device_id: str) -> str:
        assert (host, prodkey, device_id) == ("10.0.0.5", "gDa3tb", "simdev")
        return stage
    return answer


def test_provision_tests_the_login_on_a_configured_broker_first(monkeypatch) -> None:
    async def scenario() -> None:
        # let in: both steps told and the network sent; refused: the pairing stops with the step as its key and the network is never sent
        d = provision_device(monkeypatch, ble := FakeBle(), own_broker=False)
        await d.provision("home", "pw", lambda name, value: steps.append(name))
        assert steps[:3] == ["connected", "login", "login_ok"] and any(m.get("method") == "token" for m in ble.written)
        d = provision_device(monkeypatch, ble := FakeBle(), own_broker=False)
        d.driver.broker.login = login("login")
        steps.clear()
        with pytest.raises(ProvisionError, match="broker 10.0.0.5 refuses the login of the device") as stopped:
            await d.provision("home", "pw", lambda name, value: steps.append(name))
        assert stopped.value.key == "login" and steps == ["connected", "login"]
        assert not any(m.get("method") in ("token", "station") for m in ble.written)
        # the own broker is not tested
        d = provision_device(monkeypatch, FakeBle())
        steps.clear()
        await d.provision("home", "pw", lambda name, value: steps.append(name))
        assert "login" not in steps and not await d.broker_login("simdev")

    steps: list[str] = []
    asyncio.run(scenario())


def test_provision_tells_how_far_a_silent_device_came(monkeypatch) -> None:
    async def scenario() -> None:
        # nothing seen of it: the old words; seen by the broker: that step, once
        for came, key, words in ((None, "silent", "not on the broker or the network"), ("handshake", "handshake", "the encryption fails"), ("refused", "refused", "is refused"), ("connected", "connected", "does not report yet")):
            d = provision_device(monkeypatch, ble := FakeBle())
            ble.on_station = lambda: None
            if came:
                d.driver.broker.seen["simdev"] = came
            with pytest.raises(ProvisionError, match=words) as stopped:
                await d.provision("home", "pw", no_step)
            assert stopped.value.key == key and "simdev" not in d.driver.broker.seen

    asyncio.run(scenario())


def test_provision_sends_the_panel_sequence(monkeypatch, caplog) -> None:
    # the greeting acked, deviceInfo, the pairing window, token with the broker and a fresh token, station; nothing secret in the log
    async def scenario() -> list[str]:
        tokens = []
        for _ in range(2):
            d = provision_device(monkeypatch, ble := FakeBle())
            await d.provision("home", "s3cret-wifi", no_step)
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
        await d.provision("home", "pw", no_step)
        assert [m.get("method", m.get("pair")) for m in ble.written] == ["BLESPP_OK", "deviceInfo", "token", "station"]
        assert ble.written[2]["iotUrl"] == "10.0.0.5"

    asyncio.run(scenario())


def test_provision_finds_a_device_without_an_address_by_its_name(monkeypatch) -> None:
    async def scenario() -> None:
        # no address kept and Home Assistant does not see the name: not reachable, nothing written
        d = provision_device(monkeypatch, ble := FakeBle())
        d.blemac = ""
        monkeypatch.setattr(device_module.bluetooth, "async_discovered_service_info", lambda hass, connectable: [], raising=False)
        with pytest.raises(ProvisionError, match="not reachable over Bluetooth"):
            await d.provision("home", "pw", no_step)
        assert ble.written == []
        # Home Assistant sees the name the serial gives: the address is learned from it and the sequence runs
        monkeypatch.setattr(device_module.bluetooth, "async_discovered_service_info", lambda hass, connectable: [SimpleNamespace(name=d.ble_name, address="11:22:33:44:55:66")], raising=False)
        await d.provision("home", "pw", no_step)
        assert d.blemac == "11:22:33:44:55:66"
        assert [m["method"] for m in ble.written if "method" in m][:4] == ["BLESPP_OK", "deviceInfo", "token", "station"]

    asyncio.run(scenario())


def test_provision_fails_without_an_answer(monkeypatch) -> None:
    async def scenario() -> None:
        # the device never names its id nor reports on the broker: asked with getInfo until the deadline, then the error
        d = provision_device(monkeypatch, ble := FakeBle(device_id=""))
        ble.on_station = lambda: None
        with pytest.raises(ProvisionError, match="not on the broker or the network"):
            await d.provision("home", "pw", no_step)
        assert {"messageId": "1", "method": "getInfo"}.items() <= ble.written[-1].items()

    asyncio.run(scenario())


def test_provision_is_done_once_the_device_answers_over_wifi(monkeypatch) -> None:
    # gone from Bluetooth right after the network message: done once its own serial answers, also at a new address, never on another serial
    async def scenario() -> None:
        for sn_at, found in (({"new": "own"}, True), ({"old": "own"}, True), ({"new": "other"}, False), ({}, False)):
            d = provision_device(monkeypatch, ble := FakeBle())
            answers = {ip: d.sn if who == "own" else who for ip, who in sn_at.items()}
            d.ip, write = "old", d._ble_write

            async def probe(hass, ip, answers=answers):
                return {"sn": answers[ip]} if ip in answers else None

            async def find_address(device):
                device.ip = "new"

            async def no_link(read=True):
                return False

            async def write_and_go(command, d=d, ble=ble, write=write):
                done = await write(command)
                if command["method"] == "token":
                    ble.is_connected, d._ble_connect = False, no_link
                return done

            d.driver.probe, d.driver.find_address, d._ble_write = probe, find_address, write_and_go
            with nullcontext() if found else pytest.raises(ProvisionError, match="not on the broker or the network"):
                await d.provision("home", "pw", no_step)
            assert "station" not in [m.get("method") for m in ble.written]

    asyncio.run(scenario())


def test_provision_tells_its_steps_and_stops_at_the_first_report_on_the_broker(monkeypatch) -> None:
    async def scenario() -> None:
        # new on the broker: its first report ends the switch
        d = provision_device(monkeypatch, FakeBle())
        monkeypatch.setattr(device_module, "PROVISION_SWITCH_S", 5)
        steps: list = []
        started = time.time()
        await d.provision("home", "pw", lambda name, value: steps.append((name, value)))
        assert steps == [("connected", 0), ("switch", 5)] and time.time() - started < 2
        # already on the broker: a report during the switch does not count, one after it does
        d = provision_device(monkeypatch, FakeBle())
        monkeypatch.setattr(device_module, "PROVISION_SWITCH_S", 0.05)
        d._on_broker.set()
        with pytest.raises(ProvisionError, match="not on the broker or the network"):
            await d.provision("home", "pw", no_step)
        d = provision_device(monkeypatch, ble := FakeBle())
        d._on_broker.set()
        report = ble.on_station
        ble.on_station = lambda: asyncio.get_running_loop().call_later(0.1, report)
        await d.provision("home", "pw", no_step)
        # a report over the cloud is not the broker
        d = provision_device(monkeypatch, ble := FakeBle())
        ble.on_station = lambda: d.driver._on_device_message(object(), ConnectionType.CLOUD, "", "gDa3tb", "simdev", "properties/report", {})
        with pytest.raises(ProvisionError, match="not on the broker or the network"):
            await d.provision("home", "pw", no_step)

    asyncio.run(scenario())


def test_provision_tells_each_new_try_to_connect(monkeypatch) -> None:
    async def scenario() -> None:
        d = provision_device(monkeypatch, FakeBle())
        monkeypatch.setattr(device_module.bluetooth, "async_ble_device_from_address", lambda hass, address, connectable: None, raising=False)
        steps: list = []
        with pytest.raises(ProvisionError, match="not reachable over Bluetooth"):
            await d.provision("home", "pw", lambda name, value: steps.append((name, value)))
        assert steps == [("retry", 2), ("retry", 3)]

    asyncio.run(scenario())


def written(d: ZendureSolarFlow, key: str) -> list:
    return [cmd["properties"][key] for _, cmd in d.mqtt.published if key in cmd.get("properties", {})]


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


def pack_fleet(packs: dict[str, str]) -> tuple[ZendureSolarFlow, ZendureSolarFlow]:
    # two devices of one driver; the first has the packs in the list its subentry kept
    old = ZendureSolarFlow(fake_hass(), None, None, "SF800_50", {"prodkey": "gDa3tb", "device_id": "old", "sn": "EE1LH50", "batteries": packs}, "SolarFlow 800", 800, -800)
    new = make_device()
    for d in (old, new):
        for e in d.entities.values():
            e.hass = None
        d.driver = SimpleNamespace(devices={"old": old, "new": new}, entry_id="entry", manufacturer="Zendure")
        d.changes = []
        d.on_config_changed = d.changes.append
    return old, new


def test_the_capacity_is_what_the_packs_in_the_list_hold() -> None:
    # right after a restart no pack has reported: the list the subentry kept gives the capacity, the internal pack by its name; a saved number no longer counts
    async def scenario() -> None:
        old, _ = pack_fleet({"CO4X11111111": "AB2000_11", "CO4X22222222": "AB2000_22"})
        assert old.kwh == 3.84 and old.kwhsensor not in old._restore
        mix = ZendureSolarFlow(fake_hass(), None, None, "SF4000_35", {"prodkey": "gDa3tb", "device_id": "mix", "sn": "HO4X35", "batteries": {"BO4X12345678": "I8000_78", "BO4X87654321": "AB1000S_21"}}, "SolarFlow 4000 Mix AC+", 4000, -4000)
        assert mix.kwh == 8.96
        ZendureBattery._registry.clear()

    asyncio.run(scenario())


@pytest.mark.parametrize("seen_before", [False, True])
def test_a_pack_reported_by_another_device_moves_there(seen_before: bool) -> None:
    # packs moved from one device to another: the reporter gets them with their name, the old device loses them and their capacity; within one run and after a restart
    async def scenario() -> None:
        sn, stays = "CO4X11111111", "CO4X22222222"
        old, new = pack_fleet({sn: "AB2000_11", stays: "AB2000_22"})
        invalidated: list[str] = []
        old.on_invalidate, new.on_invalidate = lambda: invalidated.append("old"), lambda: invalidated.append("new")
        if seen_before:
            old.update_properties({"packData": [{"sn": sn, "socLevel": 40}]}, time.time())
            assert sn in old.batteries
        pack = ZendureBattery._registry.get(sn)
        new.update_properties({"packData": [{"sn": sn, "socLevel": 41}]}, time.time())
        assert (old.battery_names, old.kwh, sn in old.batteries) == ({stays: "AB2000_22"}, 1.92, False)
        assert (new.battery_names, new.kwh) == ({sn: "AB2000_11"}, 1.92)
        assert new.batteries[sn].subentry_id == new.subentry_id and (pack is None or new.batteries[sn] is pack)
        assert old in old.changes and new in new.changes and {"old", "new"} <= set(invalidated)  # both lists are kept and the plan runs again
        ZendureBattery._registry.clear()

    asyncio.run(scenario())


def test_a_pack_deleted_in_ha_leaves_the_list() -> None:
    # the device never had these packs, or they are gone: deleting one in HA takes it out of the list and the capacity; one that is still there comes back with its next report
    async def scenario() -> None:
        sn, stays = "CO4X11111111", "CO4X22222222"
        old, _ = pack_fleet({sn: "AB2000_11", stays: "AB2000_22"})
        old.on_invalidate = lambda: None
        from custom_components.zendure_ha import async_remove_config_entry_device
        hass, entry = SimpleNamespace(data={"zendure_ha": {"entry": SimpleNamespace(devices=[old])}}), SimpleNamespace(entry_id="entry")
        assert await async_remove_config_entry_device(hass, entry, SimpleNamespace(identifiers={("zendure_ha", "AB2000_11111111")}))
        assert (old.battery_names, old.kwh) == ({stays: "AB2000_22"}, 1.92) and old in old.changes
        old.pack_deleted("SF800_50")  # another device of the entry changes nothing
        assert old.kwh == 1.92
        old.update_properties({"packData": [{"sn": sn, "socLevel": 40}]}, time.time())
        assert old.kwh == 3.84 and sn in old.battery_names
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


class SlowSession(FakeSession):
    # a local API that answers after `delay` s and, like aiohttp, gives up at the timeout of the call
    def __init__(self, report: dict, delay: float) -> None:
        super().__init__(report)
        self.delay, self.gets = delay, 0

    def get(self, url: str, headers=None, timeout=None) -> FakeResponse:
        self.gets += 1

        class Response(FakeResponse):
            async def __aenter__(self):
                async with asyncio.timeout(timeout.total):
                    return await super().__aenter__()

        return Response(json.dumps(self.report), self.delay)


def test_the_meter_gets_the_calculated_power_over_its_second(monkeypatch) -> None:
    # over zenSDK the device follows a setpoint after its wait at its rate, and the meter gets the mean over the last second; on the broker the last value
    async def scenario() -> None:
        now = [1000.0]
        d = make_device()
        d.unload()
        monkeypatch.setattr(zendure_module.time, "time", lambda: now[0])
        d.connection = ConnectionType.ZENSDK
        assert d.power_metered() == 0
        d.update_properties({"properties": {"outputHomePower": 300}}, 1000.0)
        assert d.power_metered() == 300
        d._sent.append((1000.0, 700))
        for now[0], low, high in ((1001.0, 300, 300), (1002.35, 400, 450), (1003.35, 640, 690), (1004.5, 700, 700)):
            assert low <= d.power_metered() <= high, (now[0], d.power_metered())
        now[0], d.connection = 1001.0, ConnectionType.LOCAL
        assert d.power_metered() == 300

    asyncio.run(scenario())


def test_a_device_that_followed_its_setpoint_counts_as_it_reports(monkeypatch) -> None:
    # it stops at 650 W of the 700 W asked: once the calculation has arrived the reading counts, and the setpoint is not counted again
    async def scenario() -> None:
        now = [1000.0]
        d = make_device()
        d.unload()
        monkeypatch.setattr(zendure_module.time, "time", lambda: now[0])
        d.connection = ConnectionType.ZENSDK
        d.update_properties({"properties": {"outputHomePower": 300}}, 1000.0)
        d._sent.append((1000.0, 700))
        d.update_properties({"properties": {"outputHomePower": 650}}, 1004.0)
        assert not d._sent
        for now[0] in (1005.0, 1007.0, 1020.0):
            assert d.power_metered() == 650

    asyncio.run(scenario())


def test_a_jump_from_rest_teaches_the_rate_and_the_wait_stays_as_set(monkeypatch) -> None:
    # a slow device: it starts 2 s after the setpoint and moves 75 W/s, read every 0.25 s; the rate of that direction moves towards it, the other direction stays;
    # the wait is what the meter shows and is set per device: the device's own report, which can come later, does not move it
    async def scenario() -> None:
        d = make_device()
        d.unload()
        d.connection = ConnectionType.ZENSDK
        d.update_properties({"properties": {"outputHomePower": 300}}, 1000.0)
        d._jump = (1000.0, 300, 700, 0.0, 0)
        d._sent.append((1000.0, 700))
        for step in range(2, 40):
            at = 1000.0 + step * 0.25
            d.update_properties({"properties": {"outputHomePower": int(max(300, min(700, 300 + 75 * (at - 1002.0))))}}, at)
        assert d._jump is None
        assert 190 < d.ramp[True] < 215 and d.ramp[False] == zendure_module.RAMP_W_S
        assert d.meter_wait == pytest.approx(zendure_module.RAMP_WAIT_S)
        d.entities["meter_wait"].update_value(1.65)
        assert d.meter_wait == pytest.approx(1.65) and d.wait == pytest.approx((1.65 - zendure_module.LINE_AHEAD_S,) * 2)

    asyncio.run(scenario())


def test_a_model_reacts_as_it_was_measured(monkeypatch) -> None:
    # the SF2400 AC as built by the driver: its own time, whatever meter_wait is restored to, a later start from a standstill, and slow only while charging less
    async def scenario() -> None:
        now = [1000.0]
        monkeypatch.setattr(zendure_module.time, "time", lambda: now[0])
        driver = ZendureDriver(fake_hass(), "entry", [], Distribution(fake_hass(), "entry"))
        d = driver.build_device("sub", "SF2400_37", {"prodkey": "BC8B7F", "device_id": "ac", "sn": "AB3C37", "product": "solarFlow2400AC"}, find_product("solarFlow2400AC"))
        d.unload()
        d.entities["meter_wait"].update_value(1.75)
        assert d.wait == (0.9, 0.85) and d.cold == (4.6, 5.1) and d.cold_smart == 0.8
        d.connection, d.state = ConnectionType.ZENSDK, DeviceState.ACTIVE
        d.update_properties({"properties": {"outputHomePower": 0, "gridInputPower": 0}}, now[0])

        def line(at: float) -> float:
            now[0] = at
            d.line_to(at)
            return d._line[-1][1]

        # from a standstill nothing before 5.1 s, also not for the setpoint that comes in between; running it takes 0.85 s
        d.power(300, DistributionMode.SMART)
        now[0] = 1002.0
        d.power(600, DistributionMode.SMART)
        assert line(1005.0) == 0 and line(1005.8) == 600
        now[0] = 1010.0
        d.power(300, DistributionMode.SMART)
        assert line(1010.7) == 600 and line(1011.2) == 300

        # with smartMode 1 it starts from a standstill after 0.8 s
        d.smart_mode = 1
        d.power(0, DistributionMode.SMART)
        d.update_properties({"properties": {"outputHomePower": 0}}, line(1014.0) or 1014.0)
        now[0] = 1030.0
        d.power(300, DistributionMode.SMART)
        assert line(1030.6) == 0 and line(1031.2) == 300

        # charging: 240 W/s more, 58 W/s less
        d._sent.clear()
        d._line.append((1040.0, -300.0))
        d._sent.append((1040.0, -1500))
        assert line(1042.9) == pytest.approx(-780, abs=30)
        d._sent.clear()
        d._line.append((1050.0, -1500.0))
        d._sent.append((1050.0, -300))
        assert line(1052.9) == pytest.approx(-1384, abs=10)

    asyncio.run(scenario())


def test_a_model_that_fades_out_loses_a_share_of_the_rest_per_second() -> None:
    # the SF1600 AC+: 38 % of what is left per second while delivering, a straight 60 W/s while charging more, which also starts later
    async def scenario() -> None:
        d = make_device()
        d.unload()
        row = find_product("solarFlow1600AC+")
        d.reacts(row.wait, row.cold, row.cold_smart, row.speed)
        for start, target, after in ((300.0, 700, 547), (700.0, 300, 453), (-300.0, -700, -420)):
            d._line.append((1000.0, start))
            d._sent.clear()
            d._sent.append((1000.0, target))
            d.line_to(1000.0 + row.wait[target > 0] + 2)
            assert d._line[-1][1] == pytest.approx(after, abs=12)
            d._line.clear()

    asyncio.run(scenario())


def test_a_model_with_its_own_time_for_charging(monkeypatch) -> None:
    # the SF1600 AC+ starts later while charging: each way its own time, a stop lands once and stays, and smartMode 1 starts it no quicker
    async def scenario() -> None:
        now = [1000.0]
        monkeypatch.setattr(zendure_module.time, "time", lambda: now[0])
        row = find_product("solarFlow1600AC+")
        for start, target, wait in ((300.0, 700, 0.9), (-300.0, -700, 1.8), (300.0, 0, 0.9), (-300.0, 0, 1.8)):
            d = make_device()
            d.unload()
            d.reacts(row.wait, row.cold, row.cold_smart, (1000.0,) * 4)
            d._line.append((1000.0, start))
            d._sent.extend([(990.0, start), (1000.0, target)])
            d.line_to(1000.0 + wait - 0.15)
            assert d._line[-1][1] == start
            for at in (1.0, 1.5, 2.5):
                d.line_to(1000.0 + wait + at)
                assert d._line[-1][1] == target, (start, target, at)
        d = make_device()
        d.unload()
        d.reacts(row.wait, row.cold, row.cold_smart, row.speed)
        d.connection, d.state, d.smart_mode = ConnectionType.ZENSDK, DeviceState.ACTIVE, 1
        for watts, cold in ((-300, 12.4), (300, 10.9)):
            d.power_since, d.start_at = 0.0, 0.0
            d.setpoint.update_value(0)
            d.power(watts, DistributionMode.SMART)
            assert d.start_at == 1000.0 + cold

    asyncio.run(scenario())


def replay_recording(monkeypatch, name: str) -> tuple[float, float, float]:
    # one recording of 24-12-2026 (SF2400, zenSDK) through the device: house demand jitter with the calculated power and with the 0.9 s old reading, and how far the calculation is from the readings
    recording = json.load(open(os.path.join(os.path.dirname(__file__), "meter_second_20261224.json"), encoding="utf-8"))[name]
    series = lambda key, at: next((watts for moment, watts in reversed(recording[key]) if moment <= at), recording[key][0][1])
    events = sorted([(at, 0, watts) for at, watts in recording["sent"]] + [(at, 1, watts) for at, watts in recording["readings"]] + [(at, 2, watts) for at, watts in recording["meter"]])
    result: list[float] = []

    async def scenario() -> None:
        now = [0.0]
        d = make_device()
        d.unload()
        monkeypatch.setattr(zendure_module.time, "time", lambda: now[0])
        d.connection = ConnectionType.ZENSDK
        house: tuple[list[float], list[float]] = ([], [])
        apart: list[float] = []
        for now[0], kind, watts in events:
            if kind == 0:
                d._sent.append((now[0], watts))
            elif kind == 1:
                d.line_to(now[0])
                apart.append(abs(next(w for at, w in reversed(d._line) if at <= now[0] - zendure_module.LINE_AHEAD_S or at == d._line[0][0]) - watts))
                d.update_properties({"properties": {"outputHomePower": watts}}, now[0])
            elif now[0] > 16:
                other = sum(series("other", now[0] - 0.95 + step / 10) for step in range(10)) / 10 if "other" in recording else 0
                house[0].append(watts + other + d.power_metered())
                house[1].append(watts + other + series("readings", now[0] - 0.9))
        result.extend(sum(abs(b - a) for a, b in zip(h, h[1:])) / (len(h) - 1) for h in house)
        result.append(sum(apart[100:]) / len(apart[100:]))

    asyncio.run(scenario())
    return result[0], result[1], result[2]


def test_the_calculated_power_keeps_the_house_demand_flat_while_regulating(monkeypatch) -> None:
    # 170 setpoints shortly after each other against a second battery as disturbance: the demand jumps half as much as with the 0.9 s old reading
    calculated, reading, apart = replay_recording(monkeypatch, "control")
    assert calculated < 32 and calculated < 0.6 * reading, (calculated, reading)
    assert apart < 25, apart


def test_the_calculated_power_follows_single_jumps(monkeypatch) -> None:
    # jumps of 100, 400 and 800 W from rest: the calculation stays close to what the device reports; in this recording the meter ran a second behind, so the demand is not judged here
    calculated, reading, apart = replay_recording(monkeypatch, "jumps")
    assert apart < 25, apart


def test_the_fleet_measures_how_old_the_meter_value_is(monkeypatch) -> None:
    # four recordings of single jumps (SF2400, 24 and 25-12-2026) with a meter value that was 0, 0.65, 0.75 and 1 s old: on a line that is known the fleet finds its place from the jumps, and with it the house demand stays flat
    recordings = json.load(open(os.path.join(os.path.dirname(__file__), "meter_second_20261224.json"), encoding="utf-8"))

    async def scenario(name: str) -> tuple[float, float, float]:
        recording, now = recordings[name], [0.0]
        d = make_device()
        d.unload()
        monkeypatch.setattr(zendure_module.time, "time", lambda: now[0])
        d.connection = ConnectionType.ZENSDK
        dist = Distribution(fake_hass(), "entry")
        dist.devices, dist.wear_date, dist.order_date, dist.mode = [d], float("inf"), float("inf"), DistributionMode.OFF
        dist.meter_line = (0.3, 1.5, 0.8)
        for e in dist.entities.values():
            e.hass = None
        house: tuple[list[float], list[float]] = ([], [])
        for now[0], kind, watts in sorted([(at, 0, watts) for at, watts in recording["sent"]] + [(at, 1, watts) for at, watts in recording["readings"]] + [(at, 2, watts) for at, watts in recording["meter"]]):
            if kind == 0:
                d._sent.append((now[0], watts))
                d.power_since = now[0]
            elif kind == 1:
                d.update_properties({"properties": {"outputHomePower": watts}}, now[0])
            else:
                await dist._process_p1(int(watts), [0, 0, 0, 0], now[0])
                if now[0] > recording["sent"][1][0]:
                    house[0].append(watts + d.power_metered(dist.meter_age))
                    house[1].append(watts + d.power_metered())
        return dist.meter_age, *(sum(abs(b - a) for a, b in zip(h, h[1:])) / (len(h) - 1) for h in house)

    for name, measured in (("jumps_2150", 0.0), ("jumps_2329", 0.65), ("jumps_1100", 0.75), ("jumps", 1.0)):
        age, with_age, without = asyncio.run(scenario(name))
        assert measured - 0.15 <= age - zendure_module.LINE_AHEAD_S <= measured + 0.25, (name, age)
        assert with_age < 16 and with_age < without, (name, with_age, without)


@pytest.mark.parametrize("shifts, interval", [(True, 1), (False, 0.4), (False, 1), (False, 2), (False, 10)])
def test_the_line_of_the_meter_is_learned_from_the_recorder(shifts: bool, interval: float, monkeypatch, caplog) -> None:
    # whatever the interval of the meter: three days of setpoints with a gap of 6 hours in each, and a meter that is a fixed 0.4 s old or climbs 0.3 s per hour and falls back 1.1 s; on the calculated power that is 1 s more
    async def scenario() -> None:
        end, rng = 1798700000.0, np.random.default_rng(1)
        start = end - 3 * 86400
        monkeypatch.setattr(distribution_module, "dt_util", SimpleNamespace(now=lambda: datetime.fromtimestamp(end, timezone.utc)))
        age = lambda at: 1.2 + np.mod(0.3 * (at - start) / 3600, 1.1) if shifts else np.full(len(at), 1.4)
        d = make_device()
        d.unload()
        row = find_product("solarFlow2400AC+")
        d.reacts(row.wait, row.cold, row.cold_smart, row.speed)
        # eight setpoints 15 s apart, every 10 minutes
        bursts = [at for at in np.arange(start + 60, end - 200, 600) if (at - start) % 86400 > 6 * 3600]
        sent = [(at + 15 * i, float(rng.integers(300, 1500))) for at in bursts for i in range(8)]
        grid = np.arange(start - 60, end, zendure_module.LINE_STEP_S)
        total = np.cumsum(d.power_history(sent, grid))
        times = np.concatenate([np.arange(at, at + 150, interval) for at in bursts])
        shown = np.searchsorted(grid, times - age(times)) - 1
        meter = list(zip(times, 2000 + rng.normal(0, 20, len(times)) - (total[shown] - total[shown - 10]) / 10))

        async def series(entity_id, since, until):
            return [(at, watts) for at, watts in (meter if entity_id == "p1" else sent) if since.timestamp() <= at < until.timestamp()]

        async def job(work, *args):
            return work(*args)

        hass = fake_hass()
        hass.async_add_executor_job = job
        dist = Distribution(hass, "entry")
        dist.devices, dist.p1_entities, dist.series = [d], [[("p1", 1)], [], [], []], series
        await dist.learn_meter()
        assert len(dist.meter_fits) == 3
        if shifts:
            slope, drop, low = dist.meter_line
            assert abs(slope - 0.3) < 0.03 and abs(drop - 1.1) < 0.11 and abs(low - 1.2) < 0.15, dist.meter_line
            assert abs(dist.meter_ages(end)[dist.meter_jumps.argmin()] - age(np.array([end]))[0]) < 0.2
        else:
            assert dist.meter_line is None and abs(dist.meter_age - 1.4) <= 0.1, dist.meter_age

        # a day without setpoints teaches nothing
        dist.meter_fits.clear()
        sent.clear()
        await dist.learn_meter()

    with caplog.at_level(logging.INFO):
        asyncio.run(scenario())
    learned, nothing = [r.getMessage() for r in caplog.records if "meter" in r.getMessage()]
    assert learned.startswith("The meter shifts" if shifts else "The meter value") and "learned from 3 days" in learned, learned
    # the age as the meter has it, without the second the calculated power runs ahead
    assert abs(float(learned.split(" s old")[0].split()[-1]) - (0.9 if shifts else 0.4)) <= (0.2 if shifts else 0.1), learned
    assert nothing == "Not enough battery movement to learn the delay of the meter"


def test_the_loop_reads_fast_until_the_setpoint_is_reached(monkeypatch) -> None:
    # after a command the first reading comes on 0.5 s, then every 0.25 s; within 20 W of the setpoint, or after the longest time, every 2 s again
    async def scenario() -> None:
        session = SlowSession({"properties": {"outputHomePower": 0}}, 0.0)
        monkeypatch.setattr(zendure_module, "async_get_clientsession", lambda hass: session)
        d = make_device()
        d.ip, d.connection, d._msg_update = "1.2.3.4", ConnectionType.ZENSDK, time.time()
        d.set_state(DeviceState.ACTIVE)
        d.power(600, DistributionMode.SMART)
        assert await wait_for(lambda: session.posts, timeout=1.0)
        await asyncio.sleep(0.4)
        assert session.gets == 0
        await asyncio.sleep(0.8)
        assert 3 <= session.gets <= 4
        session.report = {"properties": {"outputHomePower": 585}}
        assert await wait_for(lambda: d.power_actual == 585, timeout=1.0)
        reads = session.gets
        await asyncio.sleep(1.0)
        assert session.gets == reads
        # a battery that never gets there
        monkeypatch.setattr(zendure_module, "POLL_FAST_MAX_S", 1.0)
        d.power(300, DistributionMode.SMART)
        await asyncio.sleep(1.4)
        reads = session.gets
        await asyncio.sleep(1.0)
        assert session.gets == reads
        d.unload()

    asyncio.run(scenario())


def test_a_failed_reading_is_tried_again_after_two_seconds(monkeypatch) -> None:
    # a miss while the power moves: the next reading comes 2 s later, and the first answer counts it as back
    async def scenario() -> None:
        session = SlowSession({"properties": {"outputHomePower": 0}}, 5.0)
        monkeypatch.setattr(zendure_module, "async_get_clientsession", lambda hass: session)
        d = make_device()
        d.ip, d.connection, d._msg_update = "1.2.3.4", ConnectionType.ZENSDK, time.time()
        d.set_state(DeviceState.ACTIVE)
        d.power(600, DistributionMode.SMART)
        assert await wait_for(lambda: d._silent == 1, timeout=3.0)
        session.delay, reads = 0.0, session.gets
        await asyncio.sleep(1.5)
        assert session.gets == reads
        assert await wait_for(lambda: d._silent == 0, timeout=1.0) and d.connection == ConnectionType.ZENSDK
        d.unload()

    asyncio.run(scenario())


def test_a_stream_of_commands_does_not_hold_off_the_reading(monkeypatch) -> None:
    # after a missed reading the next one is due 2 s later, also when a setpoint arrives every half second in between
    async def scenario() -> None:
        session = SlowSession({"properties": {"outputHomePower": 0}}, 5.0)
        monkeypatch.setattr(zendure_module, "async_get_clientsession", lambda hass: session)
        d = make_device()
        d.ip, d.connection, d._msg_update = "1.2.3.4", ConnectionType.ZENSDK, time.time()
        d.set_state(DeviceState.ACTIVE)
        d.power(600, DistributionMode.SMART)
        assert await wait_for(lambda: d._silent == 1, timeout=3.0)
        session.delay, reads = 0.0, session.gets
        for watts in range(500, 570, 10):
            d.device_queue.put_nowait((Command.POWER, _limits(watts)))
            await asyncio.sleep(0.5)
        assert session.gets > reads and d._silent == 0
        d.unload()

    asyncio.run(scenario())


def calibration_device(soc: float, days_ago: float = 31) -> tuple[ZendureSolarFlow, Distribution]:
    # a 4 kWh device in the fleet on the local broker, soc_max 90, last full that many days ago
    hass = fake_hass()
    dist = Distribution(hass, "entry")
    d = ZendureSolarFlow(hass, ZendureDriver(hass, "entry", [], dist), None, "SF2400_D9", {"prodkey": "gDa3tb", "device_id": "simdev", "sn": "AB3CD9"}, "SF2400 AC", 2400, -2400)
    for e in (*d.entities.values(), *dist.entities.values()):
        e.hass = None
    d.mqtt, d.connection, d.on_invalidate = FakeMqtt(), ConnectionType.LOCAL, dist.on_invalidate
    d.kwh, d.soc, d.soc_max, d.full_at = 4.0, soc, 90.0, time.time() - days_ago * 86400
    dist.devices.append(d)
    return d, dist


def test_a_battery_at_rest_in_smart_discharging_gets_smart_mode_1() -> None:
    # nothing to deliver and the battery at 0 W: it hears the mode on the P1 tick, so its socket is on the battery before the car starts
    async def scenario() -> None:
        d, dist = calibration_device(50.0, days_ago=1)
        dist.mode, dist.wear_date, d.state = DistributionMode.SMART_DISCHARGING, float("inf"), DeviceState.ACTIVE
        d.update_properties({"properties": {"gridOffMode": 0, "smartMode": 0}}, time.time())
        for now in (1000.0, 1001.0, 1002.0):
            await dist._process_p1(0, [0.0, 0.0, 0.0, 0.0], now)
        assert written(d, "smartMode") == [1]
        d.unload()

    asyncio.run(scenario())


def test_smart_discharging_puts_the_car_on_the_battery() -> None:
    # 800 W cap, the car 2000 W on the socket with smartMode 0, so through the grid side and in P1 with the house of 500 W: the first tick writes smartMode 1.
    # The battery then feeds the car itself, P1 only shows the house, and the grid side stays within the cap without another smartMode write
    async def scenario() -> None:
        d, dist = calibration_device(50.0, days_ago=1)
        dist.mode, dist.max_output, dist.wear_date, d.state = DistributionMode.SMART_DISCHARGING, 800, float("inf"), DeviceState.ACTIVE
        d.update_properties({"properties": {"gridOffMode": 0, "smartMode": 0, "gridOffPower": 2000, "gridInputPower": 2000, "outputHomePower": 0}}, time.time())
        await dist._process_p1(2500, [0.0, 0.0, 0.0, 0.0], 1000.0)
        assert written(d, "smartMode") == [1]
        d.update_properties({"properties": {"smartMode": 1, "gridInputPower": 0}}, time.time())
        for now in range(1001, 1011):
            d.power_since = 0.0  # the hold after the last command has passed
            await dist._process_p1(500 - d.power_setpoint, [0.0, 0.0, 0.0, 0.0], float(now))
            d.update_properties({"properties": {"outputHomePower": d.power_setpoint}}, time.time())
        assert written(d, "smartMode") == [1] and 0 < d.power_setpoint <= 800 and max(written(d, "outputLimit")) <= 800
        d.unload()

    asyncio.run(scenario())


def test_only_a_delivery_in_individual_is_corrected_for_the_socket() -> None:
    # a fleet mode asks the grid side, and a charging battery runs its socket through the grid side with smartMode 0: 1500 W on the socket changes neither
    async def scenario() -> None:
        for watts, mode, limits in ((500, DistributionMode.SMART_DISCHARGING, {"acMode": 2, "outputLimit": 500, "inputLimit": 0}), (500, DistributionMode.MANUAL, {"acMode": 2, "outputLimit": 500, "inputLimit": 0}), (-800, DistributionMode.INDIVIDUAL, {"acMode": 1, "outputLimit": 0, "inputLimit": 800})):
            d = make_device()
            d.connection = ConnectionType.LOCAL
            d.update_properties({"properties": {"gridOffMode": 0, "smartMode": 1, "gridOffPower": 1500}}, time.time())
            steer(d, watts, mode)
            assert d.mqtt.published[-1][1]["properties"] == limits
            d.unload()

    asyncio.run(scenario())


@pytest.mark.parametrize("sign", [1, -1])
def test_a_device_that_stays_behind_is_asked_what_it_manages(sign: int, monkeypatch) -> None:
    now = [1000.0]
    monkeypatch.setattr(zendure_module.time, "time", lambda: now[0])

    async def scenario() -> None:
        d = make_device()

        def follow(manages: int, seconds: int, asked: int = 2400) -> int:
            # it delivers what is asked up to what it manages, a clamp every second as the regulation does
            for _ in range(seconds):
                now[0] += 1
                d.power_actual = sign * min(manages, abs(d.power_setpoint))
                d.setpoint.update_value(d.clamp(sign * asked))
            return abs(d.clamp(sign * asked))

        # nearly full or too warm: the full power for 25 s, then what it delivers plus the step, down with it as well
        assert follow(2400, 5) == 2400
        assert follow(1000, 20) == 2400
        assert follow(1000, 10) == 1000 + d.POWER_SET
        assert follow(600, 3) == 600 + d.POWER_SET
        # it manages more again: the limit rises a step at a time to the full power
        assert 600 + d.POWER_SET < follow(2400, 10) < 2400
        assert follow(2400, 60) == 2400
        # asked for less than it delivers: the full power counts again at once
        follow(1000, 30)
        assert d.limited
        follow(1000, 2, 500)
        assert not d.limited
        # a calibration charge runs outside the fleet and keeps the full power, also when the limit was on before it
        follow(1000, 30)
        assert d.limited
        d.allow_control = False
        assert follow(100, 60) == 2400
        assert not d.limited

    asyncio.run(scenario())
