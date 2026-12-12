"""End-to-end tests of the orchestrator against a synthetic plant.

The database is real, the physics is real; only the weather and the meter
readings are synthesised.  That is enough to exercise the parts most likely to
be wrong in a way unit tests cannot see: the downscaling, the interaction of
curtailment with learning, and the scoring split.
"""

from __future__ import annotations

import math

from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from core.config import INTERVAL_SECONDS, GeometrySegment, PlantConfig
from core.quality import VALUE_MEASURED
from core.forecast import (
    CURSOR_LEARN,
    DAY_AHEAD_ISSUE_HOUR_LOCAL,
    HOUR,
    MIN_SCORED_DAYS,
    ForecastEngine,
    floor_hour,
    local_midnight,
)
from core.learning import GhiBiasModel
from core.physics import PhysicsEngine, to_index
from core.store import Store

#: 2025-06-21, local midnight in Europe/Berlin, on the hour grid.
DAY_START = 1_750_456_800
NOON = DAY_START + 12 * HOUR
DAY_SECONDS = 86400


@pytest.fixture
def engine(seeded_store: Store, plant: PlantConfig) -> ForecastEngine:
    engine = ForecastEngine(plant, seeded_store)
    engine.load_models()
    return engine


def clear_sky_forecast(
    engine: ForecastEngine,
    store: Store,
    issued_at: int,
    start_ts: int,
    hours: int,
    scale: float = 1.0,
    clouds: float = 0.0,
    lead_time_h: int | None = None,
) -> None:
    """Write a physically consistent forecast derived from the clear-sky model.

    With ``lead_time_h`` every hour gets its own issue that many hours before
    the target, which is what a coordinator polling every 30 minutes actually
    produces.  Without it, one issue covers the whole window.
    """
    stamps = [start_ts + index * HOUR + HOUR / 2 for index in range(hours)]
    idx = to_index(stamps)
    solar_position = engine.physics.solar_position(idx)
    clear = engine.physics.clearsky(idx, solar_position=solar_position)

    rows = []
    for offset in range(hours):
        ts = start_ts + offset * HOUR
        issue = ts - lead_time_h * HOUR if lead_time_h is not None else issued_at
        rows.append(
            (
                issue,
                ts,
                "open_meteo",
                int((ts - issue) / HOUR),
                float(clear["ghi"].iloc[offset]) * scale,
                float(clear["dni"].iloc[offset]) * scale,
                float(clear["dhi"].iloc[offset]) * scale,
                20.0,
                clouds,
                2.0,
                60.0,
                0.0,      # rain_mm
                None,     # rain_probability_pct -- not what these tests exercise
                1013.0,
                1,
            )
        )
    store.upsert_weather_forecast(rows)


def write_measurements(
    store: Store,
    string_id: str,
    hour_ts: int,
    power_w: float,
    limit_w: float | None = None,
    coverage: float = 1.0,
) -> None:
    """Twelve five-minute rows making up one hour at constant power."""
    rows = []
    for step in range(12):
        ts = hour_ts + step * 300
        rows.append(
            (
                ts,
                string_id,
                power_w * 300 / 3600,
                power_w,
                coverage,
                10,
                limit_w,
                None,
                "measured",
            )
        )
    store.upsert_5min(rows)


class TestForecast:
    def test_no_weather_data_yields_no_forecast(self, engine: ForecastEngine):
        assert engine.forecast(DAY_START, hours=24) == []

    def test_clear_day_produces_every_string(
        self, engine: ForecastEngine, seeded_store: Store
    ):
        clear_sky_forecast(engine, seeded_store, DAY_START, DAY_START, 24)
        rows = engine.forecast(DAY_START, hours=24, start_ts=DAY_START)

        assert {row.string_id for row in rows} == {"s1", "s2", "s3"}
        assert len(rows) == 24 * 3

        daily = {}
        for row in rows:
            daily[row.string_id] = daily.get(row.string_id, 0.0) + row.potential_kwh
        # 1.8 kWp south at 30 deg on a clear June day in northern Germany.
        assert 6.0 < daily["s1"] < 13.0
        assert all(value > 0 for value in daily.values())

    def test_shallow_tilt_beats_steep_tilt_in_june(
        self, engine: ForecastEngine, seeded_store: Store
    ):
        """s1 and s2 face the same way; only the tilt differs."""
        clear_sky_forecast(engine, seeded_store, DAY_START, DAY_START, 24)
        rows = engine.forecast(DAY_START, hours=24, start_ts=DAY_START)
        per_kwp = {}
        for row in rows:
            per_kwp.setdefault(row.string_id, 0.0)
            per_kwp[row.string_id] += row.potential_kwh
        assert per_kwp["s1"] / 1.80 > per_kwp["s2"] / 1.00

    def test_night_hours_are_zero(
        self, engine: ForecastEngine, seeded_store: Store
    ):
        clear_sky_forecast(engine, seeded_store, DAY_START, DAY_START, 24)
        rows = engine.forecast(DAY_START, hours=24, start_ts=DAY_START)
        midnight = [row for row in rows if row.ts_utc == DAY_START]
        assert all(row.potential_kwh == pytest.approx(0.0) for row in midnight)

    def test_overcast_forecast_yields_less(
        self, engine: ForecastEngine, seeded_store: Store
    ):
        clear_sky_forecast(engine, seeded_store, DAY_START, DAY_START, 24, scale=1.0)
        bright = sum(
            row.potential_kwh
            for row in engine.forecast(DAY_START, hours=24, start_ts=DAY_START)
        )
        clear_sky_forecast(
            engine, seeded_store, DAY_START + 1, DAY_START, 24, scale=0.25, clouds=95
        )
        dull = sum(
            row.potential_kwh
            for row in engine.forecast(DAY_START + 1, hours=24, start_ts=DAY_START)
        )
        assert dull < bright * 0.5

    def test_downscaling_preserves_the_clearsky_shape(
        self, engine: ForecastEngine, seeded_store: Store
    ):
        """Holding GHI flat across an hour is badly wrong near sunrise; the
        clear-sky index must carry the shape instead."""
        clear_sky_forecast(engine, seeded_store, DAY_START, DAY_START, 24)
        # The sunrise hour: clear-sky GHI climbs from ~0 to ~46 W/m2 within it.
        sunrise_hour = DAY_START + 5 * HOUR
        index = engine._midpoint_index(sunrise_hour, sunrise_hour + HOUR)
        rows = seeded_store.latest_forecast(
            sunrise_hour, sunrise_hour + HOUR, "open_meteo"
        )
        conditions = engine._downscale(index, engine._hourly_frame(rows))
        values = conditions["ghi"].to_numpy()
        assert values[-1] > values[0] * 10  # a flat hourly value would be constant
        assert values.std() > 0

    def test_geometry_history_is_honoured_per_timestamp(
        self, engine: ForecastEngine, seeded_store: Store
    ):
        """Old hours must keep using the tilt that was actually installed."""
        switch = DAY_START + 12 * HOUR
        seeded_store.add_geometry(
            "s2", GeometrySegment(switch, 180, 15, 1.0, note="flattened at noon")
        )
        clear_sky_forecast(engine, seeded_store, DAY_START, DAY_START, 24)
        rows = engine.forecast(DAY_START, hours=24, start_ts=DAY_START)

        morning = [r for r in rows if r.string_id == "s2" and r.ts_utc == DAY_START + 8 * HOUR]
        afternoon = [r for r in rows if r.string_id == "s2" and r.ts_utc == DAY_START + 14 * HOUR]
        assert morning and afternoon

        seeded_store.delete_geometry("s2", switch)
        engine.store._geometry_cache.clear()
        unchanged = engine.forecast(DAY_START, hours=24, start_ts=DAY_START)
        afternoon_steep = [
            r for r in unchanged if r.string_id == "s2" and r.ts_utc == DAY_START + 14 * HOUR
        ]
        # A 60 deg panel in June yields less at 14:00 than a 15 deg one.
        assert afternoon_steep[0].potential_kwh < afternoon[0].potential_kwh

    def test_the_running_hour_keeps_its_five_minute_detail(
        self, engine: ForecastEngine, seeded_store: Store
    ):
        """Without it the remaining forecast can only count the hour whole."""
        clear_sky_forecast(engine, seeded_store, DAY_START, DAY_START, 24)
        noon = DAY_START + 12 * HOUR
        rows = engine.forecast(noon + 1800, hours=24, start_ts=DAY_START)

        detailed = {row.ts_utc for row in rows if row.fine}
        assert detailed == {noon, noon + HOUR}

    def test_the_parts_add_up_to_the_hour_they_split(
        self, engine: ForecastEngine, seeded_store: Store
    ):
        """The correction is applied to both, so a split can never disagree
        with the hour it splits."""
        clear_sky_forecast(engine, seeded_store, DAY_START, DAY_START, 24)
        noon = DAY_START + 12 * HOUR
        rows = [
            row
            for row in engine.forecast(noon, hours=24, start_ts=DAY_START)
            if row.ts_utc == noon
        ]
        assert rows
        for row in rows:
            assert sum(value for _ts, value in row.fine) == pytest.approx(
                row.potential_kwh
            )

    def test_the_intervals_are_starts_on_the_five_minute_grid(
        self, engine: ForecastEngine, seeded_store: Store
    ):
        clear_sky_forecast(engine, seeded_store, DAY_START, DAY_START, 24)
        noon = DAY_START + 12 * HOUR
        row = next(
            row
            for row in engine.forecast(noon, hours=24, start_ts=DAY_START)
            if row.ts_utc == noon and row.fine
        )
        assert [ts for ts, _v in row.fine] == [noon + i * 300 for i in range(12)]

    def test_scoring_runs_pay_nothing_for_detail_they_do_not_read(
        self, engine: ForecastEngine, seeded_store: Store
    ):
        """Backfill and scoring work on whole hours."""
        clear_sky_forecast(engine, seeded_store, DAY_START, DAY_START, 24)
        rows = engine._evaluate(
            engine._midpoint_index(DAY_START, DAY_START + HOUR),
            engine._downscale(
                engine._midpoint_index(DAY_START, DAY_START + HOUR),
                engine._hourly_frame(
                    seeded_store.latest_forecast(
                        DAY_START, DAY_START + HOUR, engine.plant.forecast_source
                    )
                ),
                apply_bias=False,
            ),
            apply_learning=False,
            is_forecast=False,
        )
        assert all(row.fine == () for row in rows)

    def test_forecast_is_logged_for_later_scoring(
        self, engine: ForecastEngine, seeded_store: Store
    ):
        clear_sky_forecast(engine, seeded_store, DAY_START, DAY_START, 24)
        rows = engine.forecast(DAY_START, hours=24, start_ts=DAY_START)

        written = engine.log_forecast(DAY_START, rows)
        # The hour already running is not logged -- otherwise the quantised
        # issue time would make it look like a forecast that predates itself.
        assert written == len(rows) - len(engine.plant.strings)

        logged = seeded_store.forecast_vs_actual(DAY_START, DAY_START + 24 * HOUR)
        assert all(row["potential_kwh"] is not None for row in logged) or not logged

    def test_repeated_runs_within_an_hour_do_not_pile_up(
        self, engine: ForecastEngine, seeded_store: Store
    ):
        """The coordinator recomputes every 15 minutes; the log must not grow
        four horizons per hour."""
        clear_sky_forecast(engine, seeded_store, DAY_START, DAY_START, 24)
        rows = engine.forecast(DAY_START, hours=24, start_ts=DAY_START)

        for minute_offset in (0, 900, 1800, 2700):
            engine.log_forecast(DAY_START + minute_offset, rows)

        stored = seeded_store.statistics()["forecast_log"]
        assert stored == len(rows) - len(engine.plant.strings)


