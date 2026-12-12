"""Held back only when every known sink was full.

11.12.2026, Andy's Deye: battery at 100 %, export 1.3 kW of an ~8 kW cap, a
cloud dip below physics -- censored by the old full-battery rule although
nothing was throttled.  Issue #11: a cold battery charging at its BMS limit
with export at the cap is throttled at 50 % state of charge.
"""

from __future__ import annotations

from dataclasses import replace

import pytest

from core import curtailment as curt
from core.config import INTERVAL_SECONDS, PlantConfig
from core.forecast import HOUR, ForecastEngine
from core.store import Store
from test_forecast_engine import (  # noqa: F401 - engine is a fixture
    NOON,
    clear_sky_forecast,
    engine,
    write_measurements,
)

CAP = 8000.0
STAMPS = range(NOON, NOON + HOUR, INTERVAL_SECONDS)


# -- rules --------------------------------------------------------------- #


class TestRules:
    def test_and3(self):
        assert curt.and3(True, True) is True
        assert curt.and3(True, None) is None
        assert curt.and3(None, False) is False

    def test_charge_at_limit_margins(self):
        # 10 % of 6 kW is the margin above the 150 W floor.
        assert curt.charge_at_limit(5401.0, 6000.0) is True
        assert curt.charge_at_limit(5399.0, 6000.0) is False
        # The floor for small limits.
        assert curt.charge_at_limit(851.0, 1000.0) is True
        assert curt.charge_at_limit(849.0, 1000.0) is False

    def test_a_zero_limit_with_no_charge_is_full(self):
        assert curt.charge_at_limit(0.0, 0.0) is True

    def test_a_negative_limit_is_unknown(self):
        assert curt.charge_at_limit(100.0, -5.0) is None

    def test_charge_data_decides_over_the_state_of_charge(self):
        """100 % while charging well below what it accepts is not full."""
        assert curt.battery_saturated(100.0, 98.0, 1000.0, 6000.0, True) == (False, 0)
        assert curt.battery_saturated(50.0, 98.0, 1650.0, 1700.0, True) == (
            True,
            curt.REASON_CHARGE_LIMIT,
        )

    def test_a_gap_in_charge_data_is_unknown_not_the_soc(self):
        assert curt.battery_saturated(100.0, 98.0, None, 6000.0, True) == (None, 0)

    def test_without_charge_entities_the_soc_decides(self):
        assert curt.battery_saturated(99.0, 98.0, None, None, False) == (
            True,
            curt.REASON_BATTERY_FULL,
        )
        assert curt.battery_saturated(50.0, 98.0, None, None, False) == (False, 0)
        assert curt.battery_saturated(None, 98.0, None, None, False) == (None, 0)

    def test_export_at_the_cap(self):
        assert curt.export_saturated(-7800.0, CAP) is True
        assert curt.export_saturated(-7600.0, CAP) is False
        assert curt.export_saturated(None, CAP) is None

    def test_zero_export_counts_not_importing_as_at_the_cap(self):
        assert curt.export_saturated(50.0, 0.0) is True
        assert curt.export_saturated(150.0, 0.0) is False

    def test_no_shortfall_is_a_valid_reading_whatever_the_sinks(self):
        assert curt.sinks_binding(1000.0, 1050.0, None, None, True) is False

    def test_export_limited_needs_both_sinks(self):
        assert curt.sinks_binding(500.0, 1000.0, True, False, True) is False
        assert curt.sinks_binding(500.0, 1000.0, True, None, True) is None
        assert curt.sinks_binding(500.0, 1000.0, True, True, True) is True
        assert curt.sinks_binding(500.0, 1000.0, True, None, False) is True

    def test_unknown_group_verdict_survives_the_merge_when_coupled(self):
        assert curt.merge_verdicts(False, None, True) is None
        assert curt.merge_verdicts(False, None, False) is False
        assert curt.merge_verdicts(False, True, True) is True


# -- evaluation ---------------------------------------------------------- #


