"""ZendureSmartMeter telemetry parsing: flat properties and the per-phase circuits array."""

import asyncio
import json
from paho.mqtt.packettypes import PacketTypes
from paho.mqtt.reasoncodes import ReasonCode
from types import SimpleNamespace

import pytest

from conftest import fake_hass
from custom_components.zendure_ha.distribution import Distribution
from custom_components.zendure_ha.sensor import HaSensor
from custom_components.zendure_ha.zendure.device import ConnectionType, ZendureDevice
from custom_components.zendure_ha.zendure import driver as driver_module
from custom_components.zendure_ha.zendure.driver import ZendureDriver
from custom_components.zendure_ha.zendure.smartmeter import ZendureSmartMeter

HaSensor.add = staticmethod(lambda *a, **k: None)  # no HA platform in tests

# the two reports a 3CT sent on 2026-09-23 (from a user's debug log), identity, address and wifi replaced by dummies
INFO_3CT = {
    "messageId": 102628, "timestamp": 1790198923, "deviceId": "meter3ct", "productKey": "C3yT68", "deviceSn": "TE31NJN2N000001", "product": "smartMeter3CT",
    "ip": "192.168.1.32", "wifiName": "wifi", "mac": "00:00:00:00:00:01", "blemac": "00:00:00:00:00:02", "properties": {},
}
REPORT_3CT = {
    "timestamp": 1790198923, "messageId": 102629, "deviceId": "meter3ct", "productKey": "C3yT68", "version": 2, "product": "smartMeter3CT",
    "properties": {
        "dataReady": 1, "writeRsp": 0, "lampSwitch": 1, "Iotstate": 2, "factoryModeState": 0, "OTAState": 0, "LCNState": 1, "bindstate": 0, "ts": 1790198765,
        "tsZone": 14, "set_scene": 1, "rssi": -56, "localAPIEnable": True, "phaseMode": 1,
    },
    "circuits": [
        {"u": 22542, "i": 36, "pf": 0.5329999923706055, "p": 44, "sub_u": 22550, "sub_i": 0, "sub_pf": 1, "sub_p": 0, "phase": 1, "type": 0, "sub_type": 0, "i_rev": 0},
        {"u": 22506, "i": 51, "pf": 0.6729999780654907, "p": 81, "sub_u": 22512, "sub_i": 0, "sub_pf": 1, "sub_p": 0, "phase": 2, "type": 0, "sub_type": 0, "i_rev": 0},
        {"u": 22548, "i": 89, "pf": 0.4339999854564667, "p": 87, "sub_u": 22559, "sub_i": 0, "sub_pf": 1, "sub_p": 0, "phase": 3, "type": 0, "sub_type": 0, "i_rev": 0},
    ],
}


def test_smartmeter_properties_and_circuits() -> None:
    async def scenario() -> None:
        d = ZendureSmartMeter(fake_hass(), None, None, "MeterP1_D9", {"prodkey": "q331b1", "device_id": "meterdev", "sn": "SM3CD9"}, "SmartMeter P1")
        for e in d.entities.values():
            e.hass = None

        d.update_properties({"properties": {"totalPower": 2345, "totalActiveEnergy": 12345, "totalReverseEnergy": 6789, "rssi": -60}}, 0.0)
        assert d.totalPower == 2345
        assert d.entities["totalImport"].state == pytest.approx(12.345)  # Wh -> kWh
        assert d.entities["totalExport"].state == pytest.approx(6.789)
        assert d.entities["rssi"].state == -60

        d.update_properties(
            {
                "circuits": [
                    {"phase": 1, "p": 100, "i": 150, "u": 23012},
                    {"phase": 2, "p": -50, "i": 25, "u": 22990},
                    {"phase": 3},  # missing values leave the phase untouched
                    {},  # missing phase number is skipped
                ]
            },
            0.0,
        )
        assert d.phase1_power == 100
        assert d.phase1_current == pytest.approx(1.5)  # amps*100 -> A
        assert d.phase1_voltage == pytest.approx(230.12)  # volts*100 -> V
        assert d.phase2_power == -50
        assert d.phase3_power == 0.0
        d.unload()

    asyncio.run(scenario())


