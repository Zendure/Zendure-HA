"""Distribution unit tests: fleet dispatch over contract fakes with simulated time."""

import asyncio
from datetime import datetime
from types import SimpleNamespace

import pytest

from conftest import fake_hass
import custom_components.zendure_ha.distribution as distribution_module
from custom_components.zendure_ha.binary_sensor import HaBinarySensor
from custom_components.zendure_ha.const import DistributionMode, Phase
from custom_components.zendure_ha.device import DeviceState, DistributionDevice, ProfileCharge, ProfileDischarge
from custom_components.zendure_ha.distribution import Distribution
from custom_components.zendure_ha.number import HaNumber
from custom_components.zendure_ha.select import HaSelect
from custom_components.zendure_ha.switch import HaSwitch
from custom_components.zendure_ha.sensor import HaSensor

for cls in (HaSensor, HaNumber, HaBinarySensor, HaSelect, HaSwitch):
    cls.add = staticmethod(lambda *a, **k: None)  # no HA platform in tests


class FakeDevice(DistributionDevice):
    # contract fake: stores the clamped command, returns the current power_actual
    def __init__(self, device_id: str, soc: float, power: int = 2400, kwh: float = 10.0) -> None:
        super().__init__(fake_hass(), device_id, [ProfileDischarge(power), ProfileCharge(-power)])
        self.soc = soc
        self.kwh = self.kwh = kwh
        self.state = DeviceState.ACTIVE  # under our control; EXTERNAL is excluded from the order
        self.heard: DistributionMode | None = None  # the fleet mode of the last power call

    def power(self, watts: int, mode: DistributionMode) -> int:
        self.power_setpoint = max(self.power_profile[1].power, min(self.power_profile[0].power, int(watts)))
        self.heard = mode
        return self.power_actual

    def power_off(self) -> None:
        self.power_setpoint = 0
        self.state = DeviceState.EXTERNAL


def make_distribution(devices: list[FakeDevice], mode: DistributionMode = DistributionMode.SMART) -> Distribution:
    hass = fake_hass()
    dist = Distribution(hass, "entry")
    dist.devices = list(devices)
    dist.wear_date = float("inf")
    dist.mode = mode
    for e in dist.entities.values():
        e.hass = None
    return dist


def tick(dist: Distribution, demand: int, now: float) -> None:
    # one live tick: P1 shows what the fleet does not yet cover, then every device follows its setpoint perfectly
    p1 = demand - sum(d.power_actual for d in dist.devices)
    asyncio.run(dist._process_p1(int(p1), dist.power, now))
    for d in dist.devices:
        d.power_actual = d.power_setpoint


def run(dist: Distribution, demand: int, start: float, ticks: int) -> float:
    now = start
    for _ in range(ticks):
        now += 1.0
        tick(dist, demand, now)
    return now


def test_single_device_takes_the_demand() -> None:
    d1, d2 = FakeDevice("d1", 60.0), FakeDevice("d2", 30.0)
    dist = make_distribution([d1, d2])
    run(dist, 500, 1000.0, 10)
    assert 480 <= d1.power_setpoint <= 500  # highest SoC leads the discharge order
    assert d2.power_setpoint == 0


def test_a_self_regulating_device_is_not_counted_as_fleet_output() -> None:
    steered, external = FakeDevice("steered", 60.0), FakeDevice("external", 60.0)
    external.state = DeviceState.EXTERNAL  # regulates itself, so its power is already in the meter reading
    dist = make_distribution([steered, external])
    now = 1000.0
    for _ in range(15):
        now += 1.0
        external.power_actual = 500  # keeps delivering on its own decision
        asyncio.run(dist._process_p1(int(800 - steered.power_actual - external.power_actual), dist.power, now))
        steered.power_actual = steered.power_setpoint
    assert 280 <= steered.power_setpoint <= 300, "the steered device covers only what the meter still shows, not the external 500 W as well"
    assert external.power_setpoint == 0, "an external device gets no command"


@pytest.mark.parametrize(("smart_mode", "grid_in", "home_out", "grid_off_power", "share"), [
    (0, 1021, 0, 1008, 0),  # idle: the socket runs through the grid side
    (1, 0, 0, 1072, 0),  # idle: the battery feeds the socket, P1 does not see it
    (0, 1258, 0, 1059, -199),  # charging 200
    (1, 200, 0, 1065, -200),
    (0, 860, 0, 1061, 201),  # discharging 200: the house gets nothing, the grid side carries the socket less the battery
    (1, 0, 199, 1075, 199),
    (0, 0, 300, -300, 0),  # a micro inverter feeds 300 W in through the socket, out through the grid side
    (1, 0, 0, -300, 0),  # the same feed-in with smartMode 1 goes into the battery, the grid side stays at the setpoint
])
def test_the_off_grid_socket_counts_by_smart_mode(smart_mode: int, grid_in: int, home_out: int, grid_off_power: int, share: int) -> None:
    # measured on a SolarFlow 2400 AC with about 1060 W on its socket: the fleet counts the battery's share in the house, the device's own rounding aside
    d = FakeDevice("d", 50.0)
    d.power_actual, d.grid_off_power, d.smart_mode = home_out - grid_in, grid_off_power, smart_mode
    dist = make_distribution([d])
    assert abs(dist.update_telemetry(0) - share) <= 15


def test_deadband_does_not_dispatch() -> None:
    d1 = FakeDevice("d1", 60.0)
    dist = make_distribution([d1])
    run(dist, 10, 1000.0, 5)
    assert d1.power_setpoint == 0


