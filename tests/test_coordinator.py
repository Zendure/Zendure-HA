"""Coordinator unit tests: the P1 meter mapping, the settings from the entry data, and the devices that mirror the subentries."""

import asyncio
from types import MappingProxyType, SimpleNamespace

import pytest

from conftest import fake_hass
import custom_components.zendure_ha.coordinator as coordinator_module
from custom_components.zendure_ha.binary_sensor import HaBinarySensor
from custom_components.zendure_ha.button import HaButton
from custom_components.zendure_ha.const import Phase
from custom_components.zendure_ha.coordinator import Coordinator
from custom_components.zendure_ha.number import HaNumber
from custom_components.zendure_ha.select import HaSelect
from custom_components.zendure_ha.sensor import HaSensor
from custom_components.zendure_ha.switch import HaSwitch

for cls in (HaSensor, HaNumber, HaBinarySensor, HaSelect, HaSwitch, HaButton):
    cls.add = staticmethod(lambda *a, **k: None)  # no HA platform in tests


class _Entry:
    # the config entry as the coordinator sees it: its data, a subentries mapping and an update listener hook
    def __init__(self, data: dict | None = None) -> None:
        self.entry_id = "entry"
        self.data = MappingProxyType(data or {})
        self.subentries: dict = {}

    def add_update_listener(self, fn):
        return lambda: None

    def async_on_unload(self, fn) -> None:
        pass


class _ConfigEntries:
    # HA's subentry API over the fake entry; a subentry is replaced as a whole, like HA's frozen dataclass
    def async_add_subentry(self, entry, sub) -> bool:
        entry.subentries[sub.subentry_id] = sub
        return True

    def async_update_subentry(self, entry, sub, *, data=None, title=None, unique_id=None) -> bool:
        new = SimpleNamespace(subentry_id=sub.subentry_id, subentry_type=sub.subentry_type, title=sub.title if title is None else title, data=MappingProxyType(dict(sub.data if data is None else data)), unique_id=sub.unique_id)
        changed = dict(new.data) != dict(sub.data) or new.title != sub.title
        entry.subentries[sub.subentry_id] = new
        return changed

    def async_remove_subentry(self, entry, subentry_id) -> bool:
        return entry.subentries.pop(subentry_id, None) is not None

    def async_entries(self, domain=None) -> list:
        return []  # no entry here, so the device lookup takes the registry-wide path


def _sub(sid: str, stype: str, title: str, **data) -> SimpleNamespace:
    return SimpleNamespace(subentry_id=sid, subentry_type=stype, title=title, data=MappingProxyType(data), unique_id=None)


def _coord(*subs, data: dict | None = None) -> tuple[Coordinator, _Entry]:
    hass = fake_hass()
    hass.config_entries = _ConfigEntries()
    entry = _Entry(data)
    for s in subs:
        entry.subentries[s.subentry_id] = s
    return Coordinator(hass, entry), entry


def power_entity(eid: str, uom: str = "W", platform: str = "", uid: str = "") -> SimpleNamespace:
    # the unique_id is the entity name unless a test gives the one its integration makes
    return SimpleNamespace(entity_id=eid, original_device_class="power", device_class=None, unit_of_measurement=uom, platform=platform, unique_id=uid or eid.split(".")[1])


def make_coordinator(monkeypatch, entities: list) -> tuple[Coordinator, list]:
    coord, _ = _coord()
    calls: list[tuple] = []
    coord.track = lambda eid, cb, factor=1, **kw: calls.append((eid, factor, cb))  # capture instead of HA event tracking
    monkeypatch.setattr(coordinator_module, "async_track_entity_registry_updated_event", lambda hass, ids, action: lambda: None)
    monkeypatch.setattr(coordinator_module.er, "async_entries_for_device", lambda reg, did: entities)
    return coord, calls


