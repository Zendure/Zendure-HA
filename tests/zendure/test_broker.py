"""The own broker: a known device gets TLS and its replies, a stranger only brings a new device that reports, a device speaks only for itself."""

import asyncio
import json
import ssl
import struct
from types import SimpleNamespace

import pytest

from conftest import fake_hass
from custom_components.zendure_ha.distribution import Distribution
from custom_components.zendure_ha.zendure.broker import CIPHERS, ZendureBroker, masked, packet, text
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


async def connect(port: int) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    # a device: TLS 1.2 without a certificate check, as the firmware only checks the root
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname, ctx.verify_mode = False, ssl.CERT_NONE
    ctx.maximum_version = ssl.TLSVersion.TLSv1_2
    return await asyncio.open_connection("127.0.0.1", port, ssl=ctx)


async def read(reader: asyncio.StreamReader) -> tuple[int, bytes]:
    head, size = (await reader.readexactly(1))[0], (await reader.readexactly(1))[0]
    return head, await reader.readexactly(size)


def published(body: bytes) -> tuple[str, dict]:
    n = struct.unpack_from(">H", body)[0]
    return body[2:2 + n].decode(), json.loads(body[2 + n:])


async def test_known_device_gets_tls_and_its_replies() -> None:
    device = SimpleNamespace(ip="127.0.0.1", device_key="Cd3wbW9V", prodkey="65174u", connection=0, mqtt=None)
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


async def test_stranger_with_a_known_id_is_closed_and_pairing_opens_the_door() -> None:
    device = SimpleNamespace(ip="10.0.0.9", device_key="Cd3wbW9V", prodkey="65174u", connection=0, mqtt=None)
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
    device = SimpleNamespace(ip="127.0.0.1", device_key="Cd3wbW9V", prodkey="65174u", connection=0, mqtt=None)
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
    device = SimpleNamespace(ip="10.0.0.9", device_key="Cd3wbW9V", prodkey="65174u", connection=0, mqtt=None)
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
    device = SimpleNamespace(ip="10.0.0.9", device_key="Cd3wbW9V", prodkey="65174u", connection=0, mqtt=None)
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
    device = SimpleNamespace(ip="10.0.0.9", device_key="Cd3wbW9V", prodkey="65174u", connection=0, mqtt=None)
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
        device = SimpleNamespace(ip=None, device_key="Nw7dEv01", prodkey="65174u", connection=0, mqtt=None, config_changed=lambda: changes.append(1))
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
    device = SimpleNamespace(ip="10.0.0.9", device_key="Cd3wbW9V", prodkey="65174u", connection=0, mqtt=None, config_changed=lambda: changes.append(1))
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
