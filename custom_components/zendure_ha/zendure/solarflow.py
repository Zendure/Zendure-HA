"""ZendureSolarFlow: Zendure battery device with MQTT/HTTP/BLE control."""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections import deque
from datetime import timedelta
from typing import TYPE_CHECKING, Any

import numpy as np
import paho.mqtt.client as mqtt
from aiohttp import ClientError, ClientTimeout
from homeassistant.components import persistent_notification
from homeassistant.components.number import NumberMode
from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.statistics import statistics_during_period
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.util import dt as dt_util

from ..binary_sensor import HaBinarySensor
from ..config import FLEET, IDENTITY, ConfigField
from ..const import DOMAIN, PANEL_TITLE, DistributionMode, PhaseModi
from ..device import DeviceState, DistributionDevice, ProfileCharge, ProfileDischarge
from ..entity import HaEntity
from ..log import EVENT
from ..number import HaNumber
from ..select import HaSelect
from ..sensor import HaSensor
from ..switch import HaSwitch
from .battery import ZendureBattery, has_internal_pack, named_type
from .device import Command, ConnectionType, ZendureDevice, centi_convert, temp_convert

if TYPE_CHECKING:
    from .driver import ZendureDriver


_LOGGER = logging.getLogger(__name__)

HTTP_HEADER = {"content-type": "application/json; charset=UTF-8"}
HTTP_TIMEOUT = ClientTimeout(total=1)
OFFLINE_TIMEOUT = 2400.0  # some devices report in bursts with more than a minute of silence in between
STREAM_TIMEOUT = 180.0  # zenSDK is polled every 2 s and BLE pushes continuously: this long without a report is a lost device, not a burst
BLE_REPORT_S = 2  # s a device gets to report over BLE after it is asked
OFFLINE_POLLS = 5  # failed zenSDK rounds in a row before the device counts as offline
POLL_S = 2  # s between two zenSDK readings, also after a failed one
POLL_FAST_S = 0.25  # s between two while the power moves to a new setpoint; the first one after a command is skipped, no battery moves that soon
READ_FAST_S = 1  # s between two on the broker while the power moves: a Hyper renews its measured power once a second
POLL_FAST_MAX_S = 15  # s: a battery that passes its solar on may never reach the setpoint
METER_S = 1.0  # s of battery power one meter message covers: the second before it arrives
LINE_STEP_S = 0.1  # s between two points of the calculated power
LINE_KEEP_S = 4.0  # s of calculated power that is kept, and the longest gap that is filled in; covers the largest meter age and the second before it
LINE_AHEAD_S = 1.0  # s the reaction times are set early, so the measured meter age stays above 0 with a quick meter; the calculated power runs that much ahead of the device
COLD_S = 15.0  # s at 0 W after which a start is a cold one
SMART_HOLD_S = 1200  # s smartMode stays 1 after a stop, so a start within it is a quick one
RAMP_W_S = 240.0  # W/s a battery moves to a new setpoint until it has measured its own (SF2400, 24-12-2026)
RAMP_WAIT_S = 1.35  # s between sending a setpoint and the first movement on the meter, until set for the device (SF2400, 24-12-2026)
RAMP_LIMITS = ((30.0, 2000.0), (0.3, 4.0))  # what a measured rate (W/s) and a set wait (s) are kept within
RAMP_LEARN = 0.2  # share of a new measurement in the learned rate
RAMP_JUMP_W = 100  # W: a jump from rest of at least this size is measured
RAMP_MOVED_W = 15  # W away from where it started: the device has begun to move
CALIBRATE_DAYS = 30  # days after the last 100 % at which the device calibrates its pack

# the smartMode a fleet mode wants with the off-grid socket on, per sign of the setpoint (charging, 0 W, delivering): 1 feeds the socket from the battery, 0 runs it through the grid side, None writes nothing
SMART_MODE: dict[DistributionMode, tuple[int | None, int | None, int | None]] = {DistributionMode.OFF: (None, None, None), DistributionMode.MANUAL: (0, None, 1), DistributionMode.SMART: (1, 1, 1), DistributionMode.SMART_DISCHARGING: (1, 1, 1), DistributionMode.SMART_CHARGING: (0, 0, 0), DistributionMode.STORE_SOLAR: (0, 0, 0), DistributionMode.INDIVIDUAL: (0, None, 1), DistributionMode.SMART_PASSTHROUGH: (1, 1, 1)}


def _limits(watts: int) -> dict:
    # the zenSDK/BLE setpoint: the limits written straight to the device; acMode 1 charges, 2 discharges. No smartMode: every write of it is a flash write
    if watts == 0:
        return {"properties": {"acMode": 2, "outputLimit": 0, "inputLimit": 0}}
    if watts < 0:
        return {"properties": {"acMode": 1, "outputLimit": 0, "inputLimit": -watts}}
    return {"properties": {"acMode": 2, "outputLimit": watts, "inputLimit": 0}}