def test_track_p1_net_total_wins_and_phases_map(monkeypatch) -> None:
    entities = [
        power_entity("sensor.p1_power"),  # net total
        power_entity("sensor.p1_power_produced"),  # skipped: the net total wins over the pair
        power_entity("sensor.p1_power_consumed"),
        power_entity("sensor.p1_power_phase_1"),
        power_entity("sensor.p1_power_produced_phase_2"),
        power_entity("sensor.p1_power_phase_3"),
        SimpleNamespace(entity_id="sensor.p1_energy", original_device_class="energy", device_class=None, unit_of_measurement="kWh", platform="", unique_id="p1_energy"),  # not power: filtered out
    ]
    coord, calls = make_coordinator(monkeypatch, entities)
    coord._track_p1("device")
    assert coord.p1_entities[Phase.all] == [("sensor.p1_power", 1)]
    assert coord.p1_entities[Phase.l1] == [("sensor.p1_power_phase_1", 1)]
    assert coord.p1_entities[Phase.l2] == [("sensor.p1_power_produced_phase_2", -1)]
    assert coord.p1_entities[Phase.l3] == [("sensor.p1_power_phase_3", 1)]

    # only the total is tracked; the phases are read along with it, a produced phase through its negative factor
    assert [e for e, _, _ in calls] == ["sensor.p1_power"]
    values = {"sensor.p1_power": "1200", "sensor.p1_power_phase_1": "500", "sensor.p1_power_produced_phase_2": "400", "sensor.p1_power_phase_3": "300"}
    coord.hass.states = SimpleNamespace(get=lambda eid: SimpleNamespace(state=values[eid]))
    got = {}

    async def process(p1, power, now):
        got["p1"], got["power"] = p1, power

    coord.distribution._process_p1 = process
    coord.hass.async_create_task = asyncio.run
    coord._p1_changed(0)
    assert (got["p1"], got["power"]) == (1200, [0.0, 500, -400, 300])


def test_an_unreadable_p1_total_part_skips_the_reading(monkeypatch, caplog) -> None:
    # a pair with one part unavailable is no grid total: the reading is skipped with one warning per outage; an unreadable phase counts as 0 W
    coord, _ = make_coordinator(monkeypatch, [])
    coord.p1_entities = [[("sensor.p1_consumed", 1), ("sensor.p1_produced", -1)], [("sensor.p1_power_phase_1", 1)], [], []]
    values = {"sensor.p1_consumed": "unavailable", "sensor.p1_produced": "0", "sensor.p1_power_phase_1": "unknown"}
    coord.hass.states = SimpleNamespace(get=lambda eid: SimpleNamespace(state=values[eid]))
    got = []

    async def process(p1, power, now):
        got.append((p1, power[1]))

    coord.distribution._process_p1 = process
    coord.hass.async_create_task = asyncio.run
    coord._p1_changed(0)
    coord._p1_changed(0)
    assert got == [] and caplog.text.count("sensor.p1_consumed cannot be read") == 1
    values["sensor.p1_consumed"] = "1000"
    coord._p1_changed(0)
    assert got == [(1000, 0.0)] and coord._p1_missing == ""


def test_a_new_manual_power_or_mode_runs_the_distribution_at_once(monkeypatch) -> None:
    # a slow meter reports once a minute: a change of manual power or mode reads the meter as it stands and runs the distribution right away
    coord, _ = make_coordinator(monkeypatch, [power_entity("sensor.p1_power")])
    coord.distribution.entities["manual_power"].entity_id = "number.zendure_ha_manual_power"
    coord.distribution.entities["mode"].entity_id = "select.zendure_ha_mode"
    tracked = {}
    coord.track = lambda eid, cb, factor=None, **kw: tracked.__setitem__(eid, (cb, kw))
    coord._track_p1("device")
    assert set(tracked) == {"sensor.p1_power", "number.zendure_ha_manual_power", "select.zendure_ha_mode"}
    assert tracked["select.zendure_ha_mode"][1] == {"keep": True, "raw": True}, "the mode state is text: raw, or it is dropped as no number"

    coord.hass.states = SimpleNamespace(get=lambda eid: SimpleNamespace(state="-300"))
    runs = []

    async def process(p1, power, now):
        runs.append(p1)

    coord.distribution._process_p1 = process
    coord.hass.async_create_task = asyncio.run
    for eid, state in (("number.zendure_ha_manual_power", "140.0"), ("select.zendure_ha_mode", "manual")):
        tracked[eid][0](state)  # what the handler hands on for a state change of that entity
    assert runs == [-300, -300], "each change runs the distribution once on the meter as it stands"