class TestCurtailmentEvaluation:
    def test_limit_far_above_output_is_not_binding(
        self, engine: ForecastEngine, seeded_store: Store
    ):
        clear_sky_forecast(engine, seeded_store, NOON - HOUR, NOON, 1)
        # s1 and s2 share the "battery" group, so both must be present before
        # the group's total can be compared with its limit.
        write_measurements(seeded_store, "s1", NOON, power_w=300.0, limit_w=1600.0)
        write_measurements(seeded_store, "s2", NOON, power_w=150.0, limit_w=1600.0)
        # The group is battery coupled: with its state of charge unknown a
        # short interval is unknown, so the battery is shown half full.
        seeded_store.upsert_plant_state(
            [(ts, 50.0, 0.0, 0.0, 400.0, None, None) for ts in range(NOON, NOON + HOUR, 300)]
        )
        engine.evaluate_curtailment(NOON, NOON + HOUR)

        rows = seeded_store.fivemin_range("s1", NOON, NOON + HOUR)
        assert all(row["limit_binding"] == 0 for row in rows)
        assert all(row["value_kind"] == "measured" for row in rows)

    def test_the_limit_is_tested_against_the_group_total(
        self, engine: ForecastEngine, seeded_store: Store
    ):
        """A 500 W limit covering two strings is reached by their *sum*.

        Neither string alone comes close to it -- testing them individually
        would report "not binding" for a group that is plainly clipped.
        """
        clear_sky_forecast(engine, seeded_store, NOON - HOUR, NOON, 1)
        write_measurements(seeded_store, "s1", NOON, power_w=300.0, limit_w=500.0)
        write_measurements(seeded_store, "s2", NOON, power_w=200.0, limit_w=500.0)
        engine.evaluate_curtailment(NOON, NOON + HOUR)

        for string_id in ("s1", "s2"):
            rows = seeded_store.fivemin_range(string_id, NOON, NOON + HOUR)
            assert all(row["limit_binding"] == 1 for row in rows), string_id
            assert all(row["value_kind"] == "lower_bound" for row in rows)

    def test_incomplete_group_data_yields_no_verdict(
        self, engine: ForecastEngine, seeded_store: Store
    ):
        """Half a sum understates the group and would hide a binding limit."""
        clear_sky_forecast(engine, seeded_store, NOON - HOUR, NOON, 1)
        write_measurements(seeded_store, "s1", NOON, power_w=400.0, limit_w=500.0)
        engine.evaluate_curtailment(NOON, NOON + HOUR)

        rows = seeded_store.fivemin_range("s1", NOON, NOON + HOUR)
        assert all(row["limit_binding"] is None for row in rows)
        assert all(row["value_kind"] == "measured" for row in rows)

    def test_no_limit_leaves_the_flag_unknown(
        self, engine: ForecastEngine, seeded_store: Store
    ):
        clear_sky_forecast(engine, seeded_store, NOON - HOUR, NOON, 1)
        write_measurements(seeded_store, "s3", NOON, power_w=300.0, limit_w=None)
        engine.evaluate_curtailment(NOON, NOON + HOUR)
        rows = seeded_store.fivemin_range("s3", NOON, NOON + HOUR)
        assert all(row["limit_binding"] is None for row in rows)

    def _soc(self, store: Store, pct: float) -> None:
        store.upsert_plant_state(
            [
                (ts, pct, 0.0, 0.0, 400.0, None, None)
                for ts in range(NOON, NOON + HOUR, INTERVAL_SECONDS)
            ]
        )

    def test_a_full_battery_censors_without_any_commanded_limit(
        self, engine: ForecastEngine, seeded_store: Store
    ):
        """Nothing commands a limit here -- the battery simply stops taking charge.

        Undetected, this is learned as genuine underperformance on every sunny
        afternoon, at the same sun positions, which is exactly what the sky map
        reads as a permanent obstruction.
        """
        clear_sky_forecast(engine, seeded_store, NOON - HOUR, NOON, 1)
        write_measurements(seeded_store, "s1", NOON, power_w=60.0, limit_w=None)
        write_measurements(seeded_store, "s2", NOON, power_w=40.0, limit_w=None)
        self._soc(seeded_store, 100.0)
        engine.evaluate_curtailment(NOON, NOON + HOUR)

        for string_id in ("s1", "s2"):
            rows = seeded_store.fivemin_range(string_id, NOON, NOON + HOUR)
            assert all(row["limit_binding"] == 1 for row in rows), string_id
            assert all(row["value_kind"] == "lower_bound" for row in rows), string_id

    def test_a_charging_battery_leaves_the_good_hours_alone(
        self, engine: ForecastEngine, seeded_store: Store
    ):
        """The brightest hours are the most informative; censoring them is a loss."""
        clear_sky_forecast(engine, seeded_store, NOON - HOUR, NOON, 1)
        write_measurements(seeded_store, "s1", NOON, power_w=60.0, limit_w=None)
        write_measurements(seeded_store, "s2", NOON, power_w=40.0, limit_w=None)
        self._soc(seeded_store, 62.0)
        engine.evaluate_curtailment(NOON, NOON + HOUR)

        rows = seeded_store.fivemin_range("s1", NOON, NOON + HOUR)
        assert all(row["limit_binding"] == 0 for row in rows)
        assert all(row["value_kind"] == "measured" for row in rows)

    def test_an_unknown_state_of_charge_censors_nothing(
        self, engine: ForecastEngine, seeded_store: Store
    ):
        """No battery reading at all must not be read as a full battery."""
        clear_sky_forecast(engine, seeded_store, NOON - HOUR, NOON, 1)
        write_measurements(seeded_store, "s1", NOON, power_w=60.0, limit_w=None)
        write_measurements(seeded_store, "s2", NOON, power_w=40.0, limit_w=None)
        engine.evaluate_curtailment(NOON, NOON + HOUR)

        rows = seeded_store.fivemin_range("s1", NOON, NOON + HOUR)
        assert all(row["limit_binding"] is None for row in rows)

    def test_a_censored_interval_is_invisible_to_the_sky_map(
        self, engine: ForecastEngine, seeded_store: Store
    ):
        """The whole point: a throttled afternoon must not become a shadow.

        The shading collector gates on exactly these two columns, so asserting
        them is asserting that the observation is never taken.
        """
        clear_sky_forecast(engine, seeded_store, NOON - HOUR, NOON, 1)
        write_measurements(seeded_store, "s1", NOON, power_w=60.0, limit_w=None)
        write_measurements(seeded_store, "s2", NOON, power_w=40.0, limit_w=None)
        self._soc(seeded_store, 100.0)
        engine.evaluate_curtailment(NOON, NOON + HOUR)

        for row in seeded_store.fivemin_range("s1", NOON, NOON + HOUR):
            skipped = row["value_kind"] != VALUE_MEASURED or row["limit_binding"]
            assert skipped


class TestInverterOutage:
    """An inverter off the grid reports its channels near zero in full sun.

    2 Oct 2026: the Gartenhaus HMS lost the grid for six hours.  Taken at
    face value that is three strings in total shadow -- the sky map would
    learn it, and the accuracy figures would bill it to the forecast.
    """

    def test_a_dead_inverter_is_censored_and_recorded(
        self, engine: ForecastEngine, seeded_store: Store
    ):
        clear_sky_forecast(engine, seeded_store, NOON - HOUR, NOON, 1)
        write_measurements(seeded_store, "s1", NOON, power_w=0.2)
        write_measurements(seeded_store, "s2", NOON, power_w=0.1)
        censored = engine.evaluate_curtailment(NOON, NOON + HOUR)

        for string_id in ("s1", "s2"):
            rows = seeded_store.fivemin_range(string_id, NOON, NOON + HOUR)
            assert all(row["limit_binding"] == 1 for row in rows), string_id
            assert all(row["value_kind"] == "lower_bound" for row in rows)
            assert (NOON, string_id) in censored
        reasons = {
            (row["string_id"], row["reason"])
            for row in seeded_store.recent_exclusions()
        }
        assert ("s1", "inverter_outage") in reasons

    def test_one_dark_string_beside_a_working_sibling_is_not_an_outage(
        self, engine: ForecastEngine, seeded_store: Store
    ):
        """Snow or a shadow on one string leaves the rest of the inverter
        working; only all channels at once is a grid trip."""
        clear_sky_forecast(engine, seeded_store, NOON - HOUR, NOON, 1)
        write_measurements(seeded_store, "s1", NOON, power_w=0.2)
        write_measurements(seeded_store, "s2", NOON, power_w=300.0)
        engine.evaluate_curtailment(NOON, NOON + HOUR)

        rows = seeded_store.fivemin_range("s1", NOON, NOON + HOUR)
        assert all(row["value_kind"] == "measured" for row in rows)

    def test_one_dark_string_with_a_silent_sibling_is_not_an_outage(
        self, engine: ForecastEngine, seeded_store: Store
    ):
        """A sibling that reported nothing is no evidence of a grid trip; the
        dark channel alone could be snow or a shadow."""
        clear_sky_forecast(engine, seeded_store, NOON - HOUR, NOON, 1)
        write_measurements(seeded_store, "s1", NOON, power_w=0.2)
        engine.evaluate_curtailment(NOON, NOON + HOUR)

        rows = seeded_store.fivemin_range("s1", NOON, NOON + HOUR)
        assert all(row["value_kind"] == "measured" for row in rows)

    def test_deep_shade_still_counts_as_a_measurement(
        self, engine: ForecastEngine, seeded_store: Store
    ):
        """Behind the neighbour's house S4 keeps ~17 % of physics: diffuse
        light.  That is exactly what the sky map has to learn."""
        clear_sky_forecast(engine, seeded_store, NOON - HOUR, NOON, 1)
        write_measurements(seeded_store, "s3", NOON, power_w=40.0)
        engine.evaluate_curtailment(NOON, NOON + HOUR)

        rows = seeded_store.fivemin_range("s3", NOON, NOON + HOUR)
        assert all(row["limit_binding"] is None for row in rows)

    def test_a_single_dead_reading_is_not_an_outage(
        self, engine: ForecastEngine, seeded_store: Store
    ):
        clear_sky_forecast(engine, seeded_store, NOON - HOUR, NOON, 1)
        write_measurements(seeded_store, "s3", NOON, power_w=300.0)
        seeded_store.upsert_5min(
            [
                (NOON + step * 300, "s3", 0.2 * 300 / 3600, 0.2, 1.0, 10, None, None, "measured")
                for step in (4, 5)
            ]
        )
        engine.evaluate_curtailment(NOON, NOON + HOUR)

        rows = seeded_store.fivemin_range("s3", NOON, NOON + HOUR)
        assert all(row["limit_binding"] is None for row in rows)

    def test_an_outage_across_the_window_edge_is_still_seen(
        self, engine: ForecastEngine, seeded_store: Store
    ):
        """Two dead intervals at the end of one hour, more in the next: a
        quarter hour in total, judged per window it would never qualify."""
        clear_sky_forecast(engine, seeded_store, NOON - HOUR, NOON, 2)
        write_measurements(seeded_store, "s3", NOON, power_w=300.0)
        write_measurements(seeded_store, "s3", NOON + HOUR, power_w=300.0)
        seeded_store.upsert_5min(
            [
                (ts, "s3", 0.2 * 300 / 3600, 0.2, 1.0, 10, None, None, "measured")
                for ts in range(NOON + HOUR - 600, NOON + HOUR + 600, 300)
            ]
        )
        engine.evaluate_curtailment(NOON, NOON + HOUR)

        edge = {
            row["ts_utc"]: row["limit_binding"]
            for row in seeded_store.fivemin_range("s3", NOON, NOON + HOUR)
        }
        assert edge[NOON + HOUR - 300] == 1
        assert edge[NOON + HOUR - 600] == 1
        assert edge[NOON] is None


class TestOutageRescan:
    """The hours learned before the outage check existed get it once."""

    def test_the_shading_rows_of_a_past_outage_go_and_nothing_else(
        self, engine: ForecastEngine, seeded_store: Store
    ):
        from core.forecast import CURSOR_HOURLY

        clear_sky_forecast(engine, seeded_store, NOON - HOUR, NOON, 1)
        write_measurements(seeded_store, "s1", NOON, power_w=0.2)
        write_measurements(seeded_store, "s2", NOON, power_w=0.1)
        write_measurements(seeded_store, "s3", NOON, power_w=300.0)
        seeded_store.add_shading_obs(
            [
                (ts, sid, 180.0, 60.0, 0.001, 1.0, 600.0, 0.8)
                for ts in range(NOON, NOON + HOUR, 300)
                for sid in ("s1", "s2", "s3")
            ]
        )
        seeded_store.set_cursor(CURSOR_HOURLY, NOON + HOUR)

        removed = engine.rescan_outages(NOON + 2 * HOUR)

        assert removed == 24
        assert seeded_store.shading_observations_by_string() == {"s3": 12}
        for row in seeded_store.fivemin_range("s1", NOON, NOON + HOUR):
            assert row["value_kind"] == "lower_bound"
        for row in seeded_store.fivemin_range("s3", NOON, NOON + HOUR):
            assert row["limit_binding"] is None
        hourly = {
            row.string_id: row.value_kind
            for row in seeded_store.hourly_range(NOON, NOON + HOUR)
        }
        assert hourly["s1"] == "lower_bound"
        assert hourly["s3"] == "measured"

    def test_it_runs_once(self, engine: ForecastEngine, seeded_store: Store):
        from core.forecast import CURSOR_HOURLY

        clear_sky_forecast(engine, seeded_store, NOON - HOUR, NOON, 1)
        seeded_store.set_cursor(CURSOR_HOURLY, NOON + HOUR)
        engine.rescan_outages(NOON + 2 * HOUR)
        write_measurements(seeded_store, "s1", NOON, power_w=0.2)
        write_measurements(seeded_store, "s2", NOON, power_w=0.1)
        seeded_store.add_shading_obs(
            [(NOON, "s1", 180.0, 60.0, 0.001, 1.0, 600.0, 0.8)]
        )

        assert engine.rescan_outages(NOON + 3 * HOUR) == 0
        assert seeded_store.shading_observations_by_string() == {"s1": 1}


class TestMaterialisation:
    def test_hourly_is_derived_from_five_minute_rows(
        self, engine: ForecastEngine, seeded_store: Store
    ):
        write_measurements(seeded_store, "s1", NOON, power_w=600.0)
        engine.materialise_hourly(NOON, NOON + HOUR)

        rows = seeded_store.hourly_range(NOON, NOON + HOUR, "s1")
        assert len(rows) == 1
        assert rows[0].energy_kwh == pytest.approx(0.6)
        assert rows[0].quality == "exact"

    def test_partial_coverage_is_reported_not_hidden(
        self, engine: ForecastEngine, seeded_store: Store
    ):
        write_measurements(seeded_store, "s1", NOON, power_w=600.0, coverage=0.5)
        engine.materialise_hourly(NOON, NOON + HOUR)
        assert seeded_store.hourly_range(NOON, NOON + HOUR, "s1")[0].quality == "missing"

    def test_night_hour_is_classified_as_night(
        self, engine: ForecastEngine, seeded_store: Store
    ):
        midnight = DAY_START
        write_measurements(seeded_store, "s1", midnight, power_w=0.0, coverage=0.2)
        engine.materialise_hourly(midnight, midnight + HOUR)
        assert (
            seeded_store.hourly_range(midnight, midnight + HOUR, "s1")[0].quality
            == "night"
        )

    def test_a_fully_covered_night_hour_is_still_night(
        self, engine: ForecastEngine, seeded_store: Store
    ):
        """Coverage says how much was measured, not whether the sun was up."""
        midnight = DAY_START
        write_measurements(seeded_store, "s1", midnight, power_w=0.0, coverage=1.0)
        engine.materialise_hourly(midnight, midnight + HOUR)
        assert (
            seeded_store.hourly_range(midnight, midnight + HOUR, "s1")[0].quality
            == "night"
        )


