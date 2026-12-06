# Manager-mode tests (ported from 1.x)

Each row of `data/*.csv` is one case from the 1.x spec. The real `Distribution` runs against fake devices
with a battery model until it settles. The result is compared with the row.

Run with a Python that has no Home Assistant installed. `tests/conftest.py` fakes it:

```bash
pytest tests/manager_modes
```

Every case runs twice: `seeded` starts at the row's expected state (it must stay there), `cold` starts from rest.

## Mode names

| 1.x (CSV) | v2 |
|---|---|
| MATCHING | SMART |
| MATCHING_DISCHARGE | SMART_DISCHARGING |
| MATCHING_CHARGE | SMART_CHARGING |
| MANUAL, STORE_SOLAR, OFF | same |

## Not ported

Rows with `fuse_w`, `offgrid_w` or `exports`: v2 has no fuse groups, and it handles the off-grid socket differently.
Also not ported: PASSTHROUGH_SOLAR, min output, SoC balancing, bypass exclusion and the SoC boundary tests. v2 has no code for them.

## Known differences from 1.x

A case that differs from its row is marked xfail when `explain()` in `harness.py` names the reason.
Any other difference fails the test. The reasons:

- **dead band**: v2 sends nothing for 50 W or less.
- **empty battery**: v2 never commands a device at its minimum SoC, so it stores its own solar. 1.x passed that solar to the house.
- **smart charging**: v2 stores all solar on a positive P1. 1.x passed it to the house.
- **full battery**: v2 keeps a device that only passes its solar in the dispatch. 1.x left it out (#1565).
- **split**: the total is right, but v2 shares it by SoC and rating. 1.x took each device's own solar off its share first.