def test_dead_zone_drives_the_fleet_to_zero() -> None:
    d1 = FakeDevice("d1", 60.0)
    dist = make_distribution([d1])
    run(dist, 500, 1000.0, 10)
    assert d1.power_setpoint > 400
    run(dist, 30, 1010.0, 20)  # inside +/-RANGE_MIN: setpoint 0 in the current direction
    assert d1.power_setpoint == 0
    assert dist.charging is False


def test_off_mode_does_not_dispatch() -> None:
    d1 = FakeDevice("d1", 60.0)
    dist = make_distribution([d1], DistributionMode.OFF)
    run(dist, 2000, 1000.0, 5)
    assert d1.power_setpoint == 0


def test_mode_off_releases_all_devices() -> None:
    d1 = FakeDevice("d1", 60.0)
    dist = make_distribution([d1])
    run(dist, 500, 1000.0, 5)
    assert d1.power_setpoint > 0
    asyncio.run(dist.update_mode(SimpleNamespace(value=0), None))
    assert d1.power_setpoint == 0 and d1.state == DeviceState.EXTERNAL


def test_manual_mode_uses_fixed_setpoint() -> None:
    d1 = FakeDevice("d1", 60.0)
    dist = make_distribution([d1], DistributionMode.MANUAL)
    dist.manual_power = 700
    run(dist, 100, 1000.0, 10)
    assert 650 <= d1.power_setpoint <= 700


def test_mode_clamp_discharge_only() -> None:
    d1 = FakeDevice("d1", 60.0)
    dist = make_distribution([d1], DistributionMode.SMART_DISCHARGING)
    run(dist, -1500, 1000.0, 10)  # export: a discharge-only fleet must not charge
    assert d1.power_setpoint == 0


def test_mode_clamp_charge_only() -> None:
    d1 = FakeDevice("d1", 60.0)
    dist = make_distribution([d1], DistributionMode.SMART_CHARGING)
    run(dist, 1500, 1000.0, 10)  # import: a charge-only fleet must not discharge
    assert d1.power_setpoint == 0


def test_discharge_prefers_fuller() -> None:
    full, empty = FakeDevice("full", 90.0), FakeDevice("empty", 20.0)
    dist = make_distribution([empty, full])
    run(dist, 600, 1000.0, 10)  # inside the zone of one device, so the order decides alone
    assert full.power_setpoint > 0
    assert empty.power_setpoint == 0


class PhaseDevice(FakeDevice):
    # a device with the entities the detection reads: its phase select and its home in/output
    def entity_create(self) -> None:
        from custom_components.zendure_ha.const import PhaseModi

        HaSelect(self, "power_phase", PhaseModi)
        HaSensor(self, "home_output", uom="W")
        HaSensor(self, "home_input", uom="W")
        for key in ("home_output", "home_input"):
            self.entities[key].entity_id = f"sensor.{self.device_id}_{key}"


def phase_fleet(monkeypatch, jumps: dict[str, list[tuple[float, float]]]) -> tuple[Distribution, PhaseDevice, PhaseDevice]:  # noqa: ANN001
    # two devices on a three-phase meter; the recorder is replaced by the given jumps
    d1, d2 = PhaseDevice("d1", 60.0), PhaseDevice("d2", 60.0)
    dist = make_distribution([d1, d2], DistributionMode.MANUAL)
    dist.p1_entities = [[], [("sensor.l1", 1.0)], [("sensor.l2", 1.0)], [("sensor.l3", 1.0)]]
    dist.solar_panels = []

    class Recorder:
        async def async_add_executor_job(self, fn, *args):
            return fn(*args)  # the matching runs inline instead of on the recorder's thread

    monkeypatch.setattr(distribution_module, "get_instance", lambda hass: Recorder())
    monkeypatch.setattr(dist, "read_jumps", lambda ids: {eid: sorted(jumps.get(eid, [])) for eid in ids})
    return dist, d1, d2


def test_phase_detection_matches_jumps_and_clears_the_second_device_in_the_next_round(monkeypatch) -> None:  # noqa: ANN001
    # d1 steps alone twelve times and L2 follows one to one; d2 only ever steps together with d1, so it is
    # blocked in the first round and read in the second, with d1's jump given back to L2
    jumps: dict[str, list[tuple[float, float]]] = {"sensor.d1_home_output": [], "sensor.d2_home_output": [], "sensor.l2": [], "sensor.l3": []}
    for k in range(1, 13):
        t = 1000.0 * k
        jumps["sensor.d1_home_output"].append((t, 500.0))
        jumps["sensor.l2"].append((t + 1, -500.0))
        t = 1000.0 * k + 500
        jumps["sensor.d1_home_output"].append((t, 400.0))
        jumps["sensor.d2_home_output"].append((t, 600.0))
        jumps["sensor.l2"].append((t + 1, -400.0))
        jumps["sensor.l3"].append((t + 1, -600.0))
    dist, d1, d2 = phase_fleet(monkeypatch, jumps)
    asyncio.run(dist.detect_phases())
    assert d1.power_phase is Phase.l2
    assert d2.power_phase is Phase.l3