def test_smartmeter_3ct_total_is_the_sum_of_its_phases() -> None:
    async def scenario() -> None:
        d = ZendureSmartMeter(fake_hass(), None, None, "Meter3CT_01", {"prodkey": "c3yt68", "device_id": "meter3ct", "sn": "TE31NJN2N000001"}, "smartMeter3CT")
        for e in d.entities.values():
            e.hass = None

        # a 3CT reports no totalPower: the total is the sum of its three phases
        d.update_properties(REPORT_3CT, 0.0)
        assert d.totalPower == 212
        assert d.phase1_power == 44 and d.phase2_power == 81 and d.phase3_power == 87
        assert d.phase1_current == pytest.approx(0.36) and d.phase1_voltage == pytest.approx(225.42)

        # a report that carries totalPower keeps it, and circuits without power leave the total alone
        d.update_properties({"properties": {"totalPower": 300}, "circuits": [{"phase": 1, "p": 100}]}, 0.0)
        assert d.totalPower == 300
        d.update_properties({"circuits": [{"phase": 1, "u": 23000}]}, 0.0)
        assert d.totalPower == 300
        d.unload()

    asyncio.run(scenario())


def test_a_3ct_is_discovered_on_its_device_sn() -> None:
    # the 3CT names its serial deviceSn; the product comes from the payload, the prodkey and deviceId from the topic
    hass = fake_hass()
    driver = ZendureDriver(hass, "entry", [], Distribution(hass, "entry"))
    found: list[dict] = []
    driver.on_discovered = found.append
    driver._on_mqtt_message(None, ConnectionType.LOCAL, SimpleNamespace(topic="/C3yT68/meter3ct/properties/report", payload=json.dumps(INFO_3CT).encode()))
    assert len(found) == 1
    assert found[0]["sn"] == "TE31NJN2N000001" and found[0]["product"] == "smartMeter3CT" and found[0]["family"] == "Meter3CT"
    assert found[0]["device_id"] == "meter3ct" and found[0]["prodkey"] == "C3yT68"


def meter_reader_found() -> tuple[ZendureDriver, list[str]]:
    # a meter reader on mDNS: its local report gives only the MQTT address of its meter
    hass = fake_hass()
    driver = ZendureDriver(hass, "entry", [], Distribution(hass, "entry"))
    topics: list[str] = []
    driver._mqtt_clients[ConnectionType.CLOUD] = SimpleNamespace(subscribe=topics.append)

    async def probe(hass, ip):
        return {"prodkey": "", "device_id": "A0r9v5UC", "sn": "", "product": "", "ip": "192.168.1.108"}

    driver.probe = probe
    asyncio.run(driver.zeroconf_found("Zendure-MeterReader-ZEE1NBN9N422222", "192.168.1.108"))
    return driver, topics


def test_an_mdns_address_is_subscribed_for_every_meter_prodkey() -> None:
    # without a serial the cloud client asks for the address under each meter prodkey, in the spelling of the topic
    _, topics = meter_reader_found()
    assert topics == [f"/{key}/A0r9v5UC/#" for key in ("C3yT68", "14YyD8", "4XCTrG", "Y6hVTw", "U3GKpV", "Q331b1", "1dmCR8", "vV1wD7")]


def test_the_first_meter_report_after_mdns_discovers_the_meter() -> None:
    # the report names the meter serial and calls itself meter: the prodkey of the topic gives the product, mDNS the ip
    driver, _ = meter_reader_found()
    found: list[dict] = []
    driver.on_discovered = found.append
    report = {"deviceId": "A0r9v5UC", "product": "meter", "properties": {"slaveSn": "ZNB1NBN9N421761", "totalPower": 1408}}
    driver._on_mqtt_message(None, ConnectionType.CLOUD, SimpleNamespace(topic="/Q331b1/A0r9v5UC/properties/report", payload=json.dumps(report).encode()))
    assert len(found) == 1
    assert found[0]["sn"] == "ZNB1NBN9N421761" and found[0]["device_id"] == "A0r9v5UC" and found[0]["prodkey"] == "Q331b1"
    assert found[0]["family"] == "MeterP1" and found[0]["ip"] == "192.168.1.108"


