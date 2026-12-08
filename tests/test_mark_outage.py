"""mark_outage: a known outage window the detectors could not see."""

from __future__ import annotations

from core.forecast import HOUR, ForecastEngine
from core.store import Store

from test_forecast_engine import NOON, clear_sky_forecast, engine, write_measurements  # noqa: F401


def _seed(engine, store):
    clear_sky_forecast(engine, store, NOON - HOUR, NOON, 2)
    # Dull-day frozen zeros on s1/s2 -- below every detector threshold.
    write_measurements(store, "s1", NOON, power_w=0.0)
    write_measurements(store, "s2", NOON, power_w=0.0)
    write_measurements(store, "s3", NOON, power_w=12.0)
    store.add_shading_obs(
        [
            (ts, sid, 180.0, 15.0, 0.001, 1.0, 40.0, 0.2)
            for ts in range(NOON, NOON + HOUR, 300)
            for sid in ("s1", "s2", "s3")
        ]
    )


def test_marks_only_the_named_strings_and_window(engine: ForecastEngine, seeded_store: Store):
    _seed(engine, seeded_store)
    counts = engine.mark_outage(["s1", "s2"], NOON, NOON + HOUR)
    assert counts == {"intervals": 24, "hours": 2, "shading_rows_removed": 24}
    assert seeded_store.shading_observations_by_string() == {"s3": 12}
    for sid in ("s1", "s2"):
        for row in seeded_store.fivemin_range(sid, NOON, NOON + HOUR):
            assert row["value_kind"] == "lower_bound"
    for row in seeded_store.fivemin_range("s3", NOON, NOON + HOUR):
        assert row["value_kind"] == "measured"
    hourly = {
        (row.string_id, row.value_kind)
        for row in seeded_store.hourly_range(NOON, NOON + HOUR)
    }
    assert ("s1", "lower_bound") in hourly and ("s3", "measured") in hourly
    reasons = {(r["string_id"], r["reason"]) for r in seeded_store.recent_exclusions()}
    assert {("s1", "inverter_outage"), ("s2", "inverter_outage")} <= reasons


def test_outside_the_window_nothing_changes(engine: ForecastEngine, seeded_store: Store):
    _seed(engine, seeded_store)
    counts = engine.mark_outage(["s1"], NOON + HOUR, NOON + 2 * HOUR)
    assert counts["intervals"] == 0
    assert seeded_store.shading_observations_by_string() == {"s1": 12, "s2": 12, "s3": 12}