class TestLearningCycle:
    def _prepare_day(
        self,
        engine: ForecastEngine,
        store: Store,
        ratio: float = 1.0,
        clip_w: float | None = None,
    ) -> None:
        """A whole clear day of measurements derived from the physics itself.

        ``ratio`` scales the output uniformly.  ``clip_w`` additionally caps it
        the way a real inverter limit does -- ``min(physics, limit)`` -- which
        is the only shape from which the binding test can conclude anything.
        """
        clear_sky_forecast(engine, store, DAY_START - HOUR, DAY_START, 24)
        index = engine._midpoint_index(DAY_START, DAY_START + 24 * HOUR)
        conditions = engine._actual_conditions(
            index, DAY_START, DAY_START + 24 * HOUR
        )
        power, _beams = engine._interval_power(index, conditions)

        rows = []
        for string_id, series in power.items():
            for ts, watts in series.items():
                measured = watts * ratio
                # Only clip strings that belong to a group -- a groupless
                # string has no limit entity, so the collector never records a
                # limit for it and nothing could detect the clipping.
                grouped = engine.plant.string(string_id).curtailment_group_id
                if clip_w is not None and grouped:
                    measured = min(measured, clip_w)
                rows.append(
                    (
                        ts,
                        string_id,
                        measured * 300 / 3600,
                        measured,
                        1.0,
                        10,
                        clip_w if grouped else None,
                        None,
                        "measured",
                    )
                )
        store.upsert_5min(rows)

    def test_a_consistent_shortfall_is_learned(
        self, engine: ForecastEngine, seeded_store: Store
    ):
        self._prepare_day(engine, seeded_store, ratio=0.80)
        before = engine.model.factor("s1", "clear", "midday")
        stats = engine.learn(DAY_START + 24 * HOUR, max_hours=24)

        assert stats.observations_used > 0
        after = engine.model.factor("s1", "clear", "midday")
        assert after < before
        assert after < 1.0

    def test_learning_moves_the_forecast_towards_reality(
        self, engine: ForecastEngine, seeded_store: Store
    ):
        self._prepare_day(engine, seeded_store, ratio=0.80)
        raw = engine.forecast(
            DAY_START, hours=24, start_ts=DAY_START, apply_learning=False
        )
        engine.learn(DAY_START + 24 * HOUR, max_hours=24)
        corrected = engine.forecast(DAY_START, hours=24, start_ts=DAY_START)

        raw_total = sum(row.potential_kwh for row in raw)
        corrected_total = sum(row.potential_kwh for row in corrected)
        assert corrected_total < raw_total

    def test_curtailed_day_does_not_drag_the_model_down(
        self, engine: ForecastEngine, seeded_store: Store
    ):
        """The hinge rule, end to end: a summer of clipping must not teach the
        model that the strings are weak.

        The string tracks physics exactly until the 200 W limit bites, and is
        pinned there for the rest of the day.  Every one of those clipped hours
        is a lower bound, and a lower bound may never push the model down.
        """
        self._prepare_day(engine, seeded_store, ratio=1.0, clip_w=200.0)
        engine.learn(DAY_START + 24 * HOUR, max_hours=24)

        rows = seeded_store.hourly_range(DAY_START, DAY_START + 24 * HOUR, "s1")
        assert any(row.value_kind == "lower_bound" for row in rows), (
            "the scenario must actually produce censored hours"
        )
        assert engine.model.factor("s1", "clear", "midday") >= 0.99

    def test_state_survives_a_reload(
        self, engine: ForecastEngine, seeded_store: Store, plant: PlantConfig
    ):
        self._prepare_day(engine, seeded_store, ratio=0.80)
        engine.learn(DAY_START + 24 * HOUR, max_hours=24)
        learned = engine.model.factor("s1", "clear", "midday")

        reloaded = ForecastEngine(plant, seeded_store)
        reloaded.load_models()
        assert reloaded.model.factor("s1", "clear", "midday") == pytest.approx(learned)

    def test_shading_observations_are_collected_raw(
        self, engine: ForecastEngine, seeded_store: Store
    ):
        self._prepare_day(engine, seeded_store, ratio=0.80)
        engine.learn(DAY_START + 24 * HOUR, max_hours=24)
        assert seeded_store.shading_count("s1") > 0

    def test_the_collector_takes_what_is_just_inside_its_limits(
        self, engine: ForecastEngine, seeded_store: Store
    ):
        """Coverage and ratio, a notch inside and a notch outside each."""
        self._prepare_day(engine, seeded_store, ratio=0.80)
        hours = {
            "covered": (NOON - 2 * HOUR, "coverage = 0.81"),
            "thin": (NOON - HOUR, "coverage = 0.79"),
            "bright": (NOON, "power_mean_w = power_mean_w * 4.9 / 0.80"),
            "absurd": (NOON + HOUR, "power_mean_w = power_mean_w * 5.1 / 0.80"),
        }
        with seeded_store._tx() as conn:
            for hour, change in hours.values():
                conn.execute(
                    f"UPDATE string_5min SET {change} "
                    "WHERE string_id = 's3' AND ts_utc >= ? AND ts_utc < ?",
                    (hour, hour + HOUR),
                )
        engine.learn(DAY_START + 24 * HOUR, max_hours=24)

        def collected(name: str) -> list:
            hour = hours[name][0]
            return seeded_store.shading_obs_range("s3", hour, hour + HOUR)

        assert len(collected("covered")) == 12
        assert collected("thin") == []
        assert len(collected("bright")) == 12
        assert collected("absurd") == []
        assert collected("bright")[0]["ratio"] == pytest.approx(4.9, abs=1e-6)

    def test_cursor_prevents_relearning_the_same_hours(
        self, engine: ForecastEngine, seeded_store: Store
    ):
        self._prepare_day(engine, seeded_store, ratio=0.80)
        first = engine.learn(DAY_START + 24 * HOUR, max_hours=24)
        second = engine.learn(DAY_START + 24 * HOUR, max_hours=24)
        assert first.observations_used > 0
        assert second.observations_used == 0

    def test_ghi_bias_learns_from_horizon_disagreement(
        self, engine: ForecastEngine, seeded_store: Store
    ):
        """A day-ahead run that was 30 % too optimistic must be corrected, while
        the nowcast bucket stays neutral."""
        clear_sky_forecast(
            engine, seeded_store, DAY_START - 26 * HOUR, DAY_START, 24, scale=1.3
        )
        # What the source itself said an hour out is our stand-in for truth.
        clear_sky_forecast(
            engine, seeded_store, 0, DAY_START, 24, scale=1.0, lead_time_h=1
        )
        engine.learn(DAY_START + 24 * HOUR, max_hours=24)

        noon_local = 14  # 12:00 UTC in June is 14:00 in Europe/Berlin
        assert engine.ghi_bias.factor(noon_local, 30.0) < 1.0
        assert engine.ghi_bias.factor(noon_local, 1.0) == pytest.approx(1.0)

    def test_an_empty_bias_model_is_filled_from_the_history_once(
        self, engine: ForecastEngine, seeded_store: Store
    ):
        """The learn cursor only walks forward; the issues are on disk anyway.

        Without this an update that changes the model's shape costs days of
        uncorrected forecasts -- and, because the nowcast reads this model's
        evidence to decide how far to trust a measurement, days without a
        nowcast on exactly the plants that have the sensor for it.
        """
        clear_sky_forecast(
            engine, seeded_store, DAY_START - 26 * HOUR, DAY_START, 24, scale=1.3
        )
        clear_sky_forecast(
            engine, seeded_store, 0, DAY_START, 24, scale=1.0, lead_time_h=1
        )
        # The hours are already behind the cursor: the normal cycle will not
        # look at them again.
        seeded_store.set_cursor(CURSOR_LEARN, DAY_START + 24 * HOUR)
        noon_local = 14

        recovered = engine.backfill_ghi_bias(DAY_START + 24 * HOUR)

        assert recovered > 0
        assert engine.ghi_bias.factor(noon_local, 30.0) < 1.0

    def test_two_cycles_at_once_do_not_sum_the_history_twice(
        self, engine: ForecastEngine, seeded_store: Store
    ):
        """Around a restart two learn cycles can overlap.

        The ratio would survive it -- both sums double -- but the evidence
        count would not, and the nowcast reads that count to decide how far
        to trust a measurement.
        """
        clear_sky_forecast(
            engine, seeded_store, DAY_START - 26 * HOUR, DAY_START, 24, scale=1.3
        )
        clear_sky_forecast(
            engine, seeded_store, 0, DAY_START, 24, scale=1.0, lead_time_h=1
        )
        now = DAY_START + 24 * HOUR
        assert engine.backfill_ghi_bias(now) > 0
        once = engine.ghi_bias.buckets[(14, "24-48h")].n_eff

        assert engine.backfill_ghi_bias(now) == 0
        assert engine.ghi_bias.buckets[(14, "24-48h")].n_eff == pytest.approx(once)

    def test_the_backfill_survives_a_restart(
        self, engine: ForecastEngine, seeded_store: Store, plant
    ):
        """It must be written, not just computed.

        ``learn`` returns before its own save whenever no hour has closed, so
        a pass left to that save is lost on the next restart -- and its
        marker is already claimed, so it never runs again. That combination
        leaves the model permanently empty, which is worse than never having
        backfilled at all.
        """
        clear_sky_forecast(
            engine, seeded_store, DAY_START - 26 * HOUR, DAY_START, 24, scale=1.3
        )
        clear_sky_forecast(
            engine, seeded_store, 0, DAY_START, 24, scale=1.0, lead_time_h=1
        )
        assert engine.backfill_ghi_bias(DAY_START + 24 * HOUR) > 0

        restarted = ForecastEngine(plant, seeded_store)
        restarted.load_models()

        assert restarted.ghi_bias.factor(14, 30.0) < 1.0

    def test_the_backfill_runs_once_and_not_after_a_reset(
        self, engine: ForecastEngine, seeded_store: Store
    ):
        """Its own cursor, not emptiness: a reset must stay reset."""
        clear_sky_forecast(
            engine, seeded_store, DAY_START - 26 * HOUR, DAY_START, 24, scale=1.3
        )
        clear_sky_forecast(
            engine, seeded_store, 0, DAY_START, 24, scale=1.0, lead_time_h=1
        )
        assert engine.backfill_ghi_bias(DAY_START + 24 * HOUR) > 0

        engine.ghi_bias = GhiBiasModel()
        assert engine.backfill_ghi_bias(DAY_START + 24 * HOUR) == 0
        assert not engine.ghi_bias.buckets

    def test_a_plant_without_history_backfills_nothing(
        self, engine: ForecastEngine, seeded_store: Store
    ):
        assert engine.backfill_ghi_bias(DAY_START) == 0

    def test_the_backfill_does_not_wait_for_the_hour_to_turn(
        self, engine: ForecastEngine, seeded_store: Store
    ):
        """An upgrade lands between two hour boundaries, not on one.

        ``learn`` returns early when nothing has closed since the cursor, so
        a backfill behind that gate would leave the model empty -- and the
        nowcast off -- for up to an hour after every upgrade.
        """
        clear_sky_forecast(
            engine, seeded_store, DAY_START - 26 * HOUR, DAY_START, 24, scale=1.3
        )
        clear_sky_forecast(
            engine, seeded_store, 0, DAY_START, 24, scale=1.0, lead_time_h=1
        )
        now = DAY_START + 24 * HOUR + 1800          # half past the hour
        seeded_store.set_cursor(CURSOR_LEARN, floor_hour(now))

        stats = engine.learn(now, max_hours=24)

        assert stats.hours_materialised == 0, "nothing new should have been learned"
        assert stats.bias_backfilled > 0
        assert engine.ghi_bias.factor(14, 30.0) < 1.0


class TestScoring:
    def _score_day(self, engine: ForecastEngine, store: Store, actual_ratio: float):
        clear_sky_forecast(engine, store, DAY_START - HOUR, DAY_START, 24)
        rows = engine.forecast(
            DAY_START, hours=24, start_ts=DAY_START, apply_learning=False
        )
        engine.log_forecast(DAY_START - HOUR, rows)

        hourly = []
        for row in rows:
            hourly.append(
                (
                    row.ts_utc,
                    row.string_id,
                    row.potential_kwh * actual_ratio,
                    1.0,
                    0.0,
                    None,
                    None,
                    None,
                    "measured",
                    "exact" if row.potential_kwh > 0 else "night",
                )
            )
        store.upsert_hourly(hourly)

    def test_perfect_forecast_scores_zero(
        self, engine: ForecastEngine, seeded_store: Store
    ):
        self._score_day(engine, seeded_store, actual_ratio=1.0)
        result = engine.score(DAY_START, DAY_START + 24 * HOUR)
        assert result["uncensored"]["wmape"] == pytest.approx(0.0, abs=1e-6)
        assert result["uncensored"]["bias"] == pytest.approx(0.0, abs=1e-9)

    def test_overforecast_shows_positive_bias(
        self, engine: ForecastEngine, seeded_store: Store
    ):
        self._score_day(engine, seeded_store, actual_ratio=0.8)
        result = engine.score(DAY_START, DAY_START + 24 * HOUR)
        assert result["uncensored"]["wmape"] == pytest.approx(0.25, rel=0.02)
        assert result["uncensored"]["bias"] > 0

    def test_censored_hours_are_reported_separately(
        self, engine: ForecastEngine, seeded_store: Store
    ):
        """Only the uncensored figure describes model quality; reporting one
        number without saying which is how "78.6 % accuracy" means nothing."""
        self._score_day(engine, seeded_store, actual_ratio=1.0)
        rows = seeded_store.hourly_range(DAY_START, DAY_START + 24 * HOUR)
        clipped = [
            (
                row.ts_utc,
                row.string_id,
                (row.energy_kwh or 0.0) * 0.3,
                row.coverage,
                1.0,
                None,
                None,
                None,
                "lower_bound",
                row.quality,
            )
            for row in rows
            if row.string_id == "s1"
        ]
        seeded_store.upsert_hourly(clipped)

        result = engine.score(DAY_START, DAY_START + 24 * HOUR)
        assert result["hours_uncensored"] < result["hours_scored"]
        assert result["uncensored"]["wmape"] == pytest.approx(0.0, abs=1e-6)
        assert result["all_hours"]["wmape"] > 0.1

    def test_empty_window_returns_nulls_not_crashes(self, engine: ForecastEngine):
        result = engine.score(DAY_START, DAY_START + HOUR)
        assert result["uncensored"]["wmape"] is None
        assert result["hours_scored"] == 0

    def test_daily_bias_is_per_day_not_per_hour(
        self, engine: ForecastEngine, seeded_store: Store
    ):
        """The two bias fields differ by exactly the day's scored hour count.

        Publishing the hourly mean as "how far off the day was" understates it
        by an order of magnitude, which is why the daily figure exists.
        """
        self._score_day(engine, seeded_store, actual_ratio=0.8)
        metrics = engine.score(DAY_START, DAY_START + 24 * HOUR)["uncensored"]

        assert metrics["days"] == 1
        assert metrics["daily_bias_kwh"] == pytest.approx(
            metrics["bias"] * metrics["n"], rel=1e-3
        )
        assert metrics["daily_bias_kwh"] > metrics["bias"]


