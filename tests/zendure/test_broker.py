"""The own broker: a known device gets TLS and its replies, a stranger only brings a new device that reports, a device speaks only for itself."""

import asyncio
import json
import logging
import ssl
import struct
from types import SimpleNamespace

import pytest
from paho.mqtt.packettypes import PacketTypes
from paho.mqtt.reasoncodes import ReasonCode

from conftest import fake_hass
from custom_components.zendure_ha.config import Config
from custom_components.zendure_ha.zendure.device import ZendureDevice
from custom_components.zendure_ha.coordinator import Coordinator
from custom_components.zendure_ha.distribution import Distribution
from custom_components.zendure_ha.zendure import broker as broker_module
from custom_components.zendure_ha.zendure.broker import CIPHERS, ZendureBroker, masked, packet, text, tls_context
from custom_components.zendure_ha.zendure.device import ConnectionType
from custom_components.zendure_ha.zendure.driver import ZendureDriver


def make_driver(devices: dict) -> ZendureDriver:
    driver = ZendureDriver(fake_hass(), "entry", [], Distribution(fake_hass(), "entry"))
    driver.devices.update(devices)

    async def probe(hass, ip):
        return None  # nothing on the network answers as a Zendure device

    driver.probe = probe
    return driver


async def start(driver: ZendureDriver) -> tuple[ZendureBroker, int]:
    broker = ZendureBroker(driver)
    assert await broker.start("127.0.0.1", 0)
    return broker, broker.server.sockets[0].getsockname()[1]


async def connect(port: int, ciphers: str = "DEFAULT") -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    # a device: TLS 1.2 without a certificate check, as the firmware only checks the root
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname, ctx.verify_mode = False, ssl.CERT_NONE
    ctx.maximum_version = ssl.TLSVersion.TLSv1_2
    ctx.set_ciphers(ciphers)
    return await asyncio.open_connection("127.0.0.1", port, ssl=ctx)


async def read(reader: asyncio.StreamReader) -> tuple[int, bytes]:
    head, size = (await reader.readexactly(1))[0], (await reader.readexactly(1))[0]
    return head, await reader.readexactly(size)


def published(body: bytes) -> tuple[str, dict]:
    n = struct.unpack_from(">H", body)[0]
    return body[2:2 + n].decode(), json.loads(body[2 + n:])


async def test_known_device_gets_tls_and_its_replies() -> None:
    device = SimpleNamespace(ip="127.0.0.1", device_key="Cd3wbW9V", prodkey="65174u", connection=0, mqtt=None, _on_broker=asyncio.Event())
    broker, port = await start(make_driver({"HED4NENBN470562": device}))
    try:
        reader, writer = await connect(port)
        assert writer.get_extra_info("cipher")[0] in CIPHERS.split(":")

        # connect and subscribe: the reporting is kicked off right after
        writer.write(packet(0x10, text("MQTT") + b"\x04\x02\x00\x1e" + text("Cd3wbW9V")))
        assert await read(reader) == (0x20, b"\0\0")
        writer.write(packet(0x82, b"\0\x01" + text("iot/65174u/Cd3wbW9V/#") + b"\x01"))
        assert await read(reader) == (0x90, b"\0\x01\0")
        assert published((await read(reader))[1]) == ("iot/65174u/Cd3wbW9V/properties/read", {"properties": ["getAll"]})

        # a message for another device id is dropped; its own time request is answered over this connection
        writer.write(packet(0x30, text("/65174u/other/time-sync") + b'{"messageId": 1}'))
        writer.write(packet(0x30, text("/65174u/Cd3wbW9V/time-sync") + b'{"messageId": 2}'))
        topic, reply = published((await read(reader))[1])
        assert topic == "iot/65174u/Cd3wbW9V/time-sync/reply" and reply["messageId"] == 2
        assert device.mqtt is not None

        # the connection closing leaves the device without a client
        writer.write(packet(0xE0, b""))
        await writer.drain()
        writer.close()
        for _ in range(50):
            if device.mqtt is None:
                break
            await asyncio.sleep(0.01)
        assert device.mqtt is None
    finally:
        broker.close()