def _sinks_plant(
    plant: PlantConfig,
    *,
    cap: float | None = CAP,
    charge: bool = False,
    grid: bool = True,
    export_limited: bool = True,
    temperature: bool = False,
) -> PlantConfig:
    groups = tuple(
        replace(
            group,
            battery_soc_entity="sensor.hybrid_soc",
            export_limited=export_limited,
            battery_temperature_entity="sensor.temp" if temperature else None,
            charge_power_entity="sensor.charge" if charge else None,
            charge_limit_entity="sensor.limit" if charge else None,
        )
        if group.group_id == "battery"
        else group
        for group in plant.groups
    )
    state = replace(
        plant.plant_state,
        grid_power_entity="sensor.grid" if grid else None,
        export_limit_w=cap,
    )
    return replace(plant, groups=groups, plant_state=state)


def _engine(store: Store, plant: PlantConfig) -> ForecastEngine:
    engine = ForecastEngine(plant, store)
    engine.load_models()
    return engine


def _dip(engine: ForecastEngine, store: Store) -> None:
    """Well below clear-sky physics at noon: a cloud or a throttle."""
    clear_sky_forecast(engine, store, NOON - HOUR, NOON, 1)
    write_measurements(store, "s1", NOON, power_w=60.0, limit_w=None)
    write_measurements(store, "s2", NOON, power_w=40.0, limit_w=None)


def _grid(store: Store, grid_w: float) -> None:
    store.upsert_plant_state(
        [(ts, None, None, grid_w, None, None, None) for ts in STAMPS]
    )


def _group(store: Store, soc, charge=None, limit=None, temp=None) -> None:
    store.upsert_group_state(
        [(ts, "battery", soc, charge, limit, temp) for ts in STAMPS]
    )


def _verdicts(store: Store) -> set:
    return {
        (row["limit_binding"], row["limit_reasons"])
        for row in store.fivemin_range("s1", NOON, NOON + HOUR)
    }


class TestEvaluation:
    def test_andys_11_dec_full_battery_free_export_is_not_censored(
        self, seeded_store: Store, plant: PlantConfig
    ):
        engine = _engine(seeded_store, _sinks_plant(plant))
        _dip(engine, seeded_store)
        _group(seeded_store, 100.0)
        _grid(seeded_store, -1300.0)
        engine.evaluate_curtailment(NOON, NOON + HOUR)
        assert _verdicts(seeded_store) == {(0, 0)}

    def test_export_at_cap_with_battery_headroom_is_a_cloud(
        self, seeded_store: Store, plant: PlantConfig
    ):
        """Review counterexample: the dip lowers the charge, export stays."""
        engine = _engine(seeded_store, _sinks_plant(plant, charge=True))
        _dip(engine, seeded_store)
        _group(seeded_store, 60.0, charge=1000.0, limit=6000.0)
        _grid(seeded_store, -CAP)
        engine.evaluate_curtailment(NOON, NOON + HOUR)
        assert _verdicts(seeded_store) == {(0, 0)}

    def test_issue_11_cold_battery_at_its_limit_is_censored(
        self, seeded_store: Store, plant: PlantConfig
    ):
        engine = _engine(seeded_store, _sinks_plant(plant, charge=True))
        _dip(engine, seeded_store)
        _group(seeded_store, 50.0, charge=1650.0, limit=1700.0)
        _grid(seeded_store, -CAP)
        engine.evaluate_curtailment(NOON, NOON + HOUR)
        assert _verdicts(seeded_store) == {
            (1, curt.REASON_CHARGE_LIMIT | curt.REASON_EXPORT_CAP)
        }

    def test_unknown_export_is_unknown(
        self, seeded_store: Store, plant: PlantConfig
    ):
        engine = _engine(seeded_store, _sinks_plant(plant))
        _dip(engine, seeded_store)
        _group(seeded_store, 100.0)
        engine.evaluate_curtailment(NOON, NOON + HOUR)
        assert _verdicts(seeded_store) == {(None, None)}

    def test_without_a_cap_the_battery_alone_decides_as_before(
        self, seeded_store: Store, plant: PlantConfig
    ):
        engine = _engine(seeded_store, _sinks_plant(plant, cap=None))
        _dip(engine, seeded_store)
        _group(seeded_store, 100.0)
        _grid(seeded_store, -1300.0)
        engine.evaluate_curtailment(NOON, NOON + HOUR)
        assert _verdicts(seeded_store) == {(1, curt.REASON_BATTERY_FULL)}

    def test_zero_export_and_a_full_battery_is_censored(
        self, seeded_store: Store, plant: PlantConfig
    ):
        engine = _engine(seeded_store, _sinks_plant(plant, cap=0.0))
        _dip(engine, seeded_store)
        _group(seeded_store, 100.0)
        _grid(seeded_store, 40.0)
        engine.evaluate_curtailment(NOON, NOON + HOUR)
        assert _verdicts(seeded_store) == {
            (1, curt.REASON_BATTERY_FULL | curt.REASON_EXPORT_CAP)
        }