class TestDayAheadScore:
    """Scoring against what the forecast said the evening before."""

    def _day(self, engine: ForecastEngine, store: Store, day_start: int) -> None:
        """One complete day: perfect nowcasts, an evening run that was half."""
        clear_sky_forecast(engine, store, day_start - HOUR, day_start, 24)
        rows = engine.forecast(
            day_start, hours=24, start_ts=day_start, apply_learning=False
        )
        cutoff = engine.day_ahead_cutoff(day_start)

        store.upsert_hourly(
            [
                (
                    row.ts_utc,
                    row.string_id,
                    row.potential_kwh,
                    1.0,
                    0.0,
                    None,
                    None,
                    None,
                    "measured",
                    "exact" if row.potential_kwh > 0 else "night",
                )
                for row in rows
            ]
        )
        store.log_forecast(
            [(row.ts_utc - HOUR, row.ts_utc, row.string_id, row.potential_kwh, "physics")
             for row in rows]
        )
        store.log_forecast(
            [(cutoff, row.ts_utc, row.string_id, row.potential_kwh * 0.5, "physics")
             for row in rows]
        )

    def _days(self, engine: ForecastEngine, store: Store, count: int) -> int:
        for index in range(count):
            self._day(engine, store, DAY_START + index * 24 * HOUR)
        # Midday of the day after the last complete one.
        return DAY_START + count * 24 * HOUR + 12 * HOUR

    def test_it_reads_the_evening_run_not_the_nowcast(
        self, engine: ForecastEngine, seeded_store: Store
    ):
        now_ts = self._days(engine, seeded_store, 3)

        nowcast = engine.score(DAY_START, now_ts)
        day_ahead = engine.score_day_ahead(3, now_ts)

        assert nowcast["uncensored"]["wmape"] == pytest.approx(0.0, abs=1e-6)
        assert day_ahead["uncensored"]["wmape"] == pytest.approx(0.5, rel=0.02)
        assert day_ahead["days_scored"] == 3
        assert day_ahead["issue_hour_local"] == DAY_AHEAD_ISSUE_HOUR_LOCAL

    def test_the_running_day_never_enters_the_score(
        self, engine: ForecastEngine, seeded_store: Store
    ):
        """Half a day of production against a whole day of forecast is not a miss."""
        now_ts = self._days(engine, seeded_store, 3)
        before = engine.score_day_ahead(3, now_ts)

        # Today, still in progress: only the morning has been measured.
        today = DAY_START + 3 * 24 * HOUR
        clear_sky_forecast(engine, seeded_store, today - HOUR, today, 24)
        rows = engine.forecast(today, hours=24, start_ts=today, apply_learning=False)
        cutoff = engine.day_ahead_cutoff(today)
        partial = [row for row in rows if row.ts_utc < today + 10 * HOUR]
        seeded_store.upsert_hourly(
            [
                (r.ts_utc, r.string_id, r.potential_kwh, 1.0, 0.0, None, None, None,
                 "measured", "exact" if r.potential_kwh > 0 else "night")
                for r in partial
            ]
        )
        seeded_store.log_forecast(
            [(cutoff, r.ts_utc, r.string_id, r.potential_kwh * 0.5, "physics")
             for r in rows]
        )

        after = engine.score_day_ahead(3, now_ts)
        assert after["days_scored"] == before["days_scored"] == 3
        assert after["uncensored"]["wmape"] == pytest.approx(
            before["uncensored"]["wmape"]
        )

    def test_it_publishes_the_days_it_scored(
        self, engine: ForecastEngine, seeded_store: Store
    ):
        """A dashboard should not have to rebuild this from recorder
        statistics of a forecast entity."""
        now_ts = self._days(engine, seeded_store, 3)
        history = engine.score_day_ahead(3, now_ts)["history"]

        assert len(history["plant"]) == 3
        for day, predicted, actual in history["plant"]:
            assert len(day) == 10  # YYYY-MM-DD
            # The evening run was half the day's actual, by construction.
            assert predicted == pytest.approx(actual * 0.5, rel=0.02)

    def test_every_string_carries_its_own_days(
        self, engine: ForecastEngine, seeded_store: Store
    ):
        now_ts = self._days(engine, seeded_store, 3)
        history = engine.score_day_ahead(3, now_ts)["history"]

        assert set(history["strings"]) == {"s1", "s2", "s3"}
        for series in history["strings"].values():
            assert len(series) == 3
        # The strings add up to the plant, day by day.
        for index, (day, predicted, _actual) in enumerate(history["plant"]):
            summed = sum(
                series[index][1] for series in history["strings"].values()
            )
            assert summed == pytest.approx(predicted, abs=0.01)

    def test_the_running_day_is_published_with_a_null_actual(
        self, engine: ForecastEngine, seeded_store: Store
    ):
        """Kept out of every score, but it is the number a reader looks for in
        the morning; leaving it out reads as "nothing was announced"."""
        now_ts = self._days(engine, seeded_store, 3)
        today = DAY_START + 3 * 24 * HOUR
        clear_sky_forecast(engine, seeded_store, today - HOUR, today, 24)
        rows = engine.forecast(today, hours=24, start_ts=today, apply_learning=False)
        cutoff = engine.day_ahead_cutoff(today)
        seeded_store.log_forecast(
            [(cutoff, r.ts_utc, r.string_id, r.potential_kwh, "physics") for r in rows]
        )

        result = engine.score_day_ahead(3, now_ts)
        # The score itself is untouched: still three complete days.
        assert result["days_scored"] == 3
        last_day, predicted, actual = result["history"]["plant"][-1]
        expected = datetime.fromtimestamp(
            now_ts, tz=ZoneInfo(engine.plant.time_zone)
        ).strftime("%Y-%m-%d")
        assert last_day == expected
        assert actual is None
        # Published rounded to three decimals, like every other row.
        assert predicted == pytest.approx(
            sum(row.potential_kwh for row in rows), abs=5e-4
        )

    def test_a_day_nobody_announced_is_left_out(
        self, engine: ForecastEngine, seeded_store: Store
    ):
        """A zero would read as a forecast of nothing rather than as silence."""
        now_ts = self._days(engine, seeded_store, 3)
        history = engine.score_day_ahead(3, now_ts)["history"]
        assert all(row[2] is not None for row in history["plant"])

    def test_the_rolling_score_does_not_pay_for_it(
        self, engine: ForecastEngine, seeded_store: Store
    ):
        """Only the day-ahead score has a reader for the per-string days."""
        now_ts = self._days(engine, seeded_store, 3)
        assert "history" not in engine.score(DAY_START, now_ts)

    def test_it_withholds_the_number_until_enough_days(
        self, engine: ForecastEngine, seeded_store: Store
    ):
        """One day of history makes a confident percentage out of one day's weather."""
        now_ts = self._days(engine, seeded_store, MIN_SCORED_DAYS - 1)
        result = engine.score_day_ahead(MIN_SCORED_DAYS - 1, now_ts)

        assert result["uncensored"]["wmape"] is None
        assert result["uncensored"]["daily_bias_kwh"] is None
        # Silent about the number, but not about how far off publishing is.
        assert result["days_scored"] == MIN_SCORED_DAYS - 1
        assert result["uncensored"]["days"] == MIN_SCORED_DAYS - 1
        assert result["hours_scored"] > 0


def test_monthly_weights_are_geometry_weighted(engine: ForecastEngine):
    weights = engine.monthly_weights()
    assert len(weights) == 12
    assert math.isclose(sum(weights), 1.0, abs_tol=1e-9)
    assert sum(weights[3:8]) > 0.45


class TestTrackerCeiling:
    """A micro-inverter caps each tracker far below the module's capability.

    No limit entity ever reports that ceiling, so without modelling it the
    learning layer sees a string that "weakens in bright sun" -- a systematic,
    irradiance-dependent error of exactly the kind this project exists to remove.
    """

    def _plant_with_cap(self, plant: PlantConfig, cap: float) -> PlantConfig:
        import dataclasses

        strings = tuple(
            dataclasses.replace(s, max_power_w=cap) if s.string_id == "s3" else s
            for s in plant.strings
        )
        return dataclasses.replace(plant, strings=strings)

    def test_clipping_is_detected_without_any_limit_entity(
        self, seeded_store: Store, plant: PlantConfig
    ):
        capped = self._plant_with_cap(plant, 200.0)
        engine = ForecastEngine(capped, seeded_store)
        engine.load_models()
        clear_sky_forecast(engine, seeded_store, NOON - HOUR, NOON, 1)
        # s3 has no curtailment group at all -- the ceiling is its only limit.
        write_measurements(seeded_store, "s3", NOON, power_w=200.0, limit_w=None)
        engine.evaluate_curtailment(NOON, NOON + HOUR)

        rows = seeded_store.fivemin_range("s3", NOON, NOON + HOUR)
        assert all(row["limit_binding"] == 1 for row in rows)
        assert all(row["value_kind"] == "lower_bound" for row in rows)

    def test_output_below_the_ceiling_stays_a_measurement(
        self, seeded_store: Store, plant: PlantConfig
    ):
        capped = self._plant_with_cap(plant, 200.0)
        engine = ForecastEngine(capped, seeded_store)
        engine.load_models()
        clear_sky_forecast(engine, seeded_store, NOON - HOUR, NOON, 1)
        write_measurements(seeded_store, "s3", NOON, power_w=60.0, limit_w=None)
        engine.evaluate_curtailment(NOON, NOON + HOUR)

        rows = seeded_store.fivemin_range("s3", NOON, NOON + HOUR)
        assert all(row["limit_binding"] == 0 for row in rows)
        assert all(row["value_kind"] == "measured" for row in rows)

    def test_the_published_forecast_respects_the_ceiling(
        self, seeded_store: Store, plant: PlantConfig
    ):
        """Promising energy the channel physically cannot pass through would
        inflate every accuracy figure afterwards."""
        engine = ForecastEngine(plant, seeded_store)
        engine.load_models()
        clear_sky_forecast(engine, seeded_store, DAY_START, DAY_START, 24)
        free = sum(
            r.potential_kwh
            for r in engine.forecast(DAY_START, hours=24, start_ts=DAY_START)
            if r.string_id == "s3"
        )

        capped_engine = ForecastEngine(self._plant_with_cap(plant, 200.0), seeded_store)
        capped_engine.load_models()
        capped = sum(
            r.potential_kwh
            for r in capped_engine.forecast(DAY_START, hours=24, start_ts=DAY_START)
            if r.string_id == "s3"
        )
        assert capped < free

    def test_a_generous_ceiling_changes_nothing(
        self, seeded_store: Store, plant: PlantConfig
    ):
        engine = ForecastEngine(plant, seeded_store)
        engine.load_models()
        clear_sky_forecast(engine, seeded_store, DAY_START, DAY_START, 24)
        free = sum(
            r.potential_kwh
            for r in engine.forecast(DAY_START, hours=24, start_ts=DAY_START)
            if r.string_id == "s3"
        )
        high = ForecastEngine(self._plant_with_cap(plant, 5000.0), seeded_store)
        high.load_models()
        unchanged = sum(
            r.potential_kwh
            for r in high.forecast(DAY_START, hours=24, start_ts=DAY_START)
            if r.string_id == "s3"
        )
        assert unchanged == pytest.approx(free)

    def test_a_clipped_summer_does_not_teach_weakness(
        self, seeded_store: Store, plant: PlantConfig
    ):
        """The hinge rule must hold for hardware ceilings too."""
        capped = self._plant_with_cap(plant, 200.0)
        engine = ForecastEngine(capped, seeded_store)
        engine.load_models()
        clear_sky_forecast(engine, seeded_store, DAY_START - HOUR, DAY_START, 24)
        index = engine._midpoint_index(DAY_START, DAY_START + 24 * HOUR)
        conditions = engine._actual_conditions(index, DAY_START, DAY_START + 24 * HOUR)
        power, _beams = engine._interval_power(index, conditions)

        rows = []
        for ts, watts in power["s3"].items():
            measured = min(watts, 200.0)
            rows.append(
                (ts, "s3", measured * 300 / 3600, measured, 1.0, 10, None, None,
                 "measured")
            )
        seeded_store.upsert_5min(rows)
        engine.learn(DAY_START + 24 * HOUR, max_hours=24)

        hourly = seeded_store.hourly_range(DAY_START, DAY_START + 24 * HOUR, "s3")
        assert any(row.value_kind == "lower_bound" for row in hourly)
        assert engine.model.factor("s3", "clear", "midday") >= 0.99