async def seen(broker: ZendureBroker, device_id: str) -> str | None:
    # what the broker kept of a device, once its connection was handled
    for _ in range(50):
        if device_id in broker.seen:
            break
        await asyncio.sleep(0.01)
    return broker.seen.get(device_id)


async def test_the_broker_keeps_how_far_a_paired_device_came() -> None:
    # a device in its pairing window: connected, refused on the address of another device, or stopped in the encryption; a new window forgets it
    broker, port = await start(make_driver({}))
    try:
        broker.pair("new1")
        reader, writer = await connect(port)
        writer.write(packet(0x10, text("MQTT") + b"\x04\x02\x00\x1e" + text("new1")))
        assert await read(reader) == (0x20, b"\0\0")
        assert await seen(broker, "new1") == "connected"
        writer.close()
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        writer.write(b"no tls at all\r\n")
        writer.close()
        for _ in range(50):
            if broker.seen["new1"] == "handshake":
                break
            await asyncio.sleep(0.01)
        assert broker.seen["new1"] == "handshake"
        broker.pairing["new1"] = 0
        broker.pair("new1")
        assert "new1" not in broker.seen
    finally:
        broker.close()
    broker, port = await start(make_driver({"EE1": SimpleNamespace(ip="127.0.0.1", device_key="known", prodkey="gDa3tb", connection=0, mqtt=None)}))
    try:
        broker.pair("new2")
        reader, writer = await connect(port)
        writer.write(packet(0x10, text("MQTT") + b"\x04\x02\x00\x1e" + text("new2")))
        assert await seen(broker, "new2") == "refused"
        # a stranger outside a window is not kept
        writer.write(packet(0x10, text("MQTT") + b"\x04\x02\x00\x1e" + text("stranger")))
        await asyncio.sleep(0.05)
        assert "stranger" not in broker.seen
    finally:
        broker.close()


async def test_the_login_test_refuses_a_certificate_outside_the_emq_root(monkeypatch, tmp_path) -> None:
    # the own broker shows a certificate under the EMQ RootCA; with other roots as the trusted ones it is refused in the encryption
    import certifi

    broker, port = await start(make_driver({}))
    try:
        assert await broker.login("127.0.0.1", "gDa3tb", "NewDev01", port) == ""
        (tmp_path / "cacert.pem").write_text(open(certifi.where(), encoding="utf-8").read(), encoding="utf-8")
        monkeypatch.setattr(broker_module, "CERTS", str(tmp_path))
        assert await broker.login("127.0.0.1", "gDa3tb", "NewDev01", port) == "tls"
    finally:
        broker.close()


async def test_the_login_test_names_the_step_another_broker_stops_at() -> None:
    # the own broker stands in for one that lets the device in; the others refuse the connection, the encryption, the login or the topic
    asked: list[bytes] = []

    async def plain(reader, writer):
        writer.close()

    def refusing(connack: int, suback: int):
        async def serve(reader, writer):
            await writer.start_tls(ctx)
            asked.append((await read(reader))[1])
            writer.write(packet(0x20, bytes([0, connack])))
            await read(reader)
            writer.write(packet(0x90, bytes([0, 1, suback])))
        return serve

    ctx = tls_context()
    broker, port = await start(make_driver({}))
    servers = [await asyncio.start_server(handler, "127.0.0.1", 0) for handler in (plain, refusing(5, 0), refusing(0, 0x80))]
    ports = [s.sockets[0].getsockname()[1] for s in servers]
    try:
        assert await broker.login("127.0.0.1", "gDa3tb", "NewDev01", port) == ""
        assert await broker.login("127.0.0.1", "gDa3tb", "NewDev01", ports[0]) == "tls"
        assert await broker.login("127.0.0.1", "gDa3tb", "NewDev01", ports[1]) == "login"
        assert await broker.login("127.0.0.1", "gDa3tb", "NewDev01", ports[2]) == "subscribe"
        # the device's own id as the client id, its user the id in lower case, then a password of 16 hex digits
        assert asked[0].startswith(text("MQTT") + b"\x04\xc2\x00\x3c" + text("NewDev01") + text("newdev01") + b"\0\x10")
        assert len(asked[0][-16:].decode()) == 16 and int(asked[0][-16:], 16) >= 0 and asked[0][-16:].isupper()
    finally:
        broker.close()
        for s in servers:
            s.close()
    assert await broker.login("127.0.0.1", "gDa3tb", "NewDev01", ports[0]) == "unreachable"