def test_track_p1_pair_without_net(monkeypatch) -> None:
    entities = [power_entity("sensor.grid_power_consumed"), power_entity("sensor.grid_power_produced", uom="kW")]
    coord, calls = make_coordinator(monkeypatch, entities)
    coord._track_p1("device")
    assert coord.p1_entities[Phase.all] == [("sensor.grid_power_consumed", 1), ("sensor.grid_power_produced", -1000)]  # sign and kW -> W factor in one
    assert [e for e, _, _ in calls] == ["sensor.grid_power_consumed", "sensor.grid_power_produced"]


def test_track_p1_phase_letters_map(monkeypatch) -> None:
    # Shelly and Huawei name their phases "Phase A/B/C", so the entity id carries phase_a/b/c, not a digit
    entities = [
        power_entity("sensor.grid_total_power"),  # a net total so no notification is raised
        power_entity("sensor.shelly_phase_a_power"),
        power_entity("sensor.huawei_phase_b_active_power"),
        power_entity("sensor.meter_phase_c_power"),
    ]
    coord, _ = make_coordinator(monkeypatch, entities)
    coord._track_p1("device")
    assert coord.p1_entities[Phase.l1] == [("sensor.shelly_phase_a_power", 1)]
    assert coord.p1_entities[Phase.l2] == [("sensor.huawei_phase_b_active_power", 1)]
    assert coord.p1_entities[Phase.l3] == [("sensor.meter_phase_c_power", 1)]


def test_track_p1_dutch_phases_map(monkeypatch) -> None:
    # a HomeWizard in a Dutch HA names its phases "Vermogen fase 1/2/3": they are phases, not totals that count the grid twice
    entities = [power_entity("sensor.p1_meter_vermogen"), power_entity("sensor.p1_meter_vermogen_fase_1"), power_entity("sensor.p1_meter_vermogen_fase_2"), power_entity("sensor.p1_meter_vermogen_fase_3")]
    coord, _ = make_coordinator(monkeypatch, entities)
    coord._track_p1("device")
    assert coord.p1_entities[Phase.all] == [("sensor.p1_meter_vermogen", 1)]
    assert coord.p1_entities[Phase.l1] == [("sensor.p1_meter_vermogen_fase_1", 1)]
    assert coord.p1_entities[Phase.l2] == [("sensor.p1_meter_vermogen_fase_2", 1)]
    assert coord.p1_entities[Phase.l3] == [("sensor.p1_meter_vermogen_fase_3", 1)]


def test_track_p1_reads_the_phases_on_child_devices(monkeypatch) -> None:
    # HA 2026.12: a Shelly Pro 3EM puts each phase on a child device, kept in child_devices and not in devices
    on_device = {"meter": [power_entity("sensor.shellypro3em_total_active_power")], **{f"ph_{p}": [power_entity(f"sensor.shellypro3em_phase_{p}_active_power")] for p in "abc"}}
    coord, _ = make_coordinator(monkeypatch, [])
    registry = SimpleNamespace(devices=[], child_devices=[SimpleNamespace(id=f"ph_{p}", parent_device_id="meter") for p in "abc"])
    monkeypatch.setattr(coordinator_module.dr, "async_get", lambda hass: registry)
    monkeypatch.setattr(coordinator_module.er, "async_entries_for_device", lambda reg, did: on_device[did])
    coord._track_p1("meter")
    assert coord.p1_entities[Phase.all] == [("sensor.shellypro3em_total_active_power", 1)]
    assert [coord.p1_entities[p] for p in (Phase.l1, Phase.l2, Phase.l3)] == [[(f"sensor.shellypro3em_phase_{p}_active_power", 1)] for p in "abc"]


def test_track_p1_skips_the_capacity_tariff_entities(monkeypatch) -> None:
    # a HomeWizard P1 in Belgium also gives the monthly peak and the quarter average in W; added to the total they fake an import
    entities = [
        power_entity("sensor.p1_digital_meter_power", platform="homewizard"),
        power_entity("sensor.p1_digital_meter_peak_demand_current_month", platform="homewizard"),
        power_entity("sensor.p1_digital_meter_active_average_demand", platform="homewizard"),
    ]
    coord, calls = make_coordinator(monkeypatch, entities)
    coord._track_p1("device")
    assert coord.p1_entities[Phase.all] == [("sensor.p1_digital_meter_power", 1)]
    assert [e for e, _, _ in calls] == ["sensor.p1_digital_meter_power"]