class TestLearningCursor:
    """The cursor must advance without ever stepping over unprocessed hours."""

    def _prepare(self, engine: ForecastEngine, store: Store, hours: int) -> None:
        clear_sky_forecast(engine, store, DAY_START - HOUR, DAY_START, hours)
        index = engine._midpoint_index(DAY_START, DAY_START + hours * HOUR)
        conditions = engine._actual_conditions(
            index, DAY_START, DAY_START + hours * HOUR
        )
        power, _beams = engine._interval_power(index, conditions)
        store.upsert_5min(
            [
                (ts, sid, w * 0.85 * 300 / 3600, w * 0.85, 1.0, 10, None, None,
                 "measured")
                for sid, series in power.items()
                for ts, w in series.items()
            ]
        )

    def test_a_backlog_is_worked_off_instead_of_skipped(
        self, engine: ForecastEngine, seeded_store: Store
    ):
        """After downtime longer than the window, the old hours must still be
        learned -- previously the cursor jumped straight past them."""
        self._prepare(engine, seeded_store, hours=48)
        now = DAY_START + 48 * HOUR
        seeded_store.set_cursor("model_learned", DAY_START)

        first = engine.learn(now, max_hours=12)
        cursor_after_first = seeded_store.get_cursor("model_learned")
        assert cursor_after_first == DAY_START + 12 * HOUR, (
            "the cursor must advance by one window, not jump to now"
        )
        assert first.hours_materialised > 0

        total = first.hours_materialised
        for _ in range(6):
            total += engine.learn(now, max_hours=12).hours_materialised
        assert seeded_store.get_cursor("model_learned") >= now - HOUR
        assert total > first.hours_materialised, "later chunks were processed"

    def test_cold_start_stays_bounded(
        self, engine: ForecastEngine, seeded_store: Store
    ):
        """With no cursor at all we look back a fixed window, not for ever."""
        self._prepare(engine, seeded_store, hours=48)
        engine.learn(DAY_START + 48 * HOUR, max_hours=6)
        cursor = seeded_store.get_cursor("model_learned")
        assert cursor <= DAY_START + 48 * HOUR
        assert cursor >= DAY_START + 41 * HOUR

    def test_nothing_to_do_leaves_the_cursor_untouched(
        self, engine: ForecastEngine, seeded_store: Store
    ):
        seeded_store.set_cursor("model_learned", DAY_START + 100 * HOUR)
        engine.learn(DAY_START + 48 * HOUR, max_hours=12)
        assert seeded_store.get_cursor("model_learned") == DAY_START + 100 * HOUR


class TestBiasIgnoresHindsight:
    def test_an_analysis_issued_after_the_hour_is_not_scored(
        self, engine: ForecastEngine, seeded_store: Store
    ):
        """Open-Meteo's ``past_days`` returns rows for hours already over.

        Those are analyses, not forecasts.  They are a fine yardstick, but
        scoring them would flatter the short-horizon buckets with hindsight.
        """
        clear_sky_forecast(
            engine, seeded_store, DAY_START - 26 * HOUR, DAY_START, 24, scale=1.3
        )
        # Issued a day *after* every target hour: horizon is negative.
        clear_sky_forecast(
            engine, seeded_store, DAY_START + 30 * HOUR, DAY_START, 24, scale=1.0
        )
        engine.learn(DAY_START + 24 * HOUR, max_hours=24)

        noon_local = 14
        assert engine.ghi_bias.factor(noon_local, 1.0) == pytest.approx(1.0), (
            "the 0-6h bucket must not be trained on hindsight"
        )


class TestUncoveredHours:
    """A source that stops short must produce a gap, not a confident zero.

    Home Assistant weather entities commonly publish 24 or 48 hours. With a
    72-hour window the missing hours used to become 0 W/m2 and the day-after
    sensor read 0.00 kWh for ever, next to a correct today.
    """

    def test_hours_the_source_never_delivered_are_omitted(
        self, engine: ForecastEngine, seeded_store: Store
    ):
        clear_sky_forecast(engine, seeded_store, DAY_START, DAY_START, 24)
        rows = engine.forecast(DAY_START, hours=72, start_ts=DAY_START)
        hours = {row.ts_utc for row in rows}
        assert hours, "the covered day must still be forecast"
        assert max(hours) < DAY_START + 24 * HOUR, (
            "hours beyond the source's horizon must not be emitted"
        )

    def test_a_full_window_is_unaffected(
        self, engine: ForecastEngine, seeded_store: Store
    ):
        clear_sky_forecast(engine, seeded_store, DAY_START, DAY_START, 72)
        rows = engine.forecast(DAY_START, hours=72, start_ts=DAY_START)
        hours = {row.ts_utc for row in rows}
        assert len(hours) == 72

    def test_night_hours_inside_the_horizon_are_kept_as_zero(
        self, engine: ForecastEngine, seeded_store: Store
    ):
        """Dark is a real answer; absent is not."""
        clear_sky_forecast(engine, seeded_store, DAY_START, DAY_START, 24)
        rows = engine.forecast(DAY_START, hours=24, start_ts=DAY_START)
        midnight = [r for r in rows if r.ts_utc == DAY_START]
        assert midnight
        assert all(r.potential_kwh == pytest.approx(0.0) for r in midnight)


class TestSkipReasonsAreRecorded:
    """A bare "skipped" count is not an observation, it is a shrug.

    A plant sat at zero learned observations for two days with nothing in the
    diagnostics to distinguish "it was night" from "the physics came back
    empty in broad daylight" -- four quite different problems behind one
    number.
    """

    def test_a_night_hour_says_night(self, engine: ForecastEngine, store: Store):
        stats = engine.learn(DAY_START + 3 * HOUR)
        assert "zero_physics_in_daylight" not in stats.skipped

    def test_the_reasons_add_up_to_the_total(self, engine: ForecastEngine):
        stats = engine.learn(DAY_START + 5 * HOUR)
        assert sum(stats.skipped.values()) == stats.observations_skipped

    def test_the_breakdown_reaches_the_diagnostics(self, engine: ForecastEngine):
        stats = engine.learn(DAY_START + 5 * HOUR)
        assert "skipped_because" in stats.as_dict()

    def test_a_refusal_records_the_figures_behind_it(
        self, engine: ForecastEngine, seeded_store: Store
    ):
        """The count says an hour was refused; only the numbers say why.

        "ratio_out_of_range: 4" reads the same whether a kWp is wrong by a
        factor of ten, a restart cut an hour in half, or a string really did
        produce what it claims -- and on a plant nobody here can log into,
        that count is the whole diagnosis.
        """
        assert engine.store.recent_exclusions() == []

        # Fifty times the physics: past MAX_RATIO, so every hour is refused.
        TestLearningCycle._prepare_day(
            TestLearningCycle(), engine, seeded_store, ratio=50.0
        )
        stats = engine.learn(DAY_START + 24 * HOUR, max_hours=24)

        assert stats.skipped.get("ratio_out_of_range")
        assert stats.observations_used == 0

        rows = engine.store.recent_exclusions()
        row = next(r for r in rows if r["reason"] == "ratio_out_of_range")
        for field in ("physics=", "measured=", "ratio="):
            assert field in (row["detail"] or ""), row["detail"]
        # The real figures, not placeholders.
        assert "ratio=50." in row["detail"], row["detail"]

    def test_a_healthy_day_records_nothing(
        self, engine: ForecastEngine, seeded_store: Store
    ):
        """The table is a finding, not a log: no refusals, no rows."""
        TestLearningCycle._prepare_day(
            TestLearningCycle(), engine, seeded_store, ratio=1.0
        )
        stats = engine.learn(DAY_START + 24 * HOUR, max_hours=24)

        assert stats.observations_used > 0
        assert engine.store.recent_exclusions() == []


class TestUnshadedIsCarriedAlongside:
    """So a chart can show what the sky map is actually contributing.

    Without it the only visible gap is forecast-versus-reality, which says
    nothing about whether the map has learned anything useful yet.
    """

    def _sky(self, engine: ForecastEngine, factor: float):
        import math

        from core.shading import Cell, ShadingMap, ShadingModel

        engine.shading = ShadingModel(
            maps={
                "s1": ShadingMap(
                    cells={
                        (azimuth, elevation): Cell(value=math.log(factor), n=10_000.0)
                        for azimuth in range(36)
                        for elevation in range(19)
                    },
                    reference=0.0,
                )
            }
        )

    def _rows(self, engine: ForecastEngine, store: Store):
        start = DAY_START + 11 * HOUR
        clear_sky_forecast(engine, store, start - HOUR, start, hours=2)
        return [
            row
            for row in engine.forecast(start, hours=1, start_ts=start)
            if row.string_id == "s1"
        ]

    def test_without_a_map_the_two_agree(self, engine: ForecastEngine, seeded_store):
        for row in self._rows(engine, seeded_store):
            assert row.unshaded_kwh == pytest.approx(row.potential_kwh)

    def test_the_gap_is_the_shadow(self, engine: ForecastEngine, seeded_store):
        self._sky(engine, 0.5)
        rows = self._rows(engine, seeded_store)
        assert rows
        for row in rows:
            assert row.potential_kwh == pytest.approx(row.unshaded_kwh * 0.5, rel=0.02)

    def test_unshaded_is_never_below_the_forecast(
        self, engine: ForecastEngine, seeded_store
    ):
        """Shading only ever subtracts, so the bare curve is the upper one."""
        self._sky(engine, 0.3)
        for row in self._rows(engine, seeded_store):
            assert row.unshaded_kwh >= row.potential_kwh - 1e-9

    def test_an_unmapped_string_is_unaffected(
        self, engine: ForecastEngine, seeded_store
    ):
        self._sky(engine, 0.5)
        start = DAY_START + 11 * HOUR
        clear_sky_forecast(engine, seeded_store, start - HOUR, start, hours=2)
        others = [
            row
            for row in engine.forecast(start, hours=1, start_ts=start)
            if row.string_id == "s2"
        ]
        assert others
        for row in others:
            assert row.unshaded_kwh == pytest.approx(row.potential_kwh)

    def test_a_capped_tracker_does_not_overstate_the_shadow(
        self, seeded_store, plant: PlantConfig
    ):
        """The ceiling binds with or without the shadow.

        Dividing an already capped value by the shade factor would report a
        430 W channel under half shade as though it could have made 860 W --
        when without the shadow it would simply have sat on its ceiling.
        """
        from dataclasses import replace

        capped = replace(
            plant,
            strings=tuple(
                replace(s, max_power_w=200.0) if s.string_id == "s1" else s
                for s in plant.strings
            ),
        )
        engine = ForecastEngine(capped, seeded_store)
        engine.load_models()
        self._sky(engine, 0.5)
        rows = self._rows(engine, seeded_store)
        assert rows
        ceiling_kwh = 200.0 / 1000.0
        for row in rows:
            assert row.unshaded_kwh <= ceiling_kwh + 1e-6
            assert row.potential_kwh <= ceiling_kwh + 1e-6

    def test_the_bare_curve_never_exceeds_nameplate(self, engine: ForecastEngine, seeded_store):
        """The physics clips at nameplate, and that clip is where linearity ends.

        On a bright, cold interval the shaded value is already sitting on the
        ceiling, so dividing the shade back out would invent power the module
        could never make.
        """
        self._sky(engine, 0.2)
        rows = self._rows(engine, seeded_store)
        assert rows
        nameplate_kwh = 1.80  # s1, one hour at full output
        for row in rows:
            assert row.unshaded_kwh <= nameplate_kwh + 1e-6

    def test_the_chain_multiplies_out_to_the_forecast(
        self, engine: ForecastEngine, seeded_store
    ):
        """Every layer reported, and they have to reconstruct the result.

        A dashboard that shows the chain is only worth looking at if the
        chain is the one that actually ran.
        """
        self._sky(engine, 0.6)
        rows = self._rows(engine, seeded_store)
        assert rows
        for row in rows:
            physics = row.unshaded_kwh / row.correction if row.correction else 0.0
            rebuilt = physics * row.shading_factor * row.correction
            assert rebuilt == pytest.approx(row.potential_kwh, rel=1e-6)

    def test_an_unshaded_string_reports_a_shading_factor_of_one(
        self, engine: ForecastEngine, seeded_store
    ):
        for row in self._rows(engine, seeded_store):
            assert row.shading_factor == pytest.approx(1.0)

    def test_the_bias_is_not_part_of_the_energy_chain(
        self, engine: ForecastEngine, seeded_store
    ):
        """It was applied to the irradiance, upstream of the physics.

        Reporting it alongside a baseline that already contains it invites a
        waterfall that multiplies the same correction in twice.
        """
        self._sky(engine, 0.6)
        # Seed a real bias, or every row reports 1.0 and the assertion below
        # passes against an implementation that double-counts.
        for hour_local in range(24):
            for _ in range(60):
                engine.ghi_bias.observe(
                    hour_local=hour_local,
                    horizon_h=0.0,
                    measured_ghi=800.0,
                    forecast_ghi=1000.0,
                )
        rows = self._rows(engine, seeded_store)
        biased = [row for row in rows if row.bias_factor != 1.0]
        assert biased, "the fixture must actually exercise a non-neutral bias"
        for row in biased:
            physics = row.unshaded_kwh / row.correction if row.correction else 0.0
            plain = physics * row.shading_factor * row.correction
            with_bias = plain * row.bias_factor
            assert plain == pytest.approx(row.potential_kwh, rel=1e-6)
            assert with_bias != pytest.approx(row.potential_kwh, rel=1e-6)


