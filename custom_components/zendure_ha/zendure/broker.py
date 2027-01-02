"""The own MQTT broker for the Zendure devices: TLS on 8883 with the certificate their firmware trusts, for devices of the fleet and new devices that only report."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import ssl
import struct
import time
from typing import TYPE_CHECKING

from homeassistant.components import persistent_notification

from ..const import DOMAIN, PANEL_TITLE
from .device import ConnectionType, masked

if TYPE_CHECKING:
    from .driver import ZendureDriver

_LOGGER = logging.getLogger(__name__)

PORT = 8883  # fixed in the firmware
MAX_PACKET = 16384  # the firmware cuts its reports at 756 bytes
READ_TIMEOUT = 120  # the firmware pings every 30 s
PAIRING_S = 600
LOGIN_S = 10  # s a configured broker gets for each step of the login test
CIPHERS = "ECDHE-RSA-AES128-GCM-SHA256:ECDHE-RSA-AES256-GCM-SHA384:AES256-SHA256:AES128-SHA256"  # the last two for a Hyper 2000, which offers no newer one
CERTS = os.path.join(os.path.dirname(__file__), "certs")


def tls_context() -> ssl.SSLContext:
    # TLS 1.2 only, with the two GCM suites both zenSDK 2 and 3 offer first; file I/O, so off the event loop
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.minimum_version = ctx.maximum_version = ssl.TLSVersion.TLSv1_2
    ctx.set_ciphers(CIPHERS)
    ctx.load_cert_chain(os.path.join(CERTS, "cert.pem"), os.path.join(CERTS, "key.pem"))
    return ctx


def device_context() -> ssl.SSLContext:
    # what a device offers a broker: TLS 1.2 with the same suites, and only a certificate under the EMQ RootCA is trusted; file I/O, so off the event loop
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname = False
    ctx.load_verify_locations(os.path.join(CERTS, "cacert.pem"))
    ctx.minimum_version = ctx.maximum_version = ssl.TLSVersion.TLSv1_2
    ctx.set_ciphers(CIPHERS)
    return ctx


def text(s: str) -> bytes:
    return struct.pack(">H", len(s.encode())) + s.encode()


def packet(kind: int, body: bytes) -> bytes:
    # fixed header with the remaining length as a varint
    size, head = len(body), bytearray([kind])
    while True:
        b, size = size & 0x7F, size >> 7
        head.append(b | (0x80 if size else 0))
        if not size:
            return bytes(head) + body


class Connection:
    """One device on the broker; the driver keeps it as the device's MQTT client."""

    def __init__(self, writer: asyncio.StreamWriter, ip: str, keys: set[str], newcomer: bool = False) -> None:
        self.writer = writer
        self.ip = ip
        self.keys = keys  # the device ids this connection may speak for; empty = the first topic decides, for a newcomer the CONNECT
        self.newcomer = newcomer  # from an address no rule admits: it speaks for a new device id, which only reports
        self.client_id = ""

    def publish(self, topic: str, payload: str) -> None:
        if not self.writer.is_closing():
            self.writer.write(packet(0x30, text(topic) + payload.encode()))


