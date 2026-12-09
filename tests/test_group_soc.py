"""A curtailment group judged by its own battery.

A site with a hybrid inverter next to a charge controller has two batteries
that fill at different times.  Judging the hybrid by the other battery's state
of charge censors bright hours that were never held back -- or misses the ones
that were.
"""

from __future__ import annotations

from dataclasses import replace

import pytest

from core.config import INTERVAL_SECONDS, PlantConfig
from core.forecast import HOUR, ForecastEngine
from core.store import Store
from test_forecast_engine import (  # noqa: F401 - engine is a fixture
    NOON,
    clear_sky_forecast,
    engine,
    write_measurements,
)

GROUP_SOC = "sensor.hybrid_soc"


def _with_group_soc(plant: PlantConfig) -> PlantConfig:
    groups = tuple(
        replace(group, battery_soc_entity=GROUP_SOC)
        if group.group_id == "battery"
        else group
        for group in plant.groups
    )
    return replace(plant, groups=groups)


def _plant_soc(store: Store, pct: float) -> None:
    store.upsert_plant_state(
        [
            (ts, pct, 0.0, 0.0, 400.0, None, None)
            for ts in range(NOON, NOON + HOUR, INTERVAL_SECONDS)
        ]
    )


def _group_soc(store: Store, pct: float, group_id: str = "battery") -> None:
    store.upsert_group_state(
        [(ts, group_id, pct) for ts in range(NOON, NOON + HOUR, INTERVAL_SECONDS)]
    )


def _throttled_hour(engine: ForecastEngine, store: Store) -> None:
    clear_sky_forecast(engine, store, NOON - HOUR, NOON, 1)
    write_measurements(store, "s1", NOON, power_w=60.0, limit_w=None)
    write_measurements(store, "s2", NOON, power_w=40.0, limit_w=None)


def _flags(store: Store) -> set:
    return {
        row["limit_binding"] for row in store.fivemin_range("s1", NOON, NOON + HOUR)
    }


class TestStore:
    def test_series_is_per_group(self, store: Store):
        store.upsert_group_state([(NOON, "a", 40.0), (NOON, "b", 90.0)])
        assert store.group_soc_series("a", NOON, NOON + HOUR) == {NOON: 40.0}
        assert store.group_soc_series("b", NOON, NOON + HOUR) == {NOON: 90.0}

    def test_an_unreadable_flush_keeps_what_was_known(self, store: Store):
        store.upsert_group_state([(NOON, "a", 55.0)])
        store.upsert_group_state([(NOON, "a", None)])
        assert store.group_soc_series("a", NOON, NOON + HOUR) == {NOON: 55.0}

    def test_a_fresh_reading_replaces_the_old_one(self, store: Store):
        store.upsert_group_state([(NOON, "a", 55.0)])
        store.upsert_group_state([(NOON, "a", 80.0)])
        assert store.group_soc_series("a", NOON, NOON + HOUR) == {NOON: 80.0}

    def test_a_v15_database_gains_the_table_and_keeps_its_rows(self, tmp_path):
        """The table comes from _SCHEMA on connect; nothing existing is touched."""
        import sqlite3

        path = tmp_path / "v15.db"
        seeded = Store(path)
        seeded.connect()
        seeded.upsert_plant_state([(NOON, 42.0, 0.0, 0.0, 400.0, None, None)])
        seeded.close()
        conn = sqlite3.connect(path)
        conn.execute("DROP TABLE group_state_5min")
        conn.execute("PRAGMA user_version = 15")
        conn.commit()
        conn.close()

        store = Store(path)
        store.connect()
        try:
            assert store.battery_soc_series(NOON, NOON + HOUR) == {NOON: 42.0}
            store.upsert_group_state([(NOON, "a", 70.0)])
            assert store.group_soc_series("a", NOON, NOON + HOUR) == {NOON: 70.0}
        finally:
            store.close()

    def test_raw_rows_age_out_with_compaction(self, store: Store):
        old = NOON - 200 * 86400
        store.upsert_group_state([(old, "a", 50.0), (NOON, "a", 60.0)])
        deleted = store.compact(NOON + HOUR, raw_days=90)
        assert deleted["group_state_5min"] == 1
        assert store.group_soc_series("a", old, NOON + HOUR) == {NOON: 60.0}


class TestCurtailment:
    @pytest.fixture
    def own_engine(self, seeded_store: Store, plant: PlantConfig) -> ForecastEngine:
        engine = ForecastEngine(_with_group_soc(plant), seeded_store)
        engine.load_models()
        return engine

    def test_own_full_battery_censors_although_the_plant_battery_charges(
        self, own_engine: ForecastEngine, seeded_store: Store
    ):
        _throttled_hour(own_engine, seeded_store)
        _plant_soc(seeded_store, 40.0)
        _group_soc(seeded_store, 100.0)
        own_engine.evaluate_curtailment(NOON, NOON + HOUR)
        assert _flags(seeded_store) == {1}

    def test_own_charging_battery_ignores_a_full_plant_battery(
        self, own_engine: ForecastEngine, seeded_store: Store
    ):
        """The case that motivated it: the other battery is full, this one is not."""
        _throttled_hour(own_engine, seeded_store)
        _plant_soc(seeded_store, 100.0)
        _group_soc(seeded_store, 60.0)
        own_engine.evaluate_curtailment(NOON, NOON + HOUR)
        assert _flags(seeded_store) == {0}

    def test_no_own_reading_does_not_fall_back_to_the_plant(
        self, own_engine: ForecastEngine, seeded_store: Store
    ):
        """Another battery's state says nothing about this one."""
        _throttled_hour(own_engine, seeded_store)
        _plant_soc(seeded_store, 100.0)
        own_engine.evaluate_curtailment(NOON, NOON + HOUR)
        assert _flags(seeded_store) == {None}

    def test_without_own_sensor_the_plant_battery_still_applies(
        self, engine: ForecastEngine, seeded_store: Store
    ):
        _throttled_hour(engine, seeded_store)
        _plant_soc(seeded_store, 100.0)
        _group_soc(seeded_store, 10.0)
        engine.evaluate_curtailment(NOON, NOON + HOUR)
        assert _flags(seeded_store) == {1}


class TestConfig:
    def test_group_soc_is_tracked(self, plant: PlantConfig):
        assert GROUP_SOC in _with_group_soc(plant).tracked_entities
        assert GROUP_SOC not in plant.tracked_entities