class TestHourClassification:
    """Every hour handed in must come back classified.

    ``_classify_hours`` asks the physics for all its offsets in one call and
    then pairs them with the hours by position.  A batch that returned fewer
    rows than it was given would pair the survivors correctly and drop the
    rest, and every caller falls back to ("partly_cloudy", "midday") for a
    missing hour -- a silently wrong classification rather than a crash, on
    exactly the hours the model learns from.
    """

    def _conditions(self, engine: ForecastEngine, hours: int):
        import pandas as pd

        rows = []
        for n in range(hours):
            hour = DAY_START + n * HOUR
            for step in range(0, HOUR, INTERVAL_SECONDS):
                rows.append(
                    {
                        "hour": hour,
                        "ts_utc": hour + step,
                        "ghi": 400.0,
                        "cs_ghi": 500.0,
                        "rain_mm": 0.0,
                        "clouds_pct": 20.0,
                    }
                )
        return pd.DataFrame(rows)

    def test_every_hour_is_classified(self, engine: ForecastEngine):
        hours = 24
        classes = engine._classify_hours(self._conditions(engine, hours))
        assert len(classes) == hours
        expected = {DAY_START + n * HOUR for n in range(hours)}
        assert set(classes) == expected

    def test_dayparts_follow_the_sun_across_the_day(self, engine: ForecastEngine):
        classes = engine._classify_hours(self._conditions(engine, 24))
        # Berlin in June: solar noon a little after 11:00 UTC / 13:00 local.
        by_hour = {
            (hour - DAY_START) // HOUR: part for hour, (_, part) in classes.items()
        }
        # Hourly buckets, each inside the daypart it replaced.
        from core.learning import coarse_of

        assert all(part.startswith("h") for part in by_hour.values())
        assert coarse_of(by_hour[8]) == "morning"
        assert coarse_of(by_hour[13]) == "midday"
        assert coarse_of(by_hour[17]) == "afternoon"
        assert len({by_hour[h] for h in (8, 9, 10)}) == 3

    def test_a_daypart_branch_still_classifies_by_daypart(
        self, engine: ForecastEngine
    ):
        from core.learning import DAYPART_SCHEME_COARSE

        engine.daypart_scheme = DAYPART_SCHEME_COARSE
        classes = engine._classify_hours(self._conditions(engine, 24))
        by_hour = {
            (hour - DAY_START) // HOUR: part for hour, (_, part) in classes.items()
        }
        assert by_hour[8] == "morning"
        assert by_hour[13] == "midday"
        assert by_hour[17] == "afternoon"

    def test_an_empty_frame_is_not_a_crash(self, engine: ForecastEngine):
        import pandas as pd

        empty = pd.DataFrame(
            columns=["hour", "ts_utc", "ghi", "cs_ghi", "rain_mm", "clouds_pct"]
        )
        assert engine._classify_hours(empty) == {}


class TestLocalMidnight:
    """Two days a year are not 86400 seconds long.

    Adding a fixed day to a timestamp lands an hour off local midnight across a
    DST change, which is how "yesterday" comes to start at 01:00 and a day's
    energy gets summed over the wrong window. Both transitions inside the
    plants' own zones are pinned here: Sydney shortens 4 October 2026 to 23
    hours, Berlin stretches 25 October to 25.
    """

    @pytest.mark.parametrize(
        "zone,day,offset,expected",
        [
            # Berlin, the 25-hour day: the naive sum gives 25.10. 01:00.
            ("Europe/Berlin", (2026, 10, 26), -1, (2026, 10, 25)),
            ("Europe/Berlin", (2026, 10, 25), 1, (2026, 10, 26)),
            # Sydney, the 23-hour day: the naive sum gives 05.10. 01:00.
            ("Australia/Sydney", (2026, 10, 4), 1, (2026, 10, 5)),
            ("Australia/Sydney", (2026, 10, 5), -1, (2026, 10, 4)),
            # And the spring transition in Berlin, the other direction.
            ("Europe/Berlin", (2026, 3, 30), -1, (2026, 3, 29)),
            # An ordinary day must keep working.
            ("Europe/Berlin", (2026, 6, 15), -1, (2026, 6, 14)),
        ],
    )
    def test_it_lands_on_local_midnight(
        self, zone: str, day: tuple, offset: int, expected: tuple
    ):
        tz = ZoneInfo(zone)
        start = int(datetime(*day, tzinfo=tz).timestamp())
        result = datetime.fromtimestamp(local_midnight(start, offset, tz), tz)

        assert (result.year, result.month, result.day) == expected
        assert (result.hour, result.minute) == (0, 0)

    def test_a_week_back_from_a_transition_day(self):
        """The savings week is built the same way, up to seven days back.

        Checks the dates, not only that the clock reads midnight: landing on
        local midnight of the *wrong day* is exactly the failure here.
        """
        tz = ZoneInfo("Europe/Berlin")
        # Monday 26 October 2026, the day after the clocks went back.
        monday = int(datetime(2026, 10, 26, tzinfo=tz).timestamp())
        for back in range(8):
            result = datetime.fromtimestamp(local_midnight(monday, -back, tz), tz)
            expected = date(2026, 10, 26) - timedelta(days=back)
            assert result.date() == expected, back
            assert (result.hour, result.minute) == (0, 0), back

    def test_a_doubled_midnight_resolves_to_the_first_one(self):
        """Havana turns the clock back over midnight: it happens twice.

        Asked from inside the repeated hour, the day must still start at its
        first midnight.  Carrying the fold through instead holds the day to
        start an hour late, so today loses an hour of its own data and
        yesterday gains one.
        """
        tz = ZoneInfo("America/Havana")
        repeated = datetime(2026, 11, 1, 0, 30, tzinfo=tz, fold=1)
        first = datetime(2026, 11, 1, 0, 30, tzinfo=tz, fold=0)

        assert local_midnight(int(repeated.timestamp()), 0, tz) == local_midnight(
            int(first.timestamp()), 0, tz
        )
        start = datetime.fromtimestamp(
            local_midnight(int(first.timestamp()), 0, tz), tz
        )
        assert start.date() == date(2026, 11, 1)
        assert (start.hour, start.minute) == (0, 0)

    @pytest.mark.parametrize(
        "zone,day",
        [
            ("America/Santiago", (2026, 9, 6)),
            ("Asia/Beirut", (2026, 3, 29)),
        ],
    )
    def test_a_skipped_midnight_still_starts_the_day(
        self, zone: str, day: tuple
    ):
        """Zones that jump the clock forward over midnight: 00:00 never occurs.

        Asked from a time that does exist on such a day, the day still has to
        begin at its real beginning -- the instant after the jump.  Nothing is
        asserted about a time inside the gap, because two readings of an hour
        that never happened are genuinely different instants, sometimes on
        different dates, and demanding they agree would be a test of nothing.
        """
        tz = ZoneInfo(zone)
        noon = datetime(*day, 12, 0, tzinfo=tz)
        start = datetime.fromtimestamp(
            local_midnight(int(noon.timestamp()), 0, tz), tz
        )
        assert start.date() == date(*day)
        # Not 00:00 on these days: that hour does not exist.
        assert start.hour in (0, 1)
        # And it is the earliest instant of the local day.
        assert start.timestamp() <= noon.timestamp()
        # Over the timestamp, not with a timedelta: arithmetic on an aware
        # datetime moves the wall clock, which is the very thing under test.
        earlier = datetime.fromtimestamp(start.timestamp() - 60, tz)
        assert earlier.date() < date(*day)

    def test_the_offset_is_calendar_days_not_elapsed_time(self):
        """Across the 25-hour day the step really is longer than 86400 s."""
        tz = ZoneInfo("Europe/Berlin")
        start = int(datetime(2026, 10, 25, tzinfo=tz).timestamp())
        assert local_midnight(start, 1, tz) - start == 25 * 3600


class TestTheShadowBranch:
    """A second engine on the same database, learning from corrected readings.

    The whole design rests on one rule: anything describing *what happened*
    has a single author, and only what a branch *concluded* is its own. Break
    that and the two branches overwrite each other's bookkeeping, which looks
    like a comparison right up until the moment its result means nothing.
    """

    @staticmethod
    def with_sensor(plant):
        from dataclasses import replace

        return replace(
            plant,
            weather_sources=replace(
                plant.weather_sources, ghi_entity="sensor.station_ghi"
            ),
        )

    @staticmethod
    def seed_irradiance(store, hour, wm2=600.0, stuck=False):
        # A live sensor never repeats to the bit; a constant hour is a stuck
        # one and is dropped before anything believes it.
        store.upsert_weather_actual(
            [
                (
                    hour + step, None, None, None, None, None,
                    wm2 if stuck else wm2 + step / 300.0, None,
                )
                for step in range(0, HOUR, 300)
            ]
        )

    @staticmethod
    def shadow(plant, store):
        from core.irradiance_check import Calibration

        engine = ForecastEngine(
            plant,
            store,
            variant="cal",
            shadow=True,
            # Deliberately a real curve, and one whose knots straddle the
            # sun's height at the test's noon: an inert one, or one that
            # faded out over the window, would let a branch that writes into
            # the live namespace pass unnoticed.
            calibration=Calibration(((10.0, 1.40), (65.0, 1.20))),
        )
        engine.load_models()
        return engine

    def test_the_two_branches_keep_separate_models(self, seeded_store, plant):
        live = ForecastEngine(plant, seeded_store)
        live.load_models()
        shade = self.shadow(plant, seeded_store)

        from core.learning import Effect

        live.model.plant["clear|h+0"] = Effect(value=0.20, n_eff=12.0)
        shade.model.plant["clear|h+0"] = Effect(value=-0.30, n_eff=12.0)
        live.save_models(NOON)
        shade.save_models(NOON)

        reloaded_live = ForecastEngine(plant, seeded_store)
        reloaded_live.load_models()
        reloaded_shade = self.shadow(plant, seeded_store)
        assert reloaded_live.model.plant["clear|h+0"].value == pytest.approx(0.20)
        assert reloaded_shade.model.plant["clear|h+0"].value == pytest.approx(-0.30)

    def test_the_shadow_keeps_its_own_cursor(self, seeded_store, plant):
        """Otherwise one branch would step the other over its own hours."""
        live = ForecastEngine(plant, seeded_store)
        live.load_models()
        live.learn(NOON + 3 * HOUR)
        shade = self.shadow(plant, seeded_store)
        assert seeded_store.get_cursor(CURSOR_LEARN, default=0) > 0
        assert seeded_store.get_cursor("model_learned#cal", default=0) == 0

    def test_the_shadow_starts_now_and_not_two_days_ago(self, seeded_store, plant):
        """Forward only, and on the first pass too.

        A cold start reaches back two days. For a branch that exists to test
        a different reading of the past, that is the one thing it must not
        do -- its first window would be hours it never saw corrected.
        """
        shade = self.shadow(plant, seeded_store)
        shade.learn(NOON + 3 * HOUR)
        cursor = seeded_store.get_cursor("model_learned#cal", default=0)
        assert cursor >= floor_hour(NOON + 3 * HOUR) - HOUR

    #: Everything that records what happened rather than what a branch
    #: concluded.  Two branches writing any of these would overwrite each
    #: other's bookkeeping, and the comparison would be measuring that.
    SHARED_WRITES = (
        "update_curtailment_flags",
        "mark_conversion_censored",
        "upsert_hourly",
        "materialise_plant_hourly",
        "add_shading_obs",
        "add_exclusion",
        "replace_effects",
        "set_cursor",
    )

    @staticmethod
    def recording(store, names):
        """A store that notes which of ``names`` were called, and with what."""
        seen: list[tuple[str, tuple]] = []

        class Recorder:
            def __getattr__(self, item):
                target = getattr(store, item)
                if item not in names:
                    return target

                def wrapper(*args, **kwargs):
                    seen.append((item, args))
                    return target(*args, **kwargs)

                return wrapper

        return Recorder(), seen

    def test_the_shadow_writes_none_of_the_shared_bookkeeping(
        self, seeded_store, plant
    ):
        """The heart of the isolation, and checked by watching the calls.

        Not by counting rows: most of these writes are upserts, so a shadow
        branch repeating the live branch's work leaves the table exactly the
        same size while quietly deciding what it contains.
        """
        live = ForecastEngine(plant, seeded_store)
        live.load_models()
        live.learn(NOON + 3 * HOUR)

        recorder, seen = self.recording(seeded_store, set(self.SHARED_WRITES))
        shade = self.shadow(plant, recorder)
        shade.learn(NOON + 3 * HOUR)

        touched = {name for name, _args in seen}
        # The one exception, and it is namespaced: a branch has to remember
        # how far it has learned.
        cursors = {args[0] for name, args in seen if name == "set_cursor"}
        assert touched <= {"set_cursor"}, f"shadow wrote shared state: {touched}"
        # Plus its own daypart-scheme stamp, namespaced like the cursor.
        assert cursors <= {"model_learned#cal", "daypart_scheme#cal"}, cursors
        assert "model_learned#cal" in cursors

    def test_the_shadow_never_claims_the_one_off_bias_backfill(
        self, seeded_store, plant
    ):
        """It claims the cursor before doing the work, so even an empty run
        would lock the live branch out of a backfill it has not had yet."""
        from core.forecast import CURSOR_BIAS

        shade = self.shadow(plant, seeded_store)
        shade.learn(NOON + 3 * HOUR)
        assert seeded_store.get_cursor(CURSOR_BIAS, default=0) == 0

    def test_the_shadow_learns_one_hour_not_two_days(self, seeded_store, plant):
        """A cold start reaches back 48 hours. For this branch that is the
        one thing it must not do: its first window would be hours it never
        saw corrected, learned as if it had."""
        now = NOON + 3 * HOUR
        shade = self.shadow(plant, seeded_store)
        shade.learn(now)
        live = ForecastEngine(plant, seeded_store)
        live.load_models()
        live.learn(now)

        last_closed = floor_hour(now) - HOUR
        assert shade.last_window == (last_closed, last_closed + HOUR)
        # The live branch, cold, reaches back its whole window.
        assert live.last_window[0] < shade.last_window[0]

    def test_a_stuck_sensor_stays_stuck_for_the_shadow_too(
        self, seeded_store, plant
    ):
        """The nowcast must refuse a frozen sensor in both branches.

        A curve that climbs with the sun turns three identical readings into
        three different ones, and the check that exists to catch a dead
        instrument would pass it through.
        """
        from core import persistence

        sensed = self.with_sensor(plant)
        self.seed_irradiance(seeded_store, NOON, wm2=400.0, stuck=True)
        shade = self.shadow(sensed, seeded_store)
        _state, reason = shade._sky_now(NOON + HOUR - 1)
        assert reason == persistence.REASON_FROZEN

    def test_the_branch_reaches_the_log_beside_the_published_one(
        self, seeded_store, plant
    ):
        """One call, every variant, one row.

        The pairing picks an issue with a subquery and then reads the whole
        row, so a potential and a variant can never come from different runs
        -- at the price that a write leaving one out blanks it.
        """
        live = ForecastEngine(plant, seeded_store)
        live.load_models()
        issued = NOON
        clear_sky_forecast(live, seeded_store, issued, issued, 6)
        rows = live.forecast(issued, hours=6, start_ts=issued)
        assert rows, "the fixture must produce something to log"
        calibrated = {
            (row.ts_utc, row.string_id): row.potential_kwh * 1.3 for row in rows
        }
        live.log_forecast(issued, rows, None, calibrated)

        logged = seeded_store.forecast_log_as_of(issued, issued + 6 * HOUR)
        assert logged
        for row in logged:
            assert row["calibrated_kwh"] == pytest.approx(
                row["potential_kwh"] * 1.3, rel=1e-3
            )

    def test_a_curve_changes_what_the_branch_believes_it_measured(
        self, seeded_store, plant
    ):
        sensed = self.with_sensor(plant)
        self.seed_irradiance(seeded_store, NOON)
        live = ForecastEngine(sensed, seeded_store)
        shade = self.shadow(sensed, seeded_store)
        raw = live._measured_ghi(NOON, NOON + HOUR)
        corrected = shade._measured_ghi(NOON, NOON + HOUR)
        assert raw is not None and corrected is not None
        assert (corrected > raw).all()
        # The curve is a function of the sun's height, not one number: at
        # noon in June the sun climbs through the hour, so the factor is not
        # the same at its start and its end.
        assert (corrected / raw).nunique() > 1

    def test_the_liveness_check_still_reads_the_raw_sensor(
        self, seeded_store, plant
    ):
        """A rising curve would turn a stuck sensor into a lively one.

        Three identical readings on a climbing sun become three different
        ones the moment a curve is applied before the check -- and a dead
        instrument would go on driving the nowcast.
        """
        sensed = self.with_sensor(plant)
        # A stuck sensor: the same reading all hour.
        self.seed_irradiance(seeded_store, NOON, wm2=400.0, stuck=True)
        shade = self.shadow(sensed, seeded_store)
        raw = shade._raw_measured_ghi(NOON, NOON + HOUR)
        corrected = shade._calibrated_ghi(NOON, NOON + HOUR)
        assert raw is not None
        assert raw.nunique() == 1, "the fixture must hand the check a frozen sensor"
        assert corrected.nunique() > 1, "and the curve must be what unfreezes it"

        from core import persistence

        assert persistence.looks_frozen(raw.to_numpy())
        assert not persistence.looks_frozen(corrected.to_numpy())