def test_phase_detection_leaves_a_device_whose_step_spreads_over_the_phases(monkeypatch) -> None:  # noqa: ANN001
    # a three-phase device lowers every phase by a third: no phase stands out, so nothing is set
    jumps: dict[str, list[tuple[float, float]]] = {"sensor.d1_home_output": [], "sensor.l1": [], "sensor.l2": [], "sensor.l3": []}
    for k in range(1, 13):
        t = 1000.0 * k
        jumps["sensor.d1_home_output"].append((t, 900.0))
        for phase in ("sensor.l1", "sensor.l2", "sensor.l3"):
            jumps[phase].append((t + 1, -300.0))
    dist, d1, _ = phase_fleet(monkeypatch, jumps)
    asyncio.run(dist.detect_phases())
    assert d1.power_phase is None


def test_charge_prefers_emptier() -> None:
    full, empty = FakeDevice("full", 80.0), FakeDevice("empty", 20.0)
    dist = make_distribution([full, empty], DistributionMode.SMART_CHARGING)
    run(dist, -600, 1000.0, 15)  # inside one zone; the reversal countdown runs first
    assert empty.power_setpoint < 0
    assert full.power_setpoint == 0


def test_full_battery_not_charged() -> None:
    full = FakeDevice("full", 90.0)  # at soc_max: no charge headroom
    dist = make_distribution([full], DistributionMode.SMART_CHARGING)
    run(dist, -2000, 1000.0, 15)
    assert full.power_setpoint == 0


def test_empty_battery_not_discharged() -> None:
    empty = FakeDevice("empty", 5.0)  # below soc_min: no discharge headroom
    dist = make_distribution([empty])
    run(dist, 500, 1000.0, 10)
    assert empty.power_setpoint == 0
    run(dist, -1500, 1010.0, 15)  # solar surplus: charging is still allowed
    assert empty.power_setpoint < 0


def test_order_ranks_by_soc() -> None:
    a, b, c = FakeDevice("a", 30.0), FakeDevice("b", 60.0), FakeDevice("c", 85.0)
    dist = make_distribution([a, b, c])
    run(dist, 500, 1000.0, 1)
    assert dist.profile[False].order == [c, b, a]  # fuller first for discharge
    assert dist.profile[True].order == [a, b, c]  # emptier first for charge


def test_order_quantizes_the_soc() -> None:
    a, b = FakeDevice("a", 62.0), FakeDevice("b", 68.0)
    dist = make_distribution([a, b])
    run(dist, 500, 1000.0, 1)
    assert dist.profile[False].order == [a, b]  # same 10% bucket: fleet order wins, the 6% difference does not
    dist2 = make_distribution([FakeDevice("a", 62.0), FakeDevice("b", 78.0)])
    run(dist2, 500, 1000.0, 1)
    assert [d.device_id for d in dist2.profile[False].order] == ["b", "a"]  # a real bucket difference does rank


def test_wear_balance_prefers_less_cycled() -> None:
    fresh, worn = FakeDevice("fresh", 70.0), FakeDevice("worn", 70.0)
    fresh.wear = 2.0
    worn.wear = 20.0
    dist = make_distribution([worn, fresh])
    run(dist, 600, 1000.0, 10)  # inside the zone of one device
    assert dist.profile[False].order[0] is fresh
    assert fresh.power_setpoint > 0 and worn.power_setpoint == 0


def test_direction_change_waits_for_the_integral() -> None:
    d1 = FakeDevice("d1", 60.0)
    dist = make_distribution([d1])
    now = run(dist, 500, 1000.0, 10)
    tick(dist, -800, now + 1.0)  # opposite demand: first sample only arms the confirmation
    tick(dist, -800, now + 2.0)  # second sample: fleet to zero, countdown starts
    assert d1.power_setpoint == 0 and dist.charging is False
    run(dist, -800, now + 2.0, 6)
    assert dist.charging is True and d1.power_setpoint < 0


def test_reverse_factor_raises_on_quick_flips() -> None:
    d1 = FakeDevice("d1", 60.0)
    dist = make_distribution([d1])
    now = run(dist, 500, 1000.0, 10)
    dist.profile[True].last_change = now  # the fleet reversed to charging moments ago
    tick(dist, -800, now + 30.0)  # the first opposite sample arms the countdown
    assert dist.reverse_delta == 5 * dist.profile[True].reverse_ws  # within a minute: 5x
    dist2 = make_distribution([FakeDevice("d1", 60.0)])
    now = run(dist2, 500, 1000.0, 10)
    tick(dist2, -800, now + 30.0)
    assert dist2.reverse_delta == dist2.profile[True].reverse_ws  # no recent flip: 1x


def test_stray_device_is_stopped_again() -> None:
    d1, d2 = FakeDevice("d1", 60.0), FakeDevice("d2", 50.0)
    d1.power_setpoint = d1.power_actual = 200
    d2.power_setpoint = d2.power_actual = 300  # left over from an earlier mode: it delivers, so it runs along at first
    dist = make_distribution([d1, d2])
    now = run(dist, 500, 1000.0, 5)
    assert d1.power_setpoint > 0 and d2.power_setpoint > 0
    run(dist, 500, now, 60)  # two devices are too wide a set for 500 W: the emptiest one sits under 15 % of its maximum and is stopped once its time is up
    assert d1.power_setpoint == 500 and d2.power_setpoint == 0


def test_no_dispatch_while_capacity_is_unknown() -> None:
    d1 = FakeDevice("d1", 60.0, kwh=0.0)  # discovered, but no packData yet
    d1.state = DeviceState.CREATED
    dist = make_distribution([d1], DistributionMode.MANUAL)
    dist.manual_power = 500
    run(dist, 0, 1000.0, 5)
    assert d1.power_setpoint == 0  # a device without capacity cannot be ranked, so the order stays empty