def test_a_known_device_is_subscribed_with_its_own_prodkey() -> None:
    # on a cloud connect the topic carries the device's prodkey, never a wildcard on the first level
    hass = fake_hass()
    driver = ZendureDriver(hass, "entry", [], Distribution(hass, "entry"))
    driver.devices["ZNB1NBN9N421761"] = SimpleNamespace(device_key="A0r9v5UC", prodkey="Q331b1")
    topics: list[str] = []
    driver._on_mqtt_connect(SimpleNamespace(subscribe=topics.append, publish=lambda *a: None), ConnectionType.CLOUD, None, ReasonCode(PacketTypes.CONNACK, "Success"), None)
    assert "/Q331b1/A0r9v5UC/#" in topics
    assert not [t for t in topics if t.startswith("/+/")]


def test_a_known_meter_follows_its_address_on_its_second_serial() -> None:
    # a meter with two serials is found on the one its reader announces on mDNS, also when the local API does not answer
    hass = fake_hass()
    driver = ZendureDriver(hass, "entry", [], Distribution(hass, "entry"))
    meter = SimpleNamespace(sn="ZNB1NBN9N421761", reader_sn="ZEE1NBN9N422222", device_key="A0r9v5UC", ip="192.168.1.108", connection=ConnectionType.OFFLINE, config_changed=lambda: None)
    meter.title, meter.set_ip = "meter", lambda ip: ZendureDevice.set_ip(meter, ip)  # the real rule on the stand-in
    driver.devices[meter.sn] = meter
    found: list[dict] = []
    driver.on_discovered = found.append

    async def probe(hass, ip):
        raise AssertionError("a device known on its mDNS serial is not asked first")

    driver.probe = probe
    asyncio.run(driver.zeroconf_found("Zendure-MeterReader-ZEE1NBN9N422222", "192.168.1.120"))
    assert meter.ip == "192.168.1.120" and found == []

    # discovered again on that second serial, it is no newcomer either
    driver.discover("ZEE1NBN9N422222", "SmartMeter P1", "A0r9v5UC", "Q331b1")
    assert found == []


def known_device(connection: ConnectionType, info: dict | None) -> tuple[ZendureDriver, SimpleNamespace]:
    # a known SolarFlow on 10.0.0.5 and what its Device.GetInfo answers, None for a model without that call
    hass = fake_hass()
    driver = ZendureDriver(hass, "entry", [], Distribution(hass, "entry"))
    d = SimpleNamespace(sn="HOA1NAN9N385012", device_key="simdev", ip="10.0.0.5", connection=connection, title="SF4000", config_changed=lambda: None)
    d.set_ip = lambda ip: ZendureDevice.set_ip(d, ip)  # the real rule on the stand-in
    driver.devices[d.sn] = d

    async def device_info(ip):
        return info

    driver.device_info = device_info
    return driver, d


@pytest.mark.parametrize(
    ("info", "connection", "expected"),
    [
        # on Wi-Fi alone the address it answers on is its own: it follows, also while the old one still counts as working
        ({"sn": "HOA1NAN9N385012", "ip": "10.0.0.9", "ethSupported": False, "ethGotIp": False, "ethIp": "0.0.0.0"}, ConnectionType.ZENSDK, "10.0.0.9"),
        # with the cable in, the cabled address goes first, whichever of its two addresses was announced
        ({"sn": "HOA1NAN9N385012", "ip": "10.0.0.9", "ethSupported": True, "ethGotIp": True, "ethIp": "10.0.0.7"}, ConnectionType.ZENSDK, "10.0.0.7"),
        # a LAN port without a cable: the address it answers on
        ({"sn": "HOA1NAN9N385012", "ip": "10.0.0.9", "ethSupported": True, "ethGotIp": False, "ethIp": "0.0.0.0"}, ConnectionType.OFFLINE, "10.0.0.9"),
        # another serial answers at that address: a working address stays
        ({"sn": "HOA1NAN9N999999", "ip": "10.0.0.9"}, ConnectionType.ZENSDK, "10.0.0.5"),
        # a model without the call follows the announcement, also while the old address still counts as working
        (None, ConnectionType.ZENSDK, "10.0.0.9"),
        (None, ConnectionType.OFFLINE, "10.0.0.9"),
    ],
)
def test_a_known_device_says_itself_which_address_is_its_own(info: dict | None, connection: ConnectionType, expected: str) -> None:
    driver, d = known_device(connection, info)
    asyncio.run(driver.zeroconf_found("Zendure-SolarFlow4000-HOA1NAN9N385012", "10.0.0.9"))
    assert d.ip == expected


