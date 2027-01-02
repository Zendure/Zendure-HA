"""ZendureDevice: shared BLE transport for every Zendure device; the concrete class owns its own device loop."""

from __future__ import annotations

import asyncio
import json
import logging
import random
import re
import string
import time
from collections.abc import Callable
from contextlib import suppress
from enum import IntEnum
from typing import TYPE_CHECKING, Any

from bleak import BleakClient
from bleak_retry_connector import establish_connection
from homeassistant.components import bluetooth
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr

from ..const import DOMAIN
from ..log import EVENT, Counts
from ..sensor import HaSensor

if TYPE_CHECKING:
    from .driver import ZendureDriver


_LOGGER = logging.getLogger(__name__)

COMMAND_CHAR = "0000c304-0000-1000-8000-00805f9b34fb"
READ_CHAR = "0000c305-0000-1000-8000-00805f9b34fb"

# the BLE advertised name of a legacy/Hyper device starts with a per-product letter (from solarflow-bt-manager), not sn[0]
BLE_LETTER = {"hyper": "E", "hub1200": "P", "hub2000": "H", "aio": "R", "ace": "F"}

# the waits of the panel's provisioning: between the messages, for the switch to Wi-Fi, for the report on the broker, between its polls and between connect tries
PROVISION_STEP_S = 2.0
PROVISION_SWITCH_S = 25.0
PROVISION_DEADLINE_S = 90.0
PROVISION_POLL_S = 1.5
# why a pairing stopped, by the key the panel has its own text for: the first four from the login test on a configured broker, the rest from what was seen of the device
STOPPED = {
    "unreachable": "broker {broker} is not reachable on port 8883, the network was not sent",
    "tls": "broker {broker} refuses the encryption of the device (TLS or certificate), the network was not sent",
    "login": "broker {broker} refuses the login of the device: the user is missing or the password is wrong, the network was not sent",
    "subscribe": "broker {broker} lets the device log in but not onto its own topic (authorization), the network was not sent",
    "silent": "not on the broker or the network, check the Wi-Fi network and its password",
    "handshake": "reaches the broker, but the encryption fails",
    "refused": "reaches the broker, but is refused: the broker does not know this device on this address",
    "connected": "is connected to the broker, but does not report yet",
}
BLE_RETRY_S = 1.0

SECRET = re.compile(r'("(?:token|password|psw|pwd|passwd|wifiPsw)"\s*:\s*)"(?:[^"\\]|\\.)*"', re.I)


def masked(text: str) -> str:
    # tokens and passwords never reach the raw log
    return SECRET.sub(r'\1"***"', text)


def signed_convert(v) -> int:
    """Decode a 16-bit two's complement value."""
    v = int(v)
    return v - 65536 if v >= 32768 else v


def temp_convert(v) -> float:
    """Convert decikelvin to Celsius."""
    return round((float(v) - 2731) / 10, 1)


def deci_convert(v) -> float:
    """Convert a signed tenth to its unit."""
    return signed_convert(v) / 10.0


def centi_convert(v) -> float:
    """Convert a signed hundredth to its unit."""
    return signed_convert(v) / 100.0


class Command(IntEnum):
    TIMEOUT = 0
    POWER = 1
    WRITE = 2


class ConnectionType(IntEnum):
    OFFLINE = 0
    LOCAL = 1
    CLOUD = 2
    ZENSDK = 3
    BLE = 4


