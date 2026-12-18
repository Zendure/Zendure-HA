# Distribution mode tests

Each row of `data/*.csv` is one case. The real `Distribution` runs against fake devices
with a battery model until it settles. The result is compared with the row.

Run with a Python that has no Home Assistant installed. `tests/conftest.py` fakes it:

```bash
pytest tests/distribution_modes
```

Every case runs twice: `seeded` starts at the row's expected state (it must stay there), `cold` starts from rest.

## Mode names

The `mode` column of a CSV holds a `DistributionMode` name, and the file is that name in lowercase (`smart_charging.csv`).

## Left out

Rows with `fuse_w`, `offgrid_w` or `exports`: there are no fuse groups, and the off-grid socket is handled differently.
Also left out: min output, SoC balancing, bypass exclusion and the SoC boundary tests. There is no code for them.

## Known differences from the rows

A case that differs from its row is marked xfail when `explain()` in `harness.py` names the reason.
Any other difference fails the test. The reasons:

- **dead band**: nothing is sent for 50 W or less.
- **empty battery**: a device at its minimum SoC is never commanded, so it stores its own solar.
- **smart charging**: all solar is stored on a positive P1.
- **full battery**: a device that only passes its solar stays in the dispatch (#1565).
- **split**: the total is right, but it is shared by SoC and rating.

## Smart passthrough

The smart passthrough mode never stores solar. So in `data/smart_passthrough.csv` case 208 expects an empty device to pass its solar.
Cases 213 to 220 check that the battery covers only the gap on top of the solar; 218 to 220 change the solar mid-run.

Optional columns `pv_end_w` and `pv2_end_w`: the solar steps to this value half way through the run. The expected values are those after the step.
Such a row always starts from rest, so its `seeded` run is skipped.
