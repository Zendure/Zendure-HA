"""Distribution unit tests: fleet dispatch over contract fakes with simulated time, and the fleet output cap."""

from custom_components.zendure_ha.const import DistributionMode, Phase
from custom_components.zendure_ha.device import DeviceState, DistributionDevice, ProfileCharge, ProfileDischarge
from custom_components.zendure_ha.distribution import RANGE_MIN, Distribution


class FakeDevice(DistributionDevice):
    # contract fake: stores the clamped command, returns the current power_actual
    def __init__(self, hass, device_id: str, soc: float, power: int = 2400, kwh: float = 10.0) -> None:  # noqa: ANN001
        super().__init__(hass, device_id, [ProfileDischarge(power), ProfileCharge(-power)])
        self.soc = soc
        self.kwh = kwh
        self.state = DeviceState.ACTIVE  # under our control; EXTERNAL is excluded from the order

    def power(self, watts: int, mode: DistributionMode) -> int:
        self.power_setpoint = max(self.power_profile[1].power, min(self.power_profile[0].power, int(watts)))
        return self.power_actual

    def power_off(self) -> None:
        self.power_setpoint = 0
        self.state = DeviceState.EXTERNAL


def make_distribution(hass, entry, devices: list[FakeDevice], mode: DistributionMode = DistributionMode.SMART, max_output: int = 0) -> Distribution:  # noqa: ANN001
    dist = Distribution(hass, entry.entry_id)
    dist.devices = list(devices)
    dist.wear_date = float("inf")
    dist.mode = mode
    dist.max_output = max_output
    return dist


async def tick(dist: Distribution, demand: int, now: float) -> None:
    # one live tick: P1 shows what the fleet does not yet cover, then every device follows its setpoint perfectly
    p1 = demand - sum(d.power_actual for d in dist.devices)
    await dist._process_p1(int(p1), dist.power, now)
    for d in dist.devices:
        d.power_actual = d.power_setpoint


async def run(dist: Distribution, demand: int, start: float, ticks: int) -> float:
    now = start
    for _ in range(ticks):
        now += 1.0
        await tick(dist, demand, now)
    return now


async def test_a_device_without_power_in_a_direction_stays_out_of_the_order(hass, entry) -> None:  # noqa: ANN001
    # the app limit reported as 0 (or a Hub that cannot charge) gives a 0 W profile; it must not be ranked, let alone divide by its band
    d1, d0 = FakeDevice(hass, "d1", 60.0), FakeDevice(hass, "d0", 60.0, power=0)
    dist = make_distribution(hass, entry, [d1, d0])
    dist.update_order()
    assert dist.profile[False].order == [d1] and dist.profile[True].order == [d1]


async def test_display_sensors_follow_the_meter(hass, entry) -> None:  # noqa: ANN001
    d1 = FakeDevice(hass, "d1", 60.0)
    dist = make_distribution(hass, entry, [d1], DistributionMode.OFF)
    dist.capacity = 8.0
    d1.power_actual = 300
    dist.solar = 200  # the solar groups, summed by the coordinator; a device's own DC solar only feeds its bypass
    await dist._process_p1(400, dist.power, 1000.0)
    e = dist.entities
    assert (e["grid_import"].state, e["grid_export"].state, e["discharge_power"].state, e["charge_power"].state) == (400, 0, 300, 0)
    assert e["house_load"].state == 900  # import + solar + delivery
    assert e["available_kwh"].state == 5.0 and e["soc"].state == 62.5
    assert d1.power_setpoint == 0, "mode OFF never dispatches"


async def test_large_demand_spreads_over_the_fleet(hass, entry) -> None:  # noqa: ANN001
    devices = [FakeDevice(hass, f"d{i}", 60.0, 800, 2.0) for i in range(3)]
    dist = make_distribution(hass, entry, devices)
    await run(dist, 2000, 1000.0, 40)
    total = sum(d.power_setpoint for d in devices)
    assert 1900 <= total <= 2000
    assert all(d.power_setpoint > RANGE_MIN for d in devices)