class ZendureDevice:
    """Zendure identity, HA registry entry and BLE transport; the concrete class runs EntityDevice.__init__ after this."""

    DIAGNOSTIC = HaSensor  # a reported property without a definition is shown as a diagnostic sensor, not dropped

    def __init__(self, hass: HomeAssistant, driver: ZendureDriver | None, subentry_id: str | None, name: str, data: dict[str, Any], model: str) -> None:
        self.driver = driver
        self.sn: str = data["sn"]
        self.prodkey: str = data.get("prodkey", "")
        self.device_key: str = data.get("device_id", "")  # the MQTT address, empty until a broker, cloud or BLE find fills it
        self.model = model
        self.ip: str | None = data.get("ip") or None
        self.blemac: str = data.get("blemac") or ""
        sn = self.sn
        if (model.lower().startswith("solarflow") or "smart" in model.lower()) and len(sn) >= 4:
            self.ble_name: str | None = f"Zen{sn[0]}{sn[2]}{sn[3]}_{sn[-1]}"  # SolarFlow and smart meters
        elif len(sn) >= 3:
            # legacy and Hyper advertise Zen<product letter><sn[2]>_<sn[-2:]>; the first letter is per product, not sn[0]
            letter = next((v for k, v in BLE_LETTER.items() if k in model.lower()), sn[0])
            self.ble_name = f"Zen{letter}{sn[2]}_{sn[-2:]}"
        else:
            self.ble_name = None
        self._msg_id: int = 100000
        self.counts = Counts()  # what this device was sent over the last 24 hours, for the diagnostics tab
        self.modules: dict[str, int] = {}  # firmware version per module, from the device's own firmware report
        self.esp_version = 0  # the zenSDK version (ESP32 module); 0 = zenSDK 2, which does not report it
        self._ble_client: BleakClient | None = None
        # the device's BLESPP greeting, which a connect waits for
        self._ble_spp = asyncio.Event()
        self._ble_id = ""  # the device id the device names over BLE, which opens the pairing window
        self._on_broker = asyncio.Event()  # the device reported on the local broker, which a provisioning waits for
        if driver is not None:
            # the registry entry carries what HA shows; the serial and the device key stay in the subentry
            dr.async_get(hass).async_get_or_create(config_entry_id=driver.entry_id, config_subentry_id=subentry_id, identifiers={(DOMAIN, self.sn)}, name=name, manufacturer=driver.manufacturer, model=model, model_id=self.prodkey or None, connections={(dr.CONNECTION_BLUETOOTH, self.blemac)} if self.blemac else None)

    def subentry_data(self) -> dict[str, Any]:
        return {"product": self.model, "sn": self.sn, "device_id": self.device_key, "prodkey": self.prodkey, "ip": self.ip or "", "blemac": self.blemac}

    def firmware_report(self, payload: dict) -> None:
        # the module versions the device runs; only zenSDK 3 lists its own ESP32 module
        self.modules = {str(m["module"]): int(m["version"]) for m in payload.get("modules") or [] if isinstance(m, dict) and "module" in m and "version" in m}
        self.esp_version = self.modules.get("ESP32", 0)

    def set_ip(self, ip: str) -> None:
        # the address the device is reached on; a new one is an event, and it is saved
        if ip != self.ip:
            EVENT.info("%s address: %s -> %s", self.title, self.ip or "none", ip)
        self.ip = ip
        self.config_changed()  # a no-op for the subentry when nothing changed

    def _ble_close(self) -> None:
        # the BLE link closed and forgotten, so the device's connection slot is free for the next attempt or another client
        if self._ble_client is not None:
            self.hass.async_create_task(self._ble_client.disconnect())
            self._ble_client = None

    async def _ble_connect(self, read: bool = True) -> bool:
        if self._ble_client and self._ble_client.is_connected:
            return True
        self._ble_client = None
        if not self.ble_name:
            return False
        try:
            if not self.blemac:
                # first contact: the discovery flow normally fills this, this is the fallback
                info = next((i for i in bluetooth.async_discovered_service_info(self.hass, True) if (i.name or "").startswith(self.ble_name)), None)
                if info is None:
                    _LOGGER.debug("BLE %s not found", self.ble_name)
                    return False
                self.blemac = info.address
                self.config_changed()
            if (device := bluetooth.async_ble_device_from_address(self.hass, self.blemac, True)) is None:
                _LOGGER.debug("BLE %s (%s) not reachable", self.ble_name, self.blemac)
                return False
            self._ble_client = await establish_connection(BleakClient, device, self.device_id)
            _LOGGER.debug("BLE connected to %s (%s)", self.ble_name, self.blemac)
            # the greeting, which the notify handler acks with a bare BLESPP_OK; a connect goes on without it after 10 s, as before
            self._ble_spp.clear()
            await self._ble_client.start_notify(READ_CHAR, self._ble_on_notify)
            with suppress(TimeoutError):
                await asyncio.wait_for(self._ble_spp.wait(), 10)
            if read:
                await self._ble_command({"properties": ["getAll"], "method": "read"})  # kicks off the continuous reporting
            return True
        except Exception:
            _LOGGER.debug("BLE connect failed for %s", self.device_id, exc_info=True)
            self._ble_close()
            return False

    async def _ble_command(self, command: dict, method: str | None = None) -> bool:
        if not self._ble_client or not self._ble_client.is_connected:
            _LOGGER.debug("BLE command not connected for %s", self.device_id)
            return False
        try:
            self._msg_id += 1
            if method is not None:
                command["method"] = method
            if "messageId" not in command:
                command["messageId"] = self._msg_id
                command["timestamp"] = int(time.time())
                command["deviceId"] = self.device_id
            _LOGGER.debug("BLE -> %s: %s", self.device_id, masked(json.dumps(command)))
            return await self._ble_write(command)
        except Exception:
            _LOGGER.debug("BLE command failed for %s", self.device_id)
            return False

    async def _ble_write(self, command: dict) -> bool:
        # the command written as it is; no log line receives it, so the network message's password and token never reach the log
        try:
            await self._ble_client.write_gatt_char(COMMAND_CHAR, json.dumps(command).encode(), response=False)
            self.counts.add("ble")
            return True
        except Exception:
            _LOGGER.debug("BLE command failed for %s", self.device_id)
            return False

    def _ble_on_notify(self, sender, data: bytearray) -> None:
        try:
            response = json.loads(data.decode())
        except (UnicodeDecodeError, json.JSONDecodeError):
            return
        if response.get("method") != "report":
            _LOGGER.debug("BLE <- %s: %s", self.device_id, masked(data.decode("utf-8", "ignore")))
        method = response.get("method")
        # the id the device names itself by, as the panel learns it
        if response.get("deviceId"):
            self._ble_id = str(response["deviceId"])
        if method == "BLESPP" and self._ble_client:
            # ack every BLESPP with a bare BLESPP_OK, exactly like the proven scripts: no messageId, timestamp or deviceId
            asyncio.get_running_loop().create_task(self._ble_client.write_gatt_char(COMMAND_CHAR, b'{"method": "BLESPP_OK"}', response=False))
            self._ble_spp.set()
        if method == "report":
            self.update_properties(response, time.time())  # telemetry is a continuous push, replies answer a request

    async def provision(self, ssid: str, password: str, step: Callable[[str, int], None]) -> None:
        """Move the device onto the broker over HA's Bluetooth and tell each step; the network and the token are never kept."""
        self._ble_id = ""
        token = "".join(random.choices(string.ascii_letters + string.digits, k=16))
        try:
            # connect, then the device info and the network with the broker, a step apart
            await self._ble_link(3, step)
            step("connected", 0)
            await asyncio.sleep(PROVISION_STEP_S)
            await self._ble_send({"messageId": 101, "method": "deviceInfo", "slaveSN": "jump", "timeZone": "GMT+08:00"})
            await asyncio.sleep(PROVISION_STEP_S)
            # a configured broker that does not let the device in stops the pairing here, before the device leaves where it is
            if self.driver.broker.server is None and (self._ble_id or self.device_key):
                step("login", 0)
            if await self.broker_login(self._ble_id or self.device_key):
                step("login_ok", 0)
            self._ble_pair()
            # the network message goes past the command log, which only names the device
            _LOGGER.debug("BLE -> %s: network message", self.device_id)
            if not await self._ble_write({"AM": 3, "homeId": 64847, "iotUrl": self.driver.broker_host, "messageId": 1002, "method": "token", "password": password, "ssid": ssid, "timeZone": "GMT+08:00", "token": token}):
                raise HomeAssistantError(f"{self.name}: not reachable over Bluetooth")
            await asyncio.sleep(PROVISION_STEP_S)
            # station switches it over; a device that is already gone from Bluetooth may be on its way to the network
            with suppress(HomeAssistantError):
                await self._ble_link(20, step)
                await self._ble_send({"messageId": 1003, "method": "station"})
            step("switch", int(PROVISION_SWITCH_S))
            # a device already on the broker reports until it switches over: only what comes after that counts
            if self._on_broker.is_set():
                await asyncio.sleep(PROVISION_SWITCH_S)
                self._on_broker.clear()
            elif await self._broker_report(PROVISION_SWITCH_S):
                return
            step("wait", int(PROVISION_DEADLINE_S))
            await self.arrived(ask=True)
        finally:
            self._ble_close()

    async def arrived(self, ask: bool = False) -> None:
        """Wait until the switched device reports on the broker or answers over Wi-Fi; ask: over Bluetooth for its id, until it named it."""
        deadline = time.time() + PROVISION_DEADLINE_S
        while time.time() < deadline:
            self._ble_pair()
            if self._ble_id:
                self._ble_close()
            elif ask and await self._ble_connect(read=False):
                await self._ble_command({"messageId": "1", "method": "getInfo", "timestamp": int(time.time() * 1000)})
            if await self._broker_report(PROVISION_POLL_S) or await self._wifi_answer():
                return
        raise self._stopped(self.driver.broker.seen.pop(self._ble_id or self.device_key, "silent"))

    async def broker_login(self, device_id: str) -> bool:
        """Log in on a configured broker as this device does, which stops the pairing when it is not let in; False: the own broker or no id, nothing tested."""
        if self.driver.broker.server is not None or not device_id:
            return False
        if stage := await self.driver.broker.login(self.driver.broker_host, self.prodkey, device_id):
            raise self._stopped(stage)
        return True

    def _stopped(self, key: str) -> Exception:
        # the error of a pairing that stopped, with the key of its text in the panel
        err = HomeAssistantError(f"{self.name}: {STOPPED[key].format(broker=self.driver.broker_host)}")
        err.key = key
        return err

    async def _wifi_answer(self) -> bool:
        # a zenSDK model answers with its own serial; without an answer mDNS is asked for its address, for the next round
        if self.ip and (find := await self.driver.probe(self.hass, self.ip)) and find["sn"] == self.sn:
            return True
        await self.driver.find_address(self)
        return False

    async def _broker_report(self, seconds: float) -> bool:
        # waits for a report of the device on the broker, True once it is there
        with suppress(TimeoutError):
            await asyncio.wait_for(self._on_broker.wait(), seconds)
        return self._on_broker.is_set()

    async def _ble_link(self, tries: int, step: Callable[[str, int], None]) -> None:
        # the panel's connect: a number of tries a second apart, without the reporting kick
        for attempt in range(1, tries + 1):
            if attempt > 1:
                step("retry", attempt)
            if await self._ble_connect(read=False):
                return
            await asyncio.sleep(BLE_RETRY_S)
        raise HomeAssistantError(f"{self.name}: not reachable over Bluetooth")

    async def _ble_send(self, command: dict) -> None:
        if not await self._ble_command(command):
            raise HomeAssistantError(f"{self.name}: not reachable over Bluetooth")

    def _ble_pair(self) -> None:
        # the own broker lets this device in from its new address for a while; a configured broker has no window
        if self.driver.broker.server is not None and (device_id := self._ble_id or self.device_key):
            self.driver.broker.pair(device_id)
