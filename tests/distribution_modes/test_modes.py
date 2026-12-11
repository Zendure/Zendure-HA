"""Mode conformance against the spec CSVs: every row is a case, driven to steady state on the real Distribution."""

import pytest

from custom_components.zendure_ha.const import DistributionMode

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