class TestTheFrozenCurve:
    """The curve a branch reads with must not move underneath it.

    A curve recomputed on every restart would leave one model holding
    observations learned under two different meanings of the same reading --
    the mistake the whole two-branch design exists to avoid, reproduced
    inside a single branch.
    """

    def test_a_curve_survives_a_restart_unchanged(self, store):
        from core.irradiance_check import (
            SCOPE_CALIBRATION,
            Calibration,
            curve_from_rows,
            curve_to_rows,
        )

        curve = Calibration(((9.3, 1.5), (19.8, 1.5), (30.1, 1.343), (48.0, 1.26)))
        store.save_effects(SCOPE_CALIBRATION, curve_to_rows(curve), NOON)
        read_back = curve_from_rows(store.load_effects(SCOPE_CALIBRATION))

        assert read_back.revision == curve.revision
        for elevation in (5.0, 9.3, 15.0, 30.1, 40.0, 48.0, 70.0):
            assert read_back.factor(elevation) == pytest.approx(
                curve.factor(elevation)
            )

    def test_an_inactive_curve_stores_nothing_to_read_back(self, store):
        """A healthy sensor produces no knots, so there is nothing to freeze."""
        from core.irradiance_check import (
            SCOPE_CALIBRATION,
            Calibration,
            curve_from_rows,
            curve_to_rows,
        )

        store.save_effects(SCOPE_CALIBRATION, curve_to_rows(Calibration()), NOON)
        assert not curve_from_rows(store.load_effects(SCOPE_CALIBRATION)).active

    def test_knots_come_back_in_order(self, store):
        """They are keyed by elevation as text, and text sorts "9" after "48"."""
        from core.irradiance_check import (
            SCOPE_CALIBRATION,
            Calibration,
            curve_from_rows,
            curve_to_rows,
        )

        curve = Calibration(((9.3, 1.5), (48.0, 1.26)))
        store.save_effects(SCOPE_CALIBRATION, curve_to_rows(curve), NOON)
        knots = curve_from_rows(store.load_effects(SCOPE_CALIBRATION)).knots
        assert [x for x, _ in knots] == sorted(x for x, _ in knots)
        assert knots[0][0] == pytest.approx(9.3)


class TestTheTrialArchive:
    """What the comparison will be decided on, kept where compaction cannot reach.

    The forecast log is thinned after 35 days to one issue per hour. Of a
    56-day trial only the last 35 evening-before issues would survive, and
    the trial would end up judged on its own second half.
    """

    @staticmethod
    def seed(store, engine, hour, actual=1.0, live=1.2, shadow=0.95):
        store.upsert_hourly(
            [(hour, "s1", actual, 1.0, 0.0, None, None, None, "measured", "exact")]
        )
        # Two issues: one from the evening before, one from just before the
        # hour, which is what the two horizons in the archive mean.
        day_start = local_midnight(hour, 0, engine._tz)
        store.log_forecast(
            [
                (engine.day_ahead_cutoff(day_start), hour, "s1", live, "corrected",
                 None, None, shadow),
                (hour - HOUR, hour, "s1", live + 0.1, "corrected",
                 None, None, shadow + 0.1),
            ]
        )
        store.upsert_weather_actual(
            [
                (hour + step, None, None, None, None, None, 500.0, None)
                for step in range(0, HOUR, 300)
            ]
        )

    def test_both_horizons_land_in_one_row(self, seeded_store, plant):
        from core.experiment import archive

        engine = ForecastEngine(plant, seeded_store)
        engine.load_models()
        hour = NOON
        self.seed(seeded_store, engine, hour)

        assert archive(engine, hour, hour + HOUR) == 1
        row = seeded_store.experiment_hours()[0]
        assert row["actual_kwh"] == pytest.approx(1.0)
        # The last issue before the hour, so the nowcast is in it.
        assert row["live_kwh"] == pytest.approx(1.3)
        assert row["shadow_kwh"] == pytest.approx(1.05)
        # And the evening before, where the nowcast does not reach.
        assert row["live_da_kwh"] == pytest.approx(1.2)
        assert row["shadow_da_kwh"] == pytest.approx(0.95)

    def test_it_records_how_clear_the_sky_measurably_was(
        self, seeded_store, plant
    ):
        """From the raw sensor, so it selects the same hours for both branches."""
        from core.experiment import archive

        engine = ForecastEngine(plant, seeded_store)
        engine.load_models()
        self.seed(seeded_store, engine, NOON)
        archive(engine, NOON, NOON + HOUR)
        clearness = seeded_store.experiment_hours()[0]["clearness"]
        assert clearness is not None and 0.3 < clearness < 1.2

    def test_a_curtailed_hour_is_marked_by_either_branch(
        self, seeded_store, plant
    ):
        """A bright hour held back is the one thing no forecast can be
        blamed for, and the two branches disagree about which hours those
        are -- so the archive takes the union."""
        from core.experiment import archive

        engine = ForecastEngine(plant, seeded_store)
        engine.load_models()
        self.seed(seeded_store, engine, NOON)
        engine.censored_hours = {(NOON, "s1")}
        archive(engine, NOON, NOON + HOUR)
        assert seeded_store.experiment_hours()[0]["censored"] == 1

    def test_a_later_pass_completes_a_row_rather_than_duplicating_it(
        self, seeded_store, plant
    ):
        from core.experiment import archive

        engine = ForecastEngine(plant, seeded_store)
        engine.load_models()
        self.seed(seeded_store, engine, NOON)
        archive(engine, NOON, NOON + HOUR)
        archive(engine, NOON, NOON + HOUR)
        assert len(seeded_store.experiment_hours()) == 1


class TestTheSharedMapReachesBothBranches:
    """The map is shared, and the branch that does not write it still reads it.

    A shadow branch collects no shading observations -- one author, by
    design -- so the growth trigger that refits the map never fires for it.
    Left alone it would forecast the whole trial with the map it loaded at
    startup, and lose for a reason that has nothing to do with calibration.
    """

    def test_the_shadow_refits_from_the_shared_observations(
        self, seeded_store, plant
    ):
        from core.irradiance_check import Calibration

        shade = ForecastEngine(
            plant,
            seeded_store,
            variant="cal",
            shadow=True,
            calibration=Calibration(((10.0, 1.40), (65.0, 1.20))),
        )
        shade.load_models()
        fitted_at = shade._shading_fitted_day

        # A day later, with the shared table grown by the live branch.
        live = ForecastEngine(plant, seeded_store)
        live.load_models()
        live.learn(NOON + 3 * HOUR)
        shade.learn(NOON + 3 * HOUR + DAY_SECONDS)

        assert shade._shading_fitted_day != fitted_at


class TestTheTrialCannotChangeTheForecast:
    """The rule that makes a trial safe to ship to someone else's roof.

    A second branch running beside the forecast must leave it bit for bit as
    it was. The first version broke this quietly: both branches learned on
    the union of their curtailment verdicts, which looked like fairness and
    meant the published model discarded hours it would otherwise have learned
    from, because a branch nobody asked about disagreed about them.
    """

    def test_a_peer_verdict_never_reaches_the_learning(
        self, seeded_store, plant
    ):
        engine = ForecastEngine(plant, seeded_store)
        engine.load_models()
        TestLearningCycle()._prepare_day(engine, seeded_store, ratio=0.80)
        alone = engine.learn(DAY_START + 24 * HOUR, max_hours=24)
        assert alone.observations_used > 0, "the day must be learnable at all"
        learned_alone = engine.model.factor("s1", "clear", "midday")

        # The same day again from the same starting point, with a peer that
        # calls every hour curtailed.  The models have to be wound back too,
        # or the second run would simply be learning the day twice.
        seeded_store.clear_effects(None)
        seeded_store.set_cursor(CURSOR_LEARN, 0)
        beside_engine = ForecastEngine(plant, seeded_store)
        beside_engine.load_models()
        beside_engine.censored_hours = {
            (hour, string.string_id)
            for hour in range(DAY_START, DAY_START + 25 * HOUR, HOUR)
            for string in plant.strings
        }
        beside = beside_engine.learn(DAY_START + 24 * HOUR, max_hours=24)

        assert beside.observations_used == alone.observations_used
        assert beside.censored_hours == alone.censored_hours
        assert beside_engine.model.factor(
            "s1", "clear", "midday"
        ) == pytest.approx(learned_alone)

    def test_the_archive_still_excludes_what_either_branch_doubted(
        self, seeded_store, plant
    ):
        """Where the two verdicts do meet: the comparison, not the training."""
        from core.experiment import archive

        engine = ForecastEngine(plant, seeded_store)
        engine.load_models()
        TestTheTrialArchive.seed(seeded_store, engine, NOON)
        engine.censored_hours = {(NOON, "s1")}
        archive(engine, NOON, NOON + HOUR)
        assert seeded_store.experiment_hours()[0]["censored"] == 1


class TestTheArchiveSkipsTheNight:
    """A dark hour can never be selected, so storing it only grows a table
    that nothing purges."""

    def test_a_night_hour_is_not_archived(self, seeded_store, plant):
        from core.experiment import archive

        engine = ForecastEngine(plant, seeded_store)
        engine.load_models()
        midnight = DAY_START
        seeded_store.upsert_hourly(
            [(midnight, "s1", 0.0, 1.0, 0.0, None, None, None, "measured", "night")]
        )
        seeded_store.log_forecast(
            [(midnight - HOUR, midnight, "s1", 0.0, "corrected", None, None, 0.0)]
        )
        archive(engine, midnight, midnight + HOUR)
        assert seeded_store.experiment_hours() == []


class TestEachBranchAppliesItsOwnVerdict:
    """Its own, and only its own -- in both directions.

    The stored ``value_kind`` is the live branch's conclusion, because it is
    the one that writes the stamp. A branch reading corrected physics has to
    censor the hours it found the limit binding in, and learn from the hours
    the live branch censored but it did not. Adding only would be the same
    asymmetry the other way round.
    """

    @staticmethod
    def shadow_engine(plant, store):
        from core.irradiance_check import Calibration

        engine = ForecastEngine(
            plant, store, variant="cal", shadow=True,
            calibration=Calibration(((10.0, 1.40), (65.0, 1.20))),
        )
        engine.load_models()
        return engine

    def test_it_censors_what_it_judged(self, seeded_store, plant):
        from core.forecast import LearnStats

        live = ForecastEngine(plant, seeded_store)
        live.load_models()
        TestLearningCycle()._prepare_day(live, seeded_store, ratio=0.80)
        window = (DAY_START, DAY_START + 24 * HOUR)
        live.materialise_hourly(*window)

        shade = self.shadow_engine(plant, seeded_store)
        free = LearnStats()
        shade._learn_effects(*window, free)
        assert free.observations_used > 0
        assert free.censored_hours == 0

        held = LearnStats()
        shade.own_censored = {
            (hour, string.string_id)
            for hour in range(window[0], window[1] + HOUR, HOUR)
            for string in plant.strings
        }
        shade._learn_effects(*window, held)
        assert held.censored_hours > 0

    def test_it_learns_from_what_the_other_branch_censored(
        self, seeded_store, plant
    ):
        """Where the published branch saw a limit bite and this one did not."""
        from core.forecast import LearnStats
        from core.quality import VALUE_LOWER_BOUND

        live = ForecastEngine(plant, seeded_store)
        live.load_models()
        TestLearningCycle()._prepare_day(live, seeded_store, ratio=0.80)
        window = (DAY_START, DAY_START + 24 * HOUR)
        live.materialise_hourly(*window)
        # The live branch's stamp on every hour.
        with seeded_store._lock:  # noqa: SLF001 - a test may look inside
            seeded_store._conn.execute(
                "UPDATE string_hourly SET value_kind = ?", (VALUE_LOWER_BOUND,)
            )

        shade = self.shadow_engine(plant, seeded_store)
        shade.own_censored = set()
        stats = LearnStats()
        shade._learn_effects(*window, stats)
        assert stats.observations_used > 0
        assert stats.censored_hours == 0