def test_track_p1_skips_the_statistics_entities(monkeypatch: pytest.MonkeyPatch) -> None:
    # Tibber's average, minimum and maximum, DSMR's threshold and HomeWizard's battery group are no grid readings
    keys = ("power", "average_power", "min_power", "max_power", "actual_threshold_electricity", "battery_group_power")
    coord, _ = make_coordinator(monkeypatch, [power_entity(f"sensor.meter_{key}") for key in keys])
    coord._track_p1("device")
    assert coord.p1_entities[Phase.all] == [("sensor.meter_power", 1)]


def test_track_p1_huawei_phase_sign_flips(monkeypatch) -> None:
    # Huawei signs the grid export-positive, so its phases are negated against the import-positive convention
    entities = [
        power_entity("sensor.power_meter_active_power", platform="huawei_solar", uid="HV1_power_meter_active_power"),  # a total so no notification is raised
        *(power_entity(f"sensor.inverter_phase_{p}_active_power", platform="huawei_solar", uid=f"HV1_active_grid_{p.upper()}_power") for p in "abc"),  # the name says inverter, the unique_id says grid
    ]
    coord, _ = make_coordinator(monkeypatch, entities)
    coord._track_p1("device")
    assert coord.p1_entities[Phase.l1] == [("sensor.inverter_phase_a_active_power", -1)]
    assert coord.p1_entities[Phase.all] == [("sensor.power_meter_active_power", -1)]


@pytest.mark.parametrize(("platform", "sensors", "total", "phases"), [
    # per brand its Dutch entity names with the unique_id key the integration gives them, and what the grid total and the phases are
    ("dsmr", {"verbruikt_vermogen": "current_electricity_usage", "geproduceerd_vermogen": "current_electricity_delivery", "actuele_drempelwaarde_elektriciteit": "actual_threshold_electricity", **{f"verbruikt_vermogen_fase_l{n}": f"instantaneous_active_power_l{n}_positive" for n in (1, 2, 3)}, **{f"geproduceerd_vermogen_fase_l{n}": f"instantaneous_active_power_l{n}_negative" for n in (1, 2, 3)}}, {"verbruikt_vermogen": 1, "geproduceerd_vermogen": -1}, 2),
    ("tibber", {"vermogen": "rt_power", "opgewekt_vermogen": "rt_powerProduction", "gemiddeld_vermogen": "rt_averagePower", "minimaal_vermogen": "rt_minPower", "maximaal_vermogen": "rt_maxPower"}, {"vermogen": 1, "opgewekt_vermogen": -1}, 0),
    ("youless", {"huidig_stroomverbruik": "usage", "extra_stroomverbruik": "extra_usage", "gemiddelde_piek": "average_peak", "maandpiek": "month_peak", **{f"vermogen_fase_{n}": f"phase_{n}_power" for n in (1, 2, 3)}}, {"huidig_stroomverbruik": 1}, 1),
    ("anker_solix", {"grid_power": "grid_power_signed", "grid_usage": "grid_to_home_power", "grid_export": "photovoltaic_to_grid_power", **{f"grid_power_l{n}": f"grid_power_signed_l{n}" for n in (1, 2, 3)}}, {"grid_power": 1}, 1),
    ("plugwise", {"netto_elektriciteit": "net_electricity_point", **{f"elektriciteitsverbruik_fase_{w}": f"electricity_phase_{w}_consumed" for w in ("one", "two", "three")}}, {"netto_elektriciteit": 1}, 1),
    ("discovergy", {"totaal_vermogen": "power", **{f"vermogen_fase_{n}": f"power{n}" for n in (1, 2, 3)}}, {"totaal_vermogen": 1}, 1),
])
def test_track_p1_reads_the_unique_id_in_any_language(monkeypatch, platform: str, sensors: dict, total: dict, phases: int) -> None:
    coord, _ = make_coordinator(monkeypatch, [power_entity(f"sensor.meter_{name}", platform=platform, uid=f"E0012345_{key}") for name, key in sensors.items()])
    coord._track_p1("device")
    assert coord.p1_entities[Phase.all] == [(f"sensor.meter_{name}", sign) for name, sign in total.items()]
    assert [len(coord.p1_entities[phase]) for phase in (Phase.l1, Phase.l2, Phase.l3)] == [phases] * 3