@pytest.mark.parametrize("offered, used", [
    ("AES256-SHA256:AES256-SHA:AES128-SHA256:AES128-SHA", "AES256-SHA256"),  # what a Hyper 2000 offers, seen on the network
    ("AES256-SHA256:ECDHE-RSA-AES128-GCM-SHA256", "ECDHE-RSA-AES128-GCM-SHA256"),  # a device that knows a newer one keeps it
])
async def test_a_hyper_gets_in_with_its_older_encryption(offered, used) -> None:
    broker, port = await start(make_driver({"EE1": SimpleNamespace(ip="127.0.0.1", device_key="hyper", prodkey="gDa3tb", connection=0, mqtt=None)}))
    try:
        reader, writer = await connect(port, offered)
        assert writer.get_extra_info("cipher")[0] == used
        writer.write(packet(0x10, text("MQTT") + b"\x04\x02\x00\x1e" + text("hyper")))
        assert await read(reader) == (0x20, b"\0\0")
        writer.close()
    finally:
        broker.close()


async def test_stranger_with_a_known_id_is_closed_and_pairing_opens_the_door() -> None:
    device = SimpleNamespace(ip="10.0.0.9", device_key="Cd3wbW9V", prodkey="65174u", connection=0, mqtt=None, _on_broker=asyncio.Event())
    broker, port = await start(make_driver({"HED4NENBN470562": device}))
    try:
        # a known id from another address is refused, no CONNACK
        reader, writer = await connect(port)
        writer.write(packet(0x10, text("MQTT") + b"\x04\x02\x00\x1e" + text("Cd3wbW9V")))
        with pytest.raises((asyncio.IncompleteReadError, ConnectionError, OSError)):
            await read(reader)
        writer.close()
        broker.pair("Cd3wbW9V")
        # the firmware connects with its deviceId as the client id; a paired device gets in
        reader, writer = await connect(port)
        writer.write(packet(0x10, text("MQTT") + b"\x04\x02\x00\x1e" + text("Cd3wbW9V")))
        assert await read(reader) == (0x20, b"\0\0")
        writer.close()
    finally:
        broker.close()


async def test_wrong_client_id_on_an_admitted_address_is_closed() -> None:
    device = SimpleNamespace(ip="127.0.0.1", device_key="Cd3wbW9V", prodkey="65174u", connection=0, mqtt=None, _on_broker=asyncio.Event())
    broker, port = await start(make_driver({"HED4NENBN470562": device}))
    try:
        reader, writer = await connect(port)
        # the address is admitted for Cd3wbW9V, but a connection claiming another id is refused, no CONNACK
        writer.write(packet(0x10, text("MQTT") + b"\x04\x02\x00\x1e" + text("someoneelse")))
        with pytest.raises((asyncio.IncompleteReadError, ConnectionError, OSError)):
            await read(reader)
        writer.close()
    finally:
        broker.close()


async def test_probe_admits_a_known_id_from_a_new_address() -> None:
    device = SimpleNamespace(ip="10.0.0.9", device_key="Cd3wbW9V", prodkey="65174u", connection=0, mqtt=None, _on_broker=asyncio.Event())
    driver = make_driver({"HED4NENBN470562": device})

    async def probe(hass, ip):
        return {"device_id": "Cd3wbW9V"}  # the device answers its local API on the new address

    driver.probe = probe
    broker, port = await start(driver)
    try:
        reader, writer = await connect(port)
        writer.write(packet(0x10, text("MQTT") + b"\x04\x02\x00\x1e" + text("Cd3wbW9V")))
        assert await read(reader) == (0x20, b"\0\0")
        writer.close()
    finally:
        broker.close()