async def test_max_output_caps_the_fleet_delivery(hass, entry) -> None:  # noqa: ANN001
    # three 800 W devices, each allowed 800 W by the app: together they would deliver 2400 W; the German cap holds the sum at 800
    devices = [FakeDevice(hass, f"d{i}", 60.0, 800, 2.0) for i in range(3)]
    dist = make_distribution(hass, entry, devices, max_output=800)
    await run(dist, 2000, 1000.0, 40)
    total = sum(d.power_setpoint for d in devices)
    assert 700 <= total <= 800, total


async def test_max_output_leaves_charging_alone(hass, entry) -> None:  # noqa: ANN001
    devices = [FakeDevice(hass, f"d{i}", 30.0, 800, 2.0) for i in range(3)]
    dist = make_distribution(hass, entry, devices, max_output=800)
    await run(dist, -2000, 1000.0, 60)
    total = sum(d.power_setpoint for d in devices)
    assert total <= -1900, total


async def _hold(hass, entry, devices: list[FakeDevice], house: dict[int, float], ticks: int = 10) -> tuple[Distribution, dict]:  # noqa: ANN001
    # the house draws this per phase; the meter reads it minus whatever the fleet delivers there, the way a real meter does
    dist = make_distribution(hass, entry, devices, DistributionMode.MANUAL)
    dist.manual_power = 0
    dist.phase_limit_w = 1000.0
    now = 1000.0
    for _ in range(ticks):
        now += 1.0
        for phase in (1, 2, 3):
            dist.power[phase] = house[phase] - sum(d.power_actual for d in devices if d.power_phase == Phase(phase))
        await dist._process_p1(int(sum(dist.power)), dist.power, now)
        for d in devices:
            d.power_actual = d.power_setpoint
    return dist, {phase: house[phase] - sum(d.power_actual for d in devices if d.power_phase == Phase(phase)) for phase in (1, 2, 3)}


async def test_the_guard_is_capped_by_what_the_device_can_deliver(hass, entry) -> None:  # noqa: ANN001
    d1 = FakeDevice(hass, "d1", 60.0, 800)
    d1.power_phase = Phase.l1
    _, meters = await _hold(hass, entry, [d1], {1: 3000.0, 2: 0.0, 3: 0.0})
    assert d1.power_setpoint == 800, "2000 W short, but the device is rated 800 W"
    assert meters[1] == 2200.0, "it gives what it has and the phase stays over its limit"


async def test_the_guard_leaves_the_plan_alone_inside_the_limit(hass, entry) -> None:  # noqa: ANN001
    d1 = FakeDevice(hass, "d1", 60.0)
    d1.power_phase = Phase.l1
    dist = make_distribution(hass, entry, [d1])
    dist.phase_limit_w = 1000.0
    dist.power = [0.0, 800.0, 0.0, 0.0]
    await run(dist, 500, 1000.0, 10)
    assert 480 <= d1.power_setpoint <= 500, "the phase stays under its limit, so the plan decides"


async def test_bypass_solar_is_house_baseline_but_the_battery_part_is_not(hass, entry) -> None:  # noqa: ANN001
    # the device delivers 900 W of which 400 W is solar passing straight through; only the 500 W from the battery is the fleet's
    d1 = FakeDevice(hass, "d1", 60.0)
    d1.bypass, d1.solar, d1.power_actual = True, 400, 900
    dist = make_distribution(hass, entry, [d1], DistributionMode.OFF)
    await dist._process_p1(0, dist.power, 1000.0)
    assert dist.entities["discharge_power"].state == 500


async def test_offgrid_load_is_added_back_to_the_fleet_contribution(hass, entry) -> None:  # noqa: ANN001
    # the socket draws 150 W through gridInputPower, so power_actual reads it as charging while the house never sees it
    d1 = FakeDevice(hass, "d1", 60.0)
    d1.power_actual, d1.grid_off_power = -150, 150
    dist = make_distribution(hass, entry, [d1], DistributionMode.OFF)
    await dist._process_p1(150, dist.power, 1000.0)
    assert dist.entities["charge_power"].state == 0, "the socket is a house load, not the fleet charging"