def test_track_p1_stops_without_one_net_or_one_pair(monkeypatch, caplog) -> None:
    # a lone phase_1 is no phase: with the total next to it the grid would count twice, so the regulator gets no total and the user is told what was found
    said = []
    monkeypatch.setattr(coordinator_module.persistent_notification, "async_create", lambda hass, text, *a: said.append(text))
    coord, calls = make_coordinator(monkeypatch, [power_entity("sensor.p1_power"), power_entity("sensor.p1_power_phase_1")])
    with caplog.at_level("INFO"):
        coord._track_p1("device")
    assert coord.p1_entities == [[], [], [], []] and not calls
    assert "found: sensor.p1_power, sensor.p1_power_phase_1" in said[0]
    assert "P1 meter  (auto)" in caplog.text, "what was chosen is in the log"

    # one phase configured: the lone phase sensor only stays out of the total
    coord.distribution.phases = 1
    coord._track_p1("device")
    assert coord.p1_entities == [[("sensor.p1_power", 1)], [], [], []]


def test_track_p1_takes_the_users_own_entities(monkeypatch) -> None:
    # the meter gives two totals; the user's own choice replaces them and the phases stay those of the device
    coord, calls = make_coordinator(monkeypatch, [power_entity("sensor.p1_power"), power_entity("sensor.p1_other_power"), *(power_entity(f"sensor.p1_power_phase_{n}") for n in (1, 2, 3))])
    coord.hass.states = SimpleNamespace(get=lambda eid: SimpleNamespace(state="1", attributes={"unit_of_measurement": "kW" if eid == "sensor.my_export" else "W"}))
    d = coord.distribution
    d.p1_source, d.p1_total = "total", "sensor.my_net"
    coord._track_p1("device")
    assert coord.p1_entities[Phase.all] == [("sensor.my_net", 1)] and coord.p1_entities[Phase.l1] == [("sensor.p1_power_phase_1", 1)]
    assert [e for e, _, _ in calls] == ["sensor.my_net"]

    d.p1_source, d.p1_consumed, d.p1_produced = "pair", "sensor.my_import", "sensor.my_export"
    coord._track_p1("device")
    assert coord.p1_entities[Phase.all] == [("sensor.my_import", 1), ("sensor.my_export", -1000)]


def test_track_p1_takes_the_users_own_entity_without_a_device(monkeypatch) -> None:
    # a template sensor has no device: no meter entities, the own entity is the total
    coord, calls = make_coordinator(monkeypatch, [])
    coord.hass.states = SimpleNamespace(get=lambda eid: SimpleNamespace(state="1", attributes={"unit_of_measurement": "W"}))
    d = coord.distribution
    d.p1_source, d.p1_total = "total", "sensor.my_net"
    coord._track_p1("")
    assert coord.p1_entities == [[("sensor.my_net", 1)], [], [], []]
    assert [e for e, _, _ in calls] == ["sensor.my_net"]


def test_track_p1_lets_the_previous_meter_go(monkeypatch) -> None:
    # a new meter choice drops the registrations of the one before, so the old meter no longer feeds the regulator
    coord, _ = _coord()
    coord.hass.states = SimpleNamespace(get=lambda eid: None)
    released = []
    coord._p1_unsubs = [lambda: released.append("old")]
    monkeypatch.setattr(coordinator_module.er, "async_entries_for_device", lambda reg, did: [power_entity("sensor.p1_power")])
    monkeypatch.setattr(coordinator_module, "async_track_state_change_event", lambda hass, ids, handler: lambda: released.append(ids[0]))
    monkeypatch.setattr(coordinator_module, "async_track_entity_registry_updated_event", lambda hass, ids, action: lambda: released.append("registry"))
    coord._track_p1("device")
    assert released == ["old"] and len(coord._p1_unsubs) == 2
    coord._p1_unsubs[0]()
    assert released == ["old", "sensor.p1_power"]