def test_dispatch_starts_as_soon_as_capacity_arrives() -> None:
    d1 = FakeDevice("d1", 60.0, kwh=0.0)
    d1.state = DeviceState.CREATED
    dist = make_distribution([d1], DistributionMode.MANUAL)
    d1.on_invalidate = dist.on_invalidate  # the driver wires this on every distribution device
    dist.manual_power = 500
    now = run(dist, 0, 1000.0, 3)
    assert d1.power_setpoint == 0

    d1.kwh = 10.0  # packData arrives and the device reports for the first time
    d1.set_state(DeviceState.ACTIVE)
    run(dist, 0, now, 3)
    assert d1.power_setpoint > 0  # without the invalidation the empty order would stay frozen for 10 minutes


def test_capacity_counts_the_usable_band_of_reporting_devices() -> None:
    d1, d2 = FakeDevice("d1", 50.0, kwh=10.0), FakeDevice("d2", 50.0, kwh=10.0)
    d2.state = DeviceState.OFFLINE
    dist = make_distribution([d1, d2])
    dist.on_invalidate()
    assert dist.capacity == 8.0  # 10 kWh over the 10-90% band; the offline device does not count


def test_fleet_soc_is_a_percentage_of_the_usable_band() -> None:
    d1 = FakeDevice("d1", 50.0, kwh=10.0)
    dist = make_distribution([d1], DistributionMode.MANUAL)
    dist.on_invalidate()
    run(dist, 0, 1000.0, 1)
    assert dist.entities["soc"].state == 50.0  # 4 kWh available of the 8 kWh band


def test_fleet_soc_is_unknown_while_every_battery_is_offline() -> None:
    d1 = FakeDevice("d1", 50.0, kwh=10.0)
    dist = make_distribution([d1], DistributionMode.MANUAL)
    d1.on_invalidate = dist.on_invalidate
    dist.on_invalidate()
    now = run(dist, 0, 1000.0, 1)
    d1.set_state(DeviceState.OFFLINE)
    now = run(dist, 0, now, 1)
    assert dist.entities["soc"].state is None and dist.entities["available_kwh"].state is None
    # back at its lower limit: empty, which is a known value
    d1.soc = d1.soc_min
    d1.set_state(DeviceState.ACTIVE)
    run(dist, 0, now, 1)
    assert dist.entities["soc"].state == 0 and dist.entities["available_kwh"].state == 0


def test_fleet_soc_counts_a_battery_outside_our_control() -> None:
    d1, d2 = FakeDevice("d1", 50.0, kwh=10.0), FakeDevice("d2", 50.0, kwh=10.0)
    dist = make_distribution([d1, d2], DistributionMode.OFF)
    d2.state = DeviceState.EXTERNAL
    dist.on_invalidate()
    now = run(dist, 0, 1000.0, 1)
    assert dist.entities["soc"].state == 50.0 and dist.entities["available_kwh"].state == 8.0
    # the fleet off: every battery is on its own, what is in them stays
    dist.power_off()
    run(dist, 0, now, 1)
    assert dist.entities["soc"].state == 50.0 and dist.entities["available_kwh"].state == 8.0


def test_state_change_invalidates_the_order_on_both_sides() -> None:
    d1 = FakeDevice("d1", 60.0)
    d1.state = DeviceState.EXTERNAL  # outside our control, so the step below is a real crossing
    dist = make_distribution([d1])
    d1.on_invalidate = dist.on_invalidate

    dist.order_date = 5000.0
    d1.set_state(DeviceState.ACTIVE)  # joins the fleet
    assert dist.order_date == 0

    dist.order_date = 5000.0
    d1.set_state(DeviceState.CONFIRM)  # stays in control, no re-ranking
    assert dist.order_date == 5000.0

    d1.set_state(DeviceState.OFFLINE)  # drops out
    assert dist.order_date == 0


def test_state_change_without_a_hook_is_safe() -> None:
    d1 = FakeDevice("d1", 60.0)  # not attached to a distribution yet
    d1.set_state(DeviceState.OFFLINE)
    assert d1.state == DeviceState.OFFLINE


def test_update_mode_guards(monkeypatch) -> None:
    notes: list[str] = []
    monkeypatch.setattr(distribution_module.persistent_notification, "async_create", lambda hass, message, *a: notes.append(message))
    d1 = FakeDevice("d1", 60.0)
    d1.state = DeviceState.OFFLINE
    dist = make_distribution([d1])
    asyncio.run(dist.update_mode(SimpleNamespace(value=2), None))
    assert notes == ["No devices online, not possible to start the operation"]

    d1.state = DeviceState.EXTERNAL  # online again, but no P1 meter configured
    asyncio.run(dist.update_mode(SimpleNamespace(value=2), None))
    assert notes[1] == "No P1 meter configured, the distribution never runs without it"

    dist.p1_source = "total"  # the user's own entity needs no device
    asyncio.run(dist.update_mode(SimpleNamespace(value=2), None))
    assert len(notes) == 2

    dist.p1_source, dist.p1_device = "auto", "meter"
    asyncio.run(dist.update_mode(SimpleNamespace(value=2), None))
    assert len(notes) == 2  # both guards pass: no new notification


