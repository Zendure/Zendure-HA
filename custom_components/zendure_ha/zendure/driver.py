"""ZendureDriver: connects to MQTT, discovers devices, routes telemetry."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import random
import ssl
import time
from collections.abc import Callable
from datetime import datetime
from logging.handlers import RotatingFileHandler
from types import SimpleNamespace
from typing import Any, NamedTuple

import paho.mqtt.client as mqtt
from aiohttp import ClientTimeout
from bleak import BleakClient
from bleak_retry_connector import establish_connection
from homeassistant.components import bluetooth, network, zeroconf
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from zeroconf import AddressResolver, IPVersion

from ..config import ConfigField
from ..const import DOMAIN
from ..device import DeviceState, DistributionDevice
from ..driver import Driver
from ..entity import EntityDevice
from ..log import EVENT
from .battery import ZendureBattery
from .broker import Connection, ZendureBroker, masked
from .device import COMMAND_CHAR, READ_CHAR, ConnectionType, ZendureDevice
from .smartmeter import ZendureSmartMeter
from .solarflow import ZendureHub, ZendureHyper, ZendureLegacy, ZendureSolarFlow

_LOGGER = logging.getLogger(__name__)

SF_HAKEY = "C*dafwArEOXK"
USER_ID = 38555  # the cloud sends this account id in its replies (captured 2026-08-24); the device seems to expect it

# the Zendure brokers only offer EMQX's stock RootCA: the chain is checked against it, the name not, the server cert carries none
CLOUD_PORT = 8883
CLOUD_TLS = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
CLOUD_TLS.check_hostname = False
CLOUD_TLS.load_verify_locations(cadata="""-----BEGIN CERTIFICATE-----
MIIDUTCCAjmgAwIBAgIJAPPYCjTmxdt/MA0GCSqGSIb3DQEBCwUAMD8xCzAJBgNV
BAYTAkNOMREwDwYDVQQIDAhoYW5nemhvdTEMMAoGA1UECgwDRU1RMQ8wDQYDVQQD
DAZSb290Q0EwHhcNMjAwNTA4MDgwNjUyWhcNMzAwNTA2MDgwNjUyWjA/MQswCQYD
VQQGEwJDTjERMA8GA1UECAwIaGFuZ3pob3UxDDAKBgNVBAoMA0VNUTEPMA0GA1UE
AwwGUm9vdENBMIIBIjANBgkqhkiG9w0BAQEFAAOCAQ8AMIIBCgKCAQEAzcgVLex1
EZ9ON64EX8v+wcSjzOZpiEOsAOuSXOEN3wb8FKUxCdsGrsJYB7a5VM/Jot25Mod2
juS3OBMg6r85k2TWjdxUoUs+HiUB/pP/ARaaW6VntpAEokpij/przWMPgJnBF3Ur
MjtbLayH9hGmpQrI5c2vmHQ2reRZnSFbY+2b8SXZ+3lZZgz9+BaQYWdQWfaUWEHZ
uDaNiViVO0OT8DRjCuiDp3yYDj3iLWbTA/gDL6Tf5XuHuEwcOQUrd+h0hyIphO8D
tsrsHZ14j4AWYLk1CPA6pq1HIUvEl2rANx2lVUNv+nt64K/Mr3RnVQd9s8bK+TXQ
KGHd2Lv/PALYuwIDAQABo1AwTjAdBgNVHQ4EFgQUGBmW+iDzxctWAWxmhgdlE8Pj
EbQwHwYDVR0jBBgwFoAUGBmW+iDzxctWAWxmhgdlE8PjEbQwDAYDVR0TBAUwAwEB
/zANBgkqhkiG9w0BAQsFAAOCAQEAGbhRUjpIred4cFAFJ7bbYD9hKu/yzWPWkMRa
ErlCKHmuYsYk+5d16JQhJaFy6MGXfLgo3KV2itl0d+OWNH0U9ULXcglTxy6+njo5
CFqdUBPwN1jxhzo9yteDMKF4+AHIxbvCAJa17qcwUKR5MKNvv09C6pvQDJLzid7y
E2dkgSuggik3oa0427KvctFf8uhOV94RvEDyqvT5+pgNYZ2Yfga9pD/jjpoHEUlo
88IGU8/wJCx3Ds2yc8+oBg/ynxG8f/HmCC1ET6EHHoe2jlo8FpU/SgGtghS1YL30
IWxNsPrUP+XsZpBJy/mvOhE5QXo6Y35zDqqj8tI7AGmAWu22jg==
-----END CERTIFICATE-----""")


class Product(NamedTuple):
    cls: type
    family: str  # names the device (family_<serial tail>)
    pwr_max: int = 0  # the two powers belong to a battery device; a smart meter has none
    pwr_min: int = 0
    prodkeys: tuple[str, ...] = ()  # the cloud and the BLE handshake name no product, only one of these keys
    wait: tuple[float, float] = (0.0, 0.0)  # s from a setpoint to the first movement while it runs, charging and delivering, LINE_AHEAD_S early; 0: not measured, the number meter_wait of the device counts
    cold: tuple[float, float] = (0.0, 0.0)  # s from the first setpoint after a standstill to the first power, charging and delivering, LINE_AHEAD_S early; 0: not measured, as while it runs
    cold_smart: float = 0.0  # the same with smartMode 1, for a model that starts quicker with it; 0: it does not
    speed: tuple[float, float, float, float] = (0.0, 0.0, 0.0, 0.0)  # W/s it moves while charging more, charging less, delivering more and delivering less; under 1 the share of the rest per second, for a model that fades out; 0: not measured, what the device learns
    mdns: str = ""  # the model part of the host name it answers to on mDNS, zendure-<this>-<serial>; empty: the model is not on mDNS


# one table for every product; the key is the product string the device reports over zenSDK, mDNS or MQTT
# the mDNS names are measured on the models at hand; a guessed one follows the measured pattern: the product string, on a Mix model with the plus as a dash
PRODUCTS: dict[str, Product] = {
    "solarflow2400ac": Product(ZendureSolarFlow, "SF2400AC", 2400, -2400, ("BC8B7F",), (0.9, 0.85), (4.6, 5.1), 0.8, (240.0, 58.0, 2000.0, 2000.0), mdns="solarFlow2400AC"),
    "solarflow2400ac+": Product(ZendureSolarFlow, "SF2400AC+", 2400, -2400, ("5fG27j",), (0.5, 0.5), (7.6, 5.6), 0.0, (235.0, 235.0, 235.0, 235.0), mdns="solarFlow2400AC+"),
    "solarflow2400pro": Product(ZendureSolarFlow, "SF2400Pro", 2400, -2400, ("2Qe7C9",), (0.6, 0.5), (3.8, 3.4), 0.0, (240.0, 240.0, 240.0, 240.0), mdns="solarFlow2400Pro"),
    "solarflow1600ac+": Product(ZendureSolarFlow, "SF1600AC+", 1600, -1600, ("65174u", "64174u"), (1.8, 0.9), (12.4, 10.9), 0.0, (60.0, 0.0, 0.48, 0.48), mdns="solarFlow1600AC+"),
    "solarflow800": Product(ZendureSolarFlow, "SF800", 800, -1000, ("a4ss5P", "b1nhmc", "n8sky9"), mdns="solarFlow800"),  # guessed
    "solarflow800pro": Product(ZendureSolarFlow, "SF800Pro", 800, -1000, ("R3mn8U",), (0.55, 0.5), (8.0, 7.7), 0.0, (70.0, 78.0, 70.0, 85.0), mdns="solarFlow800Pro"),
    "solarflow800pro2": Product(ZendureSolarFlow, "SF800Pro2", 800, -1000, ("nVyeqM",), mdns="solarFlow800Pro2"),  # guessed
    "solarflow800plus": Product(ZendureSolarFlow, "SF800Plus", 800, -800, ("8n77V3",), mdns="solarFlow800Plus"),  # guessed
    "solarflow4000mixac+": Product(ZendureSolarFlow, "SF4000MixAC+", 3600, -3600, ("gVVY0C", "1hJUS4",), (0.85, 0.7), (3.5, 3.8), speed=(500.0, 500.0, 500.0, 500.0), mdns="solarFlow4000MixAC-"),
    "solarflow4000mixpro": Product(ZendureSolarFlow, "SF4000MixPro", 3600, -3600, ("k50Hwq",), (0.95, 0.7), (0.8, 1.1), speed=(500.0, 500.0, 500.0, 500.0), mdns="solarFlow4000MixPro"),
    "solarflow3000mixac+": Product(ZendureSolarFlow, "SF3000MixAC+", 3000, -3000, ("g0wyvD",), mdns="solarFlow3000MixAC-"),  # guessed
    "solarflow3600max": Product(ZendureSolarFlow, "SF3600Max", 3600, -3600, ("X778J3",), mdns="solarFlow3600Max"),  # guessed
    "solarflow3680mixpro": Product(ZendureSolarFlow, "SF3680MixPro", 3600, -3600, ("XmJ71C",), mdns="solarFlow3680MixPro"),  # guessed
    "solarflow3680mixac+": Product(ZendureSolarFlow, "SF3680MixAC+", 3600, -3600, ("1v6Tyt",), mdns="solarFlow3680MixAC-"),  # guessed
    "hyper2000": Product(ZendureHyper, "Hyper2000", 1200, -1200, ("gDa3tb", "B3Dxda", "ja72u0")),
    "solarflowpro": Product(ZendureHyper, "Hyper2000", 1200, -1200),  # what a Hyper 2000 calls itself on the broker
    "hub1200": Product(ZendureHub, "Hub1200", 1200, 0, ("73bkTV",)),
    "hub2000": Product(ZendureHub, "Hub2000", 1200, 0, ("a8yh63",)),
    "aio2400": Product(ZendureLegacy, "AIO2400", 1200, 0, ("ywf7hv",)),
    "ace1500": Product(ZendureLegacy, "Ace1500", 800, -900, ("8bm93h",)),
    "smartmeter3ct": Product(ZendureSmartMeter, "Meter3CT", 0, 0, ("C3yT68", "14YyD8", "4XCTrG"), mdns="smartMeter3CT"),
    "smartmeter3ct-s": Product(ZendureSmartMeter, "Meter3CTS", 0, 0, ("Y6hVTw",), mdns="smartMeter3CT-S"),  # guessed
    "smartmeter1ct-s": Product(ZendureSmartMeter, "Meter1CTS", 0, 0, ("U3GKpV",), mdns="smartMeter1CT-S"),  # guessed
    "smartmeterp1": Product(ZendureSmartMeter, "MeterP1", 0, 0, ("Q331b1",), mdns="MeterReader"),
    "smartplug": Product(ZendureSmartMeter, "Plug", 0, 0, ("1dmCR8",), mdns="smartPlug"),  # guessed
    "smartct": Product(ZendureSmartMeter, "MeterCT", 0, 0, ("vV1wD7",), mdns="smartCT"),  # guessed
}
PRODKEYS: dict[str, str] = {key.lower(): product for product, row in PRODUCTS.items() for key in row.prodkeys}


def find_product(product: str) -> Product | None:
    # the product string is written differently per route ("SolarFlow 800 Pro" from the cloud, "solarFlow800Pro" locally)
    return PRODUCTS.get(product.lower().replace(" ", ""))


class ZendureDriver(Driver):
    """Connects to MQTT, discovers devices, routes telemetry; the coordinator turns its finds into subentries."""

    id = "zendure"  # the settings section and the subentry type of the devices
    manufacturer = "Zendure"
    LOGO = "zendure_ha"
    ZEROCONF = [{"type": "_http._tcp.local.", "name": "zendure-*"}, {"type": "_zendure._tcp.local.", "name": "zendure-*"}]
    BLUETOOTH = [{"local_name": "Zen*", "connectable": True}]
    CONFIG = [
        ConfigField("id", {"text": {}}, cast=str, is_key=True, readonly=True),
        ConfigField("broker_host", {"text": {}}, cast=str, required=False, readonly=True),  # where the devices are sent, shown; connect sets it
        ConfigField("apptoken", {"text": {"type": "password"}}, cast=str, required=False),
        # whether the connection works, or why not, shown; connect sets it
        ConfigField("status", {"select": {"options": [{"value": "connecting", "label": "Connecting"}, {"value": "listening", "label": "Listening"}, {"value": "port_taken", "label": "Port taken, switched to the broker there"}, {"value": "connected", "label": "Connected"}, {"value": "refused", "label": "Login refused"}, {"value": "disconnected", "label": "Disconnected"}, {"value": "unreachable", "label": "Unreachable"}]}}, cast=str, required=False, readonly=True),
        # the own broker or another one, and the raw log: expert settings
        ConfigField("mqtt_connection", {"select": {"options": [{"value": "internal", "label": "Internal"}, {"value": "external", "label": "External"}]}}, cast=str, required=False, expert=True, section_key="expert"),
        ConfigField("mqtt_host", {"text": {}}, cast=str, required=False, expert=True, section_key="expert", visible_when={"mqtt_connection": "external"}),
        ConfigField("mqtt_port", {"number": {"min": 1, "max": 65535, "mode": "box"}}, cast=int, required=False, expert=True, section_key="expert", visible_when={"mqtt_connection": "external"}),
        ConfigField("mqtt_user", {"text": {}}, cast=str, required=False, expert=True, section_key="expert", visible_when={"mqtt_connection": "external"}),
        ConfigField("mqtt_psw", {"text": {"type": "password"}}, cast=str, required=False, expert=True, section_key="expert", visible_when={"mqtt_connection": "external"}),
        ConfigField("mqtt_log", {"boolean": {}}, cast=bool, expert=True, section_key="expert"),
    ]
    ADD = [  # a device that is never found: its identity by hand, the addresses it is reached on
        ConfigField("sn", {"text": {}}, cast=str),
        ConfigField("product", {"text": {}}, cast=str),
        *(ConfigField(k, {"text": {}}, cast=str, required=False) for k in ("device_id", "prodkey", "ip", "blemac")),
    ]

    def __init__(self, hass, entry_id: str, all_devices: list[EntityDevice], distribution) -> None:
        super().__init__(hass, entry_id, all_devices, distribution)
        self._ips: dict[str, str] = {}  # serial or MQTT address -> ip from mDNS, for a device that is not built yet
        self._mqtt_clients: dict[ConnectionType, mqtt.Client] = {}
        self._mqtt_log = logging.getLogger(f"{DOMAIN}.mqtt")  # raw payload log; the file is opened on first use
        self.mqtt_log = False  # write every raw MQTT payload to the raw MQTT log
        self._ble_probed: set[str] = set()  # addresses asked over Bluetooth who they are; once per run
        self.broker = ZendureBroker(self)  # the own broker, used when no other broker is configured

        self.mqtt_connection = ""  # internal: the own broker, external: the one in mqtt_host; empty until connect reads it from an older setting
        self.status = ""  # one of the status options: whether the connection works, or why not; set by connect and the MQTT callbacks
        self.on_save: Callable | None = None  # awaited with the driver after connect changed its settings itself; the coordinator stores them
        self.apptoken: str = ""
        self.cloud_url: str = ""
        self.mqtt_host: str = ""
        self.mqtt_port: int = 1883
        self.mqtt_user: str = ""
        self.mqtt_psw: str = ""
        self.local_ip = "127.0.0.1"  # HA's own LAN address: the devices reach the own broker there
        self.broker_host = ""  # the broker a device is sent to: the configured one, else HA itself
        self.on_connect: Callable | None = None  # awaited with the driver in connect once the addresses are known, before the broker answers a registration
        self.on_unload: Callable | None = None  # called with the driver in unload
        self.on_message: Callable | None = None  # called with the driver after the shared handling of a message of a known device
        self.on_register: Callable | None = None  # called with the driver after the register reply on the local connection
        self.register_params: dict[str, Any] = {}  # extra params that ride along in the register reply

    async def _lan_address(self) -> tuple[str, int]:
        # HA's address and HTTP port as HA knows them; before http is up, the source address of the host
        api = getattr(getattr(self.hass, "config", None), "api", None)
        if (ip := getattr(api, "local_ip", None)) is None:
            try:
                ip = await network.async_get_source_ip(self.hass)
            except Exception:  # no network component (tests)
                ip = "127.0.0.1"
        return str(ip), getattr(api, "port", None) or 8123

    async def connect(self) -> None:
        """Connect to the broker: the own one on HA's address, or a configured one."""

        # disconnect first
        await self.unload()

        # an older setting has no choice yet: a configured broker stays external, else the own one; the outcome follows
        self.mqtt_connection = self.mqtt_connection or ("external" if self.mqtt_host else "internal")
        self.status = "connecting"

        # the addresses the devices get: the broker in the platform config and at pairing
        self.local_ip = (await self._lan_address())[0]
        self.broker_host = self.mqtt_host if self.mqtt_connection == "external" else self.local_ip

        # what the extras prepare is in place before the first registration is answered
        if self.on_connect is not None:
            await self.on_connect(self)

        # internal: the integration is the broker on its own LAN address; a taken port switches to the broker that holds it there, and that is stored
        if self.mqtt_connection == "internal":
            if await self.broker.start(self.local_ip):
                self.status = "listening"
            else:
                self.status = "port_taken"
                self.mqtt_connection, self.mqtt_host = "external", self.local_ip
                if self.on_save is not None:
                    await self.on_save(self)
        # external: the configured broker
        if self.mqtt_connection == "external":
            self._add_mqtt_client(ConnectionType.LOCAL, self.mqtt_host, self.mqtt_port, self.mqtt_user, self.mqtt_psw)

        if not self.apptoken:
            return
        try:
            base64_url = base64.b64decode(self.apptoken).decode("utf-8")
            api_url, app_key = base64_url.rsplit(".", 1)
            timestamp = int(time.time())
            nonce = str(random.randint(10000, 99999))
            sign_params = {"appKey": app_key, "timestamp": timestamp, "nonce": nonce}
            body_str = "".join(f"{k}{v}" for k, v in sorted(sign_params.items()))
            sign = hashlib.sha1(f"{SF_HAKEY}{body_str}{SF_HAKEY}".encode()).hexdigest().upper()

            headers = {"Content-Type": "application/json", "timestamp": str(timestamp), "nonce": nonce, "clientid": "zenHa", "sign": sign}
            session = async_get_clientsession(self.hass)  # HA's shared session, never closed here
            async with session.post(f"{api_url}/api/ha/deviceList", json={"appKey": app_key}, headers=headers, timeout=ClientTimeout(total=10)) as resp:
                data = await resp.json()

            code = data.get("code")
            if code != 200 or not data.get("success"):
                _LOGGER.warning("Cloud: apikey %s... rejected, code=%s msg=%s", self.apptoken[:10], code, data.get("msg", ""))
                return
            result = data["data"]
            device_list = result.get("deviceList", []) or []
            _LOGGER.info("Cloud: %d device(s), code=%s", len(device_list), code)
            for dev in device_list:
                if dev_id := dev.get("deviceKey", ""):
                    self.discover(dev.get("snNumber", ""), dev.get("product", ""), dev_id, dev.get("productKey", ""), dev.get("ip", "") or "")

            # setup MQTT
            mqtt_cfg = result.get("mqtt", {})
            if mqtt_cfg and mqtt_cfg.get("url"):
                # the API hands out the plain port; the same broker speaks TLS on CLOUD_PORT
                self.cloud_url = mqtt_cfg["url"].split(":")[0]
                self._add_mqtt_client(ConnectionType.CLOUD, self.cloud_url, CLOUD_PORT, mqtt_cfg.get("username", ""), mqtt_cfg.get("password", ""), mqtt_cfg.get("clientId"))
        except Exception as err:
            _LOGGER.warning("Cloud API failed for key %s... (%s)", self.apptoken[:10], err)

    async def unload(self) -> None:
        """Disconnect all MQTT clients."""
        clients = list(self._mqtt_clients.values())
        for client in clients:
            client.disconnect()
        for client in clients:
            # loop_stop joins the paho thread; off the event loop, or a paho callback blocking on run_coroutine_threadsafe deadlocks HA
            await asyncio.get_running_loop().run_in_executor(None, client.loop_stop)
        self._mqtt_clients.clear()
        self.broker.close()
        ZendureBattery._registry.clear()  # class-level registry must not hand out stale instances after a reload
        if self.on_unload is not None:
            self.on_unload(self)

    def discover(self, sn: str, product: str, device_id: str = "", prodkey: str = "", ip: str = "", blemac: str = "", allow_control: bool = True) -> None:
        # a device the cloud, the broker, mDNS or Bluetooth told us about; the coordinator turns it into a subentry, which comes back through init_device
        # without a serial there is nothing to identify: a meter reader reports the meter it reads, not itself; a device known on either serial is no newcomer
        if self.on_discovered is None or not sn or self.device_by_serial(sn) is not None:
            return
        product = product if find_product(product) else PRODKEYS.get(prodkey.lower(), product)  # the cloud hands over a product key, never a product; a meter calls itself meter
        if not (row := find_product(product)):
            _LOGGER.warning("Zendure: skipping %s: unknown product %s", sn, product)
            return
        EVENT.info("Found Zendure device: %s", product)  # a newcomer has no name yet, and its serial stays out of the events
        ip = ip or self._ips.pop(sn, "") or self._ips.pop(device_id, "")  # an address mDNS saw before the cloud or the broker named the device
        # a newcomer on the own broker only reports until the user lets the fleet steer it
        self.on_discovered({"sn": sn, "product": product, "device_id": device_id, "prodkey": prodkey, "ip": ip, "blemac": blemac, **({} if allow_control else {"allow_control": False}), "family": row.family})

    @classmethod
    def product_row(cls, data: dict[str, Any]) -> Product | None:
        return find_product(str(data.get("product", "")))  # the product string differs per route

    def build_device(self, subentry_id: str, name: str, data: dict[str, Any], row: Product) -> EntityDevice:
        # an address mDNS saw before the device was built; the coordinator writes it to the subentry right after the build
        if not data.get("ip") and (ip := self._ips.pop(data["sn"], None) or self._ips.pop(data.get("device_id", ""), None)):
            data = {**data, "ip": ip}
        powers = (row.pwr_max, row.pwr_min) if issubclass(row.cls, DistributionDevice) else ()
        device = row.cls(self.hass, self, subentry_id, name, data, data["product"], *powers)
        device.family = row.family
        if any(row.wait):
            device.reacts(row.wait, row.cold, row.cold_smart, row.speed)
        return device

    def device_by_serial(self, sn: str) -> EntityDevice | None:
        # a device on either of its serials: its own, or the second one a meter announces on mDNS (the serial of its reader)
        if not sn:
            return None
        return self.devices.get(sn) or next((d for d in self.devices.values() if getattr(d, "reader_sn", "") == sn), None)

    @classmethod
    def match_zeroconf(cls, info: Any) -> dict[str, Any] | None:
        # the hostname is zendure-{productModel}-{sn}; the serial links the find to a device, the ip is what we learn
        parts = str(info.name).split("._")[0].split("-")
        if len(parts) < 3 or parts[0].lower() != "zendure":
            return None
        return {"sn": parts[-1], "model": "-".join(parts[1:-1]), "ip": str(info.host)}

    @staticmethod
    def own_serial(find: dict[str, Any], host: dict[str, Any]) -> None:
        # no serial in the report: a device that names a known product on mDNS (a 3CT) has the mDNS serial as its own
        if not find["sn"] and find_product(host["model"]):
            find.update(sn=host["sn"], product=find["product"] or host["model"])

    @classmethod
    async def first_find(cls, hass: Any, info: Any) -> dict[str, Any] | None:
        # before the entry exists: a Bluetooth advertisement is asked over Bluetooth, an mDNS find over its local API
        if hasattr(info, "address"):
            return await cls.probe_ble(hass, str(info.address))
        if (match := cls.match_zeroconf(info)) is None:
            return None
        if (find := await cls.probe(hass, match["ip"])) is not None:
            cls.own_serial(find, match)
        return find

    def bluetooth_found(self, info: Any, _change: Any) -> None:
        # HA's callback for a Zen* advertisement: one of our devices learns its address; a stranger is asked who it is, once
        if (device := self.match_bluetooth(info)) is not None:
            device.blemac = str(info.address)
            device.config_changed()
        elif (address := str(info.address)) not in self._ble_probed and not any(getattr(d, "blemac", "") == address for d in self.devices.values()):
            self._ble_probed.add(address)
            self.hass.async_create_task(self._bluetooth_found(address))

    async def _bluetooth_found(self, address: str) -> None:
        if (find := await self.probe_ble(self.hass, address)) is not None:
            self.discover(find["sn"], find.get("product", ""), find["device_id"], find["prodkey"], blemac=address)

    @classmethod
    async def probe_ble(cls, hass: Any, address: str) -> dict[str, Any] | None:
        # the start of the provisioning handshake and nothing more: connect, ack the BLESPP, and read the identity the device sends
        try:
            device = bluetooth.async_ble_device_from_address(hass, address, True)
        except Exception as err:  # no bluetooth stack in this HA
            _LOGGER.debug("Zendure BLE probe of %s: %s", address, err)
            device = None
        if device is None:
            return None
        replies: asyncio.Queue[dict] = asyncio.Queue()

        def on_notify(_sender: Any, data: bytearray) -> None:
            try:
                replies.put_nowait(json.loads(data.decode()))
            except (UnicodeDecodeError, json.JSONDecodeError):
                pass

        found: dict[str, Any] = {}
        client = None
        try:
            client = await establish_connection(BleakClient, device, address)
            await client.start_notify(READ_CHAR, on_notify)
            async with asyncio.timeout(10):
                while len(found) < 3:
                    message = await replies.get()
                    if message.get("method") == "BLESPP":
                        await client.write_gatt_char(COMMAND_CHAR, b'{"method": "BLESPP_OK"}', response=False)
                    for source in (message, message.get("properties") or {}):
                        found.update({key: str(source[key]) for key in ("productKey", "sn", "deviceId") if source.get(key)})
        except Exception as err:  # a timeout too: the device did not hand over its identity
            _LOGGER.debug("Zendure BLE probe of %s: %s", address, err)
        finally:
            if client is not None:
                await client.disconnect()
        if len(found) < 3:
            _LOGGER.warning("Zendure BLE probe of %s: no identity in the handshake, got %s", address, sorted(found))
            return None
        return {"prodkey": found["productKey"], "product": PRODKEYS.get(found["productKey"].lower(), ""), "device_id": found["deviceId"], "sn": found["sn"], "blemac": address}

    async def zeroconf_found(self, name: str, ip: str, _properties: dict | None = None) -> None:
        # the serial in the mDNS name is the device's own, or on a meter reader the second serial of the meter it reads: both point to the same device
        if not name.lower().startswith("zendure-"):
            return  # _http._tcp carries every web server on the network
        host = self.match_zeroconf(SimpleNamespace(name=name, host=ip))
        # a known device follows its address on either serial, also when its local API does not answer; a device on LAN and Wi-Fi announces both
        if host is not None and (d := self.device_by_serial(host["sn"])) is not None:
            # the device says itself where it is: its cabled address when the cable has one, else the one it answers on; that replaces a working address too
            if (info := await self.device_info(ip)) is not None and info["sn"] == d.sn:
                d.set_ip(info["ethIp"] if info.get("ethGotIp") and info.get("ethIp") else info.get("ip") or ip)
            # a model without that call follows the announcement; where another serial answers, a working address stays
            elif info is None or d.connection != ConnectionType.ZENSDK:
                d.set_ip(ip)
            return
        if not (find := await self.probe(self.hass, ip)) or not (find["sn"] or find["device_id"]):
            if host is None:
                return
            find = {"prodkey": "", "device_id": "", "sn": host["sn"], "product": host["model"], "ip": ip}
        elif host is not None:
            # still no serial after that: a meter reader, the mDNS serial is its meter's second one
            self.own_serial(find, host)
            if not find["sn"]:
                find["reader_sn"] = host["sn"]
        # a device we know follows its address; one that is not built yet gets it when it is
        for d in self.devices.values():
            if d.sn == find["sn"] or (find["device_id"] and d.device_key == find["device_id"]):
                if (reader := find.get("reader_sn")) and getattr(d, "reader_sn", "") != reader:
                    d.reader_sn = reader
                d.set_ip(ip)
                return
        self._ips[find["sn"] or find["device_id"]] = ip
        # an address without a product key: the cloud brings its reports only on a topic that names the address
        if find["device_id"] and not find["prodkey"] and (client := self._mqtt_clients.get(ConnectionType.CLOUD)) is not None:
            self._subscribe_meter(client, find["device_id"])
        self.discover(find["sn"], find["product"], find["device_id"], find["prodkey"], ip)

    def _subscribe_meter(self, client: Any, device_id: str) -> None:
        # the cloud broker refuses a wildcard for the prodkey, so every meter prodkey gets its own subscription
        for key in [key for row in PRODUCTS.values() if row.cls is ZendureSmartMeter for key in row.prodkeys]:
            client.subscribe(f"/{key}/{device_id}/#")

    async def find_address(self, d: Any) -> None:
        # a device that is no longer at its address is asked for on mDNS by its host name; the answer goes the way of an announcement
        if (row := find_product(d.model or "")) is None or not row.mdns:
            return
        name = f"zendure-{row.mdns}-{getattr(d, 'reader_sn', '') or d.sn}"
        try:
            resolver = AddressResolver(f"{name}.local.")
            if await resolver.async_request((await zeroconf.async_get_async_instance(self.hass)).zeroconf, 3000) and (addresses := resolver.parsed_addresses(IPVersion.V4Only)):
                await self.zeroconf_found(name, addresses[0])
        except Exception as err:
            _LOGGER.debug("Zendure mDNS question for %s failed: %s", name, err)

    async def device_info(self, ip: str) -> dict[str, Any] | None:
        # what the device at this address says about itself: its serial, its address and, on a model with a LAN port, the cabled one; not every model knows the call
        try:
            session = async_get_clientsession(self.hass)
            async with session.post(f"http://{ip}/rpc", json={"method": "Device.GetInfo"}, timeout=ClientTimeout(total=4)) as response:
                info = await response.json(content_type=None)
                return info if response.status == 200 and info.get("sn") else None
        except Exception as err:
            _LOGGER.debug("Zendure info of %s failed: %s", ip, err)
            return None

    @classmethod
    async def probe(cls, hass: Any, ip: str) -> dict[str, Any] | None:
        # the zenSDK report identifies the device: a SolarFlow gives sn and product, a meter reader the deviceId of its meter
        try:
            session = async_get_clientsession(hass)
            async with session.get(f"http://{ip}/properties/report", timeout=ClientTimeout(total=4)) as response:
                report = await response.json(content_type=None)
        except Exception as err:
            _LOGGER.debug("Zendure probe of %s failed: %s", ip, err)
            return None
        return {"prodkey": str(report.get("productKey") or ""), "device_id": str(report.get("deviceId") or ""), "sn": str(report.get("sn") or ""), "product": str(report.get("product") or ""), "ip": ip}

    def match_bluetooth(self, info: Any) -> EntityDevice | None:
        # identify by the serial tail in the manufacturer data (authoritative, like the vendor app); the derived BLE name is only a fallback when there is none, since that name is wrong when a serial does not start with the product letter
        tails = [m.decode("utf-8", "ignore")[:-1] for m in (getattr(info, "manufacturer_data", None) or {}).values() if m and len(m) > 1]
        for d in self.devices.values():
            if tails:
                if any(t and d.sn.endswith(t) for t in tails):
                    return d
            elif d.ble_name and (info.name or "").startswith(d.ble_name):
                return d
        return None

    def _add_mqtt_client(self, conn: ConnectionType, host: str, port: int, username: str, password: str, client_id: str | None = None) -> None:
        if conn in self._mqtt_clients:
            return  # already connected; a config-save reload must not stack a second client
        try:
            client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id, userdata=conn)
            client.on_connect = self._on_mqtt_connect
            client.on_disconnect = self._on_mqtt_disconnect
            client.on_message = self._on_mqtt_message
            client.on_connect_fail = self._on_mqtt_connect_fail
            client.username_pw_set(username, password)
            # the cloud broker only over TLS
            if conn == ConnectionType.CLOUD:
                client.tls_set_context(CLOUD_TLS)
            client.connect_async(host, port)
            client.loop_start()
            self._mqtt_clients[conn] = client
            _LOGGER.info("MQTT connecting to %s:%s", host, port)
        except (ConnectionRefusedError, OSError, ValueError):
            _LOGGER.warning("MQTT connection failed to %s:%s", host, port)
            # the configured broker shows it is not reached; an empty host is a ValueError
            if conn == ConnectionType.LOCAL:
                self.status = "unreachable"

    def _on_mqtt_connect(self, client: Any, userdata: Any, _flags: Any, rc: Any, _props: Any) -> None:
        # a broker that refused us gets no subscriptions or requests: say why, and the configured broker shows it
        if rc.is_failure:
            _LOGGER.warning("MQTT [%s] refused: %s", userdata, rc)
            if userdata == ConnectionType.LOCAL:
                self.status = "refused"
            return
        EVENT.info("MQTT [%s] connected", userdata)
        # the configured broker shows it let us in; a plain attribute, set on paho's thread
        if userdata == ConnectionType.LOCAL:
            self.status = "connected"
            client.subscribe("/#")  # local broker: everything, discovery needs it
        # the mDNS addresses without a device yet; a waiting serial gets meter subscriptions that match nothing
        if userdata != ConnectionType.LOCAL:
            for key in list(self._ips):
                self._subscribe_meter(client, key)
        for d in list(self.devices.values()):
            # without an MQTT address there is no topic to talk to; that device is steered over zenSDK
            if not d.device_key:
                continue
            if userdata != ConnectionType.LOCAL:
                client.subscribe(f"/{d.prodkey}/{d.device_key}/#")  # the cloud broker refuses a wildcard for the prodkey
            # kick off the reporting, the same read BLE sends right after connecting
            client.publish(f"iot/{d.prodkey}/{d.device_key}/properties/read", json.dumps({"properties": ["getAll"]}))

    def _on_mqtt_disconnect(self, client: Any, userdata: Any, _flags: Any, rc: Any, _props: Any) -> None:
        # a dropped connection is warned with its reason; the one unload asks for stays at INFO
        (_LOGGER.warning if rc.is_failure else EVENT.info)("MQTT [%s] disconnected, rc=%s", userdata, rc)
        # the configured broker shows the connection is gone; a refusal stays, paho disconnects right after it
        if userdata == ConnectionType.LOCAL and self.status != "refused":
            self.status = "disconnected"

    def _on_mqtt_connect_fail(self, client: Any, userdata: Any) -> None:
        # paho's thread could not reach the configured broker; it retries on its own, so the warning comes once per outage
        if userdata == ConnectionType.LOCAL:
            if self.status != "unreachable":
                _LOGGER.warning("MQTT connection failed to %s:%s", self.mqtt_host, self.mqtt_port)
            self.status = "unreachable"

    def _on_mqtt_message(self, client: Any, userdata: Any, msg: Any) -> None:
        """Paho callback on its own network thread: hop onto the HA event loop, where all downstream work must run."""
        try:
            if not msg.payload:
                return  # empty

            if self.mqtt_log:
                self.log_raw(msg.topic, masked(msg.payload.decode("utf-8", "ignore")))

            _, prodkey, deviceid, topic = msg.topic.split("/", 3)
            payload = json.loads(msg.payload.decode("utf-8", "ignore"))
            # the device side on the event loop, where all downstream work must run
            self.hass.loop.call_soon_threadsafe(self._on_device_message, client, userdata, msg.topic, prodkey, deviceid, topic, payload)

        except RuntimeError:
            pass  # loop closed during shutdown, drop the message
        except Exception as ex:
            _LOGGER.warning("MQTT message %s: %s", msg.topic, ex)

    def log_raw(self, topic: str, payload: str) -> None:
        # one raw payload in the raw MQTT log; called off the event loop (paho thread or executor), so the file never blocks it
        if not self._mqtt_log.handlers:
            handler = RotatingFileHandler(self.hass.config.path(f"{DOMAIN}_mqtt.jsonl"), maxBytes=20_000_000, backupCount=3)
            handler.setFormatter(logging.Formatter("%(message)s"))
            self._mqtt_log.addHandler(handler)
            self._mqtt_log.setLevel(logging.INFO)
            self._mqtt_log.propagate = False
        self._mqtt_log.info(json.dumps({"t": time.time(), "topic": topic, "payload": payload}))

    def _on_device_message(self, client: Any, userdata: Any, msg_topic: str, prodkey: str, deviceid: str, topic: str, payload: dict) -> None:
        """A broker message on the event loop: the device it belongs to handles it, an unknown one is discovered."""
        try:
            # a registration is answered for every device, also one not known yet
            if topic == "register":
                self._register_reply(client, userdata, msg_topic, payload)
                payload = {"deviceSn": (payload.get("params") or {}).get("deviceSn")}  # its serial, for the discovery below
            if (d := next((d for d in self.devices.values() if d.device_key == deviceid), None)) is not None:
                # a device on zenSDK stays there: the broker still brings its reports, the commands go over HTTP;
                # otherwise the client that brought the report sends the commands, also after a reconnect made a new one.
                # The client is kept either way: the broker messages (dev/debug, fetchHems, firmware) use it
                d.mqtt = client
                if userdata == ConnectionType.LOCAL:
                    d._on_broker.set()
                if d.connection != ConnectionType.ZENSDK:
                    d.connection = userdata
                # a device without an address is bound to the one it connected from on the own broker
                if isinstance(client, Connection) and not d.ip:
                    d.set_ip(client.ip)

                match topic:
                    case "properties/report" | "properties/read/reply":
                        d.update_properties(payload, time.time())

                    case "properties/energy":
                        # the 1.5 s report of a device with a hemsId: its two powers under the names of the full report
                        p = payload.get("properties") or {}
                        d.update_properties({"properties": {k: p[s] for s, k in (("chargePower", "gridInputPower"), ("outputPower", "outputHomePower")) if s in p}}, time.time())

                    case "firmware/report":
                        d.firmware_report(payload)

                    case "function/invoke/reply":
                        if isinstance(d, ZendureSolarFlow) and payload.get("messageId") == d._msg_id:
                            d._msg_update = time.time()
                            d.set_state(DeviceState.CONFIRM)

                    case "time-sync":
                        z = datetime.now().astimezone().strftime("%z")
                        reply = json.dumps({"zoneOffset": f"{z[:3]}:{z[3:]}", "timestamp": int(time.time()), "userId": USER_ID, "messageId": payload.get("messageId", "none")})
                        client.publish(f"iot{msg_topic}/reply", reply)
                # the extras handle more topics of the device
                if self.on_message is not None:
                    self.on_message(self, d, client, prodkey, deviceid, topic, payload)
            else:
                if sn := payload.get("log", {}).get("sn") or payload.get("slaveSN") or payload.get("properties", {}).get("slaveSn") or payload.get("deviceSn"):
                    if (known := self.devices.get(sn)) is None:
                        self.discover(sn, str(payload.get("product", "")), deviceid, prodkey, allow_control=not getattr(client, "newcomer", False))
                    # a newcomer never takes over the MQTT address of a device the fleet knows
                    elif known.device_key != deviceid and not getattr(client, "newcomer", False):
                        # the topic carries the MQTT address; a device that came from mDNS learns it here
                        known.device_key = deviceid
                        known.prodkey = prodkey
                        known.config_changed()
        except Exception as ex:
            _LOGGER.warning("MQTT message %s: %s", msg_topic, ex)

    def _register_reply(self, client: Any, userdata: Any, msg_topic: str, payload: dict) -> None:
        # zenSDK 3 rejects a reply without params; extra params ride along in them
        _LOGGER.info("Register on %s", msg_topic)
        if userdata != ConnectionType.LOCAL:
            return
        token = (payload.get("params") or {}).get("token")
        reply = {"token": token, "result": 0, "params": {"result": 0, "token": token, **self.register_params, "userId": USER_ID}}
        client.publish(f"iot{msg_topic}/replay", json.dumps(reply))  # no retain: a retained replay reboot-loops the device
        # the extras publish to the same device after the reply
        if self.on_register is not None:
            self.on_register(self, client, msg_topic)