class TestUnprovenHeadroom:
    """A state of charge below full proves no room when cold or at the cap."""

    def test_cold_battery_short_of_physics_is_censored_as_uncertain(
        self, seeded_store: Store, plant: PlantConfig
    ):
        engine = _engine(
            seeded_store, _sinks_plant(plant, export_limited=False, temperature=True)
        )
        _dip(engine, seeded_store)
        _group(seeded_store, 50.0, temp=1.0)
        engine.evaluate_curtailment(NOON, NOON + HOUR)
        assert _verdicts(seeded_store) == {(1, curt.REASON_BATTERY_UNCERTAIN)}

    def test_cold_battery_with_unknown_soc_is_censored_too(
        self, seeded_store: Store, plant: PlantConfig
    ):
        engine = _engine(
            seeded_store, _sinks_plant(plant, export_limited=False, temperature=True)
        )
        _dip(engine, seeded_store)
        _group(seeded_store, None, temp=1.0)
        engine.evaluate_curtailment(NOON, NOON + HOUR)
        assert _verdicts(seeded_store) == {(1, curt.REASON_BATTERY_UNCERTAIN)}

    def test_warm_battery_is_judged_by_its_state_of_charge(
        self, seeded_store: Store, plant: PlantConfig
    ):
        engine = _engine(
            seeded_store, _sinks_plant(plant, export_limited=False, temperature=True)
        )
        _dip(engine, seeded_store)
        _group(seeded_store, 50.0, temp=5.0)  # at the threshold is not cold
        engine.evaluate_curtailment(NOON, NOON + HOUR)
        assert _verdicts(seeded_store) == {(0, 0)}

    def test_a_missing_temperature_censors_nothing(
        self, seeded_store: Store, plant: PlantConfig
    ):
        engine = _engine(
            seeded_store, _sinks_plant(plant, export_limited=False, temperature=True)
        )
        _dip(engine, seeded_store)
        _group(seeded_store, 50.0)
        engine.evaluate_curtailment(NOON, NOON + HOUR)
        assert _verdicts(seeded_store) == {(0, 0)}

    def test_cold_but_free_export_is_not_held_back(
        self, seeded_store: Store, plant: PlantConfig
    ):
        """The inverter could have exported what the battery refused."""
        engine = _engine(seeded_store, _sinks_plant(plant, temperature=True))
        _dip(engine, seeded_store)
        _group(seeded_store, 50.0, temp=1.0)
        _grid(seeded_store, -1300.0)
        engine.evaluate_curtailment(NOON, NOON + HOUR)
        assert _verdicts(seeded_store) == {(0, 0)}

    def test_export_at_cap_without_charge_data_is_uncertain(
        self, seeded_store: Store, plant: PlantConfig
    ):
        engine = _engine(seeded_store, _sinks_plant(plant))
        _dip(engine, seeded_store)
        _group(seeded_store, 50.0)
        _grid(seeded_store, -CAP)
        engine.evaluate_curtailment(NOON, NOON + HOUR)
        assert _verdicts(seeded_store) == {
            (1, curt.REASON_BATTERY_UNCERTAIN | curt.REASON_EXPORT_CAP)
        }

    def test_charge_data_overrides_the_cold(
        self, seeded_store: Store, plant: PlantConfig
    ):
        engine = _engine(
            seeded_store,
            _sinks_plant(plant, export_limited=False, temperature=True, charge=True),
        )
        _dip(engine, seeded_store)
        _group(seeded_store, 50.0, charge=500.0, limit=6000.0, temp=1.0)
        engine.evaluate_curtailment(NOON, NOON + HOUR)
        assert _verdicts(seeded_store) == {(0, 0)}

    def test_no_shortfall_when_cold_is_a_valid_reading(
        self, seeded_store: Store, plant: PlantConfig
    ):
        engine = _engine(
            seeded_store, _sinks_plant(plant, export_limited=False, temperature=True)
        )
        clear_sky_forecast(engine, seeded_store, NOON - HOUR, NOON, 1)
        # Far above any physics: whatever the battery did, nothing was lost.
        write_measurements(seeded_store, "s1", NOON, power_w=5000.0, limit_w=None)
        write_measurements(seeded_store, "s2", NOON, power_w=5000.0, limit_w=None)
        _group(seeded_store, 50.0, temp=-3.0)
        engine.evaluate_curtailment(NOON, NOON + HOUR)
        assert _verdicts(seeded_store) == {(0, 0)}

    def test_temperature_column_on_an_existing_db(self, store: Store):
        store.upsert_group_state([(NOON, "a", 50.0, None, None, -2.0)])
        assert store.group_temperature_series("a", NOON, NOON + HOUR) == {NOON: -2.0}