async def test_stranger_with_a_new_id_is_discovered_as_reporting_only() -> None:
    device = SimpleNamespace(ip="10.0.0.9", device_key="Cd3wbW9V", prodkey="65174u", connection=0, mqtt=None, _on_broker=asyncio.Event())
    driver = make_driver({"HED4NENBN470562": device})
    found: list = []
    driver.on_discovered = found.append
    broker, port = await start(driver)
    try:
        reader, writer = await connect(port)
        writer.write(packet(0x10, text("MQTT") + b"\x04\x02\x00\x1e" + text("Nw7dEv01")))
        assert await read(reader) == (0x20, b"\0\0")

        # a publish for the known device is dropped; its own report reaches the driver and is discovered without control
        writer.write(packet(0x30, text("/65174u/Cd3wbW9V/properties/report") + b'{"product": "solarFlow1600AC+", "log": {"sn": "HED4NENBN470562"}}'))
        writer.write(packet(0x30, text("/65174u/Nw7dEv01/properties/report") + b'{"product": "solarFlow1600AC+", "log": {"sn": "HNEW00000000001"}}'))
        for _ in range(50):
            if found:
                break
            await asyncio.sleep(0.01)
        assert [(f["sn"], f["device_id"], f["allow_control"]) for f in found] == [("HNEW00000000001", "Nw7dEv01", False)]
        assert device.mqtt is None
        writer.close()

        # without a CONNECT a stranger speaks for no device id: its first topic does not admit the known one
        reader, writer = await connect(port)
        writer.write(packet(0x30, text("/65174u/Cd3wbW9V/time-sync") + b'{"messageId": 1}'))
        writer.write(packet(0xC0, b""))
        assert await read(reader) == (0xD0, b"")
        assert device.mqtt is None
        writer.close()
    finally:
        broker.close()


async def test_stranger_reporting_a_known_serial_does_not_take_its_address() -> None:
    device = SimpleNamespace(ip="10.0.0.9", device_key="Cd3wbW9V", prodkey="65174u", connection=0, mqtt=None, _on_broker=asyncio.Event())
    broker, port = await start(make_driver({"HED4NENBN470562": device}))
    try:
        reader, writer = await connect(port)
        writer.write(packet(0x10, text("MQTT") + b"\x04\x02\x00\x1e" + text("Nw7dEv01")))
        assert await read(reader) == (0x20, b"\0\0")
        # the newcomer names the known battery's serial: the battery keeps its MQTT address
        writer.write(packet(0x30, text("/x9x9x9/Nw7dEv01/properties/report") + b'{"product": "solarFlow1600AC+", "log": {"sn": "HED4NENBN470562"}}'))
        writer.write(packet(0xC0, b""))
        assert await read(reader) == (0xD0, b"")
        assert (device.device_key, device.prodkey) == ("Cd3wbW9V", "65174u")
        writer.close()
    finally:
        broker.close()


async def test_newcomer_without_an_address_is_bound_to_its_connection() -> None:
    driver = make_driver({})
    driver.on_discovered = lambda data: None
    broker, port = await start(driver)
    try:
        reader, writer = await connect(port)
        writer.write(packet(0x10, text("MQTT") + b"\x04\x02\x00\x1e" + text("Nw7dEv01")))
        assert await read(reader) == (0x20, b"\0\0")

        # the coordinator built the discovered device without an address; its next messages bind it to the connection's, persisted once
        changes: list = []
        device = SimpleNamespace(ip=None, device_key="Nw7dEv01", prodkey="65174u", connection=0, mqtt=None, _on_broker=asyncio.Event(), config_changed=lambda: changes.append(1))
        device.title, device.set_ip = "newcomer", lambda ip: ZendureDevice.set_ip(device, ip)  # the real rule on the stand-in
        driver.devices["HNEW00000000001"] = device
        for n in (1, 2):
            writer.write(packet(0x30, text("/65174u/Nw7dEv01/time-sync") + b'{"messageId": %d}' % n))
            assert published((await read(reader))[1])[1]["messageId"] == n
        assert device.ip == "127.0.0.1" and changes == [1]
        writer.close()

        # a reconnect from that address is admitted on it
        reader, writer = await connect(port)
        writer.write(packet(0x10, text("MQTT") + b"\x04\x02\x00\x1e" + text("Nw7dEv01")))
        assert await read(reader) == (0x20, b"\0\0")
        writer.close()
    finally:
        broker.close()