class TestRebaseShading:
    """A corrected geometry carries the string's observations with it.

    s3 really faces 110 degrees and delivers 0.8 of its physics.  It was
    configured as 78, so the collector divided those watts by the wrong plane.
    """

    RIGHT = GeometrySegment(0, azimuth_deg=110, tilt_deg=27, kwp=0.95)
    WRONG = GeometrySegment(0, azimuth_deg=78, tilt_deg=27, kwp=0.95)
    END = DAY_START + 24 * HOUR

    def _collected_against_the_wrong_plane(
        self, engine: ForecastEngine, store: Store
    ) -> None:
        TestLearningCycle()._prepare_day(engine, store, ratio=0.80)
        store.replace_latest_geometry("s3", self.WRONG)
        engine.learn(self.END, max_hours=24)
        store.replace_latest_geometry("s3", self.RIGHT)

    @staticmethod
    def _rows(store: Store, string_id: str = "s3") -> dict[int, tuple]:
        return {
            int(row["ts_utc"]): (row["ratio"], row["physics_w"], row["beam"])
            for row in store.shading_obs_range(string_id, 0, 2**40)
        }

    def test_the_wrong_plane_shows_up_as_shade_that_is_not_there(
        self, engine: ForecastEngine, seeded_store: Store
    ):
        self._collected_against_the_wrong_plane(engine, seeded_store)
        ratios = [ratio for ratio, _, _ in self._rows(seeded_store).values()]
        assert max(ratios) - min(ratios) > 0.2, "the scenario must be visible"

    def test_the_rows_land_where_the_right_plane_would_have_put_them(
        self, engine: ForecastEngine, seeded_store: Store
    ):
        self._collected_against_the_wrong_plane(engine, seeded_store)
        before = self._rows(seeded_store)
        counts = engine.rebase_shading("s3", self.WRONG, self.END, trusted=True)

        after = self._rows(seeded_store)
        assert counts["updated"] == len(after) > 0
        assert counts["updated"] + counts["dropped"] == len(before)
        for ratio, _, _ in after.values():
            assert ratio == pytest.approx(0.80, abs=1e-6)

    def test_the_measured_watts_are_what_survives(
        self, engine: ForecastEngine, seeded_store: Store
    ):
        self._collected_against_the_wrong_plane(engine, seeded_store)
        before = self._rows(seeded_store)
        engine.rebase_shading("s3", self.WRONG, self.END, trusted=True)
        for ts, (ratio, physics_w, _) in self._rows(seeded_store).items():
            assert ratio * physics_w == pytest.approx(
                before[ts][0] * before[ts][1], rel=1e-9
            )

    def test_the_beam_share_follows_the_plane(
        self, engine: ForecastEngine, seeded_store: Store
    ):
        self._collected_against_the_wrong_plane(engine, seeded_store)
        before = self._rows(seeded_store)
        engine.rebase_shading("s3", self.WRONG, self.END, trusted=True)
        after = self._rows(seeded_store)
        assert any(
            abs(after[ts][2] - before[ts][2]) > 0.02 for ts in after
        )

    def test_the_beam_share_is_moved_not_replaced(
        self, engine: ForecastEngine, seeded_store: Store
    ):
        """What the collector stored stays the starting point.

        A share reconstructed today would overwrite it with another weather
        run's opinion; only the difference between the planes is applied.
        """
        self._collected_against_the_wrong_plane(engine, seeded_store)
        rows = self._rows(seeded_store)
        nudged, blank = sorted(ts for ts in rows if abs(ts - NOON) < HOUR)[:2]
        ratio, physics_w, beam = rows[nudged]
        seeded_store.rewrite_shading_obs(
            "s3",
            [
                (nudged, ratio, physics_w, beam - 0.10),
                (blank, rows[blank][0], rows[blank][1], None),
            ],
            [],
        )
        engine.rebase_shading("s3", self.WRONG, self.END, trusted=True)
        after = self._rows(seeded_store)

        index = engine._midpoint_index(DAY_START, self.END)
        conditions = engine._actual_conditions(index, DAY_START, self.END)
        _, right = engine._interval_power(index, conditions, apply_shading=False)
        assert after[nudged][2] == pytest.approx(right["s3"][nudged] - 0.10, abs=1e-9)
        assert after[blank][2] is None

    def test_the_siblings_are_not_touched(
        self, engine: ForecastEngine, seeded_store: Store
    ):
        self._collected_against_the_wrong_plane(engine, seeded_store)
        before = self._rows(seeded_store, "s1")
        engine.rebase_shading("s3", self.WRONG, self.END, trusted=True)
        assert self._rows(seeded_store, "s1") == before

    def test_from_memory_it_is_applied_once_and_only_once(
        self, engine: ForecastEngine, seeded_store: Store
    ):
        self._collected_against_the_wrong_plane(engine, seeded_store)
        first = engine.rebase_shading("s3", self.WRONG, self.END)
        once = self._rows(seeded_store)
        second = engine.rebase_shading("s3", self.WRONG, self.END)

        assert first["updated"] > 0
        assert second["updated"] == 0 and second["dropped"] == 0
        assert second["kept"] == first["updated"]
        assert self._rows(seeded_store) == once

    def test_a_string_that_was_never_wrong_is_left_alone(
        self, engine: ForecastEngine, seeded_store: Store
    ):
        TestLearningCycle()._prepare_day(engine, seeded_store, ratio=0.80)
        engine.learn(self.END, max_hours=24)
        before = self._rows(seeded_store)
        counts = engine.rebase_shading("s3", self.WRONG, self.END)

        assert counts["updated"] == 0 and counts["dropped"] == 0
        assert self._rows(seeded_store) == before

    def _seen_dimmer(self, store: Store) -> None:
        """As if the collector had read 0.7 of the light today's rows say."""
        rows = self._rows(store)
        store.rewrite_shading_obs(
            "s3",
            [(ts, r / 0.7, p * 0.7, beam) for ts, (r, p, beam) in rows.items()],
            [],
        )

    def test_a_level_offset_does_not_pass_for_the_other_plane(
        self, engine: ForecastEngine, seeded_store: Store
    ):
        TestLearningCycle()._prepare_day(engine, seeded_store, ratio=0.80)
        engine.learn(self.END, max_hours=24)
        self._seen_dimmer(seeded_store)
        before = self._rows(seeded_store)
        # Both ways round: whichever plane is the lower one would win a test
        # on level alone.
        for azimuth in (78, 142):
            other = GeometrySegment(0, azimuth_deg=azimuth, tilt_deg=27, kwp=0.95)
            assert engine.rebase_shading("s3", other, self.END)["updated"] == 0
        assert self._rows(seeded_store) == before

    def test_a_level_offset_does_not_hide_the_wrong_plane(
        self, engine: ForecastEngine, seeded_store: Store
    ):
        self._collected_against_the_wrong_plane(engine, seeded_store)
        self._seen_dimmer(seeded_store)
        assert engine.rebase_shading("s3", self.WRONG, self.END)["updated"] > 0

    def test_a_plane_that_differs_only_by_a_factor_is_not_guessed_at(
        self, engine: ForecastEngine, seeded_store: Store
    ):
        TestLearningCycle()._prepare_day(engine, seeded_store, ratio=0.80)
        engine.learn(self.END, max_hours=24)
        before = self._rows(seeded_store)
        smaller = GeometrySegment(0, azimuth_deg=110, tilt_deg=27, kwp=0.50)

        assert engine.rebase_shading("s3", smaller, self.END)["updated"] == 0
        assert self._rows(seeded_store) == before
        # ...but the caller who has just replaced the segment is believed.
        assert (
            engine.rebase_shading("s3", smaller, self.END, trusted=True)["updated"]
            > 0
        )

    def test_rows_collected_after_the_correction_are_not_read(
        self, engine: ForecastEngine, seeded_store: Store
    ):
        self._collected_against_the_wrong_plane(engine, seeded_store)
        before = self._rows(seeded_store)
        engine.rebase_shading("s3", self.WRONG, NOON, trusted=True)
        after = self._rows(seeded_store)

        assert any(ts < NOON for ts in after)
        for ts, row in after.items():
            if ts >= NOON:
                assert row == before[ts]
            else:
                assert row[0] == pytest.approx(0.80, abs=1e-6)

    def test_rows_before_the_period_began_are_not_read(
        self, engine: ForecastEngine, seeded_store: Store
    ):
        """Each earlier period is carried over from its own start only."""
        self._collected_against_the_wrong_plane(engine, seeded_store)
        before = self._rows(seeded_store)
        engine.rebase_shading("s3", self.WRONG, self.END, trusted=True, since_ts=NOON)
        after = self._rows(seeded_store)

        assert any(ts < NOON for ts in after)
        for ts, row in after.items():
            if ts < NOON:
                assert row == before[ts]
            else:
                assert row[0] == pytest.approx(0.80, abs=1e-6)

    def test_without_the_weather_nothing_is_guessed(
        self, engine: ForecastEngine, seeded_store: Store
    ):
        self._collected_against_the_wrong_plane(engine, seeded_store)
        before = self._rows(seeded_store)
        with seeded_store._tx() as conn:
            conn.execute("DELETE FROM weather_forecast")
        counts = engine.rebase_shading("s3", self.WRONG, self.END, trusted=True)

        assert counts["out_of_reach"] == len(before)
        assert self._rows(seeded_store) == before

    def test_backfilled_hours_are_left_to_the_backfill(
        self, engine: ForecastEngine, seeded_store: Store
    ):
        self._collected_against_the_wrong_plane(engine, seeded_store)
        ts = NOON + 1800
        seeded_store.add_shading_obs(
            [(ts, "s3", 180.0, 55.0, 0.5, 0.79, 400.0, 0.6)]
        )
        engine.rebase_shading("s3", self.WRONG, self.END, trusted=True)
        assert self._rows(seeded_store)[ts] == (0.5, 400.0, 0.6)

    def test_an_interval_just_above_the_coverage_floor_is_carried_over(
        self, engine: ForecastEngine, seeded_store: Store
    ):
        self._collected_against_the_wrong_plane(engine, seeded_store)
        ts = min(self._rows(seeded_store))
        with seeded_store._tx() as conn:
            conn.execute(
                "UPDATE shading_obs SET weight = 0.81 "
                "WHERE string_id = 's3' AND ts_utc = ?",
                (ts,),
            )
        engine.rebase_shading("s3", self.WRONG, self.END, trusted=True)
        assert self._rows(seeded_store)[ts][0] == pytest.approx(0.80, abs=1e-6)

    def test_the_ratio_range_is_the_collectors(
        self, engine: ForecastEngine, seeded_store: Store
    ):
        self._collected_against_the_wrong_plane(engine, seeded_store)
        rows = self._rows(seeded_store)
        inside, outside = sorted(rows, key=lambda ts: rows[ts][0])[:2]
        # ``ratio * 0.80 / stored`` is where a row lands, so these two are
        # placed either side of the limit.
        for ts, lands_at in ((inside, 4.9), (outside, 5.1)):
            stored, physics_w, beam = rows[ts]
            assert lands_at * stored / 0.80 < 5.0
            seeded_store.rewrite_shading_obs(
                "s3", [(ts, lands_at * stored / 0.80, physics_w, beam)], []
            )
        counts = engine.rebase_shading("s3", self.WRONG, self.END, trusted=True)

        after = self._rows(seeded_store)
        assert counts["dropped"] == 1
        assert outside not in after
        assert after[inside][0] == pytest.approx(4.9, abs=1e-6)

    def test_a_ratio_the_collector_would_have_refused_is_dropped(
        self, engine: ForecastEngine, seeded_store: Store
    ):
        self._collected_against_the_wrong_plane(engine, seeded_store)
        rows = self._rows(seeded_store)
        # Where the wrong plane saw the most light relative to the right one.
        ts = min(rows, key=lambda ts: rows[ts][0])
        ratio, physics_w, beam = rows[ts]
        assert ratio < 0.75
        # Just inside the range against the wrong plane, outside it against
        # the right one.
        seeded_store.rewrite_shading_obs("s3", [(ts, 4.99, physics_w, beam)], [])
        counts = engine.rebase_shading("s3", self.WRONG, self.END, trusted=True)

        assert counts["dropped"] == 1
        assert ts not in self._rows(seeded_store)

    def test_the_map_loses_its_phantom(
        self, engine: ForecastEngine, seeded_store: Store
    ):
        self._collected_against_the_wrong_plane(engine, seeded_store)
        engine.fit_shading(self.END, force=True)
        phantom = [cell["ratio"] for cell in engine.shading.grid("s3")]
        engine.rebase_shading("s3", self.WRONG, self.END, trusted=True)
        engine.fit_shading(self.END, force=True)
        repaired = [cell["ratio"] for cell in engine.shading.grid("s3")]

        assert max(phantom) - min(phantom) > 0.1
        assert max(repaired) - min(repaired) < 0.02
