# Output paths and curtailment

*[README](../README.md) · [Setup](setup.md) · [Sensors](sensors.md) · [How it works](how-it-works.md) · [Shading](shading.md) · [Accuracy](accuracy.md) · [Curtailment](curtailment.md) · [Savings](economics.md) · [Services](services.md) · [Status](status.md)*

## Output paths (DC, AC, battery)

The forecast core is DC — what the panels deliver. Optionally, each
curtailment group can declare an **output path** that converts its share:

- **`direct`** (DC → inverter → grid/house): forecast of AC energy behind
  the inverter, through a load-dependent datasheet efficiency curve, with
  optional clipping at the inverter's rated AC power. The value is
  *hardware potential*: it is never capped at commanded or legal feed-in
  limits — a plant limited to 800 W by regulation but built bigger will
  see more here than it may feed in.
- **`storage`** (DC → external MPPT → battery): forecast of energy landing
  in the battery. It deliberately ends at the battery terminal — when that
  energy leaves the battery again is a control decision, not a forecast.
  AC and battery-charge forecasts are different quantities and must not be
  summed.

With no path configured (the default) nothing changes: no new entities,
DC-only, identical to every release before v1.20.

---

## Curtailment

A **commanded limit is not curtailment.** At a 1796 W limit with 600 W
available, the measurement is exact. It only becomes a lower bound when the
inverter actually runs into the wall:

```python
binding = measured_w >= limit_w * 0.97 and physics_potential_w > limit_w * 1.05
```

The collector cannot decide this — it knows the limit but not the potential — so
the flag stays `NULL` until physics has run. `NULL` (unevaluated) and `0`
(evaluated, not binding) stay distinguishable in the database on purpose.

When a string is censored, the integration tries to reconstruct its potential
from a demonstrably free peer string, under strict gating: sun above 12°, both
strings meaningfully loaded, neither shaded, and peers agreeing with each other.
The result is a weak pseudo-label, weighted 0.25–0.5, never a measurement.

**When every group is curtailed at once** — summer midday, battery full, load
covered — there is no defensible point value at all. The forecast keeps running
and the GHI bias keeps learning, but the string potential cannot be evidenced.
That is a limit of the method, not a bug, and it is reported as such rather than
papered over.

### Battery-coupled groups

A battery-coupled inverter commands no limit; it throttles when its output has
nowhere left to go. PV Strings censors an interval only when the strings
delivered more than 10 % below physics *and* every sink it knows of was full:

- **Battery:** state of charge at or above the group's threshold — or, when
  *charge power* and *charge limit* sensors are set, the battery charging at
  its limit (within 10 %, at least 150 W). The charge sensors then decide
  alone, so a cold battery or one tapering near full counts at any state of
  charge, and a battery at 100 % that still charges below its limit does not.
  The limit is what the battery accepts right now in W (BMS limit, or the
  lower of BMS limit and inverter setting); a limit in A needs a template
  sensor (A × battery voltage).
- **Grid**, for a group flagged *regulates to the export cap*: export at 97 % of
  the cap, less 100 W. Cap and grid power sensor are set in the options; 0 is
  zero export. Without both, the battery alone decides.

Without charge sensors a battery below its full threshold only *looks* free.
Two cases are therefore censored as `battery_uncertain` when the strings fall
short: the battery is colder than the group's *cold below* threshold (needs a
battery temperature sensor; default 5 °C — LFP cells limit charging near 0 °C),
or the export is at the cap. This costs the cloud dips in those hours too; a
missing temperature reading censors nothing, and one the sensor has not
reported for three hours counts as missing. Charge sensors, when set, replace
both guesses with the measured limit.

An interval whose sinks cannot be read is not censored. Each censored
interval records why (`commanded`, `tracker`, `battery_full`, `charge_limit`,
`export_cap`, `battery_uncertain`, `outage`, `marked`); `pvstrings.get_day` lists them per hour as
`curtail_reasons` while the five-minute rows exist, and the diagnostics count
them over the last seven days. Intervals marked with `pvstrings.mark_outage`
stay censored when they are judged again.