class ZendureSolarFlow(ZendureDevice, DistributionDevice):
    """Zendure battery device with MQTT/HTTP/BLE communication."""

    BROKER_READ = False  # on the broker its power is asked for all the time, as zenSDK is read
    DEADBAND_W = 20  # W: a smaller change is not sent, the fleet gives it to the next device
    POWER_MAX_TIME = 5  # s a command has to show in the measured power: ZenSDK reports it after ~3.1 s (#1844), the broker after 1.1 to 2.4 s

    CONFIG = [
        *IDENTITY,
        ConfigField("prodkey", {"text": {}}, cast=str, readonly=True),
        ConfigField("sn", {"text": {}}, cast=str, readonly=True),
        ConfigField("ip", {"text": {}}, cast=str, required=False),
        ConfigField("blemac", {"text": {}}, cast=str, required=False),
        ConfigField("allow_control", {"boolean": {}}, cast=bool),
        ConfigField("ble_name", {"text": {}}, cast=str, visible_when={"name": "-"}, readonly=True),
        *FLEET,
        *(ConfigField(k, {"entity": {}}, readonly=True) for k in ("bypass", "grid_state", "solar", "temp")),
        ConfigField("connection", {"number": {}}, cast=int, readonly=True),
    ]

    def __init__(self, hass: HomeAssistant, driver: ZendureDriver | None, subentry_id: str | None, name: str, data: dict[str, Any], model: str, pwr_max: int, pwr_min: int) -> None:
        ZendureDevice.__init__(self, hass, driver, subentry_id, name, data, model)
        DistributionDevice.__init__(self, hass, data["sn"], [ProfileDischarge(pwr_max), ProfileCharge(pwr_min)], name, subentry_id)
        self.connection = ConnectionType.OFFLINE
        self.allow_control: bool = data.get("allow_control", True)  # on by default: off, the device only reports and stays out of the fleet
        self.entities["output_limit"].update_range(0, abs(pwr_max))
        self.entities["input_limit"].update_range(0, abs(pwr_min))
        self.entities["charge_max_power"].update_range(0, abs(pwr_min))
        self.charge_max_power = abs(pwr_min)
        self.entities["charge_max_power"].update_value(self.charge_max_power)
        self._msg_update = 0.0
        self._silent = 0  # zenSDK rounds without an answer in a row
        self._sent: deque[tuple[float, int]] = deque(maxlen=8)  # the setpoints sent over zenSDK the device still has to follow: time, watts
        self._line: deque[tuple[float, float]] = deque([(0.0, 0.0)], maxlen=int(LINE_KEEP_S / LINE_STEP_S) + 8)  # the calculated power: time, watts
        self._jump: tuple[float, int, int, float, int] | None = None  # a jump from rest being measured: sent, from, to, first movement seen at, watts then
        self.ramp = [RAMP_W_S, RAMP_W_S]  # W/s the device moves, down and up
        self.speed = (0.0, 0.0, 0.0, 0.0)  # the same as measured on the model: charging more, charging less, delivering more, delivering less; 0: the learned one
        self.wait = (RAMP_WAIT_S - LINE_AHEAD_S,) * 2  # s before it moves, charging and delivering, LINE_AHEAD_S early
        self.cold = (0.0, 0.0)  # the same from a standstill; 0: not measured
        self.cold_smart = 0.0  # the same with smartMode 1, for a model that starts quicker with it
        self.typed = False  # the reaction is the one of the model, meter_wait does not count
        self.start_at = 0.0  # when a start from a standstill gives its first power, no setpoint moves the calculated power before it
        self.meter_age = LINE_AHEAD_S  # s the meter value is old, as the distribution last asked for
        self.entities["meter_wait"].update_value(RAMP_WAIT_S)
        self._own_broker_set = False  # a zenSDK 3 device reachable over HTTP is moved to the own broker once per run
        self.mqtt: mqtt.Client | None = None
        self.batteries: dict[str, ZendureBattery] = {}
        self.battery_names: dict[str, str] = dict(data.get("batteries", {}))  # pack serial -> name, fixed at first sight like the device name; the packs under this device
        self.packs_changed()
        self.home_input: int = 0
        self.home_output: int = 0
        self.battery_input: int = 0
        self.battery_output: int | None = None  # None until the packs are reported
        self.input_limit: int = 0  # the limits the device reports it works with: the echo of our last command
        self.output_limit: int = 0
        self.grid_state: int | None = None  # the last gridState, to notify once when the AC side loses the grid
        self.heat_state = False  # the reported heatState: while the pack heats, its input power is not counted as charged
        self.hems_state = False  # the reported hemsState: on a Hyper each write of it is a flash write, so it is only lowered when it is up
        self.smart_mode_wanted: int | None = None  # the smartMode the fleet mode last wanted: a write only on a change of it, so one flash write per change whatever the device reports
        self.smart_mode_held = False  # smartMode is 1 for a quick start and goes back to 0 after SMART_HOLD_S at rest
        self.reading = False  # the measured power is being asked for after a command
        self.read_timer: asyncio.TimerHandle | None = None  # the next read, cancelled on unload
        self.rounds = 0  # rounds of the device loop since the last watch
        self.device_queue: asyncio.Queue[tuple[Command, Any]] = asyncio.Queue()
        self.device_task = asyncio.get_running_loop().create_task(self.device_loop())

    def unload(self) -> None:
        if self.device_task is not None:
            self.device_task.cancel()
        if self.read_timer is not None:
            self.read_timer.cancel()
        self._ble_close()

    def watch(self) -> None:
        # an offline device or a loop without a round is logged: the first hour every quarter, after that every hour
        rounds, self.rounds = self.rounds, 0
        if (not rounds or self.state == DeviceState.OFFLINE) and ((quarters := (time.time() - self.state_since) // 900) <= 4 or quarters % 4 == 0):
            line = next((f.f_lineno for f in self.device_task.get_stack()), "ended")
            EVENT.info("%s %s: %s rounds, loop at %s, ip %s", self.title, self.state.name.lower(), rounds, line, self.ip)

    @property
    def meter_wait(self) -> float:
        return self.wait[1] + LINE_AHEAD_S

    @meter_wait.setter
    def meter_wait(self, seconds: float) -> None:
        # set in HA or restored, for a model that is not measured: what the meter shows of this device starts this long after a setpoint; its own report can come later than that
        if not self.typed:
            self.wait = (float(seconds) - LINE_AHEAD_S,) * 2

    def reacts(self, wait: tuple[float, float], cold: tuple[float, float], cold_smart: float, speed: tuple[float, float, float, float]) -> None:
        # how the model reacts to a setpoint, as measured
        self.wait, self.cold, self.cold_smart, self.speed, self.typed = wait, cold, cold_smart, speed, True

    @property
    def charge_max_power(self) -> int:
        return -self.power_profile[1].power

    @charge_max_power.setter
    def charge_max_power(self, watts: int) -> None:
        # set in the panel or restored: the plan charges at this power too, its floor and bands follow, and the fleet reorders
        self.power_profile[1].power = -int(watts)
        self.power_profile[1].__post_init__()
        if self.on_invalidate is not None:
            self.on_invalidate()

    def packs_changed(self) -> None:
        # the capacity is what the packs in the list hold, so a pack that left takes its share along; the fleet reorders and plans again
        if (kwh := round(sum(named_type(sn, name)[1] for sn, name in self.battery_names.items()), 3)) != self.kwh:
            self.kwhsensor.update_value(kwh)
            if self.on_invalidate is not None:
                self.on_invalidate()

    def pack_left(self, sn: str) -> str | None:
        # a pack that moved to another device or was deleted in HA leaves the list; its name goes along
        self.batteries.pop(sn, None)
        if (name := self.battery_names.pop(sn, None)) is not None:
            self.packs_changed()
            self.config_changed()
        return name

    def pack_deleted(self, device_id: str) -> None:
        # deleted in HA: the pack with that HA identity leaves the list; one that still hangs under the device comes back with its next report
        for sn, name in list(self.battery_names.items()):
            if f"{named_type(sn, name)[0]}_{sn[-8:]}" == device_id:
                ZendureBattery._registry.pop(sn, None)
                self.pack_left(sn)

    def subentry_data(self) -> dict[str, Any]:
        return {**ZendureDevice.subentry_data(self), "batteries": self.battery_names, "allow_control": self.allow_control}

    # only created on the first report: which of these a device sends depends on its model and its wiring
    SENSORS: dict[str, tuple[type[HaEntity], str, dict[str, Any]]] = {
        "acFirmwareVersion": (HaSensor, "ac_firmware_version", {"disabled": True}),
        "acHardwareVersion": (HaSensor, "ac_hardware_version", {"disabled": True}),
        "acOutputPower": (HaSensor, "ac_output_power", {"uom": "W", "device_class": "power", "state_class": "measurement"}),
        "autoHeat": (HaSelect, "auto_heat", {"options": {0: "off", 1: "on"}}),
        "autoRecover": (HaSwitch, "auto_recover", {"disabled": True}),
        "batteryElectric": (HaSensor, "battery_electric", {"uom": "W", "device_class": "power", "state_class": "measurement"}),
        "BatVolt": (HaSensor, "bat_volt", {"uom": "V", "device_class": "voltage", "state_class": "measurement", "convert": centi_convert}),
        "bmsFirmwareVersion": (HaSensor, "bms_firmware_version", {"disabled": True}),
        "bmsHardwareVersion": (HaSensor, "bms_hardware_version", {"disabled": True}),
        "buzzerSwitch": (HaSwitch, "buzzer_switch", {"disabled": True}),
        "ctOff": (HaBinarySensor, "ct_off", {"disabled": True}),
        "dcFirmwareVersion": (HaSensor, "dc_firmware_version", {"disabled": True}),
        "dcHardwareVersion": (HaSensor, "dc_hardware_version", {"disabled": True}),
        "dcOutputPower": (HaSensor, "dc_output_power", {"uom": "W", "device_class": "power", "state_class": "measurement"}),
        "dspversion": (HaSensor, "dsp_version", {"disabled": True}),
        "energyPower": (HaSensor, "energy_power", {"uom": "W", "state_class": "measurement", "disabled": True}),
        "Fanmode": (HaSwitch, "fanmode", {}),
        "fanSpeed": (HaSelect, "fan_speed", {"options": {0: "auto", 1: "normal", 2: "fast"}}),
        "Fanspeed": (HaSelect, "fan_speed", {"options": {0: "auto", 1: "normal", 2: "fast"}}),
        "fanSwitch": (HaSwitch, "fan_switch", {}),
        "gridOffMode": (HaSelect, "grid_off_mode", {"options": {0: "normal", 1: "eco", 2: "off"}}),
        "gridOffPower": (HaSensor, "grid_off_power", {"uom": "W", "device_class": "power", "state_class": "measurement", "aggr": True}),
        "gridPower": (HaSensor, "grid_power", {"uom": "W", "device_class": "power", "state_class": "measurement", "aggr": True}),
        "gridReverse": (HaSelect, "grid_reverse", {"options": {0: "disabled", 1: "allow", 2: "forbidden"}}),
        "gridState": (HaBinarySensor, "grid_state", {}),
        "hubState": (HaSwitch, "auto_shutdown", {}),
        "lampSwitch": (HaSwitch, "lamp_switch", {}),
        "localState": (HaBinarySensor, "local_state", {"disabled": True}),
        "lowTemperature": (HaBinarySensor, "low_temperature", {}),
        "masterFirmwareVersion": (HaSensor, "master_firmware_version", {"disabled": True}),
        "masterhaerVersion": (HaSensor, "masterhaer_version", {"disabled": True}),
        "masterHardwareVersion": (HaSensor, "master_hardware_version", {"disabled": True}),
        "masterSoftVersion": (HaSensor, "master_soft_version", {"disabled": True}),
        "masterSwitch": (HaBinarySensor, "master_switch", {"disabled": True}),
        "mpptFirmwareVersion": (HaSensor, "mppt_firmware_version", {"disabled": True}),
        "restState": (HaBinarySensor, "rest_state", {"disabled": True}),
        "reverseState": (HaBinarySensor, "reverse_state", {}),
        "rssi": (HaSensor, "rssi", {"uom": "dBm", "device_class": "signal_strength", "state_class": "measurement", "disabled": True}),
        "softVersion": (HaSensor, "soft_version", {"disabled": True}),
        "soh": (HaSensor, "soh", {"uom": "%", "state_class": "measurement", "convert": lambda v: v / 10.0}),
        "solarInputPower": (HaSensor, "solar", {"uom": "W", "device_class": "power", "state_class": "measurement", "icon": "mdi:solar-panel", "aggr": True}),
        "solarPower1": (HaSensor, "solar_power1", {"uom": "W", "device_class": "power", "state_class": "measurement", "icon": "mdi:solar-panel"}),
        "solarPower2": (HaSensor, "solar_power2", {"uom": "W", "device_class": "power", "state_class": "measurement", "icon": "mdi:solar-panel"}),
        "solarPower3": (HaSensor, "solar_power3", {"uom": "W", "device_class": "power", "state_class": "measurement", "icon": "mdi:solar-panel"}),
        "solarPower4": (HaSensor, "solar_power4", {"uom": "W", "device_class": "power", "state_class": "measurement", "icon": "mdi:solar-panel"}),
        "solarPower5": (HaSensor, "solar_power5", {"uom": "W", "device_class": "power", "state_class": "measurement", "icon": "mdi:solar-panel"}),
        "solarPower6": (HaSensor, "solar_power6", {"uom": "W", "device_class": "power", "state_class": "measurement", "icon": "mdi:solar-panel"}),
        "totalBatteryVolt": (HaSensor, "total_battery_volt", {"uom": "V", "device_class": "voltage", "state_class": "measurement", "convert": centi_convert}),
        "VoltWakeup": (HaSensor, "volt_wakeup", {"uom": "V", "device_class": "voltage", "state_class": "measurement", "disabled": True}),
        "wifiState": (HaBinarySensor, "wifi_state", {"disabled": True}),
    }
    HANDLED = ("smartMode", "chargeLimit", "chargeMaxLimit", "getAll")  # read in update_properties, no entity of their own; getAll is the echo of the read at connect

    def entity_create(self) -> None:
        HaSensor(self, "soc", "electricLevel", uom="%", device_class="battery", state_class="measurement")
        HaNumber(self, "soc_min", "minSoc", uom="%", minimum=0, maximum=100, factor=0.1, restore=True)
        HaNumber(self, "soc_max", "socSet", uom="%", minimum=0, maximum=100, factor=0.1, restore=True)
        HaSensor(self, "soc_limit", "socLimit", state_class="measurement")
        HaSensor(self, "next_calibration", device_class="timestamp", category=EntityCategory.DIAGNOSTIC)
        # the device's own limits, for automations while the distribution is off; the range follows the app limits below
        HaNumber(self, "output_limit", "outputLimit", uom="W", minimum=0, maximum=800, mode=NumberMode.SLIDER)
        HaNumber(self, "input_limit", "inputLimit", uom="W", minimum=0, maximum=800, mode=NumberMode.SLIDER)
        HaNumber(self, "charge_max_power", uom="W", minimum=0, maximum=800, mode=NumberMode.SLIDER, restore=True)
        HaNumber(self, "meter_wait", uom="s", minimum=RAMP_LIMITS[1][0], maximum=RAMP_LIMITS[1][1], step=0.05, restore=True, on_changed=lambda _entity, _value: None)  # the integration's own: nothing goes to the device
        HaNumber(self, "individual", uom="W", minimum=-10000, maximum=10000, on_changed=lambda _entity, _value: None)  # the setpoint of the individual mode, the integration's own: nothing goes to the device; power() holds it to the rated power

        HaSensor(self, "home_input", "gridInputPower", uom="W", device_class="power", state_class="measurement", aggr=True)
        HaSensor(self, "home_output", "outputHomePower", uom="W", device_class="power", state_class="measurement", aggr=True)
        HaSensor(self, "battery_input", "outputPackPower", uom="W", device_class="power", state_class="measurement", aggr=True, aggr_if=lambda: not self.heat_state)  # the pack heater's draw is not charged energy
        HaSensor(self, "battery_output", "packInputPower", uom="W", device_class="power", state_class="measurement", aggr=True)
        HaSensor(self, "temp", "hyperTmp", uom="°C", device_class="temperature", state_class="measurement", convert=temp_convert)
        HaSensor(self, "power_max", "inverseMaxPower", uom="W", device_class="power", state_class="measurement")
        self.setpoint = HaSensor(self, "power_setpoint", uom="W", device_class="power", state_class="measurement")
        self.setpoint.update_value(0)  # no command sent yet
        HaSelect(self, "power_phase", PhaseModi, on_changed=self.update_phase, restore=True)

        HaBinarySensor(self, "bypass", "pass")
        HaBinarySensor(self, "heat_state", "heatState")
        HaBinarySensor(self, "hems_state", "hemsState", disabled=True)  # kept for the writes of the flag; the devices do not report it back

        self.kwhsensor = HaSensor(self, "kwh", uom="kWh", device_class="energy_storage", state_class="measurement")  # from the pack list, which the subentry keeps: over weak wifi the packs report late
        HaSensor(self, "rte", uom="%", state_class="measurement", precision=1)

    def mqtt_publish(self, topic: str, command: dict) -> None:
        """Send a JSON command to the device via MQTT."""
        if not self.mqtt or not self.device_key:
            return
        self._msg_id += 1
        command["messageId"] = self._msg_id
        command["timestamp"] = int(time.time())
        command["deviceId"] = self.device_key
        topic = f"iot/{self.prodkey}/{self.device_key}/{topic}"
        payload = json.dumps(command, default=lambda o: o.__dict__)
        self.mqtt.publish(topic, payload)
        self.counts.add("mqtt")

    def mqtt_power(self, watts: int) -> None:
        """Broker command for a setpoint: the limits zenSDK writes, as a property write."""
        self.mqtt_publish("properties/write", _limits(watts))

    def mqtt_power_off(self) -> None:
        self.mqtt_publish("properties/write", _limits(0))

    def mqtt_read(self) -> None:
        """The measured power by name, every second until it is at the setpoint or has had its time."""
        self.mqtt_publish("properties/read", {"properties": ["outputHomePower", "gridInputPower"]})
        # read all the time, fast until the power is at the setpoint; otherwise only after a command
        self.reading = abs(self.power_actual - self.power_setpoint) > self.DEADBAND_W and time.time() - self.power_since < POLL_FAST_MAX_S if self.BROKER_READ else not self.power_reached(time.time())
        if self.reading or (self.BROKER_READ and self.allow_control):
            self.read_timer = self.hass.loop.call_later(READ_FAST_S if self.reading else POLL_S, self.mqtt_read)

    @property
    def followed(self) -> bool:
        # its power is read all the time: a new setpoint goes out at once, and the meter is compared with the second it covers
        return self.connection == ConnectionType.ZENSDK or (self.BROKER_READ and self.connection in (ConnectionType.CLOUD, ConnectionType.LOCAL))

    def entity_write(self, entity, value):
        self.properties_write({entity.vendor_id: value})
        # HEMS keeps its own copy of the SoC limits: zenSDK 3 fetches them again from the API shortly after the write
        if entity.vendor_id in ("minSoc", "socSet") and self.esp_version >= 0x3000 and hasattr(self.hass.loop, "call_later"):
            self.hass.loop.call_later(2, self.mqtt_publish, "function/invoke", {"function": "fetchHems", "arguments": {}})

    def properties_write(self, properties: dict) -> None:
        # a property write over the device's own way: the broker, or the zenSDK / BLE queue
        command = {"properties": properties}
        if self.connection in [ConnectionType.CLOUD, ConnectionType.LOCAL]:
            self.mqtt_publish("properties/write", command)
        elif self.connection != ConnectionType.OFFLINE:
            self.device_queue.put_nowait((Command.WRITE, command))

    def smart_mode_follow(self, watts: int, mode: DistributionMode) -> None:
        # only with the off-grid socket on (normal or eco): smartMode written once per change of the wanted value, and not when the device already reports it
        if getattr(self.entities.get("gridOffMode"), "value", None) not in (0, 1) or (wanted := SMART_MODE[mode][(watts > 0) - (watts < 0) + 1]) is None or wanted == self.smart_mode_wanted:
            return
        self.smart_mode_wanted = wanted
        if wanted != self.smart_mode:
            self.properties_write({"smartMode": wanted})

    def smart_mode_hold(self, now: float) -> None:
        # only for a model with a measured quick start, and not with the off-grid socket on, where smartMode follows the fleet mode
        if not self.cold_smart or getattr(self.entities.get("gridOffMode"), "value", None) in (0, 1):
            self.smart_mode_held = False
            return
        # a setpoint goes first, and nothing changes while the device runs or cannot be steered
        if not self.device_queue.empty() or self.power_setpoint or self.state < DeviceState.EXTERNAL:
            return
        # 1 after a stop in the fleet, 0 after SMART_HOLD_S at rest or out of the fleet: each once, every write is a flash write
        hold = self.state > DeviceState.EXTERNAL and now - self.power_since < SMART_HOLD_S
        if hold == self.smart_mode_held:
            return
        self.smart_mode_held, self.smart_mode_wanted = hold, None
        if hold != (self.smart_mode == 1):
            self.properties_write({"smartMode": int(hold)})

    def power(self, watts: int, mode: DistributionMode) -> int:
        # an offline device is not steered: nothing is sent, the setpoint stays as it was
        if self.state in (DeviceState.OFFLINE, DeviceState.NOGRID):
            return self.power_actual
        watts = self.clamp(watts)
        watts = max(-self.charge_max_power, watts)
        # passthrough: the device delivers at least its own solar, so none of it is stored; a passing device adds its solar below already
        if mode == DistributionMode.SMART_PASSTHROUGH and not self.passing:
            watts = max(watts, min(self.solar, self.power_profile[0].power))

        # the off-grid socket's smartMode follows the fleet mode, on its own write apart from the setpoint
        self.smart_mode_follow(watts, mode)
        # outputPower is an absolute target and the pass-through is already flowing, so ask for it on top or the command sits below it; the setpoint of individual and manual is the whole output already
        if self.passing and watts > 0 and mode not in (DistributionMode.INDIVIDUAL, DistributionMode.MANUAL):
            watts = min(self.power_profile[0].power, watts + self.solar)

        # where the meter steers, a change goes out at once to a device that is read all the time; otherwise the device first gets POWER_MAX_TIME to follow its last command
        now = time.time()
        direct = self.followed and not self._silent and mode not in (DistributionMode.OFF, DistributionMode.INDIVIDUAL)
        changed = direct and abs(watts - self.power_setpoint) >= self.DEADBAND_W
        if not changed and not self.power_reached(now) and now - self.power_since < self.POWER_MAX_TIME:
            return self.power_actual

        # from a standstill it starts later, unless smartMode 1 keeps this model ready
        start_s = self.smart_mode == 1 and self.cold_smart or self.cold[int(watts > 0)]
        cold = start_s and not self.power_setpoint and abs(self.power_actual) < self.DEADBAND_W and now - self.power_since >= COLD_S
        if not self.new_setpoint(watts):
            return self.power_actual
        if cold:
            self.start_at = now + start_s
        if self.connection in [ConnectionType.CLOUD, ConnectionType.LOCAL]:
            self.mqtt_power(watts)
            # over the broker the device reports on its own clock: ask for the measured power until it is in
            if not self.reading and hasattr(self.hass.loop, "call_later"):
                self.reading = True
                if self.read_timer is not None:
                    self.read_timer.cancel()
                self.read_timer = self.hass.loop.call_later(READ_FAST_S, self.mqtt_read)
        elif self.connection != ConnectionType.OFFLINE:
            # over zenSDK the calculated power follows every setpoint sent, and a jump from rest is a measurement of the device itself
            if self.connection == ConnectionType.ZENSDK:
                self._jump = (now, self.power_actual, watts, 0.0, 0) if not self._sent and abs(watts - self.power_actual) >= RAMP_JUMP_W else None
                self._sent.append((now, watts))
            self.device_queue.put_nowait((Command.POWER, _limits(watts)))
        else:
            return self.power_actual
        self.set_state(DeviceState.SENT)  # the state machine follows our setpoint only: SENT, CONFIRM on the reply, ACTIVE once the power follows
        return self.power_actual

    def power_off(self) -> None:
        # hems overrules the settings while its flag is up: 0 W first, then the flag down on its own write
        if self.connection in [ConnectionType.CLOUD, ConnectionType.LOCAL]:
            self.mqtt_power_off()
        elif self.connection != ConnectionType.OFFLINE:
            self.device_queue.put_nowait((Command.POWER, _limits(0)))
        # the hems flag down on its own write after the 0 W, only when the device reports it up
        if self.hems_state:
            self.hems_state = False
            self.entity_write(self.entities["hemsState"], 0)
        self.setpoint.update_value(0)
        if self.state not in (DeviceState.OFFLINE, DeviceState.NOGRID):
            self.set_state(DeviceState.EXTERNAL)  # an offline device stays offline: it counts in no capacity until it reports again

    def full(self, at: float) -> None:
        # the last time it was full and the calibration due 30 days later, to the hour; 0 is no 100 % in the recorder, which leaves the sensor empty
        self.full_at = at
        if at:
            self.entities["next_calibration"].update_value(dt_util.utc_from_timestamp(at + CALIBRATE_DAYS * 86400).replace(minute=0, second=0, microsecond=0))

    def full_read(self) -> float:
        # the last day in the recorder on which the SoC reached 100 %, 0 when there is none; runs on the recorder's thread
        soc = self.entities["soc"].entity_id
        stats = statistics_during_period(self.hass, dt_util.now() - timedelta(days=CALIBRATE_DAYS), None, {soc}, "day", None, {"max"})
        return max((row["start"] for row in stats.get(soc, []) if (row["max"] or 0) >= 100), default=0.0)

    def update_properties(self, payload: dict, now: float) -> None:
        # update last update; only a report that carries data is a sign of life
        if payload.get("properties") or payload.get("packData"):
            self._msg_update = now

        # an ACE reports its Hub in bindSn: out of the fleet, and it attaches as the Hub's charge path
        if (bind := payload.get("bindSn", "-1")) != "-1":
            if self.allow_control:
                self.allow_control = False
                self.set_state(DeviceState.CONTROLLER)
                self.driver.distribution.devices.remove(self)
                self.config_changed()
            if (hub := self.driver.devices.get(bind)) is not None and hub.ace is not self:
                hub.ace = self
                hub.power_profile[1].power = -self.charge_max_power
                hub.power_profile[1].__post_init__()

        # update the batteries
        if batprops := payload.get("packData"):
            for bp in batprops:
                if (sn := bp.pop("sn", None)) is not None:
                    if (bat := self.batteries.get(sn)) is None:
                        # a B serial under an SF4000 or SF3000 Mix is the internal pack or an AB1000S: only packType tells them apart, so a delta without it waits for the full report
                        if sn[:1] == "B" and "packType" not in bp and sn not in ZendureBattery._registry and has_internal_pack(self):
                            continue
                        # a pack hangs under one device: reported here while another device has it in its list, it moved and takes its name along
                        for other in self.driver.devices.values() if self.driver is not None else ():
                            if other is not self and sn in getattr(other, "battery_names", {}):
                                self.battery_names.setdefault(sn, other.pack_left(sn))
                        if (bat := ZendureBattery._registry.get(sn)) is None:
                            bat = ZendureBattery(self.hass, sn, self, bp.get("packType"))
                        else:
                            bat.link(self)
                            self.battery_names.setdefault(sn, bat.name)
                        self.batteries[sn] = bat
                        self.packs_changed()
                        self.config_changed()
                    if bat and bp:
                        bat.update_properties(bp, now)

        # update the device entities
        for k, v in (payload.get("properties") or {}).items():
            # at 0 W a device can keep repeating its last output: never more than its solar and its packs give
            if k == "outputHomePower" and v and not self.power_setpoint and self.connection == ConnectionType.ZENSDK and self.battery_output is not None:
                v = max(0, min(v, int(self.solar + self.battery_output - self.battery_input)))
            # update the entities; the state handling below must also run on unchanged values
            self.entity_update(k, v)

            if k in ["outputHomePower", "gridInputPower"]:
                self.power_actual = self.home_output - self.home_input
                if self.grid_state != 0 and self.power_reached(now):
                    self.set_state(DeviceState.ACTIVE)
            elif k == "inverseMaxPower":
                self.power_profile[0].power = v  # the discharge limit as configured in the Zendure app
                self.power_profile[0].__post_init__()  # floor and bands follow the new limit
                self.entities["output_limit"].update_range(0, v)
            elif k == "gridState":
                self.grid_state = v
            elif k == "smartMode":
                self.smart_mode = v
            elif k in ["chargeLimit", "chargeMaxLimit"]:
                self.entities["input_limit"].update_range(0, v)
            elif k == "electricLevel" and v >= 100:
                self.full(now)
            elif k in ["minSoc", "socSet", "socLimit"]:
                # reorder the devices based on capacity
                if self.on_invalidate:
                    self.on_invalidate()
        if not self.ip and (ip := payload.get("ip")):
            self.set_ip(ip)
        if not self.followed:
            return

        # the stretch from the first movement after a jump from rest to the setpoint gives the rate; the wait is set per device, as the meter shows it
        if self._jump:
            sent, start, target, first_at, first = self._jump
            up, moved = target > start, abs(self.power_actual - start)
            if now - sent > POLL_FAST_MAX_S:
                self._jump = None
            elif not first_at and moved > RAMP_MOVED_W:
                self._jump = (sent, start, target, now, self.power_actual)
            elif first_at and abs(target - self.power_actual) < 0.1 * abs(target - start):
                if abs(self.power_actual - first) >= RAMP_JUMP_W / 2:
                    self.learn(self.ramp, up, abs(self.power_actual - first) / (now - first_at), RAMP_LIMITS[0])
                self._jump = None

        # a device that has followed its setpoints in the calculation is what it reports: those setpoints are done, the ones it still waits on stay;
        # not before the meter shows it at the last one, the wait, the way there and the meter age together, until then the report can still be the old power
        self.line_to(now)
        watts = self._line[-1][1]
        moves = [(self.moves_at(sent, target, watts), target) for sent, target in self._sent]
        due = [(at, target) for at, target in moves if at <= now]
        shown = next((w for at, w in reversed(self._line) if at <= now - self.meter_age), watts)
        if not due or due[-1][0] + self.meter_age <= now and abs(due[-1][1] - shown) < 1 and abs(due[-1][1] - watts) < 1:
            self._sent = deque((s for s, (at, _) in zip(self._sent, moves) if at > now), maxlen=self._sent.maxlen)
            # the report is the power of now, which on the line lies LINE_AHEAD_S back; from there it is calculated again
            while self._line and self._line[-1][0] > now - LINE_AHEAD_S:
                self._line.pop()
            self._line.append((now - LINE_AHEAD_S, float(self.power_actual)))

    def learn(self, values: list[float], up: bool, measured: float, limits: tuple[float, float]) -> None:
        # a measurement moves the learned value a part of the way, inside what is plausible
        values[up] += RAMP_LEARN * (max(limits[0], min(limits[1], measured)) - values[up])

    def moves_at(self, sent: float, target: float, watts: float) -> float:
        # when the device starts to move to a setpoint: a stop counts for the way it runs, at rest the shortest wait so a stop that landed stays in effect
        wait = self.wait[int((target or watts) > 0)] if target or watts else min(self.wait)
        return max(sent + wait, self.start_at)

    def line_to(self, until: float) -> None:
        # the calculated power up to now: after its wait the device moves to each setpoint sent, at its speed for charging or delivering, more or less
        at, watts = self._line[-1]
        if not at:
            return  # no reading yet to start from
        at = max(at, until - LINE_KEEP_S)
        while at + LINE_STEP_S <= until:
            at += LINE_STEP_S
            target = next((target for sent, target in reversed(self._sent) if self.moves_at(sent, target, watts) <= at), watts)
            watts = self.toward(watts, target, LINE_STEP_S)
            self._line.append((at, watts))

    def toward(self, watts: float, target: float, seconds):
        # where the power is this long after it started to move to the target; seconds is one time or an array of them
        speed = self.speed[2 * (target > 0 or not target and watts > 0) + (abs(target) < abs(watts))] or self.ramp[int(target > watts)]
        step = speed * seconds if speed >= 1 else abs(target - watts) * (1 - np.exp(-speed * seconds))
        return watts + np.clip(target - watts, -step, step)

    def power_history(self, sent: list[tuple[float, float]], grid: np.ndarray) -> np.ndarray:
        # the calculated power on a grid of LINE_STEP_S, from the setpoints in the recorder
        watts, power = 0.0, np.zeros(len(grid))
        waits = [self.wait[int((target or before) > 0)] for (_, before), (_, target) in zip([(0.0, 0.0), *sent], sent)]
        starts = [*np.searchsorted(grid, [at + wait for (at, _), wait in zip(sent, waits)]), len(grid)]
        for (_, target), a, b in zip(sent, starts, starts[1:]):
            if b > a:
                power[a:b] = self.toward(watts, target, np.arange(1, b - a + 1) * LINE_STEP_S)
                watts = power[b - 1]
        return power

    def power_metered(self, age: float = LINE_AHEAD_S) -> int:
        # what the device delivered over the second the meter value covers, from the setpoints sent and how it follows them
        if not self.followed:
            return self.power_actual
        self.meter_age = age
        self.line_to(now := time.time())
        second = [watts for at, watts in self._line if now - age - METER_S < at <= now - age]
        return round(sum(second) / len(second)) if second else self.power_actual

    async def device_loop(self) -> None:
        timeout = 2
        read_at = time.time() + POLL_S  # when the next zenSDK reading is due; a command in between does not push it back
        state = self.state  # the status at the end of the previous round
        # the last 100 % from the recorder, once; a read that fails leaves the sensor empty and the loop running
        try:
            self.full(await get_instance(self.hass).async_add_executor_job(self.full_read))
        except Exception:
            _LOGGER.exception("calibration %s", self.device_id)
        while True:
            cmd = Command.TIMEOUT  # nothing taken off the queue yet this round
            self.rounds += 1
            try:
                # get next item from queue
                try:
                    async with asyncio.timeout(timeout):
                        cmd, value = await self.device_queue.get()
                except asyncio.TimeoutError:
                    cmd, value = Command.TIMEOUT, None

                # first the state, every round, whatever the command was: the broker reports in bursts, zenSDK and BLE stream, so they get a short leash
                if self._msg_update + (OFFLINE_TIMEOUT if self.connection in (ConnectionType.CLOUD, ConnectionType.LOCAL) else STREAM_TIMEOUT) < time.time():
                    self._connected(ConnectionType.OFFLINE)
                    self.power_actual = 0
                    self.set_state(DeviceState.OFFLINE)
                # no grid on its AC side: it can neither deliver nor charge from the grid, its connection stays
                elif self.grid_state == 0:
                    self.power_actual = 0
                    self.set_state(DeviceState.NOGRID)

                # a status change since the previous round; going offline or losing the grid is always notified
                if self.state != state:
                    if self.state in (DeviceState.OFFLINE, DeviceState.NOGRID) and state != DeviceState.CREATED:
                        persistent_notification.async_create(self.hass, f"{self.name}: {self.state.name.lower()} since {time.strftime('%H:%M')}", PANEL_TITLE, f"{DOMAIN}_grid_{self.sn}")
                    state = self.state

                # every round the device can be written to: on the broker with its client connected, otherwise not offline
                if self.mqtt if self.connection in (ConnectionType.CLOUD, ConnectionType.LOCAL) else self.connection != ConnectionType.OFFLINE:
                    self.smart_mode_hold(time.time())

                # then act on that state
                match self.connection:
                    case ConnectionType.OFFLINE:
                        await self.cmd_recover()
                        # back in: the command that came while offline goes again, over the way the next round picks; a power command with the setpoint of now
                        if self.connection != ConnectionType.OFFLINE and value is not None:
                            self.device_queue.put_nowait((cmd, _limits(self.power_setpoint) if cmd == Command.POWER else value))
                        # no way back in while it still counted: it stops counting, with no power, until a report brings it back
                        if self.connection == ConnectionType.OFFLINE and self.state > DeviceState.EXTERNAL:
                            self.power_actual = 0
                            self.set_state(DeviceState.OFFLINE)
                        timeout = 2 if self.connection != ConnectionType.OFFLINE else min(180, 2 * timeout)
                    case ConnectionType.ZENSDK:
                        await self.cmd_zensdk(value, read := cmd == Command.TIMEOUT or time.time() >= read_at)
                        # fast readings until the power has reached the last setpoint; a command only brings the next reading closer, never holds it off
                        moving = not self._silent and abs(self.power_actual - self.power_setpoint) > self.DEADBAND_W and time.time() - self.power_since < POLL_FAST_MAX_S
                        read_at = time.time() + (POLL_FAST_S if moving else POLL_S) if read else min(read_at, time.time() + 2 * POLL_FAST_S) if moving else read_at
                        timeout = max(0.0, read_at - time.time())
                    case ConnectionType.BLE:
                        timeout = 2
                        if cmd != Command.TIMEOUT:
                            await self.cmd_ble(value)
                    case _:
                        # on the broker: a device with a known ip moves to zenSDK as soon as its local API answers
                        timeout = 5
                        if self.ip:
                            await self.cmd_zensdk(None)

            except asyncio.CancelledError:
                raise
            except Exception:
                # the task must never die
                _LOGGER.exception("device task %s", self.device_id)
            finally:
                # a command taken off the queue is done, so an unload can wait for the last ones
                if cmd != Command.TIMEOUT:
                    self.device_queue.task_done()

    async def cmd_zensdk(self, payload: Any, read: bool = True) -> None:
        try:
            session = async_get_clientsession(self.hass)

            # do the command; the local API rejects a body without the serial and a message id
            if payload:
                self._msg_id += 1
                body = json.dumps({**payload, "sn": self.sn, "id": self._msg_id})
                async with session.post(f"http://{self.ip}/properties/write", data=body, headers=HTTP_HEADER, timeout=HTTP_TIMEOUT) as response:
                    self.counts.add("zensdk")
                    if response.status >= 400:
                        self.counts.add("rejected", f"HTTP {response.status}")
                        _LOGGER.warning("ZENSDK write rejected for %s: HTTP %s %s", self.device_id, response.status, (await response.text())[:200])

            # get the properties; an answer with data puts the device on zenSDK, also one that came in over the broker; an empty one leaves it to the timeout
            if read:
                payload = await self._report(session)
                self._silent = 0
                self.update_properties(payload, now := time.time())
                if self._msg_update == now:
                    self._connected(ConnectionType.ZENSDK)
            await self._to_own_broker(session)

        except Exception as err:
            # no answer while on zenSDK: after OFFLINE_POLLS in a row offline, so the next round recovers it over HTTP, BLE or the broker
            if self.connection == ConnectionType.ZENSDK:
                self._silent += 1
                self.counts.add("failed", repr(err))
                _LOGGER.warning("ZENSDK failed for %s (%s of %s)", self.device_id, self._silent, OFFLINE_POLLS)
                if self._silent >= OFFLINE_POLLS:
                    self._silent = 0
                    self._connected(ConnectionType.OFFLINE)

    async def _report(self, session: Any) -> dict:
        # the report of the device at our address; another serial there means the address went to that device: its report is not ours, and mDNS is asked where this one is
        async with session.get(f"http://{self.ip}/properties/report", headers=HTTP_HEADER, timeout=HTTP_TIMEOUT) as response:
            report = json.loads(await response.text())
        if report.get("sn", self.sn) != self.sn:
            await self.driver.find_address(self)
            raise ValueError("the report at this address is of another device")
        return report

    def _connected(self, kind: ConnectionType) -> None:
        # the connection a round ended on; a change is an event
        if kind != self.connection:
            EVENT.info("%s %s", self.title, "offline" if kind == ConnectionType.OFFLINE else f"online over {kind.name}")
        self.connection = kind

    async def _to_own_broker(self, session: Any) -> None:
        # the integration runs the broker and this zenSDK 3 device is reachable over HTTP but not on it: point it here. Mqtt.SetConfig reboots the device, so once per run
        if self._own_broker_set or self.mqtt is not None or self.esp_version < 0x3000 or self.driver is None or self.driver.broker.server is None:
            return
        self._own_broker_set = True
        body = json.dumps({"id": 1, "src": "em", "method": "Mqtt.SetConfig", "sn": self.sn, "params": {"config": {"server": self.driver.broker_host}}})
        try:
            async with session.post(f"http://{self.ip}/rpc", data=body, headers=HTTP_HEADER, timeout=HTTP_TIMEOUT) as response:
                EVENT.info("Zendure %s: moved to the own broker %s (HTTP %s)", self.title, self.driver.broker_host, response.status)
        except Exception as err:
            _LOGGER.warning("Zendure %s: move to the own broker failed: %s", self.device_id, err)

    async def cmd_ble(self, payload: Any) -> None:
        if not await self._ble_connect():
            return
        if payload:
            await self._ble_command(payload, "write")

    async def cmd_recover(self) -> None:
        if self.ip:
            try:
                session = async_get_clientsession(self.hass)
                self.update_properties(await self._report(session), now := time.time())
                # an empty reply is no recovery
                if self._msg_update == now:
                    self._connected(ConnectionType.ZENSDK)
                    return
            except (ClientError, TimeoutError):
                # nothing answers at the saved address: mDNS is asked where the device is, the next round tries that address
                await self.driver.find_address(self)
            except Exception:
                pass  # no luck connection

        # online over BLE only once the device reports: a link without data is asked again every round
        if self.ble_name and await self._ble_connect():
            if self._msg_update + STREAM_TIMEOUT < time.time():
                await self._ble_command({"properties": ["getAll"], "method": "read"})
                await asyncio.sleep(BLE_REPORT_S)
            # the broker may have brought it back in the meantime
            if self.connection == ConnectionType.OFFLINE and self._msg_update + STREAM_TIMEOUT >= time.time():
                self._connected(ConnectionType.BLE)


class ZendureLegacy(ZendureSolarFlow):
    """Models without hemsEP (AIO 2400, Ace 1500): the broker command is deviceAutomation with a nested autoModelValue."""

    def automation_value(self, watts: int) -> Any:
        return {"chargingType": 1 if watts < 0 else 0, "chargingPower": max(0, -watts), "freq": 0, "outPower": max(0, watts)}

    def mqtt_power(self, watts: int) -> None:
        self.mqtt_publish("function/invoke", {"function": "deviceAutomation", "deviceKey": self.device_key, "arguments": [{"autoModelProgram": 2, "autoModelValue": self.automation_value(watts), "msgType": 1, "autoModel": 8}]})

    def mqtt_power_off(self) -> None:
        self.mqtt_publish("function/invoke", {"function": "deviceAutomation", "deviceKey": self.device_key, "arguments": [{"autoModelProgram": 0, "autoModelValue": self.automation_value(0), "msgType": 1, "autoModel": 0}]})


class ZendureHub(ZendureLegacy):
    """Hub 1200 / Hub 2000: discharges itself; charges through an attached ACE (bindSn)."""

    ace: ZendureSolarFlow | None = None  # an attached ACE 1500: the Hub's AC charge path

    def automation_value(self, watts: int) -> Any:
        return max(0, watts)

    def mqtt_power(self, watts: int) -> None:
        # the Hub has no AC input: charging goes to the ACE, discharge stays on the Hub
        if watts < 0 and self.ace is not None:
            self.ace.mqtt_power(watts)
        else:
            super().mqtt_power(watts)

    def mqtt_power_off(self) -> None:
        if self.ace is not None:
            self.ace.mqtt_power_off()
        super().mqtt_power_off()


class ZendureHyper(ZendureSolarFlow):
    """Hyper 2000: steered over its limits and read over the broker. Not over hemsEP: behind hemsState 1 it obeys the HEMS of Zendure as well."""

    BROKER_READ = True

    def __init__(self, *args) -> None:
        super().__init__(*args)
        # a Hyper keeps the Hyper BLE name, also when it calls itself solarFlowPro on the broker
        self.ble_name = f"Zen{self.sn[0]}{self.sn[2]}_{self.sn[-2:]}" if len(self.sn) >= 3 else None

    def update_properties(self, payload: dict, now: float) -> None:
        super().update_properties(payload, now)
        # an autoModel other than 0 (a device automation, the meter mode) overrules the limits: set back to 0 when it comes in on a device we steer
        if self.allow_control and (payload.get("properties") or {}).get("autoModel", 0):
            self.properties_write({"autoModel": 0})

    def mqtt_power(self, watts: int) -> None:
        # hems overrules the limits while its flag is up, as an earlier version left it: down first
        if self.hems_state:
            self.hems_state = False
            self.entity_write(self.entities["hemsState"], 0)
        super().mqtt_power(watts)