async def test_device_with_an_address_keeps_it() -> None:
    changes: list = []
    device = SimpleNamespace(ip="10.0.0.9", device_key="Cd3wbW9V", prodkey="65174u", connection=0, mqtt=None, _on_broker=asyncio.Event(), config_changed=lambda: changes.append(1))
    broker, port = await start(make_driver({"HED4NENBN470562": device}))
    try:
        broker.pair("Cd3wbW9V")
        reader, writer = await connect(port)
        writer.write(packet(0x10, text("MQTT") + b"\x04\x02\x00\x1e" + text("Cd3wbW9V")))
        assert await read(reader) == (0x20, b"\0\0")
        writer.write(packet(0x30, text("/65174u/Cd3wbW9V/time-sync") + b'{"messageId": 1}'))
        assert published((await read(reader))[1])[1]["messageId"] == 1
        assert device.ip == "10.0.0.9" and changes == []
        writer.close()
    finally:
        broker.close()


def test_raw_log_masks_secrets() -> None:
    assert masked('{"token": "abc", "password":"p", "sn": "X"}') == '{"token": "***", "password":"***", "sn": "X"}'


def test_raw_log_masks_a_secret_with_an_escaped_quote_and_a_backslash() -> None:
    # the whole JSON string goes, escapes included; the fields next to it stay
    payload = json.dumps({"ssid": "home", "password": 'pa"ss\\wo"rd-tail', "token": 'to\\"ken', "sn": "X"})
    assert masked(payload) == '{"ssid": "home", "password": "***", "token": "***", "sn": "X"}'


def connection_driver(free: bool) -> tuple[ZendureDriver, list, list]:
    # the own broker's start and the client to another broker, recorded instead of opened; free: the own port is not taken
    driver, started, clients = make_driver({}), [], []

    async def start(host):
        started.append(host)
        return free

    driver.broker.start = start
    driver._add_mqtt_client = lambda conn, host, port, *a: clients.append((host, port))
    return driver, started, clients


async def test_the_choice_drives_the_connection() -> None:
    # internal: the own broker on HA's address; external: a client to the configured broker, which the devices are sent to
    driver, started, clients = connection_driver(True)
    await driver.connect()
    assert driver.mqtt_connection == "internal" and started == ["127.0.0.1"] and clients == []
    assert driver.broker_host == "127.0.0.1" and driver.status == "listening"
    driver.mqtt_connection, driver.mqtt_host = "external", "10.0.0.5"
    await driver.connect()
    assert started == ["127.0.0.1"] and clients == [("10.0.0.5", 1883)] and driver.broker_host == "10.0.0.5" and driver.status == "connecting"


async def test_a_taken_port_switches_to_the_broker_there_and_stores_it() -> None:
    driver, started, clients = connection_driver(False)
    # v2 keeps the settings in the entry data: the switch lands in its "zendure" section, the other sections stay
    updates = []
    entry = SimpleNamespace(data={"distribution": {"max_kw": 17.0}, "zendure": {"apptoken": "t"}})
    coord = SimpleNamespace(entry=entry, hass=SimpleNamespace(config_entries=SimpleNamespace(async_update_entry=lambda e, data: updates.append(data))))
    driver.on_save = lambda d: Coordinator._driver_save(coord, d)
    await driver.connect()
    assert started == ["127.0.0.1"] and clients == [("127.0.0.1", 1883)]
    assert (driver.mqtt_connection, driver.mqtt_host, driver.status) == ("external", "127.0.0.1", "port_taken")
    assert {k: updates[0]["zendure"][k] for k in ("mqtt_connection", "mqtt_host", "mqtt_port")} == {"mqtt_connection": "external", "mqtt_host": "127.0.0.1", "mqtt_port": 1883}
    assert updates[0]["distribution"] == {"max_kw": 17.0}


