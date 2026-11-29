"""ZendureSolarFlow unit tests: power/entity_write routing per ConnectionType, with a fake MQTT client."""

import asyncio
import json
import time

from conftest import fake_hass
import custom_components.zendure_ha.zendure.solarflow as zendure_module
from custom_components.zendure_ha.binary_sensor import HaBinarySensor
from custom_components.zendure_ha.number import HaNumber
from custom_components.zendure_ha.device import DeviceState
from custom_components.zendure_ha.sensor import HaSensor
from custom_components.zendure_ha.zendure.device import Command, ConnectionType
from custom_components.zendure_ha.zendure.solarflow import ZendureHyper, ZendureSolarFlow, _limits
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
        assert cmd["properties"] == {"smartMode": 1, "acMode": 2, "outputLimit": 700, "inputLimit": 0}

        d.power_since = 0.0  # the hold after the last command has passed
        d.power(-500, DistributionMode.MANUAL)
        _, cmd = d.mqtt.published[1]
        assert cmd["properties"] == {"smartMode": 1, "acMode": 1, "outputLimit": 0, "inputLimit": 500}

        d.power_since = 0.0
        d.power(0, DistributionMode.MANUAL)
        _, cmd = d.mqtt.published[2]
        assert cmd["properties"] == {"smartMode": 0, "acMode": 2, "outputLimit": 0, "inputLimit": 0}
        d.unload()

    asyncio.run(scenario())


def test_power_hyper_publishes_the_limits() -> None:
    # the Hyper takes the limits like a SolarFlow: RAM and backup registers on the device, no flash wear like hemsEP or deviceAutomation
    async def scenario() -> None:
        d = make_device(model="Hyper2000", cls=ZendureHyper)
        d.connection = ConnectionType.LOCAL

        d.power(600, DistributionMode.MANUAL)
        topic, cmd = d.mqtt.published[0]
        assert topic == "iot/gDa3tb/simdev/properties/write" and cmd["properties"] == {"smartMode": 1, "acMode": 2, "outputLimit": 600, "inputLimit": 0}
        assert len(d.mqtt.published) == 1  # no hemsState write while the device does not report it up

        # a raised hems flag is lowered once, before the limits
        d.hems_state = True
        d.power_since = 0.0  # the hold after the last command has passed
        d.power(-400, DistributionMode.MANUAL)
        _, cmd = d.mqtt.published[1]
        assert cmd["properties"] == {"hemsState": 0}
        _, cmd = d.mqtt.published[2]
        assert cmd["properties"] == {"smartMode": 1, "acMode": 1, "outputLimit": 0, "inputLimit": 400}

        d.power_since = 0.0
        d.power(300, DistributionMode.MANUAL)
        assert len(d.mqtt.published) == 4  # no second hemsState write
        d.unload()

    asyncio.run(scenario())


def test_power_off_publishes_off_command() -> None:
    async def scenario() -> None:
        d = make_device()
        d.connection = ConnectionType.LOCAL
        d.power_off()
        topic, cmd = d.mqtt.published[0]
        assert topic == "iot/gDa3tb/simdev/properties/write" and cmd["properties"] == {"smartMode": 0, "acMode": 2, "outputLimit": 0, "inputLimit": 0}  # 0 W first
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


def test_a_silent_streaming_device_goes_offline_within_a_minute(monkeypatch) -> None:
    # Wi-Fi gone, BLE still connects but reports nothing: offline after STREAM_TIMEOUT; a quiet broker device keeps OFFLINE_TIMEOUT for its bursts
    async def scenario() -> None:
        async def ble_up(self) -> bool:
            return True

        monkeypatch.setattr(ZendureSolarFlow, "_ble_connect", ble_up)
        ble, broker = make_device(), make_device()
        for d, connection in ((ble, ConnectionType.BLE), (broker, ConnectionType.LOCAL)):
            d.connection = connection
            d.set_state(DeviceState.ACTIVE)
            d._msg_update = time.time() - 61
        assert await wait_for(lambda: ble.state == DeviceState.OFFLINE, timeout=3.0)
        assert ble.power_actual == 0
        assert broker.state == DeviceState.ACTIVE
        ble.unload()
        broker.unload()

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