def test_update_wear_computes_cycles_and_rte(monkeypatch) -> None:
    d1 = FakeDevice("d1", 60.0)  # 10 kWh
    dist = make_distribution([d1])
    for key, eid in (("battery_input_aggr", "sensor.d1_in"), ("battery_output_aggr", "sensor.d1_out"), ("soc", "sensor.d1_soc")):
        d1.entities[key] = SimpleNamespace(entity_id=eid)
    rte: list[float] = []
    d1.entities["rte"] = SimpleNamespace(update_value=lambda v: rte.append(v))

    # daily counter growth (kWh): 24 kWh in, 21.6 kWh out over the window, both counters once back to 0; SoC dropped from 50% to 40%
    stats = {"sensor.d1_in": [{"change": 10.0}, {"change": -67.0}, {"change": 14.0}], "sensor.d1_out": [{"change": -54.0}, {"change": 21.6}], "sensor.d1_soc": [{"mean": 50}, {"mean": 40}]}

    async def executor_job(fn, *args):
        return stats

    monkeypatch.setattr(distribution_module, "get_instance", lambda hass: SimpleNamespace(async_add_executor_job=executor_job))
    monkeypatch.setattr(distribution_module.dt_util, "now", lambda: datetime.now())
    asyncio.run(dist.update_wear())

    assert d1.wear == pytest.approx((24.0 + 21.6) / (2 * 10.0))  # throughput over twice the capacity
    assert rte == [pytest.approx((21.6 - 1.0) / 24.0 * 100)]  # the 10% SoC drop corrects 1 kWh off the output


def test_a_phase_over_its_limit_is_held_under_it_by_its_own_devices() -> None:
    # 18-09: four empty packs on L1 charge along with the rest of the fleet while the house already draws 2000 W on L1.
    # The guard has to cut the L1 charging to what the phase leaves under 17 kW / 3 and keep it there; the packs are
    # empty, so charging less is the only remedy. L2 and L3 have room for everything their devices can take.
    def dev(name: str, phase: int, power: int, kwh: float) -> FakeDevice:
        d = FakeDevice(name, 10.0, power, kwh)
        d.power_phase = Phase(phase)
        d.soc_limit = 2  # the pack's own verdict: empty
        return d

    devices = [dev("sf2400pro", 1, 2400, 3.84), dev("sf1600", 1, 1600, 3.84), dev("sf2400acplus", 1, 2400, 3.84), dev("sf800pro", 1, 800, 1.92),
               dev("sf2400ac", 2, 2400, 5.76), dev("sf800", 3, 800, 1.92), dev("sf800b", 3, 800, 1.92), dev("hyper", 3, 1200, 1.92)]
    dist = make_distribution(devices, DistributionMode.MANUAL)
    dist.manual_power = -9750  # the plan charges out of the grid
    dist.charging = True
    limit = dist.phase_limit_w
    house = {1: 2000, 2: 2800, 3: 2500}
    meter = lambda phase: house[phase] - sum(d.power_actual for d in devices if d.power_phase == phase)

    now, seen = 1000.0, []
    for _ in range(12):
        now += 1.0
        for phase in (1, 2, 3):
            dist.power[phase] = meter(phase)
        asyncio.run(dist._process_p1(int(sum(dist.power)), dist.power, now))
        for d in devices:
            d.power_actual = d.power_setpoint
        seen.append(meter(1))

    settled = [round(m) for m in seen[4:]]
    assert all(m <= limit for m in settled), f"L1 stays over its {limit:.0f} W limit: {settled}"
    assert all(m >= limit - 460 for m in settled), f"L1 is cut further than the 2 A under the limit that is needed: {settled}"
    assert all(meter(phase) <= limit for phase in (2, 3)), "the other phases must not be pushed over their limit by what L1 gives up"


def _house_over_the_limit(devices: list[FakeDevice], ticks: int = 10) -> tuple[Distribution, dict]:
    # the house itself draws 7000 W on L1 over the 5667 W limit while the plan wants nothing: charging less cannot help here
    dist = make_distribution(devices, DistributionMode.MANUAL)
    dist.manual_power = 0
    house = {1: 7000, 2: 1000, 3: 1000}
    now = 1000.0
    for _ in range(ticks):
        now += 1.0
        for phase in (1, 2, 3):
            dist.power[phase] = house[phase] - sum(d.power_actual for d in devices if d.power_phase == phase)
        asyncio.run(dist._process_p1(int(sum(dist.power)), dist.power, now))
        for d in devices:
            d.power_actual = d.power_setpoint
    return dist, {phase: house[phase] - sum(d.power_actual for d in devices if d.power_phase == phase) for phase in (1, 2, 3)}


def test_a_phase_over_its_limit_is_discharged_by_its_own_devices() -> None:
    def dev(name: str, phase: int) -> FakeDevice:
        d = FakeDevice(name, 60.0)  # a pack with charge left: delivering is possible
        d.power_phase = Phase(phase)
        return d

    devices = [dev("l1", 1), dev("l2", 2), dev("l3", 3)]
    dist, meters = _house_over_the_limit(devices)
    limit = dist.phase_limit_w
    assert meters[1] <= limit, f"L1 is still over its {limit:.0f} W limit at {meters[1]:.0f} W"
    assert devices[0].power_setpoint > 0, "the device on L1 has to deliver, charging less is no remedy here"
    assert all(meters[phase] <= limit for phase in (2, 3)), "what L1 gives up must not push another phase over its own limit"