class TestMarks:
    def test_a_marked_outage_survives_re_evaluation(
        self, engine: ForecastEngine, seeded_store: Store
    ):
        clear_sky_forecast(engine, seeded_store, NOON - HOUR, NOON, 1)
        write_measurements(seeded_store, "s1", NOON, power_w=0.0, limit_w=None)
        write_measurements(seeded_store, "s2", NOON, power_w=0.0, limit_w=None)
        engine.mark_outage(["s1"], NOON, NOON + HOUR)
        # Half full: on its own the battery rule would call this free.
        seeded_store.upsert_plant_state(
            [(ts, 50.0, None, None, None, None, None) for ts in STAMPS]
        )
        engine.evaluate_curtailment(NOON, NOON + HOUR)
        assert _verdicts(seeded_store) == {(1, curt.REASON_MARKED)}

    def test_a_marked_outage_survives_a_re_flush(
        self, engine: ForecastEngine, seeded_store: Store
    ):
        clear_sky_forecast(engine, seeded_store, NOON - HOUR, NOON, 1)
        write_measurements(seeded_store, "s1", NOON, power_w=0.0, limit_w=None)
        engine.mark_outage(["s1"], NOON, NOON + HOUR)
        write_measurements(seeded_store, "s1", NOON, power_w=0.0, limit_w=None)
        assert _verdicts(seeded_store) == {(1, curt.REASON_MARKED)}

    def test_a_marked_row_from_before_reasons_is_restored(
        self, engine: ForecastEngine, seeded_store: Store
    ):
        """Marked by v1.29 (no bits): the exclusion is the durable record."""
        clear_sky_forecast(engine, seeded_store, NOON - HOUR, NOON, 1)
        write_measurements(seeded_store, "s1", NOON, power_w=0.0, limit_w=None)
        write_measurements(seeded_store, "s2", NOON, power_w=0.0, limit_w=None)
        seeded_store.update_curtailment_flags((1, ts, "s1") for ts in STAMPS)
        seeded_store.add_exclusion(NOON, "inverter_outage", "s1", "marked")
        seeded_store.upsert_plant_state(
            [(ts, 50.0, None, None, None, None, None) for ts in STAMPS]
        )
        engine.evaluate_curtailment(NOON, NOON + HOUR)
        assert _verdicts(seeded_store) == {(1, curt.REASON_MARKED)}

    def test_a_legacy_mark_survives_a_re_flush_and_re_evaluation(
        self, engine: ForecastEngine, seeded_store: Store
    ):
        clear_sky_forecast(engine, seeded_store, NOON - HOUR, NOON, 1)
        write_measurements(seeded_store, "s1", NOON, power_w=0.0, limit_w=None)
        write_measurements(seeded_store, "s2", NOON, power_w=0.0, limit_w=None)
        seeded_store.update_curtailment_flags((1, ts, "s1") for ts in STAMPS)
        seeded_store.add_exclusion(NOON, "inverter_outage", "s1", "marked")
        write_measurements(seeded_store, "s1", NOON, power_w=0.0, limit_w=None)
        seeded_store.upsert_plant_state(
            [(ts, 50.0, None, None, None, None, None) for ts in STAMPS]
        )
        engine.evaluate_curtailment(NOON, NOON + HOUR)
        assert _verdicts(seeded_store) == {(1, curt.REASON_MARKED)}

    def test_a_detected_outage_is_judged_again(
        self, engine: ForecastEngine, seeded_store: Store
    ):
        """Unlike a mark: better data may show the inverter was running."""
        clear_sky_forecast(engine, seeded_store, NOON - HOUR, NOON, 1)
        write_measurements(seeded_store, "s1", NOON, power_w=60.0, limit_w=None)
        write_measurements(seeded_store, "s2", NOON, power_w=40.0, limit_w=None)
        seeded_store.update_curtailment_flags(
            (1, ts, "s1", curt.REASON_OUTAGE) for ts in STAMPS
        )
        seeded_store.upsert_plant_state(
            [(ts, 50.0, None, None, None, None, None) for ts in STAMPS]
        )
        engine.evaluate_curtailment(NOON, NOON + HOUR)
        assert _verdicts(seeded_store) == {(0, 0)}

    def test_an_unmarked_re_flush_resets_verdict_and_reasons(
        self, seeded_store: Store, plant: PlantConfig
    ):
        engine = _engine(seeded_store, _sinks_plant(plant, cap=None))
        _dip(engine, seeded_store)
        _group(seeded_store, 100.0)
        engine.evaluate_curtailment(NOON, NOON + HOUR)
        assert _verdicts(seeded_store) == {(1, curt.REASON_BATTERY_FULL)}
        write_measurements(seeded_store, "s1", NOON, power_w=60.0, limit_w=None)
        assert _verdicts(seeded_store) == {(None, None)}


