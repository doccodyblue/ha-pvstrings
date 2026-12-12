"""The data-problem sensor: silent strings in daylight, and only then."""

from __future__ import annotations

import json
from pathlib import Path

from custom_components.pvstrings import binary_sensor as bs
from custom_components.pvstrings.collector import POWER_STALE_S

NOW = 1_800_000_000.0
ROOT = Path(bs.__file__).parent


H = 3600


def _alarm(since, expected_kwh, kwp=1.0, now=NOW):
    return bs.silent_strings({"s1": since}, {"s1": expected_kwh}, {"s1": kwp}, now)


def test_silent_after_missing_enough_light_is_a_problem():
    assert _alarm(NOW - H, 0.05) == {"s1": NOW - H}


def test_dawn_with_a_sleeping_inverter_is_not():
    """Deye Sued at 9 a.m. in December: ~30 Wh/kWp missed, inverter still asleep."""
    assert not _alarm(NOW - 10 * H, 0.03 * 2.3, kwp=2.3)


def test_threshold_scales_with_the_string():
    assert not _alarm(NOW - H, 0.10, kwp=2.3)
    assert _alarm(NOW - H, 0.12, kwp=2.3)


def test_dull_day_only_delays_it():
    """06.12.2026: S1 (1.8 kWp) frozen, at most 41 Wh/h on offer."""
    hourly = [(int(NOW) + h * H, kwh) for h, kwh in enumerate((0.01, 0.025, 0.035, 0.041))]
    since = float(hourly[0][0])
    by_two = bs.expected_kwh_since(hourly, since, since + 2 * H)
    by_four = bs.expected_kwh_since(hourly, since, since + 4 * H)
    assert not _alarm(since, by_two, kwp=1.8, now=since + 2 * H)
    assert _alarm(since, by_four, kwp=1.8, now=since + 4 * H)


def test_a_short_gap_does_not():
    assert not _alarm(NOW - 60, 5.0)


def test_unknown_size_does_not():
    assert not _alarm(NOW - H, 5.0, kwp=None)


def test_expected_energy_counts_partial_hours_pro_rata():
    hourly = [(0, 1.0), (H, 2.0)]
    assert bs.expected_kwh_since(hourly, H / 2, H + H / 4) == 0.5 + 0.5
    assert bs.expected_kwh_since(hourly, 2 * H, 3 * H) == 0.0


def test_translated_in_both_languages():
    for name in ("strings.json", "translations/en.json", "translations/de.json"):
        data = json.loads((ROOT / name).read_text())
        assert data["entity"]["binary_sensor"]["data_problem"]["name"]


def test_platform_is_registered():
    from homeassistant.const import Platform

    from custom_components.pvstrings import PLATFORMS

    assert Platform.BINARY_SENSOR in PLATFORMS