async def test_an_older_setting_with_a_broker_stays_external() -> None:
    # stored before the choice existed: only the broker address
    driver, started, clients = connection_driver(True)
    (config := Config()).payload = {"zendure": {"mqtt_host": "10.0.0.5", "mqtt_port": 1884}}
    config.deserialize(driver, driver.CONFIG)
    await driver.connect()
    assert driver.mqtt_connection == "external" and started == [] and clients == [("10.0.0.5", 1884)]


def test_closing_the_broker_closes_the_device_connections() -> None:
    # a reload builds a new driver: a device still connected to the old broker would keep feeding the old one
    async def scenario() -> None:
        async def hold(_reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            await asyncio.sleep(3600, writer)  # the device's connection stays open, as in _accept

        broker = ZendureBroker(make_driver({}))
        broker.server = await asyncio.start_server(hold, "127.0.0.1", 0)
        reader, writer = await asyncio.open_connection(*broker.server.sockets[0].getsockname()[:2])
        await asyncio.sleep(0.05)
        broker.close()
        assert await asyncio.wait_for(reader.read(), 2) == b"" and broker.server is None
        writer.close()

    asyncio.run(scenario())


def test_the_status_keeps_a_refusal_and_shows_an_unreachable_broker(caplog) -> None:
    # paho calls on_disconnect right after a refused CONNACK, and on_connect_fail when the broker is not reached; a refusal is warned with its reason, without subscribing or publishing
    driver = make_driver({})
    driver.mqtt_host = "10.0.0.5"
    sent: list = []
    client = SimpleNamespace(subscribe=sent.append, publish=lambda *a: sent.append(a))
    driver._on_mqtt_connect(client, ConnectionType.LOCAL, None, ReasonCode(PacketTypes.CONNACK, "Not authorized"), None)
    driver._on_mqtt_disconnect(client, ConnectionType.LOCAL, None, ReasonCode(PacketTypes.DISCONNECT, "Unspecified error"), None)
    assert driver.status == "refused" and sent == [] and "refused: Not authorized" in caplog.text
    driver._on_mqtt_connect_fail(client, ConnectionType.LOCAL)
    assert driver.status == "unreachable"
    driver._on_mqtt_connect(client, ConnectionType.LOCAL, None, ReasonCode(PacketTypes.CONNACK, "Success"), None)
    driver._on_mqtt_disconnect(client, ConnectionType.LOCAL, None, ReasonCode(PacketTypes.DISCONNECT, "Unspecified error"), None)
    assert driver.status == "disconnected"


def test_a_dropped_connection_is_warned_and_an_asked_one_is_not(caplog) -> None:
    # a broker that goes away disconnects with an error code; unload disconnects normally
    driver = make_driver({})
    client = SimpleNamespace(subscribe=lambda *a: None, publish=lambda *a: None)
    driver._on_mqtt_disconnect(client, ConnectionType.LOCAL, None, ReasonCode(PacketTypes.DISCONNECT, "Normal disconnection"), None)
    assert "WARNING" not in caplog.text
    driver._on_mqtt_disconnect(client, ConnectionType.LOCAL, None, ReasonCode(PacketTypes.DISCONNECT, "Unspecified error"), None)
    assert [r.levelname for r in caplog.records if "disconnected, rc=Unspecified error" in r.getMessage()] == ["WARNING"]


def test_an_unreachable_broker_warns_once_per_outage(caplog) -> None:
    # paho retries on its own: the warning names the broker once, and again after a connection that worked
    driver = make_driver({})
    driver.mqtt_host = "10.0.0.5"
    client = SimpleNamespace(subscribe=lambda *a: None, publish=lambda *a: None)
    caplog.set_level(logging.WARNING, logger="custom_components.zendure_ha.zendure.driver")
    driver._on_mqtt_connect_fail(client, ConnectionType.LOCAL)
    driver._on_mqtt_connect_fail(client, ConnectionType.LOCAL)
    assert [r.getMessage() for r in caplog.records] == ["MQTT connection failed to 10.0.0.5:1883"]
    driver._on_mqtt_connect(client, ConnectionType.LOCAL, None, ReasonCode(PacketTypes.CONNACK, "Success"), None)
    driver._on_mqtt_connect_fail(client, ConnectionType.LOCAL)
    assert len(caplog.records) == 2