class TestStore:
    def test_v16_database_gains_the_new_columns_and_keeps_rows(self, tmp_path):
        import sqlite3

        path = tmp_path / "v16.db"
        seeded = Store(path)
        seeded.connect()
        seeded.upsert_group_state([(NOON, "a", 70.0)])
        seeded.close()
        conn = sqlite3.connect(path)
        # Rebuild the two tables in their v16 shape, rows kept.
        conn.executescript(
            """
            CREATE TABLE g AS SELECT ts_utc, group_id, battery_soc_pct
                FROM group_state_5min;
            DROP TABLE group_state_5min;
            CREATE TABLE group_state_5min (
                ts_utc INTEGER NOT NULL, group_id TEXT NOT NULL,
                battery_soc_pct REAL, PRIMARY KEY (ts_utc, group_id));
            INSERT INTO group_state_5min SELECT * FROM g;
            DROP TABLE g;
            ALTER TABLE string_5min DROP COLUMN limit_reasons;
            PRAGMA user_version = 16;
            """
        )
        conn.commit()
        conn.close()

        store = Store(path)
        store.connect()
        try:
            assert store.group_soc_series("a", NOON, NOON + HOUR) == {NOON: 70.0}
            store.upsert_group_state([(NOON, "a", None, 500.0, 900.0)])
            assert store.group_charge_series("a", NOON, NOON + HOUR) == {
                NOON: (500.0, 900.0)
            }
            assert store.group_soc_series("a", NOON, NOON + HOUR) == {NOON: 70.0}
        finally:
            store.close()

    def test_reasons_are_counted_per_hour_and_string(self, store: Store):
        write_measurements(store, "s1", NOON, power_w=10.0, limit_w=None)
        store.update_curtailment_flags(
            (1, ts, "s1", curt.REASON_BATTERY_FULL | curt.REASON_EXPORT_CAP)
            for ts in list(STAMPS)[:3]
        )
        counts = store.curtail_reason_counts(NOON - HOUR)
        assert counts == {"s1": {"battery_full": 3, "export_cap": 3}}


@pytest.mark.parametrize("name", list(curt.REASON_NAMES.values()))
def test_reason_names_are_unique(name):
    assert list(curt.REASON_NAMES.values()).count(name) == 1
