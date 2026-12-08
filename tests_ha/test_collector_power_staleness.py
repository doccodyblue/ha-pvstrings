"""A power entity whose bridge died keeps its last state in HA.

5-7 Dec 2026: both MPPTs sat at a frozen 0 W for two days and were learned as
measurements.  The watchdog must write unknown for them instead, flag the
string, and leave SOC/price-like entities alone.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from homeassistant.core import State

from custom_components.pvstrings import collector as col
from custom_components.pvstrings.collector import POWER_STALE_S, Collector
from custom_components.pvstrings.core.aggregate import SampleBuffer, integrate
from custom_components.pvstrings.core.config import PlantConfig, PlantState, StringConfig

NOW = datetime(2026, 12, 6, 11, 0, tzinfo=timezone.utc)


def _state(entity_id, value, reported_ago_s):
    t = NOW - timedelta(seconds=reported_ago_s)
    return State(entity_id, value, last_changed=t, last_updated=t, last_reported=t)


def _collector(monkeypatch, states):
    plant = PlantConfig(
        name="t",
        latitude=52.5,
        longitude=13.4,
        time_zone="Europe/Berlin",
        strings=(
            StringConfig(string_id="s1", name="S1", power_entity="sensor.p1"),
            StringConfig(string_id="s2", name="S2", power_entity="sensor.p2"),
        ),
        plant_state=PlantState(battery_soc_entity="sensor.soc"),
    )
    hass = SimpleNamespace(states=SimpleNamespace(get=states.get))
    c = Collector(hass, plant, store=None)
    for entity_id in ("sensor.p1", "sensor.p2", "sensor.soc"):
        c._buffers[entity_id] = SampleBuffer(watchdog_seconds=60)
    monkeypatch.setattr(col.dt_util, "utcnow", lambda: NOW)
    return c


def _last(c, entity_id):
    return c._buffers[entity_id].samples[-1].value


def test_frozen_power_becomes_unknown_and_is_flagged(monkeypatch):
    states = {
        "sensor.p1": _state("sensor.p1", "0", POWER_STALE_S + 60),
        "sensor.p2": _state("sensor.p2", "120", 30),
        "sensor.soc": _state("sensor.soc", "19", 6 * 3600),
    }
    c = _collector(monkeypatch, states)
    c._handle_watchdog(NOW)
    assert _last(c, "sensor.p1") is None
    assert _last(c, "sensor.p2") == 120.0
    # SOC may sit still for hours; never masked.
    assert _last(c, "sensor.soc") == 19.0
    assert set(c.stats.stale_since) == {"s1"}
    assert c.stats.stale_since["s1"] == pytest.approx(
        (NOW - timedelta(seconds=POWER_STALE_S + 60)).timestamp()
    )


def test_just_inside_the_limit_is_still_a_reading(monkeypatch):
    states = {
        "sensor.p1": _state("sensor.p1", "0", POWER_STALE_S - 1),
        "sensor.p2": _state("sensor.p2", "5", 10),
    }
    c = _collector(monkeypatch, states)
    c._handle_watchdog(NOW)
    assert _last(c, "sensor.p1") == 0.0
    assert c.stats.stale_since == {}


def test_unavailable_is_flagged_but_not_stale_masked(monkeypatch):
    states = {
        "sensor.p1": _state("sensor.p1", "unavailable", 30),
        "sensor.p2": _state("sensor.p2", "5", 10),
    }
    c = _collector(monkeypatch, states)
    c._handle_watchdog(NOW)
    assert _last(c, "sensor.p1") is None
    assert "s1" in c.stats.stale_since


def test_a_fresh_event_clears_the_flag(monkeypatch):
    states = {"sensor.p1": _state("sensor.p1", "0", POWER_STALE_S + 60)}
    c = _collector(monkeypatch, states)
    c._handle_watchdog(NOW)
    assert "s1" in c.stats.stale_since
    new = _state("sensor.p1", "80", 0)
    event = SimpleNamespace(
        data={"entity_id": "sensor.p1", "new_state": new}, time_fired=NOW
    )
    c._handle_state_event(event)
    assert "s1" not in c.stats.stale_since


def test_frozen_stretch_integrates_to_a_gap_not_to_zero_energy():
    """What the watchdog leaves behind: valid samples, then unknown ones."""
    t0 = int(NOW.timestamp()) // 300 * 300
    buf = SampleBuffer(watchdog_seconds=60)
    buf.add(t0 - 60, 0.0)
    for k in range(0, 300, 60):
        buf.add(t0 + k, None)
    energy, mean, coverage, _n, _peak = integrate(buf.window(t0, t0 + 300), t0, t0 + 300, 60)
    assert coverage == 0.0 and energy is None
