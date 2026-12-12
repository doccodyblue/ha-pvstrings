"""Data problem: a string's power sensor stopped reporting in daylight.

5-7 Dec 2026 a dead MQTT bridge left two MPPTs frozen at 0 W for two days and
nobody noticed.  This is the entity an owner hangs a notification on.  Read
straight from the collector, so it reacts within a watchdog tick rather than
at the next forecast refresh.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from homeassistant.util import dt as dt_util

from . import PvStringsConfigEntry, plant_device_info
from .collector import POWER_STALE_S
from .coordinator import PvStringsCoordinator

#: Energy a string should have made since it went silent, per kWp, before the
#: silence counts.  Summed rather than a rate, so dawn does not alarm (a sleeping
#: inverter at 9 a.m. in December has ~30 Wh/kWp to miss) and a dull day only
#: delays the alarm: 6 Dec 2026, S1 frozen at 0 W with at most 41 Wh/h on
#: offer, crosses it around noon.
SILENT_WH_PER_KWP = 50.0


def expected_kwh_since(
    hourly: list[tuple[int, float]], since: float, now_ts: float
) -> float:
    """Forecast kWh between ``since`` and ``now_ts``, partial hours pro rata."""
    total = 0.0
    for start, kwh in hourly:
        lo = max(float(start), since)
        hi = min(float(start) + 3600.0, now_ts)
        if hi > lo:
            total += kwh * (hi - lo) / 3600.0
    return total


def silent_strings(
    stale_since: dict[str, float],
    expected_kwh: dict[str, float],
    kwp: dict[str, float | None],
    now_ts: float,
) -> dict[str, float]:
    """Strings silent for POWER_STALE_S that missed SILENT_WH_PER_KWP of light."""
    out: dict[str, float] = {}
    for sid, since in stale_since.items():
        size = kwp.get(sid)
        if now_ts - since < POWER_STALE_S or not size:
            continue
        if expected_kwh.get(sid, 0.0) * 1000.0 >= SILENT_WH_PER_KWP * size:
            out[sid] = since
    return out


async def async_setup_entry(
    hass: HomeAssistant,
    entry: PvStringsConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    async_add_entities([DataProblemSensor(entry.runtime_data, entry)])


class DataProblemSensor(CoordinatorEntity[PvStringsCoordinator], BinarySensorEntity):
    _attr_has_entity_name = True
    _attr_translation_key = "data_problem"
    _attr_device_class = BinarySensorDeviceClass.PROBLEM

    def __init__(self, coordinator: PvStringsCoordinator, entry) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{entry.entry_id}_data_problem"
        self._attr_device_info = plant_device_info(entry)
        self._silent: dict[str, float] = {}

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.async_on_remove(
            async_track_time_interval(
                self.hass,
                self._tick,
                timedelta(seconds=self.coordinator.plant.watchdog_seconds),
            )
        )
        self._recompute()

    @callback
    def _tick(self, _now: datetime) -> None:
        self._recompute()
        self.async_write_ha_state()

    @callback
    def _handle_coordinator_update(self) -> None:
        self._recompute()
        super()._handle_coordinator_update()

    @callback
    def _recompute(self) -> None:
        now_ts = dt_util.utcnow().timestamp()
        data = self.coordinator.data
        stale = self.coordinator.collector.stats.stale_since
        if data is None:
            self._silent = {}
            return
        expected = {
            sid: expected_kwh_since(data.strings[sid].hourly, since, now_ts)
            for sid, since in stale.items()
            if sid in data.strings
        }
        kwp = {sid: s.kwp for sid, s in data.strings.items()}
        self._silent = silent_strings(stale, expected, kwp, now_ts)

    @property
    def available(self) -> bool:
        # Must stay readable when the forecast refresh fails: that is exactly
        # when an owner wants to know whether the data side is the cause.
        return True

    @property
    def is_on(self) -> bool:
        return bool(self._silent)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        names = {s.string_id: s.name for s in self.coordinator.plant.strings}
        return {
            "silent_strings": {
                names.get(sid, sid): datetime.fromtimestamp(since, timezone.utc).isoformat()
                for sid, since in sorted(self._silent.items())
            },
            "note": (
                "On while a string's power sensor has not reported for "
                f"{POWER_STALE_S // 60} minutes, or is unavailable, and the "
                f"string should have made {SILENT_WH_PER_KWP:.0f} Wh per kWp "
                "since. Those intervals are recorded as "
                "unknown, not as zero. Use pvstrings.mark_outage for an older "
                "window that was recorded before this check existed."
            ),
        }
