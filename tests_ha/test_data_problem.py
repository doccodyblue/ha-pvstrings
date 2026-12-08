"""The data-problem sensor: silent strings in daylight, and only then."""

from __future__ import annotations

import json
from pathlib import Path

from custom_components.pvstrings import binary_sensor as bs
from custom_components.pvstrings.collector import POWER_STALE_S

NOW = 1_800_000_000.0
ROOT = Path(bs.__file__).parent


def test_silent_in_daylight_for_long_enough_is_a_problem():
    out = bs.silent_strings({"s1": NOW - POWER_STALE_S - 1}, {"s1": 0.04}, NOW)
    assert out == {"s1": NOW - POWER_STALE_S - 1}


def test_dull_day_still_counts():
    """06.12.2026: S2 expected 15 Wh in the hour; that is daylight."""
    assert bs.silent_strings({"s2": NOW - 3600}, {"s2": 0.015}, NOW)


def test_dusk_and_night_do_not():
    assert not bs.silent_strings({"s1": NOW - 3600}, {"s1": 0.005}, NOW)
    assert not bs.silent_strings({"s1": NOW - 3600}, {}, NOW)


def test_a_short_gap_does_not():
    assert not bs.silent_strings({"s1": NOW - 60}, {"s1": 0.5}, NOW)


def test_translated_in_both_languages():
    for name in ("strings.json", "translations/en.json", "translations/de.json"):
        data = json.loads((ROOT / name).read_text())
        assert data["entity"]["binary_sensor"]["data_problem"]["name"]


def test_platform_is_registered():
    from homeassistant.const import Platform

    from custom_components.pvstrings import PLATFORMS

    assert Platform.BINARY_SENSOR in PLATFORMS