@pytest.mark.parametrize(
    ("model", "asked"),
    [
        ("solarFlow2400AC+", "zendure-solarFlow2400AC+-HOA1NAN9N385012.local."),
        # a Mix model answers to its name with the plus as a dash
        ("solarFlow4000MixAC+", "zendure-solarFlow4000MixAC--HOA1NAN9N385012.local."),
        # a Hyper is not on mDNS: nothing is asked
        ("Hyper 2000", None),
    ],
)
def test_a_lost_device_is_asked_for_on_mdns_by_its_host_name(monkeypatch, model: str, asked: str | None) -> None:
    driver, d = known_device(ConnectionType.ZENSDK, {"sn": "HOA1NAN9N385012", "ip": "10.0.0.9"})
    d.model, questions = model, []

    class Resolver:
        def __init__(self, name: str) -> None:
            questions.append(name)

        async def async_request(self, zc, timeout) -> bool:
            return True

        def parsed_addresses(self, version) -> list[str]:
            return ["10.0.0.9"]

    async def instance(hass):
        return SimpleNamespace(zeroconf=None)

    monkeypatch.setattr(driver_module, "AddressResolver", Resolver)
    monkeypatch.setattr(driver_module.zeroconf, "async_get_async_instance", instance)
    asyncio.run(driver.find_address(d))
    # the answer goes the way of an announcement: the device says the address is its own and takes it
    assert questions == ([asked] if asked else []) and d.ip == ("10.0.0.9" if asked else "10.0.0.5")


def test_a_3ct_takes_the_serial_of_its_mdns_name_as_its_own() -> None:
    # the 3CT's local report gives only its MQTT address; the mDNS name carries its product and its own serial
    hass = fake_hass()
    driver = ZendureDriver(hass, "entry", [], Distribution(hass, "entry"))
    found: list[dict] = []
    driver.on_discovered = found.append

    async def probe(hass, ip):
        return {"prodkey": "", "device_id": "b25yjasq", "sn": "", "product": "", "ip": ip}

    driver.probe = probe
    asyncio.run(driver.zeroconf_found("Zendure-smartMeter3CT-TE31NJN2N151820", "192.168.179.32"))
    assert len(found) == 1
    assert found[0]["sn"] == "TE31NJN2N151820" and found[0]["product"] == "smartMeter3CT" and found[0]["family"] == "Meter3CT"
    assert found[0]["device_id"] == "b25yjasq" and found[0]["ip"] == "192.168.179.32"


def test_the_config_flow_takes_the_serial_of_a_3cts_mdns_name(monkeypatch) -> None:
    # before the entry exists the same rule holds: a known product on mDNS without a serial in its report has the mDNS serial as its own
    async def probe(hass, ip):
        return {"prodkey": "", "device_id": "b25yjasq", "sn": "", "product": "", "ip": ip}

    monkeypatch.setattr(ZendureDriver, "probe", staticmethod(probe))
    find = asyncio.run(ZendureDriver.first_find(fake_hass(), SimpleNamespace(name="Zendure-smartMeter3CT-TE31NJN2N151820._zendure._tcp.local.", host="192.168.179.32")))
    assert find["sn"] == "TE31NJN2N151820" and find["product"] == "smartMeter3CT" and find["device_id"] == "b25yjasq"


def test_a_meter_with_two_serials_is_one_device_on_both() -> None:
    async def scenario() -> None:
        d = ZendureSmartMeter(fake_hass(), None, None, "MeterP1_61", {"prodkey": "Q331b1", "device_id": "A0r9v5UC", "sn": "ZNB1NBN9N421761", "reader_sn": "ZEE1NBN9N422222"}, "SmartMeter P1")
        info = d.device_info
        assert {("zendure_ha", "ZNB1NBN9N421761"), ("zendure_ha", "ZEE1NBN9N422222")} <= (info["identifiers"] if isinstance(info, dict) else info.identifiers)
        d.unload()

    asyncio.run(scenario())
