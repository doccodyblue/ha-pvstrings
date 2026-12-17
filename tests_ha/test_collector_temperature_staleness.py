"""A battery temperature that stops updating is unknown, not cold.

A dead bridge keeps the last value for days; frozen below the cold threshold
it would censor every short interval of the group.  A write-on-change
integration legitimately leaves an idle battery at one degree for hours.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from homeassistant.core import State

from custom_components.pvstrings import collector as col
from custom_components.pvstrings.collector import TEMPERATURE_STALE_S, Collector
from custom_components.pvstrings.core.aggregate import SampleBuffer
from custom_components.pvstrings.core.config import CurtailmentGroup, PlantConfig

NOW = datetime(2026, 12, 17, 12, 0, tzinfo=timezone.utc)
END = int(NOW.timestamp())
START = END - 300


def _rows(monkeypatch, temp_reported_ago_s):
    t = NOW - timedelta(seconds=temp_reported_ago_s)
    states = {
        "sensor.temp": State(
            "sensor.temp",
            "2",
            {"unit_of_measurement": "°C"},
            last_changed=t,
            last_updated=t,
            last_reported=t,
        ),
        "sensor.soc": State("sensor.soc", "50", last_reported=NOW),
    }
    plant = PlantConfig(
        name="t",
        latitude=52.5,
        longitude=13.4,
        time_zone="Europe/Berlin",
        strings=(),
        groups=(
            CurtailmentGroup(
                group_id="g",
                name="G",
                battery_coupled=True,
                battery_soc_entity="sensor.soc",
                battery_temperature_entity="sensor.temp",
            ),
        ),
    )
    c = Collector(SimpleNamespace(states=SimpleNamespace(get=states.get)), plant, store=None)
    for entity_id, value in (("sensor.temp", 2.0), ("sensor.soc", 50.0)):
        buffer = SampleBuffer(watchdog_seconds=60)
        buffer.add(START + 60, value)
        c._buffers[entity_id] = buffer
    monkeypatch.setattr(col.dt_util, "utcnow", lambda: NOW)
    return c._build_group_rows(START, END)


def test_recent_temperature_is_recorded(monkeypatch):
    assert _rows(monkeypatch, TEMPERATURE_STALE_S - 60) == [(START, "g", 50.0, None, None, 2.0)]


def test_frozen_temperature_is_unknown_not_cold(monkeypatch):
    assert _rows(monkeypatch, TEMPERATURE_STALE_S + 60) == [(START, "g", 50.0, None, None, None)]


def test_threshold_is_a_day(monkeypatch):
    """A cold night at one degree is still cold; a silent day is a dead sensor."""
    assert _rows(monkeypatch, 20 * 3600)[0][5] == 2.0
    assert _rows(monkeypatch, 26 * 3600)[0][5] is None