def test_an_empty_pack_does_not_let_the_other_phases_charge_for_it() -> None:
    # the correction may only count on power that is really there: an empty pack delivers nothing, so the fleet setpoint stays put
    def dev(name: str, phase: int, empty: bool) -> FakeDevice:
        d = FakeDevice(name, 10.0 if empty else 60.0)
        d.power_phase = Phase(phase)
        if empty:
            d.soc_limit = 2  # the pack's own verdict: empty
        return d

    devices = [dev("l1", 1, True), dev("l2", 2, False), dev("l3", 3, False)]
    _, meters = _house_over_the_limit(devices)
    assert devices[0].power_setpoint == 0, "an empty pack cannot deliver"
    assert meters[2] == 1000 and meters[3] == 1000, f"the free phases charged for a delivery that never came: {meters}"


def test_a_battery_without_a_setpoint_hears_the_mode() -> None:
    # a battery that regulates itself (EXTERNAL or CONTROLLER, charging 1500 W) and one at rest hear SMART_CHARGING; one that is starting up is left alone
    regulating, controller, resting, starting = FakeDevice("r", 50.0), FakeDevice("c", 50.0), FakeDevice("s", 50.0), FakeDevice("u", 50.0)
    regulating.state, regulating.power_actual = DeviceState.EXTERNAL, -1500
    controller.state, controller.power_actual = DeviceState.CONTROLLER, -1500
    starting.power_setpoint = -100
    dist = make_distribution([regulating, controller, resting, starting], DistributionMode.SMART_CHARGING)
    asyncio.run(dist._process_p1(0, [0.0, 0.0, 0.0, 0.0], 1000.0))
    assert (regulating.heard, controller.heard, resting.heard, starting.heard) == (DistributionMode.SMART_CHARGING, DistributionMode.SMART_CHARGING, DistributionMode.SMART_CHARGING, None)
    assert starting.power_setpoint == -100, "the start-up command stands"


def _individual(d1: FakeDevice, d2: FakeDevice) -> Distribution:
    # d1 on L1 charges 2000 W, d2 on L2 delivers 500 W
    d1.power_phase, d2.power_phase = Phase.l1, Phase.l2
    d1.individual, d2.individual = -2000, 500
    return make_distribution([d1, d2], DistributionMode.INDIVIDUAL)


def test_individual_gives_every_battery_its_own_setpoint() -> None:
    d1, d2 = FakeDevice("d1", 50.0), FakeDevice("d2", 50.0)
    dist = _individual(d1, d2)
    run(dist, 0, 1000.0, 3)
    assert (d1.power_setpoint, d2.power_setpoint) == (-2000, 500)


@pytest.mark.parametrize(("power", "planned", "asked"), [(2400, 79, 0), (2400, 80, 80), (800, 79, 0), (800, 80, 80), (2400, -59, -59)])
def test_individual_drops_a_delivery_under_the_minimum_of_the_device(power: int, planned: int, asked: int) -> None:
    # the only one that delivers: under 80 W, whatever its rating, the panels fill the pack instead; charging stays as planned
    d = FakeDevice("d1", 50.0, power)
    d.individual = planned
    run(make_distribution([d], DistributionMode.INDIVIDUAL), 0, 1000.0, 2)
    assert d.power_setpoint == asked


@pytest.mark.parametrize(("kwh", "soc", "soc_limit", "counted"), [(10.0, 50.0, 0, 300), (10.0, 50.0, 1, 0), (10.0, 90.0, 0, 0), (0.0, 50.0, 0, 0)])
def test_only_solar_that_passes_a_full_or_missing_pack_is_house_baseline(kwh: float, soc: float, soc_limit: int, counted: int) -> None:
    # with room in the pack the bypass follows our own setpoint, so what it delivers is ours; full is the device's own verdict or soc_max, 90 % here
    d = FakeDevice("d1", soc, kwh=kwh)
    d.bypass, d.solar, d.power_actual, d.soc_limit = True, 300, 300, soc_limit
    assert make_distribution([d]).update_telemetry(0) == counted


def test_individual_leaves_a_device_without_storage_to_update_order() -> None:
    # without a pack it works as a plain inverter: update_order gives it its rated power, the individual mode does not touch it
    bare = FakeDevice("bare", 0.0, kwh=0.0)
    dist = make_distribution([bare], DistributionMode.INDIVIDUAL)
    run(dist, 0, 1000.0, 3)
    assert bare.power_setpoint == 2400


def test_an_offline_device_without_storage_is_no_plain_inverter() -> None:
    # an offline battery reports no packs, so no kWh: it is not given rated power as if it were an inverter
    bare = FakeDevice("bare", 0.0, kwh=0.0)
    bare.state = DeviceState.OFFLINE
    dist = make_distribution([bare], DistributionMode.INDIVIDUAL)
    dist.update_order()
    assert bare.power_setpoint == 0


def test_individual_hands_a_phase_over_its_limit_to_the_phase_guard() -> None:
    # L1 reads 6000 W, over its 5667: its battery stops charging and helps, L2 keeps its plan; at 5000 W, 2 A under, the plan of 2000 W does not fit the 437 W room and is held at the room; at 3000 W it fits and returns
    d1, d2 = FakeDevice("d1", 50.0), FakeDevice("d2", 50.0)
    dist = _individual(d1, d2)
    dist.power[:] = [0, 6000, 1000, 1000]
    run(dist, 0, 1000.0, 1)
    assert d1.power_setpoint >= 0 and d2.power_setpoint == 500, f"L1 taken over, L2 on plan: {d1.power_setpoint}, {d2.power_setpoint}"
    dist.power[:] = [0, 5000, 1000, 1000]
    run(dist, 0, 1010.0, 1)
    assert -437 <= d1.power_setpoint < 0, f"released 2 A under the limit, held at the room: {d1.power_setpoint}"
    dist.power[:] = [0, 3000, 1000, 1000]
    run(dist, 0, 1020.0, 1)
    assert d1.power_setpoint == -2000, "the plan fits the room, the plan is back"


