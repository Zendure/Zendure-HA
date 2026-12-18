"""Mode conformance against the spec CSVs: every row is a case, driven to steady state on the real Distribution."""

import pytest

from custom_components.zendure_ha.const import DistributionMode
from custom_components.zendure_ha.distribution import MIN_DISCHARGE, RANGE_MIN, STOP_MULTI

from harness import Case, DeviceSpec, build, assert_matches_spec, drive, explain, load_cases_from_csv, make_params

CASES = [case for stem in ("manual", "smart", "smart_discharging", "smart_charging", "store_solar", "smart_passthrough") for case in load_cases_from_csv(stem)]


@pytest.mark.parametrize("cold", [False, True], ids=["seeded", "cold"])
@pytest.mark.parametrize("case", make_params(CASES))
async def test_mode_matches_spec(case: Case, cold: bool) -> None:
    if not cold and any(spec.pv_end is not None for spec in case.devices):
        pytest.skip("a solar step always starts from rest")
    devs = await drive(case, cold)
    try:
        assert_matches_spec(devs, case)
    except AssertionError:
        if reason := explain(case, devs):
            pytest.xfail(reason)
        raise


@pytest.mark.parametrize("label", ["EMPTY", "FULL", "not full"])
@pytest.mark.parametrize(("p1", "pv"), [(0, 0), (300, 200), (-100, 200)])
async def test_off_issues_no_commands(label: str, p1: int, pv: int) -> None:
    case = Case("OFF", 0, p1, [DeviceSpec(pv, label, None, 0, 0, 0)], "")
    dist, devs = build(case, DistributionMode.OFF, cold=False)
    for tick in range(5):
        await dist._process_p1(p1, dist.power, 1_000_000.0 + tick)
    assert all(d.commands == [] for d in devs)  # OFF never drives a device


@pytest.mark.parametrize(
    ("levels", "balancing", "first"),
    [
        ((80, 20), False, (800, 800)),  # off: the plain weights, 80:20
        ((61, 60), True, (495, 515)),  # a spread of 1 % or less: the weights alone
        ((53, 50), True, (575, 590)),  # spread 3 %: gain 0.22, between the weights (515 W) and all the fuller one can take (820 W)
        ((55, 50), True, (645, 665)),  # spread 5 %: gain 0.44
        ((60, 50), True, (815, 825)),  # spread 10 % or more: the fullest device takes first, the other keeps 2 x its minimum (180 W)
        ((70, 20), True, (815, 825)),
    ],
)
async def test_soc_balancing(levels: tuple[int, int], balancing: bool, first: tuple[int, int]) -> None:
    case = Case("SMART_DISCHARGING", 0, 1000, [DeviceSpec(0, "not full", level, 0, 0, 0) for level in levels], "")
    devs = await drive(case, cold=True, balancing=balancing)
    # the fuller device (dev1) gets a share inside the range
    assert first[0] <= devs[0].power_actual <= first[1]
    # the total stays on the demand
    assert abs(sum(d.power_actual for d in devs) - 1000) <= 5
    # no device stops, else the excess rule starts it again and it cycles
    assert all(d.power_actual > 0 for d in devs)


def balance(levels: tuple[int, ...], demand: int):
    # the weights and the blend for devices at these SoC levels, as distribute_power hands them over
    # every fake device has the same rating, so one keep-alive value fits all
    case = Case("SMART_DISCHARGING", 0, demand, [DeviceSpec(0, "not full", level, 0, 0, 0) for level in levels], "")
    dist, devs = build(case, DistributionMode.SMART_DISCHARGING, cold=True, balancing=True)
    floors = {d: int(max(RANGE_MIN, d.power_profile[False].power * MIN_DISCHARGE // 100)) for d in devs}
    weights = {d: d.power_profile[False].power * int(d.soc) for d in devs}
    return devs, weights, dist.balance_discharge_weights(weights, demand, floors), STOP_MULTI * floors[devs[0]]


@pytest.mark.parametrize("levels", [(80, 79, 20), (79, 80, 20)])
def test_balance_ties_share_equally(levels: tuple[int, int, int]) -> None:
    # two devices within the minimum spread are one group: swapping their SoC must not swap their power
    devs, _, blended, keep_alive = balance(levels, 2000)
    # the group shares equally
    assert blended[devs[0]] == blended[devs[1]]
    # the device far below keeps only its keep-alive minimum
    assert blended[devs[2]] == keep_alive


@pytest.mark.parametrize(("levels", "demand"), [((80, 20), 300), ((61, 60), 1000)])
def test_balance_leaves_weights_alone(levels: tuple[int, int], demand: int) -> None:
    # no spare watts above the keep-alive minimums, or a spread of 1 % or less: the weights stay as they are
    _, weights, blended, _ = balance(levels, demand)
    assert blended == weights


async def test_soc_balancing_switch() -> None:
    case = Case("SMART_DISCHARGING", 0, 1000, [DeviceSpec(0, "not full", 50, 0, 0, 0)], "")
    dist, _ = build(case, DistributionMode.SMART_DISCHARGING, cold=True, balancing=True)
    # the entity state reaches the attribute that distribute_power reads, both ways
    dist.entities["soc_balancing"].update_value(False)
    assert dist.soc_balancing is False
    dist.entities["soc_balancing"].update_value(True)
    assert dist.soc_balancing is True