def test_track_p1_follows_a_renamed_entity(monkeypatch) -> None:
    # a renamed entity of the P1 device is collected again; a renamed own entity keeps its place under its new id, in the settings too
    coord, _ = make_coordinator(monkeypatch, [power_entity("sensor.p1_power_new")])
    coord.hass.states = SimpleNamespace(get=lambda eid: SimpleNamespace(state="1", attributes={"unit_of_measurement": "W"}))
    saved: list = []
    coord._driver_save = lambda obj: asyncio.sleep(0, saved.append(obj.p1_total))
    renamed = lambda old, new: asyncio.run(coord._p1_renamed(SimpleNamespace(data={"action": "update", "entity_id": new, "old_entity_id": old, "changes": {}})))
    renamed("sensor.p1_power", "sensor.p1_power_new")
    assert coord.p1_entities[Phase.all] == [("sensor.p1_power_new", 1)] and saved == []
    d = coord.distribution
    d.p1_source, d.p1_total = "total", "sensor.my_net"
    renamed("sensor.my_net", "sensor.my_net_new")
    assert d.p1_total == "sensor.my_net_new" and saved == ["sensor.my_net_new"] and coord.p1_entities[Phase.all] == [("sensor.my_net_new", 1)]


def test_the_settings_come_from_the_entry_through_their_cast() -> None:
    # the entry data holds a section per object under its key; each value is cast to the field's type
    coord, _ = _coord(data={"distribution": {"max_kw": "11", "max_output": 800.0, "p1_device": "meter"}, "zendure": {"apptoken": "token", "mqtt_port": 1884.0, "mqtt_log": 1}})
    coord.apply_settings()
    assert coord.distribution.id == "distribution" and coord.zendure.id == "zendure"
    assert coord.distribution.max_kw == 11.0 and coord.distribution.max_output == 800 and isinstance(coord.distribution.max_output, int)
    assert coord.distribution.p1_device == "meter" and coord.distribution.phase_limit_w == 11000 / 3
    assert coord.zendure.apptoken == "token" and coord.zendure.mqtt_port == 1884 and isinstance(coord.zendure.mqtt_port, int) and coord.zendure.mqtt_log is True
    assert not hasattr(coord.distribution, "mqtt_log"), "the raw log is the driver's setting"


def test_changed_settings_leave_nothing_running_after_the_reload() -> None:
    # Reconfigure changes the entry data and reloads: the unload runs while the update listener is at work, and nothing may start after it
    async def run() -> None:
        coord, entry = _coord(data={"distribution": {"p1_device": "meter"}, "zendure": {"apptoken": "old"}})
        coord.apply_settings()
        unloaded, started = asyncio.Event(), []

        async def connect() -> None:
            await unloaded.wait()
            started.append("connection")

        async def saved() -> None:
            pass

        coord.zendure.connect, coord.zendure.unload, coord._store_save = connect, saved, saved
        coord._track_p1 = lambda device_id: started.append("P1 meter")
        entry.data = MappingProxyType({**entry.data, "zendure": {"apptoken": "new"}})
        updated = asyncio.create_task(coord._entry_updated(coord.hass, entry))
        await asyncio.sleep(0)
        await coord.unload()
        unloaded.set()
        await updated
        assert started == []

    asyncio.run(run())


def test_a_device_is_built_from_its_subentry_and_follows_it() -> None:
    async def run() -> None:
        coord, entry = _coord(_sub("01Z", "zendure", "SF800_88", product="solarFlow800", sn="WOB1NHMAEA88", device_id="dev1", prodkey="a4ss5P"))
        coord.sync_devices()
        device = coord.zendure.devices["WOB1NHMAEA88"]
        assert device in coord.devices and device in coord.distribution.devices and device.name == "SF800_88"
        assert entry.subentries["01Z"].data["stable_name"] == "SF800_88", "the name the ids are built on is kept in the subentry"
        assert entry.subentries["01Z"].data["allow_control"] is True, "what the build knows reaches the subentry right after it"

        # a rename changes only what is shown
        coord.hass.config_entries.async_update_subentry(entry, entry.subentries["01Z"], title="Garage")
        coord.sync_subentries()
        assert device.title == "Garage" and device.name == "SF800_88"

        # allow_control off: the device leaves the fleet and its own field follows; on again, it comes back
        coord.hass.config_entries.async_update_subentry(entry, entry.subentries["01Z"], data={**entry.subentries["01Z"].data, "allow_control": False})
        coord.sync_devices()
        assert device.allow_control is False and device not in coord.distribution.devices
        coord.hass.config_entries.async_update_subentry(entry, entry.subentries["01Z"], data={**entry.subentries["01Z"].data, "allow_control": True})
        coord.sync_devices()
        assert device.allow_control is True and device in coord.distribution.devices

        # a removed subentry drops the device through the driver
        coord.hass.config_entries.async_remove_subentry(entry, "01Z")
        coord.sync_devices()
        assert "WOB1NHMAEA88" not in coord.zendure.devices and device not in coord.devices and device not in coord.distribution.devices

    asyncio.run(run())