class ZendureBroker:
    """Judges a device before TLS on its address (a stranger may only bring a new device id), then speaks just enough MQTT 3.1.1 for one device per connection."""

    def __init__(self, driver: ZendureDriver) -> None:
        self.driver = driver
        self.server: asyncio.Server | None = None
        self.ctx: ssl.SSLContext | None = None
        self.pairing: dict[str, float] = {}  # device id from the Bluetooth handshake -> end of its window
        self.seen: dict[str, str] = {}  # device id -> how far it came since it was paired: handshake, refused or connected

    async def start(self, host: str, port: int = PORT) -> bool:
        self.ctx = await asyncio.get_running_loop().run_in_executor(None, tls_context)
        try:
            self.server = await asyncio.start_server(self._accept, host, port)
        except OSError as err:
            # the port is taken, most likely by the EMQX add-on: no broker, and the user hears why
            _LOGGER.warning("Zendure broker: %s:%s not available (%s)", host, port, err)
            persistent_notification.async_create(self.driver.hass, f"{PANEL_TITLE} cannot start its Zendure broker on {host}:{port} ({err}). Another broker (EMQX?) holds the port: stop it there, or enter that broker in the Zendure settings.", PANEL_TITLE, f"{DOMAIN}_zendure_broker")
            return False
        _LOGGER.info("Zendure broker on %s:%s", host, port)
        return True

    def close(self) -> None:
        # the devices' open connections go too, so they reconnect to the broker that comes next
        if self.server is not None:
            self.server.close()
            self.server.close_clients()
            self.server = None

    def pair(self, device_id: str) -> None:
        # a device being paired over Bluetooth may connect from an address the fleet does not know yet; a new window forgets what the last one saw
        if self.pairing.get(device_id, 0) < time.time():
            self.seen.pop(device_id, None)
        self.pairing[device_id] = time.time() + PAIRING_S

    def _saw(self, device_ids: set[str], stage: str) -> None:
        # how far a device being paired came, for the pairing to tell when it does not report
        for k in device_ids & self.pairing.keys():
            self.seen[k] = stage

    async def login(self, host: str, prodkey: str, device_id: str, port: int = PORT) -> str:
        # logs in on another broker as the device does, under its own id: the step that broker stops it at, "" when it lets it in
        ctx = await asyncio.get_running_loop().run_in_executor(None, device_context)
        stage, writer = "unreachable", None
        try:
            reader, writer = await asyncio.wait_for(asyncio.open_connection(host, port), LOGIN_S)
            stage = "tls"
            await asyncio.wait_for(writer.start_tls(ctx), LOGIN_S)
            # CONNECT with the user and the password a device derives from its id, answered by a return code
            stage = "login"
            writer.write(packet(0x10, text("MQTT") + bytes([4, 0xC2]) + struct.pack(">H", 60) + text(device_id) + text(device_id.lower()) + text(hashlib.md5(device_id.encode()).hexdigest()[8:24].upper())))
            if (await asyncio.wait_for(reader.readexactly(4), LOGIN_S))[3]:
                return stage
            # SUBSCRIBE to its own topics, granted or refused per filter
            stage = "subscribe"
            writer.write(packet(0x82, struct.pack(">H", 1) + text(f"iot/{prodkey or '+'}/{device_id}/#") + b"\0"))
            if (await asyncio.wait_for(reader.readexactly(5), LOGIN_S))[4] & 0x80:
                return stage
            writer.write(packet(0xE0, b""))
            return ""
        except (asyncio.IncompleteReadError, TimeoutError, OSError):
            return stage
        finally:
            if writer is not None:
                writer.close()

    async def _admit(self, ip: str) -> set[str] | None:
        # the device ids a connection from this address may use, or None: a stranger, admitted only for a new device id
        if keys := {d.device_key for d in self.driver.devices.values() if getattr(d, "ip", None) == ip}:
            return {k for k in keys if k}
        now = time.time()
        self.pairing = {k: t for k, t in self.pairing.items() if t > now}
        if self.pairing:
            return set(self.pairing)
        if (find := await self.driver.probe(self.driver.hass, ip)) and find["device_id"]:
            return {find["device_id"]}
        return None

    async def _accept(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        ip = (writer.get_extra_info("peername") or ("",))[0]
        conn = keys = None
        try:
            if (keys := await self._admit(ip)) is None:
                _LOGGER.debug("Zendure broker: %s is not known, admitted as a newcomer", ip)
            await writer.start_tls(self.ctx)
            conn = Connection(writer, ip, keys or set(), keys is None)
            while await self._packet(conn, reader):
                await writer.drain()
        except (asyncio.IncompleteReadError, ConnectionError, TimeoutError, ssl.SSLError, OSError) as err:
            _LOGGER.debug("Zendure broker: %s closed (%r)", ip, err)
            # closed before it was a connection: the encryption failed
            if conn is None:
                self._saw(keys or set(), "handshake")
        except Exception:
            _LOGGER.warning("Zendure broker: %s dropped", ip, exc_info=True)
        finally:
            writer.close()
            # the device's client is gone: its commands wait for the reconnect
            for d in self.driver.devices.values():
                if conn is not None and getattr(d, "mqtt", None) is conn:
                    d.mqtt = None

    async def _packet(self, conn: Connection, reader: asyncio.StreamReader) -> bool:
        # one packet: the fixed header, the length, the body; False ends the connection
        head = (await asyncio.wait_for(reader.readexactly(1), READ_TIMEOUT))[0]
        size = shift = 0
        while (b := (await asyncio.wait_for(reader.readexactly(1), READ_TIMEOUT))[0]) & 0x80:
            size, shift = size | (b & 0x7F) << shift, shift + 7
            if shift > 21:
                return False
        if (size := size | b << shift) > MAX_PACKET:
            _LOGGER.warning("Zendure broker: %s sent %d bytes in one packet", conn.ip, size)
            return False
        body = await asyncio.wait_for(reader.readexactly(size), READ_TIMEOUT)
        kind, flags = head >> 4, head & 0x0F
        match kind:
            case 1:  # CONNECT: protocol name, level, flags, keepalive, client id
                at = 2 + struct.unpack_from(">H", body)[0] + 4
                conn.client_id = body[at + 2:at + 2 + struct.unpack_from(">H", body, at)[0]].decode("utf-8", "replace")
                cipher = conn.writer.get_extra_info("cipher")
                # a newcomer speaks for the client id it connects with, if no device of the fleet has it: a known id stays bound to its own address
                if conn.newcomer:
                    if not conn.client_id or any(d.device_key == conn.client_id for d in self.driver.devices.values()):
                        _LOGGER.warning("Zendure broker: %s connected as %s, not a new device id, closed", conn.ip, conn.client_id)
                        self._saw({conn.client_id}, "refused")
                        return False
                    conn.keys = {conn.client_id}
                # the firmware connects with its deviceId as the client id: when this address is admitted for known ids, the client id must be one of them
                if conn.keys and conn.client_id and conn.client_id not in conn.keys:
                    _LOGGER.warning("Zendure broker: %s connected as %s, not an admitted device id, closed", conn.ip, conn.client_id)
                    self._saw({conn.client_id}, "refused")
                    return False
                conn.writer.write(packet(0x20, b"\0\0"))
                self._saw({conn.client_id}, "connected")
                _LOGGER.info("Zendure broker: %s connected as %s, %s", conn.ip, conn.client_id, cipher[0] if cipher else "?")
            case 3:  # PUBLISH, QoS 0 to 2
                at = 2 + struct.unpack_from(">H", body)[0]
                topic, qos = body[2:at].decode("utf-8", "replace"), flags >> 1 & 3
                if qos:
                    conn.writer.write(packet(0x40 if qos == 1 else 0x50, body[at:at + 2]))
                    at += 2
                self._message(conn, topic, body[at:])
            case 6:  # PUBREL of a QoS 2 publish
                conn.writer.write(packet(0x70, body[:2]))
            case 8:  # SUBSCRIBE: every filter granted at QoS 0, then the reporting kicked off
                conn.writer.write(packet(0x90, body[:2] + b"\0" * self._filters(body)))
                for d in self.driver.devices.values():
                    if d.device_key and d.device_key in conn.keys:
                        conn.publish(f"iot/{d.prodkey}/{d.device_key}/properties/read", json.dumps({"properties": ["getAll"]}))
            case 10:  # UNSUBSCRIBE
                conn.writer.write(packet(0xB0, body[:2]))
            case 12:  # PINGREQ
                conn.writer.write(packet(0xD0, b""))
            case 14:  # DISCONNECT
                return False
        return True

    @staticmethod
    def _filters(body: bytes) -> int:
        # the number of topic filters in a SUBSCRIBE, each a string and a QoS byte
        at, n = 2, 0
        while at < len(body):
            at, n = at + 2 + struct.unpack_from(">H", body, at)[0] + 1, n + 1
        return n

    def _message(self, conn: Connection, topic: str, data: bytes) -> None:
        # a device speaks only for itself: the device id in the topic must be one this connection was admitted for
        if len(parts := topic.split("/", 3)) < 4 or not data:
            return
        _, prodkey, deviceid, sub = parts
        if not conn.keys and not conn.newcomer:
            conn.keys = {deviceid}
        if deviceid not in conn.keys:
            _LOGGER.warning("Zendure broker: %s (%s) sent for %s, dropped", conn.ip, conn.client_id, deviceid)
            return
        payload_text = data.decode("utf-8", "replace")
        _LOGGER.debug("Zendure broker: %s %s, %d bytes", deviceid, sub, len(data))
        if self.driver.mqtt_log:
            self.driver.hass.async_add_executor_job(self.driver.log_raw, topic, masked(payload_text))
        try:
            payload = json.loads(payload_text)
        except ValueError:
            return
        if isinstance(payload, dict):
            self.driver._on_device_message(conn, ConnectionType.LOCAL, topic, prodkey, deviceid, sub, payload)