def test_individual_is_not_stopped_by_update_order() -> None:
    # the fleet still points to discharging, d1 is empty and charges by its own setpoint: the new order must not stop it
    d1, d2 = FakeDevice("d1", 50.0), FakeDevice("d2", 50.0)
    d1.soc_limit = 2  # the pack's own verdict: empty, so outside the discharge order
    dist = _individual(d1, d2)
    run(dist, 0, 1000.0, 1)
    dist.update_order()
    assert d1.power_setpoint == -2000


def test_a_device_without_a_pack_runs_as_a_plain_inverter() -> None:
    # issue #35: a Hyper without a pack reports socLimit 2 all the time; it still gets its rated output, while one with a pack that says empty gets nothing
    bare, pack = FakeDevice("bare", 0.0, power=1200, kwh=0.0), FakeDevice("pack", 50.0, power=1200)
    bare.soc_limit = pack.soc_limit = 2
    assert (bare.clamp(1200), pack.clamp(1200)) == (1200, 0)


def test_individual_stops_a_battery_that_cannot_help_its_limited_phase() -> None:
    # d1 charges on L1 by plan; the house alone draws 7000 W on L1, over its limit, so delivering is needed and d1, empty, cannot: it stops, d2 on L2 keeps its plan
    d1, d2 = FakeDevice("d1", 50.0), FakeDevice("d2", 50.0)
    d1.soc_limit = 2  # the pack's own verdict: empty
    dist = _individual(d1, d2)
    run(dist, 0, 1000.0, 1)
    dist.power[:] = [0, 9000, 1000, 1000]
    run(dist, 0, 1010.0, 1)
    assert (d1.power_setpoint, d2.power_setpoint) == (0, 500)



def test_phase_detection_finds_a_device_that_reports_late(monkeypatch) -> None:  # noqa: ANN001
    # d1's meter reports every 15 s, so its step shows up to 15 s after L2 already moved: the window reaches back that far
    jumps: dict[str, list[tuple[float, float]]] = {"sensor.d1_home_output": [], "sensor.l2": []}
    for k in range(1, 13):
        t = 1000.0 * k
        jumps["sensor.l2"] += [(t, -500.0), (t + 16, -60.0)]
        jumps["sensor.d1_home_output"] += [(t + 14, 500.0), (t + 29, 60.0)]
    dist, d1, _ = phase_fleet(monkeypatch, jumps)
    asyncio.run(dist.detect_phases())
    assert d1.power_phase is Phase.l2


def test_the_own_p1_entities_list_only_power_sensors() -> None:
    # the pickers of the own P1 entities offer only power sensors
    fields = {f.id: f.selector for f in distribution_module.Distribution.CONFIG}
    assert all(fields[k] == {"entity": {"domain": "sensor", "device_class": "power"}} for k in ("p1_total", "p1_consumed", "p1_produced"))


def test_the_demand_counts_a_battery_as_the_meter_sees_it() -> None:
    # it reports 1200 W already, the meter still shows the 800 W from before: the demand stays 300 + 800, no jump of 400 W
    class AheadDevice(FakeDevice):
        power_metered = lambda self, age=0.0: 800

    d = AheadDevice("a", 50.0)
    d.power_actual = 1200
    dist = make_distribution([d])
    asyncio.run(dist._process_p1(300, [0, 0, 0, 0], 1000.0))
    assert dist.setpoint == 1100


def test_consumed_and_produced_of_one_message_give_one_calculation() -> None:
    # the grid turns from 300 W import to 200 W export: consumed reports first, produced right after it, and only both together count
    async def scenario() -> None:
        dist = make_distribution([FakeDevice("a", 50.0)])
        dist.p1_entities = [[("sensor.consumed", 1.0), ("sensor.produced", -1.0)], [], [], []]
        seen = []
        telemetry = dist.update_telemetry
        dist.update_telemetry = lambda p1: seen.append((p1, dist.power[1])) or telemetry(p1)
        await asyncio.gather(*(dist._process_p1(p1, [0, p1, 0, 0], 1000.0) for p1 in (0, -200)))
        await dist._process_p1(50, [0, 50, 0, 0], 1001.0)
        assert seen == [(-200, -200), (50, 50)]

    asyncio.run(scenario())


def test_the_fuller_device_delivers_more_than_its_part() -> None:
    # two equal devices at 80 % and 40 % share 3000 W by the square of their SoC: 4 to 1, where the SoC alone gave 2 to 1
    full, low = FakeDevice("full", 80.0), FakeDevice("low", 40.0)
    dist = make_distribution([full, low])
    for d in (full, low):
        d.power_setpoint = d.power_actual = 300
    dist.distribute_power(3000, [full, low])
    assert (full.power_setpoint, low.power_setpoint) == (2400, 600)
    # charging keeps the plain weights: the room in the pack, 60 to 20
    for d in (full, low):
        d.power_setpoint = d.power_actual = -300
    dist.distribute_power(-2000, [full, low])
    assert (full.power_setpoint, low.power_setpoint) == (-500, -1500)


class DeltaDevice(FakeDevice):
    # sends no change under 20 W, and nothing while it is busy: the setpoint stays as it was
    DEADBAND_W = 20
    busy = False

    def power(self, watts: int, mode: DistributionMode) -> int:
        return self.power_actual if self.busy or abs(watts - self.power_setpoint) < self.DEADBAND_W else super().power(watts, mode)