def test_a_duplicate_name_gets_a_suffix() -> None:
    coord, entry = _coord(_sub("01A", "solar_panel", "Zuid"), _sub("01B", "solar_panel", "zuid"))
    coord.sync_subentries()
    assert entry.subentries["01B"].title == "zuid 2" and entry.subentries["01A"].title == "Zuid"


def test_a_find_becomes_a_subentry_under_the_driver_id() -> None:
    coord, entry = _coord()
    sid = coord.zendure.on_discovered({"sn": "WOB1NHMAEA88", "product": "solarFlow800", "device_id": "", "prodkey": "", "ip": "", "blemac": "", "family": "SF800"})
    sub = entry.subentries[sid]
    assert (sub.subentry_type, sub.title, sub.unique_id) == ("zendure", "SF800_88", "zendure_WOB1NHMAEA88") and "family" not in sub.data
    assert coord.zendure.on_discovered({"sn": "WOB1NHMAEA88", "family": "SF800"}) is None, "a known serial is not added twice"


OLD_MOVE = {"remove_config_entry_id": "entry", "remove_config_subentry_id": None}
NEW_MOVE = {"new_config_entry_id": "entry", "new_config_subentry_id": "01Z"}


@pytest.mark.parametrize(("members", "expected"), [
    # before HA 2026.8 a device lists its subentries per entry: one in the main entry (None) joins its subentry, then leaves the main entry
    ([{"config_entries_subentries": {"entry": s}} for s in ({None, "01Z"}, {None}, {"01Z"}, {None})], [("add", {("zendure_ha", "SN1")}, "01Z"), ("update", "d1", OLD_MOVE), ("add", {("zendure_ha", "pack")}, "01Z"), ("update", "d2", OLD_MOVE)]),
    # from HA 2026.8 a device has one entry and one subentry: one outside its subentry moves there in one call, config_entries_subentries is never read
    ([{"config_entry_id": "entry", "config_subentry_id": s} for s in (None, None, "01Z", None)], [("update", "d1", NEW_MOVE), ("update", "d2", NEW_MOVE)]),
])
def test_a_migrated_device_and_its_packs_leave_the_main_entry(monkeypatch, members, expected) -> None:
    # 1.x left the device and its packs members of the main entry: they move to the device's subentry; d3 is there already, d4 hangs under another device
    calls = []
    dev, pack, done, other = (SimpleNamespace(id=f"d{i + 1}", identifiers={("zendure_ha", ident)}, via_device_id=via, **m) for i, (ident, via, m) in enumerate(zip(("SN1", "pack", "pack2", "x"), (None, "d1", "d1", "dx"), members)))
    registry = SimpleNamespace(devices=[dev, pack, done, other], async_get_or_create=lambda **kw: calls.append(("add", kw["identifiers"], kw["config_subentry_id"])), async_update_device=lambda device_id, **kw: calls.append(("update", device_id, kw)))
    coord, _ = _coord()
    monkeypatch.setattr(coordinator_module.dr, "async_get", lambda hass: registry)
    monkeypatch.setattr(coordinator_module, "device_by_identifier", lambda hass, identifier: dev if identifier == "SN1" else None)
    coord.leave_main_entry(SimpleNamespace(device_id="SN1", subentry_id="01Z"))
    assert calls == expected


def test_track_takes_the_unit_from_a_state_that_comes_later(monkeypatch) -> None:
    # a kW sensor without a state when it is tracked (its integration loads later): its first value still reads in watts
    coord, _ = _coord()
    coord.hass.states = SimpleNamespace(get=lambda eid: None)
    handlers = []
    monkeypatch.setattr(coordinator_module, "ha_callback", lambda f: f)  # the HA stub's decorator is a dummy
    monkeypatch.setattr(coordinator_module, "async_track_state_change_event", lambda hass, ids, handler: handlers.append(handler) or (lambda: None))
    got = []
    coord.track("sensor.solax_ac_power", got.append)
    handlers[0](SimpleNamespace(data={"new_state": SimpleNamespace(state="2.5", attributes={"unit_of_measurement": "kW"})}))
    assert got == [2500.0]