async def test_negative_offgrid_is_an_inverter_feeding_the_socket(hass, entry) -> None:  # noqa: ANN001
    # with smartMode 0 the 200 W fed in through the socket leaves through the grid side, so the device reports it as output
    d1 = FakeDevice(hass, "d1", 60.0)
    d1.power_actual, d1.grid_off_power = 200, -200
    dist = make_distribution(hass, entry, [d1], DistributionMode.OFF)
    await dist._process_p1(500, dist.power, 1000.0)
    assert (dist.entities["charge_power"].state, dist.entities["discharge_power"].state) == (0, 0), "a negative reading is solar coming in, neither a load to cover nor the fleet's output"


async def stale(dist: Distribution, p1: int, start: float, ticks: int) -> float:
    # a meter stuck on an old reading while the devices follow their setpoints
    now = start
    for _ in range(ticks):
        now += 1.0
        await dist._process_p1(p1, dist.power, now)
        for d in dist.devices:
            d.power_actual = d.power_setpoint
    return now


def notifications(monkeypatch) -> list[tuple[str, str]]:  # noqa: ANN001
    calls: list[tuple[str, str]] = []
    monkeypatch.setattr("custom_components.zendure_ha.distribution.persistent_notification.async_create", lambda _hass, message, _title, notification_id: calls.append(("create", notification_id)))
    monkeypatch.setattr("custom_components.zendure_ha.distribution.persistent_notification.async_dismiss", lambda _hass, notification_id: calls.append(("dismiss", notification_id)))
    return calls


async def test_a_stale_meter_turns_a_discharge_into_charging_without_the_p1_check(hass, entry) -> None:  # noqa: ANN001
    # the meter still shows 1500 W feed-in the fleet has long answered: P1 plus the fleet delivery is a house load of -700 W
    d1 = FakeDevice(hass, "d1", 60.0)
    dist = make_distribution(hass, entry, [d1])
    now = await run(dist, 800, 1000.0, 20)
    assert d1.power_setpoint > 700
    await stale(dist, -1500, now, 120)
    assert d1.power_setpoint < 0


async def test_the_p1_check_holds_the_fleet_on_a_meter_that_contradicts_it(hass, entry, monkeypatch) -> None:  # noqa: ANN001
    calls = notifications(monkeypatch)
    d1 = FakeDevice(hass, "d1", 60.0)
    dist = make_distribution(hass, entry, [d1])
    dist.p1_check_time = 30
    now = await run(dist, 800, 1000.0, 20)
    now = await stale(dist, -1500, now, 20)
    assert not dist.p1_implausible, "tolerated for p1_check_time"
    now = await stale(dist, -1500, now, 100)
    assert dist.p1_implausible
    assert d1.power_setpoint == 0
    assert calls == [("create", "zendure_ha_p1_implausible")]

    # the meter is back: the distribution resumes and the notification goes
    await run(dist, 800, now, 20)
    assert not dist.p1_implausible
    assert d1.power_setpoint > 700
    assert calls[-1] == ("dismiss", "zendure_ha_p1_implausible")


async def test_the_p1_check_counts_the_solar_the_integration_knows(hass, entry, monkeypatch) -> None:  # noqa: ANN001
    notifications(monkeypatch)
    d1 = FakeDevice(hass, "d1", 60.0)
    dist = make_distribution(hass, entry, [d1], DistributionMode.STORE_SOLAR)
    dist.p1_check_time = 30
    dist.solar = 2000  # 2000 W of solar, 1500 W of it fed in: a house load of 500 W
    await stale(dist, -1500, 1000.0, 60)
    assert not dist.p1_implausible


async def test_the_p1_check_leaves_manual_mode_alone(hass, entry, monkeypatch) -> None:  # noqa: ANN001
    notifications(monkeypatch)
    d1 = FakeDevice(hass, "d1", 60.0)
    dist = make_distribution(hass, entry, [d1], DistributionMode.MANUAL)
    dist.p1_check_time = 30
    dist.manual_power = 600
    await stale(dist, -1500, 1000.0, 60)
    assert not dist.p1_implausible
    assert d1.power_setpoint == 600