def test_a_change_too_small_to_send_goes_to_the_next_device() -> None:
    # four devices at 300 W and 60 W more demand: 15 W each is under every delta, together it is not: the one that is served first, the last in the order, keeps 300 W, its 15 W go to the others
    devices = [DeltaDevice(f"d{i}", 50.0) for i in range(4)]
    dist = make_distribution(devices)
    for d in devices:
        d.power_setpoint = d.power_actual = 300
    dist.distribute_power(1260, devices)
    assert [d.power_setpoint for d in devices] == [320, 320, 320, 300]
    # one that is busy with its last command leaves nothing: the others keep to their own share
    devices[3].busy = True
    dist.distribute_power(2400, devices)
    assert [d.power_setpoint for d in devices] == [600, 600, 600, 300]
    devices[3].busy = False
    # charging counts the same way
    for d in devices:
        d.power_setpoint = d.power_actual = -300
    dist.distribute_power(-1260, devices)
    assert sorted(d.power_setpoint for d in devices) == [-320, -320, -320, -300]


def test_the_bypassed_solar_in_a_setpoint_leaves_the_demand_alone() -> None:
    # the first one passes 400 W of solar and is asked for that on top: only its own share comes off, the second one gets the rest
    class Passing(FakeDevice):
        def power(self, watts: int, mode: DistributionMode) -> int:
            return super().power(watts + self.solar if watts > 0 else watts, mode)

    passing, other = Passing("a", 90.0), FakeDevice("b", 90.0)
    passing.bypass, passing.soc_limit, passing.solar = True, 1, 400
    passing.power_actual, other.power_actual = 900, 500
    make_distribution([passing, other]).distribute_power(1000, [passing, other])
    assert passing.power_setpoint == 900 and other.power_setpoint == 500


@pytest.mark.parametrize(("soc", "demand", "starts"), [((57.0, 20.0), 480, 0), ((62.0, 13.0), 480, 0), ((57.0, 40.0), 480, 1), ((57.0, 20.0), 900, 1), ((57.0, 20.0), 1000, 1)])
def test_a_battery_starts_only_with_a_share_that_keeps_it_running(soc: tuple[float, float], demand: int, starts: int) -> None:
    # two of 800 W at a steady house, the fullest runs: the other one starts once when its share stays above the stop threshold or the first cannot carry it alone, and never to be stopped again
    full, low = FakeDevice("full", soc[0], power=800), FakeDevice("low", soc[1], power=800)
    dist = make_distribution([full, low])
    now, seen = run(dist, 300, 1000.0, 10), [0]
    assert (full.power_setpoint > 0, low.power_setpoint) == (True, 0)
    for _ in range(600):
        now = run(dist, demand, now, 1)
        seen.append(low.power_setpoint)
    assert sum(a == 0 < b for a, b in zip(seen, seen[1:])) == starts
    assert (seen[-1] > 0) == bool(starts)


def test_with_two_delivering_each_keeps_its_own_minimum() -> None:
    d1, d2 = FakeDevice("d1", 50.0), FakeDevice("d2", 50.0)
    d1.individual, d2.individual = 179, 180
    run(make_distribution([d1, d2], DistributionMode.INDIVIDUAL), 0, 1000.0, 2)
    assert (d1.power_setpoint, d2.power_setpoint) == (0, 180)


def test_the_only_battery_runs_from_80_watts() -> None:
    # one of 2400 W: it stands at 79 W, starts at 80 W without delivering more than asked, and keeps running at 100 W, far under 7.5 % of its rating
    d = FakeDevice("d", 60.0)
    dist = make_distribution([d])
    now = run(dist, 79, 1000.0, 20)
    assert d.power_setpoint == 0
    now = run(dist, 80, now, 20)
    assert d.power_setpoint == 80
    run(dist, 100, now, 600)
    assert d.power_setpoint == 100


def test_the_only_battery_that_ramps_down_does_not_start_again_under_80_watts() -> None:
    # stopped by the rule and still delivering 60 W: 60 W of demand leaves it standing, 80 W starts it
    d = FakeDevice("d", 60.0)
    d.power_setpoint = d.power_actual = 60
    dist = make_distribution([d])
    for _ in range(60):
        dist.distribute_power(60, [d])
    assert d.power_setpoint == 0
    dist.distribute_power(80, [d])
    assert d.power_setpoint == 80


def test_a_battery_that_delivers_without_a_setpoint_of_ours_runs_on() -> None:
    # after a restart the setpoint is not known yet: who delivers keeps its share and is not stopped first
    d1, d2 = FakeDevice("d1", 60.0), FakeDevice("d2", 60.0)
    d1.power_actual = d2.power_actual = 600
    make_distribution([d1, d2]).distribute_power(1200, [d1, d2])
    assert d1.power_setpoint == d2.power_setpoint == 600


def test_a_battery_that_runs_alone_still_stops_under_its_own_minimum() -> None:
    # one battery of 800 W at 30 W of demand, half its minimum: nobody else carries it, and it stops all the same
    alone = FakeDevice("alone", 57.0, power=800)
    alone.power_setpoint = alone.power_actual = 30
    dist = make_distribution([alone])
    for second in range(200):
        dist.p1_time = 1000.0 + second
        dist.distribute_power(30, [alone])
        alone.power_actual = alone.power_setpoint
    assert alone.power_setpoint == 0
