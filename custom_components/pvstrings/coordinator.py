"""The coordinator: weather in, forecast out, learning in between.

Everything expensive -- pvlib, SQLite -- runs in the executor.  The hard rule
from the spec applies here above all: no side process may block the main path.
A failed weather fetch degrades the forecast to the last stored run; a failed
learning cycle leaves the model where it was.  Neither takes the entities down.
"""

from __future__ import annotations

import asyncio
import logging
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from functools import partial
from typing import Any, Mapping, Sequence

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .const import (
    DOMAIN,
    FORECAST_HOURS,
    FORECAST_INTERVAL,
    OUTLOOK_DAYS,
    OUTPUT_PATH_DIRECT,
    OUTPUT_PATH_NONE,
    OUTPUT_PATH_STORAGE,
    SCORE_WINDOWS,
    WEATHER_FORECAST_DAYS,
    WEATHER_INTERVAL,
)
from .core import economics as econ
from .core import pricing
from .core import persistence
from .core.aggregate import (
    GroupOutput,
    complete_day_totals,
    hour_share_ahead,
    merge_hourly,
    metered_hourly,
    remaining_kwh as split_remaining,
    thermal_loss_kwh,
    split_source,
)
from .core.config import (
    INTERVAL_SECONDS,
    CurtailmentGroup,
    GeometrySegment,
    PlantConfig,
)
from .core.conversion import CURVE_NEUTRAL, ConversionResult, convert_group
from .core.learning import SCOPE_CONVERSION_CURVE, daypart_slot_table
from .core.forecast import (
    HOUR,
    ForecastEngine,
    LearnStats,
    floor_hour,
    local_midnight,
)
from .core.health import Health, learn_summary
from .core.history import close_weeks
from .core.irradiance_check import (
    CURSOR_IRRADIANCE_EPOCH,
    CURSOR_IRRADIANCE_EPOCH_SINCE,
    MIN_SAMPLES_PER_HOUR,
    CURSOR_CALIBRATION_EPOCH,
    SCOPE_CALIBRATION,
    assess as assess_irradiance,
    calibration as irradiance_calibration,
    curve_from_rows,
    curve_to_rows,
    rows_to_bank,
)
from .core.physics import PhysicsEngine, clamp_to_daylight, to_index
from .core.quality import NIGHT_ELEVATION_DEG
from .core.store import Store
from .core.weather import (
    OPEN_METEO_URL,
    SOURCE_HA_WEATHER,
    OpenMeteoModelRejected,
    fetch_open_meteo_rows,
    rows_from_ha_weather,
)
from .collector import Collector

_LOGGER = logging.getLogger(__name__)

WEATHER_TIMEOUT = 30


@dataclass(slots=True)
class StringForecast:
    string_id: str
    name: str
    hourly: list[tuple[int, float]] = field(default_factory=list)
    #: Nameplate in force now; None when the string has no geometry yet.
    kwp: float | None = None
    #: The same hours with the sky map switched off.  Plotted against
    #: ``hourly`` it shows how much of the gap to reality the map explains.
    unshaded: list[tuple[int, float]] = field(default_factory=list)
    #: Per hour, what each layer of the model did to the raw physics, and the
    #: cell temperature that sits inside the physics itself.
    chain: dict[int, dict[str, float | None]] = field(default_factory=dict)
    #: Five-minute detail of the hour that has already started, and the next
    #: one.  Unrounded on purpose: it is a divisor, not a display value.
    fine: list[tuple[int, float]] = field(default_factory=list)

    def sum_between(self, start_ts: int, end_ts: int) -> float:
        return sum(
            value for ts, value in self.hourly if start_ts <= ts < end_ts
        )

    def share_ahead(self, now_ts: int) -> float | None:
        return hour_share_ahead(self.fine, now_ts)

    def remaining_kwh(self, now_ts: int, end_ts: int) -> float:
        return split_remaining(
            self.hourly, now_ts, end_ts, self.share_ahead(now_ts)
        )

    def value_at(self, ts_utc: int) -> float:
        for ts, value in self.hourly:
            if ts == ts_utc:
                return value
        return 0.0

    def heat_loss_between(self, start_ts: int, end_ts: int) -> float:
        """kWh the forecast attributes to heat in the window; negative is a gain."""
        return thermal_loss_kwh(self.hourly, self.chain, start_ts, end_ts)


@dataclass(slots=True)
class GroupForecast:
    """The forecast for the strings behind one shared inverter.

    A controller deciding what to do with a surplus needs to know how much of
    what is still to come can reach a particular inverter -- because only that
    part can charge the battery behind it, or run into its ceiling. Summing the
    plant tells it nothing, and reconstructing the share from what has already
    been produced tells it about the wrong half of the day: a plant whose
    groups face different ways has a share that moves from morning to evening.
    """

    group_id: str
    name: str
    members: list[str] = field(default_factory=list)
    hourly: list[tuple[int, float]] = field(default_factory=list)
    #: Conversion layer output (AC or battery charge), None for path "none".
    #: ``hourly`` above stays the DC series -- the existing group sensor
    #: reads it and must not move.
    output_path: str = "none"
    converted: ConversionResult | None = None
    #: The members' five-minute detail, summed. See StringForecast.fine.
    fine: list[tuple[int, float]] = field(default_factory=list)

    def sum_between(self, start_ts: int, end_ts: int) -> float:
        return sum(value for ts, value in self.hourly if start_ts <= ts < end_ts)

    def share_ahead(self, now_ts: int) -> float | None:
        return hour_share_ahead(self.fine, now_ts)

    def remaining_kwh(self, now_ts: int, end_ts: int) -> float:
        return split_remaining(
            self.hourly, now_ts, end_ts, self.share_ahead(now_ts)
        )

    def converted_remaining_kwh(self, now_ts: int, end_ts: int) -> float:
        """The same split, applied to the converted series.

        The DC share carries over unchanged: conversion happens per hour, so
        within the hour being split the efficiency is one constant and the
        shape of the two curves is identical.
        """
        if self.converted is None:
            return 0.0
        return split_remaining(
            self.converted_pairs(), now_ts, end_ts, self.share_ahead(now_ts)
        )

    def converted_pairs(self) -> list[tuple[int, float]]:
        if self.converted is None:
            return []
        return sorted(self.converted.hourly_kwh.items())

    def converted_sum_between(self, start_ts: int, end_ts: int) -> float:
        if self.converted is None:
            return 0.0
        return sum(
            value
            for ts, value in self.converted.hourly_kwh.items()
            if start_ts <= ts < end_ts
        )


@dataclass(slots=True)
class PvStringsData:
    """Everything the sensor platform needs, computed once per update."""

    generated_at: int
    day_start: int
    day_end: int
    tomorrow_start: int
    tomorrow_end: int
    day_after_start: int = 0
    day_after_end: int = 0
    strings: dict[str, StringForecast] = field(default_factory=dict)
    plant_hourly: list[tuple[int, float]] = field(default_factory=list)
    plant_unshaded: list[tuple[int, float]] = field(default_factory=list)
    #: Five-minute detail of the running hour and the next, summed over the
    #: strings. See StringForecast.fine.
    plant_fine: list[tuple[int, float]] = field(default_factory=list)
    produced_today: dict[str, float] = field(default_factory=dict)
    produced_yesterday_kwh: float = 0.0
    #: ``None`` while no forecast from the evening before yesterday exists --
    #: a fresh install has no such record, and reporting nought would read as
    #: "we predicted nothing" rather than "we were not there yet".
    forecast_yesterday_kwh: float | None = None
    #: Per curtailment group, keyed by group id.  Empty when the plant has no
    #: groups, which is the common case and must stay invisible.
    groups: dict[str, GroupForecast] = field(default_factory=dict)
    #: Plant-wide AC series: sum over the direct-path groups only.  Empty
    #: while no group has output_path "direct".  Storage groups are a
    #: different quantity (battery charge) and are deliberately not in here.
    ac_hourly: list[tuple[int, float]] = field(default_factory=list)
    #: Whole plant at the meter: direct groups AC, storage groups DC x MPPT,
    #: the rest DC.  Published to the HA Energy dashboard (energy.py).
    energy_hourly: list[tuple[int, float]] = field(default_factory=list)
    #: Local days +3..+5 (OUTLOOK_DAYS): (ISO date, kWh or None unless the
    #: whole day is covered).  Separate run, never logged or scored.
    yield_outlook: list[tuple[str, float | None]] = field(default_factory=list)
    has_direct_conversion: bool = False
    #: Strings the AC sum cannot see: ungrouped, or in a path-"none" group.
    #: A consumer treating the AC sum as "the whole plant" needs the names,
    #: not a count.
    unconverted_strings: list[str] = field(default_factory=list)
    #: Also outside the AC sum, but accounted for elsewhere: strings whose
    #: group forecasts battery charge instead.
    storage_strings: list[str] = field(default_factory=list)
    scores: dict[int, dict[str, Any]] = field(default_factory=dict)
    #: The same windows scored against the forecast as it stood the evening
    #: before, which is the question the plant is actually bought to answer.
    scores_day_ahead: dict[int, dict[str, Any]] = field(default_factory=dict)
    savings: dict[str, Any] = field(default_factory=dict)
    scenarios: dict[str, float] = field(default_factory=dict)
    amortisation: Any = None
    model_summary: dict[str, Any] = field(default_factory=dict)
    string_detail: dict[str, Any] = field(default_factory=dict)
    shading: dict[str, Any] = field(default_factory=dict)
    #: The fitted cells per string.  Separate from ``shading`` because this
    #: changes only on a refit, and the recorder can then reuse one stored
    #: attribute blob instead of writing the map out on every update.
    sky_map: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    #: Per string, what it delivers relative to physics where nothing is in
    #: the way -- the joint fit's level term.  A flat map only means something
    #: next to it; ``None`` on a single-string plant, whose absolute fit
    #: cannot know its own level.
    sky_level: dict[str, float | None] = field(default_factory=dict)
    #: Per string: "differential" when fitted against siblings, "absolute"
    #: otherwise.  Per string because one plant can hold both -- a string
    #: with no epochs in common with its siblings keeps an absolute map.
    sky_method: dict[str, str] = field(default_factory=dict)
    #: What the sky is expected to do today and tomorrow, from the same
    #: forecast rows that drive the yield prediction.
    outlook: dict[str, dict[str, Any]] = field(default_factory=dict)
    irradiance: dict[str, Any] = field(default_factory=dict)
    learn_stats: dict[str, int] = field(default_factory=dict)
    weather_ok: bool = True
    weather_error: str | None = None

    # -- plant level aggregates ---------------------------------------- #

    def plant_between(self, start_ts: int, end_ts: int) -> float:
        return sum(value for ts, value in self.plant_hourly if start_ts <= ts < end_ts)

    def plant_between_or_none(self, start_ts: int, end_ts: int) -> float | None:
        """Sum, or ``None`` when the source covered none of the window.

        Zero and "not forecast" are different answers, and a day sensor that
        confidently reports 0.00 kWh because the weather entity only publishes
        24 hours is worse than one that admits it does not know.
        """
        hours = [v for ts, v in self.plant_hourly if start_ts <= ts < end_ts]
        return sum(hours) if hours else None

    @property
    def today_kwh(self) -> float:
        return self.plant_between(self.day_start, self.day_end)

    @property
    def tomorrow_kwh(self) -> float | None:
        return self.plant_between_or_none(self.tomorrow_start, self.tomorrow_end)

    @property
    def day_after_kwh(self) -> float | None:
        return self.plant_between_or_none(self.day_after_start, self.day_after_end)

    def share_ahead(self, now_ts: int) -> float | None:
        return hour_share_ahead(self.plant_fine, now_ts)

    def remaining_kwh(self, now_ts: int) -> float:
        """What is still to come today, the running hour split at the minute.

        Counting that hour whole -- which every release before this one did --
        reported roughly a third too much at half past a bright hour, and the
        error travels straight into whatever load decision reads it.
        """
        return split_remaining(
            self.plant_hourly, now_ts, self.day_end, self.share_ahead(now_ts)
        )

    def next_hour_kwh(self, now_ts: int) -> float:
        start = floor_hour(now_ts) + HOUR
        return self.plant_between(start, start + HOUR)

    def peak_hour(self) -> tuple[int | None, float]:
        today = [
            (ts, value)
            for ts, value in self.plant_hourly
            if self.day_start <= ts < self.day_end
        ]
        if not today:
            return None, 0.0
        return max(today, key=lambda item: item[1])

    @property
    def produced_today_total(self) -> float:
        return sum(self.produced_today.values())


class PvStringsCoordinator(DataUpdateCoordinator[PvStringsData]):
    """One per config entry."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        plant: PlantConfig,
        store: Store,
    ) -> None:
        super().__init__(
            hass,
            _LOGGER,
            name=f"{DOMAIN} {plant.name}",
            update_interval=FORECAST_INTERVAL,
            config_entry=entry,
        )
        self.plant = plant
        self.store = store
        #: Datasheet efficiency curves, loaded in the executor during setup.
        self.inverter_curves: dict[str, tuple[tuple[float, float], ...]] = {}
        self.physics = PhysicsEngine(
            latitude=plant.latitude,
            longitude=plant.longitude,
            elevation_m=plant.elevation_m,
            albedo=plant.albedo,
            transposition_model=plant.transposition_model,
            time_zone=plant.time_zone,
            tz=dt_util.get_default_time_zone(),
        )
        self.engine = ForecastEngine(plant, store, self.physics)
        #: The branch that reads the irradiance sensor through a calibration
        #: curve, or ``None`` where there is no sensor, no evidence, or the
        #: evidence says the sensor is fine.  Built in ``async_setup`` once the
        #: stored pairs can be read.
        self.shadow: ForecastEngine | None = None
        self.collector = Collector(hass, plant, store)
        self._weather_entity: str | None = None
        self._last_weather_fetch: datetime | None = None
        #: Model that delivered the last Open-Meteo forecast; differs from the
        #: configured one after a fallback to best_match.
        self.weather_model_in_use: str | None = None
        self._last_learn_hour: int | None = None
        self._last_purge: date | None = None
        self._baseline_failed = False
        self._monthly_weights: list[float] | None = None
        self.last_learn_stats = LearnStats()
        self._irradiance_verdict_hour: int | None = None
        self._irradiance_verdict_memo: dict[str, Any] = {}
        self._reference_fill_day: int | None = None
        self._shadow_failed = False
        self._outlook_failed = False
        #: Held by anything that changes learned state: the hourly learn pass,
        #: a reset, a sensor swap.  The store locks a transaction at a time,
        #: which is not the same thing -- a learn pass that started before a
        #: reset would save its old model straight back afterwards, and the
        #: owner would watch the reset appear not to have worked.
        self.state_lock = asyncio.Lock()
        self._shadow_attempt_day: int | None = None
        #: The scheduled archive fetch, so shutdown can stop it.  Left to
        #: itself it outlives the entry, and the database access that follows
        #: its HTTP response reopens a store that was already closed --
        #: leaving the old coordinator working after a reload.
        self._reference_task: asyncio.Task[None] | None = None
        #: Set the moment the entry starts going away.  A refresh already
        #: inside an executor job cannot be interrupted, but nothing new has
        #: to be started on top of it -- and a reload otherwise logs the store
        #: refusing a write from a coordinator that is being discarded.
        self._shutting_down = False
        self.health = Health()

    # ------------------------------------------------------------------ #
    # setup
    # ------------------------------------------------------------------ #

    async def async_prepare(self, weather_entity: str | None = None) -> None:
        self._weather_entity = weather_entity
        # Before loading: a group pointed at a different meter has pairs
        # that answer a question about the old one.
        dropped = await self.hass.async_add_executor_job(
            self.engine.invalidate_changed_conversion_sources,
            int(dt_util.utcnow().timestamp()),
        )
        for group_id in dropped:
            _LOGGER.info(
                "pvstrings: measured AC source changed for group %s, "
                "discarding its conversion pairs and learned curve",
                group_id,
            )
        await self.hass.async_add_executor_job(self.engine.load_models)
        self.shadow = await self.hass.async_add_executor_job(
            self.build_shadow, int(dt_util.utcnow().timestamp())
        )
        await self.collector.async_start()

    async def async_shutdown(self) -> None:
        self._shutting_down = True
        if self._reference_task is not None and not self._reference_task.done():
            self._reference_task.cancel()
            with suppress(asyncio.CancelledError):
                await self._reference_task
        await self.collector.async_stop()
        await super().async_shutdown()

    # ------------------------------------------------------------------ #
    # weather
    # ------------------------------------------------------------------ #

    async def async_fetch_weather(self, force: bool = False) -> bool:
        """Pull a new irradiance forecast.  Returns whether anything was stored."""
        now = dt_util.utcnow()
        if (
            not force
            and self._last_weather_fetch is not None
            and now - self._last_weather_fetch < WEATHER_INTERVAL
        ):
            return False

        if self.plant.forecast_source == SOURCE_HA_WEATHER:
            rows = await self._fetch_ha_weather(now)
        else:
            rows = await self._fetch_open_meteo(now)

        if not rows:
            return False

        await self.hass.async_add_executor_job(
            self.store.upsert_weather_forecast, [row.as_row() for row in rows]
        )
        self._last_weather_fetch = now
        return True

    async def _fetch_open_meteo(self, now: datetime) -> list[Any]:
        session = async_get_clientsession(self.hass)

        async def get_json(params: dict[str, Any]) -> Any:
            async with session.get(
                OPEN_METEO_URL, params=params, timeout=WEATHER_TIMEOUT
            ) as response:
                if response.status == 400:
                    raise OpenMeteoModelRejected(await response.text())
                response.raise_for_status()
                return await response.json()

        rows, self.weather_model_in_use = await fetch_open_meteo_rows(
            get_json,
            self.plant.latitude,
            self.plant.longitude,
            forecast_days=WEATHER_FORECAST_DAYS,
            past_days=1,
            model=self.plant.forecast_model,
            issued_at_utc=int(now.timestamp()),
        )
        return rows

    async def _fetch_ha_weather(self, now: datetime) -> list[Any]:
        """Fallback path for installations without outbound internet.

        Cloud cover has to be converted into irradiance empirically, which is
        distinctly worse than real components -- the integration says so in its
        diagnostics rather than quietly pretending the two are equivalent.
        """
        if not self._weather_entity:
            return []
        response = await self.hass.services.async_call(
            "weather",
            "get_forecasts",
            {"entity_id": self._weather_entity, "type": "hourly"},
            blocking=True,
            return_response=True,
        )
        entries = (response or {}).get(self._weather_entity, {}).get("forecast", [])
        if not entries:
            return []

        converted: list[dict[str, Any]] = []
        for entry in entries:
            stamp = dt_util.parse_datetime(entry.get("datetime", ""))
            if stamp is None:
                continue
            converted.append({**entry, "ts_utc": int(stamp.timestamp())})

        def build() -> list[Any]:
            from .core.physics import to_index

            stamps = [item["ts_utc"] + HOUR / 2 for item in converted]
            index = to_index(stamps)
            clear = self.physics.clearsky(index)["ghi"]
            lookup = {
                item["ts_utc"]: float(value)
                for item, value in zip(converted, clear.to_numpy())
            }
            return rows_from_ha_weather(
                converted, lambda ts: lookup.get(ts, 0.0), int(now.timestamp())
            )

        return await self.hass.async_add_executor_job(build)

    # ------------------------------------------------------------------ #
    # update cycle
    # ------------------------------------------------------------------ #

    async def _async_update_data(self) -> PvStringsData:
        if self._shutting_down:
            raise UpdateFailed("the entry is being unloaded")
        weather_ok = True
        weather_error: str | None = None
        try:
            await self.async_fetch_weather()
        except Exception as err:  # noqa: BLE001 - stale weather beats no entities
            weather_ok = False
            weather_error = f"{type(err).__name__}: {err}"
            _LOGGER.warning("pvstrings: weather fetch failed: %s", weather_error)

        now = dt_util.utcnow()
        current_hour = floor_hour(now.timestamp())
        if self._last_learn_hour != current_hour:
            try:
                async with self.state_lock:
                    self.last_learn_stats = await self.hass.async_add_executor_job(
                        self._learn_both, int(now.timestamp())
                    )
                self._last_learn_hour = current_hour
                stats = self.last_learn_stats.as_dict()
                # Once an hour, in plain words.  Without it a quiet log means
                # only that nothing raised -- which is not the same as the
                # integration having done anything.
                _LOGGER.info("pvstrings: %s: %s", self.plant.name, learn_summary(stats))
                self._report_health(
                    self.health.observe_learn(stats, self.plant.learning_enabled),
                    stats,
                )
            except Exception:  # noqa: BLE001 - learning is a side process
                _LOGGER.exception("pvstrings: learning cycle failed")
            try:
                # After learning, before compaction: a week closes only once
                # the cursor has passed its end, and only while its issues
                # still exist.
                await self.hass.async_add_executor_job(
                    close_weeks,
                    self.engine,
                    int(now.timestamp()),
                    max(SCORE_WINDOWS) + 5,
                )
            except Exception:  # noqa: BLE001 - a missing week is not a broken plant
                _LOGGER.exception("pvstrings: closing accuracy weeks failed")
            try:
                # Bank the hours the sensor has just closed.  No network here:
                # the reference is fetched by the backfill service, which the
                # owner runs knowingly.  Banking anyway means that by the time
                # they do, the measurement side is already there -- including
                # for the hours the recorder will have purged by then.
                await self.hass.async_add_executor_job(
                    self._bank_irradiance_hours, int(now.timestamp())
                )
            except Exception:  # noqa: BLE001 - a diagnosis is not a forecast
                _LOGGER.exception("pvstrings: banking irradiance hours failed")
            # Scheduled, not awaited: two archive requests with a two-minute
            # timeout each sit in front of the forecast otherwise, and a
            # hanging endpoint would hold up publishing by four minutes on a
            # plant that is not even running a trial.
            self._reference_task = self.hass.async_create_task(
                self._async_top_up_references(now)
            )

        await self._async_maybe_purge(now)

        data = await self.hass.async_add_executor_job(self._build_data, now)
        data.weather_ok = weather_ok
        data.weather_error = weather_error
        data.learn_stats = self.last_learn_stats.as_dict()
        self._report_health(
            self.health.observe_coverage(
                self.collector.stats.coverage_last,
                float(data.shading.get("sun_elevation") or -90.0),
            ),
            data.learn_stats,
        )
        return data

    def _report_health(self, problem: str | None, stats: dict[str, Any]) -> None:
        """Say something the first time a problem sticks, then stay quiet.

        Both conditions are ones the integration used to pass over in silence:
        an installation can capture nothing at all, or capture perfectly and
        learn nothing from any of it, and in each case every sensor keeps
        publishing and nothing raises.
        """
        if problem == "no_capture":
            _LOGGER.warning(
                "pvstrings: %s is capturing nothing while the sun is up. "
                "The configured power entities are reporting no usable values "
                "-- check that they exist and are not unavailable. Nothing "
                "will be learned until this clears.",
                self.plant.name,
            )
        elif problem == "not_learning":
            _LOGGER.warning(
                "pvstrings: %s has folded daylight hours for several cycles "
                "without learning from any of them (%s). The forecast still "
                "works, but it is pure physics and will not improve.",
                self.plant.name,
                learn_summary(stats),
            )

    async def _async_maybe_purge(self, now: datetime) -> None:
        today = dt_util.as_local(now).date()
        if self._last_purge == today:
            return
        self._last_purge = today
        try:
            # Forecast issues have to outlive the widest score window, or
            # day-ahead accuracy starts silently dropping the hours whose
            # older issues have already been thinned away.
            deleted = await self.hass.async_add_executor_job(
                partial(
                    self.store.compact,
                    int(now.timestamp()),
                    self.plant.retention_days,
                    issue_days=max(SCORE_WINDOWS) + 5,
                )
            )
            if any(deleted.values()):
                _LOGGER.debug("pvstrings: compacted %s", deleted)
        except Exception:  # noqa: BLE001
            _LOGGER.exception("pvstrings: compaction failed")

    # ------------------------------------------------------------------ #
    # data assembly (executor)
    # ------------------------------------------------------------------ #

    def _local_day_bounds(self, moment: datetime) -> tuple[int, int]:
        # ``fold=0`` explicitly: ``replace`` carries the fold of the moment it
        # is given, and in a zone that turns the clock back over midnight there
        # are two local midnights.  Called during the second of them, the day
        # would otherwise be held to start an hour late -- today losing an
        # hour of its own data and yesterday gaining one.
        local = dt_util.as_local(moment)
        start = local.replace(
            hour=0, minute=0, second=0, microsecond=0, fold=0
        )
        return int(start.timestamp()), int((start + timedelta(days=1)).timestamp())

    def _local_midnight(self, day_start: int, days: int) -> int:
        """Local midnight ``days`` away from the one at ``day_start``."""
        return local_midnight(day_start, days, dt_util.DEFAULT_TIME_ZONE)

    def build_shadow(self, now_ts: int) -> ForecastEngine | None:
        """Start, or resume, the branch that reads the sensor through a curve.

        The curve is frozen the first time it is used and read back from the
        database afterwards.  A curve that moved with every restart would
        leave the branch holding observations learned under two different
        meanings of the same reading, which is the mistake this whole design
        exists to avoid -- only inside one model instead of across two.

        Returns ``None`` where there is no sensor, no evidence yet, or the
        evidence says the sensor is fine.  That last case needs no special
        handling: a healthy sensor produces the unity curve, and a unity
        curve is not active.
        """
        if not self.plant.calibration_trial_enabled:
            # The check runs everywhere; the trial only where someone asked
            # for it.  Spending a second forecast and a second learn pass an
            # hour on an experiment is not something to take from an owner
            # who did not ask.
            return None
        if not self.plant.weather_sources.ghi_entity:
            return None

        epoch = int(self.store.get_cursor(CURSOR_IRRADIANCE_EPOCH, default=0))
        stored = self.store.load_effects(SCOPE_CALIBRATION)
        # The curve is frozen under the epoch it was derived from.  Told that
        # the instrument changed, the branch must not carry on reading the new
        # one through the old one's correction -- that is the one case where a
        # frozen curve is worse than none.
        frozen_epoch = int(self.store.get_cursor(CURSOR_CALIBRATION_EPOCH, default=0))
        curve = curve_from_rows(stored) if stored and frozen_epoch == epoch else None
        if curve is None or not curve.active:
            verdict = assess_irradiance(self.store.irradiance_pairs(epoch))
            curve = irradiance_calibration(verdict)
            if not curve.active:
                return None
            self.store.save_effects(SCOPE_CALIBRATION, curve_to_rows(curve), now_ts)
            self.store.set_cursors({CURSOR_CALIBRATION_EPOCH: epoch})
            _LOGGER.info(
                "pvstrings: %s: calibrated branch starting, curve %s over %s",
                self.plant.name,
                curve.revision,
                curve.evidence_range,
            )

        engine = ForecastEngine(
            self.plant,
            self.store,
            self.physics,
            variant="cal",
            shadow=True,
            calibration=curve,
        )
        engine.load_models()
        return engine

    def _maybe_start_shadow(self, now_ts: int) -> None:
        """Start the calibrated branch the hour it becomes possible.

        Built only at setup and after a reset, a plant that gathered enough
        evidence on a Tuesday would start its trial at whatever restart came
        next -- weeks later, or never on a machine nobody reboots, and then
        as a surprise.
        """
        if self.shadow is not None or not self.plant.weather_sources.ghi_entity:
            return
        if not self.plant.calibration_trial_enabled:
            return
        # Once a day, not every hour.  Asking costs a full pass over the
        # banked pairs and the whole verdict on top -- tens of thousands of
        # rows on a mature plant -- and the answer can only change when the
        # archive catches up, which it does daily.  A trial can wait a day to
        # begin; it runs for six weeks.
        day = now_ts // 86400
        if self._shadow_attempt_day == day:
            return
        self._shadow_attempt_day = day
        try:
            self.shadow = self.build_shadow(now_ts)
        except Exception:  # noqa: BLE001 - a trial is not a forecast
            _LOGGER.exception("pvstrings: starting the calibrated branch failed")

    def _learn_both(self, now_ts: int) -> LearnStats:
        self._maybe_start_shadow(now_ts)
        """Run the live branch's learn pass, and the calibrated one beside it.

        Both are told which hours the *other* judged curtailed before either
        learns, and both then learn on the union.  The verdict is computed
        from irradiance, so the branches genuinely disagree about it -- and a
        branch that learned a throttled interval the other had excluded would
        book the limit as an honest loss.  Left alone, the comparison would
        partly measure which branch compensates that better.
        """
        if self.shadow is None:
            # No trial, so nothing to archive -- and the flags have to be
            # cleared, not merely not set: a sensor swap ends a trial
            # mid-life, and a live branch still carrying the old curve's name
            # would go on archiving hours under it.
            self.engine.trial_archive = False
            self.engine.trial_curve = None
            self.engine.censored_hours = set()
            return self.engine.learn(now_ts)

        window = self.engine.learn_window(now_ts)
        if window is not None:
            # The shadow's opinion of the live branch's hours, taken without
            # recording it: only one branch owns the stamps in the database.
            self.engine.censored_hours = self.shadow.evaluate_curtailment(
                *window, write=False
            )
        # Told before it learns: the archive is written at the end of the
        # live pass, once both verdicts exist.
        self.engine.trial_archive = True
        self.engine.trial_curve = self.shadow.calibration.revision
        stats = self.engine.learn(now_ts)

        try:
            self.shadow.censored_hours = self.engine.own_censored
            shadow_stats = self.shadow.learn(now_ts)
        except Exception:  # noqa: BLE001 - the published branch comes first
            _LOGGER.exception("pvstrings: calibrated branch failed to learn")
            return stats
        # Reported separately so a branch that quietly stops learning is
        # visible rather than merely absent from the comparison.
        _LOGGER.debug(
            "pvstrings: calibrated branch used %s observations, skipped %s",
            shadow_stats.observations_used,
            shadow_stats.observations_skipped,
        )
        return stats

    def _shadow_forecast(
        self, now_ts: int, day_start: int
    ) -> dict[tuple[int, str], float] | None:
        """What the calibrated branch predicts for the same hours.

        Before the live run and on the same window, for the same reason the
        baseline goes first: the live run owns the nowcast state, and a
        comparison between two branches that saw different weather issues
        would measure the issues.
        """
        if self.shadow is None:
            return None
        try:
            rows = self.shadow.forecast(
                now_ts, hours=FORECAST_HOURS, start_ts=day_start
            )
        except Exception:  # noqa: BLE001 - the published forecast comes first
            if not self._shadow_failed:
                _LOGGER.exception("pvstrings: calibrated forecast failed")
            self._shadow_failed = True
            return None
        self._shadow_failed = False
        return {(row.ts_utc, row.string_id): row.potential_kwh for row in rows}

    def _yield_outlook(
        self, now_ts: int, day_start: int
    ) -> list[tuple[str, float | None]]:
        """Days +3..+5 from their own run, after the live one was logged.

        Own window because physics picks one components flag per window: a
        longer live run could move today's numbers.  ``forecast`` rewrites the
        nowcast the live run published, so it is restored whatever happens.
        """
        bounds = [
            (self._local_midnight(day_start, day), self._local_midnight(day_start, day + 1))
            for day in OUTLOOK_DAYS
        ]
        dates = [
            dt_util.as_local(dt_util.utc_from_timestamp(start)).date().isoformat()
            for start, _end in bounds
        ]
        saved = (self.engine.last_nowcast, self.engine.last_nowcast_reason)
        try:
            rows = self.engine.forecast(
                now_ts,
                hours=(bounds[-1][1] - bounds[0][0]) // 3600,
                start_ts=bounds[0][0],
            )
        except Exception:  # noqa: BLE001 - an outlook is not the forecast
            if not self._outlook_failed:
                _LOGGER.exception("pvstrings: outlook forecast failed")
            self._outlook_failed = True
            return [(day, None) for day in dates]
        finally:
            self.engine.last_nowcast, self.engine.last_nowcast_reason = saved
        self._outlook_failed = False
        totals = complete_day_totals(
            ((row.ts_utc, row.potential_kwh) for row in rows), bounds
        )
        return list(zip(dates, totals))

    def _build_data(self, now: datetime) -> PvStringsData:
        now_ts = int(now.timestamp())
        day_start, day_end = self._local_day_bounds(now)
        tomorrow_start = day_end
        tomorrow_end = self._local_midnight(day_start, 2)
        day_after_start = tomorrow_end
        day_after_end = self._local_midnight(day_start, 3)

        # Before the live run, on the same window: the live run owns the
        # nowcast state, and the baseline must see the same weather issue.
        baseline: dict[tuple[int, str], float] | None = None
        try:
            baseline = self.engine.baseline_forecast(
                now_ts, hours=FORECAST_HOURS, start_ts=day_start
            )
        except Exception:  # noqa: BLE001 - a missing baseline is logged as NULL
            if not self._baseline_failed:
                _LOGGER.exception("pvstrings: baseline forecast failed")
            self._baseline_failed = True
        trial = None if self.shadow is None else self.shadow.calibration.revision
        calibrated = self._shadow_forecast(now_ts, day_start)
        rows = self.engine.forecast(now_ts, hours=FORECAST_HOURS, start_ts=day_start)
        # The trial can end while this cycle is running -- a reset or a sensor
        # swap, both of which clear what the old branch predicted.  Writing
        # figures computed before that would hand them straight back, and the
        # next hour's issue would not overwrite them.
        if trial is None or self.shadow is None or (
            self.shadow.calibration.revision != trial
        ):
            calibrated = None
        # One call with every variant: the upsert replaces the whole row, so a
        # write that left one out would blank it and drop the hour from the
        # comparison.
        self.engine.log_forecast(now_ts, rows, baseline, calibrated)
        yield_outlook = self._yield_outlook(now_ts, day_start)

        strings: dict[str, StringForecast] = {
            string.string_id: StringForecast(
                string.string_id,
                string.name,
                kwp=getattr(self.engine.geometry_at(string.string_id, now_ts), "kwp", None),
            )
            for string in self.plant.strings
        }
        plant_hourly: dict[int, float] = {}
        plant_unshaded: dict[int, float] = {}
        plant_fine: dict[int, float] = {}
        for row in rows:
            bucket = strings.get(row.string_id)
            if bucket is None:
                continue
            bucket.hourly.append((row.ts_utc, round(row.potential_kwh, 4)))
            bucket.unshaded.append((row.ts_utc, round(row.unshaded_kwh, 4)))
            # ``physics_kwh`` is the chain's starting point and the three
            # factors multiply out to ``potential_kwh`` exactly.  The
            # irradiance bias is *not* one of them: it was applied upstream to
            # the irradiance itself and is therefore already inside
            # ``physics_kwh``.  Reported as ``source_bias`` and named that way
            # so nothing downstream is tempted to multiply it in a second time.
            bucket.chain[row.ts_utc] = {
                "source_bias": round(row.bias_factor, 4),
                "shading": round(row.shading_factor, 4),
                "model": round(row.correction, 4),
                "physics_kwh": round(
                    row.unshaded_kwh / row.correction if row.correction else 0.0, 4
                ),
                # Not a fourth factor: heat is already inside ``physics_kwh``.
                # Reported so the chain can show what the cells cost, and the
                # air it was computed from so a hot hour explains itself.
                "thermal": round(row.thermal_factor, 4),
                "cell_temp_c": (
                    round(row.cell_temp_c, 1) if row.cell_temp_c is not None else None
                ),
                "air_temp_c": (
                    round(row.air_temp_c, 1) if row.air_temp_c is not None else None
                ),
                "wind_ms": round(row.wind_ms, 1) if row.wind_ms is not None else None,
            }
            plant_hourly[row.ts_utc] = plant_hourly.get(row.ts_utc, 0.0) + row.potential_kwh
            plant_unshaded[row.ts_utc] = (
                plant_unshaded.get(row.ts_utc, 0.0) + row.unshaded_kwh
            )
            for ts, value in row.fine:
                bucket.fine.append((ts, value))
                plant_fine[ts] = plant_fine.get(ts, 0.0) + value

        for bucket in strings.values():
            bucket.hourly.sort()
            bucket.unshaded.sort()
            bucket.fine.sort()

        # Aggregated only after every string has been computed, so that strings
        # inside one group may have entirely different geometry histories --
        # each was already evaluated against its own.  Strings belonging to no
        # group are in none of these sums, which is why the groups need not add
        # up to the plant and no synthetic "ungrouped" bucket is invented.
        groups: dict[str, GroupForecast] = {}
        ac_totals: dict[int, float] = {}
        has_direct = False
        delivery: dict[str, econ.DeliveryFactor] = {}
        for group in self.plant.groups:
            members = self.plant.strings_in_group(group.group_id)
            if not members:
                continue
            hourly = merge_hourly(
                strings[member.string_id].hourly
                for member in members
                if member.string_id in strings
            )
            # Not through merge_hourly: that rounds, and this series only
            # exists to divide one hour into parts that still add up.
            group_fine: dict[int, float] = {}
            for member in members:
                for ts, value in strings[member.string_id].fine:
                    group_fine[ts] = group_fine.get(ts, 0.0) + value
            # Downstream of everything learned: log_forecast, scoring and
            # censoring all ran on the DC series above.  Static config only
            # (executor context, no hass.states).
            convert = partial(
                convert_group,
                dict(hourly),
                output_path=group.output_path,
                rated_ac_w=group.inverter_max_ac_w,
                inverter_model=group.inverter_model,
                custom_curve=group.custom_curve,
                mppt_efficiency=group.mppt_efficiency,
                charge_efficiency=group.charge_efficiency,
                curves=self.inverter_curves,
                learned=(
                    self.engine.curves.get(f"{group.group_id}|inverter")
                    # Both switches, like every other learned layer: the
                    # plant-wide one exists so a user can see bare physics.
                    if group.curve_learning and self.plant.learning_enabled
                    else None
                ),
            )
            converted = convert(forecast_clipping=group.forecast_clipping)
            factor = self._delivery_factor(group, hourly, convert)
            for member in members:
                delivery[member.string_id] = factor
            if group.output_path == OUTPUT_PATH_DIRECT and converted is not None:
                has_direct = True
                for ts, value in converted.hourly_kwh.items():
                    ac_totals[ts] = ac_totals.get(ts, 0.0) + value
            groups[group.group_id] = GroupForecast(
                group_id=group.group_id,
                name=group.name,
                members=[member.name for member in members],
                hourly=hourly,
                output_path=group.output_path,
                converted=converted,
                fine=sorted(group_fine.items()),
            )

        data = PvStringsData(
            generated_at=now_ts,
            day_start=day_start,
            day_end=day_end,
            tomorrow_start=tomorrow_start,
            tomorrow_end=tomorrow_end,
            day_after_start=day_after_start,
            day_after_end=day_after_end,
            strings=strings,
            groups=groups,
            ac_hourly=sorted(
                (ts, round(value, 4)) for ts, value in ac_totals.items()
            ),
            has_direct_conversion=has_direct,
            unconverted_strings=sorted(
                string.name
                for string in self.plant.strings
                if (found := self.plant.group_of(string.string_id)) is None
                or found.output_path == OUTPUT_PATH_NONE
            ),
            storage_strings=sorted(
                string.name
                for string in self.plant.strings
                if (found := self.plant.group_of(string.string_id)) is not None
                and found.output_path == OUTPUT_PATH_STORAGE
            ),
            plant_hourly=sorted(
                (ts, round(value, 4)) for ts, value in plant_hourly.items()
            ),
            plant_unshaded=sorted(
                (ts, round(value, 4)) for ts, value in plant_unshaded.items()
            ),
            plant_fine=sorted(plant_fine.items()),
            yield_outlook=yield_outlook,
            energy_hourly=metered_hourly(
                {sid: bucket.hourly for sid, bucket in strings.items()},
                {s.string_id: s.curtailment_group_id for s in self.plant.strings},
                {
                    group.group_id: GroupOutput(
                        output_path=group.output_path,
                        ac_hourly=(
                            found.converted.hourly_kwh
                            if (found := groups.get(group.group_id)) is not None
                            and found.converted is not None
                            and group.output_path == OUTPUT_PATH_DIRECT
                            else None
                        ),
                        mppt_efficiency=group.mppt_efficiency,
                    )
                    for group in self.plant.groups
                },
            ),
        )

        for string in self.plant.strings:
            data.produced_today[string.string_id] = self.store.energy_kwh_between(
                day_start, now_ts, string.string_id
            )

        yesterday_start = self._local_midnight(day_start, -1)
        data.produced_yesterday_kwh = self.store.energy_kwh_between(
            yesterday_start, day_start
        )
        data.forecast_yesterday_kwh = self.engine.announced_kwh(
            yesterday_start, day_start
        )

        for days in SCORE_WINDOWS:
            data.scores[days] = self.engine.score(
                now_ts - days * 86400, now_ts, lead_time_h=0.0
            )
            data.scores_day_ahead[days] = self.engine.score_day_ahead(days, now_ts)

        data.savings = self._savings(now, day_start, now_ts, delivery)
        data.amortisation = data.savings.pop("amortisation", None)
        data.scenarios = data.savings.pop("scenarios", {})
        data.string_detail = self._string_detail(day_start, now_ts)
        data.irradiance = self._irradiance_now(now_ts)
        data.outlook = {
            "today": self.store.weather_outlook(
                day_start, day_end, self.plant.forecast_source
            ),
            "tomorrow": self.store.weather_outlook(
                tomorrow_start, tomorrow_end, self.plant.forecast_source
            ),
        }
        data.shading = self._shading_now(now_ts)
        data.sky_map = {
            string.string_id: self.engine.shading.grid(string.string_id)
            for string in self.plant.strings
        }
        data.sky_level = {
            string.string_id: self.engine.shading.level(string.string_id)
            for string in self.plant.strings
        }
        data.sky_method = {
            string.string_id: self.engine.shading.method_of(string.string_id)
            for string in self.plant.strings
        }
        data.model_summary = {
            "log_ratio": self.engine.model.summary(),
            "ghi_bias": self.engine.ghi_bias.summary(),
            "shading": {
                "method": self.engine.shading.method,
                "levels": {
                    string_id: round(value, 3)
                    for string_id, value in sorted(
                        self.engine.shading.levels.items()
                    )
                },
                "strings": self.engine.shading.summary(),
            },
            "observations": self.engine.model.observations_seen,
            # Which buckets the log-ratio keys above are, so a dashboard can
            # lay them out instead of guessing from the names: the scheme and,
            # on hours, each slot's span relative to solar noon and the
            # daypart it was seeded from.
            "daypart_scheme": self.engine.daypart_scheme,
            "daypart_slots": daypart_slot_table(self.engine.daypart_scheme),
            # Learned vs. datasheet side by side: an efficiency deviation is
            # otherwise not diagnosable after the fact.
            "conversion_curves": {
                key: curve.as_dict()
                for key, curve in sorted(self.engine.curves.items())
            },
        }
        return data

    def _shading_now(self, now_ts: int) -> dict[str, Any]:
        """What the sky map is doing to each string at this moment.

        The map's whole point is that it varies with the sun's position, so a
        static table of cells says very little on a dashboard.  One number per
        string, right now, is what tells you whether the tree is in the way --
        and it can be plotted against the day to draw the shadow's edge.
        """
        index = to_index([now_ts])
        position = self.engine.physics.solar_position(index)
        azimuth = float(position["azimuth"].iloc[0])
        elevation = float(position["apparent_elevation"].iloc[0])
        counts = self.store.shading_observations_by_string()
        below_horizon = elevation < NIGHT_ELEVATION_DEG
        # How much of the light is direct decides what a differential map's
        # clear-day loss costs right now -- the forecast scales it the same
        # way.  Measured where the nowcast found the sensor usable, the
        # source's split otherwise; unknown keeps the clear-day loss.
        measured_beam: dict[str, float] = {}
        forecast_beam: dict[str, float] = {}
        if not below_horizon:
            try:
                measured_beam, forecast_beam = self.engine.beam_share_now(now_ts)
            except Exception:  # noqa: BLE001 -- a side figure, never the update
                _LOGGER.exception("pvstrings: beam share for shading-now failed")

        # The map itself is deliberately *not* in here.  These fields change
        # on every update as the sun moves, and Home Assistant deduplicates
        # attribute blobs by hash -- a static grid sitting next to a moving
        # sun position would be written to the recorder again every few
        # minutes.  It lives on its own sensor, which changes only on a refit.
        out: dict[str, Any] = {
            "sun_azimuth": round(azimuth, 1),
            "sun_elevation": round(elevation, 1),
            "strings": {},
        }
        for string in self.plant.strings:
            sid = string.string_id
            found = self.engine.shading.maps.get(sid)
            if sid in measured_beam:
                beam, beam_source = measured_beam[sid], "measured"
            elif sid in forecast_beam:
                beam, beam_source = forecast_beam[sid], "forecast"
            else:
                beam, beam_source = None, None
            clear_day = (
                None
                if below_horizon
                else self.engine.shading.factor(sid, azimuth, elevation, now_ts)
            )
            out["strings"][sid] = {
                "name": string.name,
                # Carried per string rather than in one plant-wide table so a
                # card can show a name instead of a ULID.
                "most_shaded": (found.summary(limit=6)["most_shaded"] if found else []),
                "factor": (
                    None
                    if below_horizon
                    else round(
                        self.engine.shading.factor(
                            sid, azimuth, elevation, now_ts, beam=beam
                        ),
                        3,
                    )
                ),
                # The map's loss on a clear day at this sun position -- what
                # the state was before it knew about clouds, and what a plot
                # over the day needs to draw the shadow's edge.
                "clear_day_factor": None if clear_day is None else round(clear_day, 3),
                "beam_share": None if beam is None else round(beam, 3),
                "beam_source": beam_source,
                # The source's split for the running interval, next to the
                # measured one: the forecast applies this, so a gap between
                # the two explains a gap between sensor and forecast.
                "forecast_beam_share": (
                    None if sid not in forecast_beam else round(forecast_beam[sid], 3)
                ),
                "observations": counts.get(string.string_id, 0),
                "cells": found.observed_cells if found else 0,
                "seasonal_cells": (len(found.seasonal) // 2) if found else 0,
            }
        return out

    def _string_detail(self, day_start: int, now_ts: int) -> dict[str, Any]:
        """Per-string geometry history and today's data quality.

        The geometry history is the one thing a Lovelace card cannot reach on
        its own, and it is exactly what you need when a string starts drifting:
        a tilt that was changed three weeks ago explains a pattern that would
        otherwise look like shading.

        The quality stats cover daylight only.  Averaged over the whole day
        they would grade the source's night-time manners instead: a DTU-style
        source goes unavailable while its microinverter sleeps and started
        every day with a coverage handicap that a Victron, reporting 0 W all
        night, never had.
        """
        # Local noon's UTC date is the calendar day this daylight belongs to;
        # the UTC date of local midnight is yesterday's for any site east of
        # Greenwich.
        window = self.engine.physics.daylight_window_for(day_start + 43200)
        stats_start, stats_end = clamp_to_daylight(day_start, now_ts, window)
        out: dict[str, Any] = {}
        for string in self.plant.strings:
            history = self.store.geometry_history(string.string_id)
            current = self.store.geometry_at(string.string_id, now_ts)
            stats = self.store.interval_stats(string.string_id, stats_start, stats_end)
            group = None
            if string.curtailment_group_id:
                try:
                    group = self.plant.group(string.curtailment_group_id).name
                except KeyError:
                    group = None
            out[string.name] = {
                "string_id": string.string_id,
                "power_entity": string.power_entity,
                "group": group,
                "mount_type": string.mount_type,
                "azimuth": current.azimuth_deg if current else None,
                "tilt": current.tilt_deg if current else None,
                "kwp": current.kwp if current else None,
                "temp_coeff": current.temp_coeff if current else None,
                "geometry_periods": len(history),
                "geometry_history": [
                    {
                        "from": (
                            "Anbeginn"
                            if segment.valid_from_ts_utc == 0
                            else dt_util.as_local(
                                dt_util.utc_from_timestamp(segment.valid_from_ts_utc)
                            ).strftime("%Y-%m-%d %H:%M")
                        ),
                        "azimuth": segment.azimuth_deg,
                        "tilt": segment.tilt_deg,
                        "kwp": segment.kwp,
                        "note": segment.note,
                    }
                    for segment in history
                ],
                "today": stats,
                "produced_today_kwh": round(
                    self.store.energy_kwh_between(day_start, now_ts, string.string_id),
                    3,
                ),
            }
        return out

    def _irradiance_now(self, now_ts: int) -> dict[str, Any]:
        """Forecast, measured and clear-sky irradiance for the running hour.

        Irradiance is the dominant error source -- the physics behind it is
        deterministic -- so the gap between what the source promised and what
        actually arrived is the most informative single number the integration
        can show.  Without a sensor for the forecast side there is nothing to
        plot a pyranometer against.
        """
        hour = floor_hour(now_ts)
        rows = self.store.latest_forecast(hour, hour + HOUR, self.plant.forecast_source)
        # ``is not None``, not truthiness: at night the forecast is a perfectly
        # good 0.0 W/m2, and reading that as "no value" makes the sensor go
        # unknown every evening -- indistinguishable from a broken source.
        forecast = (
            float(rows[0]["ghi_wm2"])
            if rows and rows[0]["ghi_wm2"] is not None
            else None
        )

        measured = None
        actual = self.store.weather_actual_range(hour, hour + HOUR)
        values = [r["ghi_wm2"] for r in actual if r["ghi_wm2"] is not None]
        if values:
            measured = round(sum(values) / len(values), 1)

        from .core.physics import to_index

        index = to_index([hour + HOUR / 2])
        clearsky = round(float(self.physics.clearsky(index)["ghi"].iloc[0]), 1)

        sources = self.plant.weather_sources
        state = self.plant.plant_state
        has_sensor = bool(sources.ghi_entity or sources.illuminance_entity)
        return {
            "forecast_wm2": round(forecast, 1) if forecast is not None else None,
            "measured_wm2": measured,
            "clearsky_wm2": clearsky,
            "clearsky_index": (
                round(measured / clearsky, 3)
                if measured is not None and clearsky > 5
                else None
            ),
            "forecast_error_wm2": (
                round(forecast - measured, 1)
                if forecast is not None and measured is not None
                else None
            ),
            # Which yardstick the bias model is actually learning against.
            # Without a pyranometer it can only compare the source with its own
            # short-horizon run, which is a weaker claim and should say so.
            # Predates the nowcast feature and means something else entirely --
            # see ``nowcast_*`` below for that.
            "truth_source": "measured" if has_sensor and measured is not None else "nowcast",
            **self._nowcast_attributes(),
            # Whether the temperature and wind sensors actually reach the
            # reconstruction of past hours, as the share of today's daylight
            # intervals that carry a station value.  None without a sensor.
            "station_air_share_today": self._station_air_share(now_ts),
            "sensor_check": self._irradiance_verdict(),
            "ghi_entity": sources.ghi_entity,
            "illuminance_entity": sources.illuminance_entity,
            # Reported rather than guessed: Home Assistant never exposes entry
            # options over the API, so a dashboard that hardcoded this list
            # would keep claiming a sensor is in use long after it was removed.
            "sources": {
                label: entity
                for label, entity in (
                    ("Globalstrahlung", sources.ghi_entity),
                    ("Beleuchtungsstärke", sources.illuminance_entity),
                    ("Außentemperatur", sources.temperature_entity),
                    ("Luftfeuchte", sources.humidity_entity),
                    ("Wind", sources.wind_speed_entity),
                    ("Luftdruck", sources.pressure_entity),
                    ("Niederschlag", sources.rain_entity),
                    ("Batterie-SOC", state.battery_soc_entity),
                    ("Batterieleistung", state.battery_power_entity),
                    ("Netzleistung", state.grid_power_entity),
                    ("Hausverbrauch", state.house_load_entity),
                    *(
                        (f"Batterie-SOC {group.name}", group.battery_soc_entity)
                        for group in self.plant.groups
                    ),
                )
                if entity
            },
        }

    # ------------------------------------------------------------------ #
    # is the irradiance sensor telling the truth?
    # ------------------------------------------------------------------ #

    #: Days of recently banked hours the daily top-up tries to complete.  The
    #: archive trails real time by about a week, so yesterday's hours are not
    #: available yet and a window shorter than the lag would never catch
    #: anything.  The back catalogue is the manual service's job, not this
    #: one's: it is the owner who knows whether the sensor stood still.
    REFERENCE_TOP_UP_DAYS = 10

    async def _async_top_up_references(self, now: datetime) -> None:
        """Once a day, fetch what the archive has caught up with.

        Without this the live banking produces hours that never gain a
        reference, so the pairs stay incomplete and the verdict never learns
        anything new -- the owner would have to run the service by hand to
        see a single day's progress.
        """
        day = int(now.timestamp()) // 86400
        if self._shutting_down or self._reference_fill_day == day:
            return
        self._reference_fill_day = day
        if not self.plant.weather_sources.ghi_entity:
            return
        from .backfill import _async_fill_reference

        end = floor_hour(int(now.timestamp()))
        start = end - self.REFERENCE_TOP_UP_DAYS * 86400
        try:
            filled, crossed = await _async_fill_reference(
                self.hass, self, start, end
            )
        except Exception:  # noqa: BLE001 - a diagnosis is not a forecast
            _LOGGER.exception("pvstrings: topping up irradiance references failed")
            return
        if filled or crossed:
            self.invalidate_irradiance_verdict()
            _LOGGER.info(
                "pvstrings: %s: %s reference hours, %s cross-checked",
                self.plant.name,
                filled,
                crossed,
            )

    #: How far back the live banking reaches on each pass.  Two days, so a
    #: restart or a night of downtime does not leave a permanent gap: the
    #: store refuses duplicates, so re-reading them costs one grouped query.
    BANK_LOOKBACK_HOURS = 48

    def _bank_irradiance_hours(self, now_ts: int) -> int:
        """Put the hours that have just closed aside for the sensor check.

        ``floor_hour`` and not ``now``: the running hour is still filling, and
        a half hour's mean is not the hour's.  Re-banking is free -- the store
        never overwrites an hour, so a reference already fetched beside it
        stays put.
        """
        end = floor_hour(now_ts)
        epoch = self.store.get_cursor(CURSOR_IRRADIANCE_EPOCH, default=0)
        # The epoch's own start is the floor, not just the lookback window.
        # Without it, telling the integration "I replaced the sensor" would
        # drag the last two days of the *old* instrument into the new epoch --
        # and a healthy replacement would inherit its predecessor's verdict.
        since = self.store.get_cursor(CURSOR_IRRADIANCE_EPOCH_SINCE, default=0)
        start = max(end - self.BANK_LOOKBACK_HOURS * HOUR, int(since))
        if start >= end:
            return 0
        rows = self.store.measured_ghi_hours(start, end, MIN_SAMPLES_PER_HOUR)
        if not rows:
            return 0
        return self.store.bank_irradiance_hours(
            rows_to_bank(self.physics, rows, epoch, "live")
        )

    def invalidate_irradiance_verdict(self) -> None:
        """Drop the memo so the next update recomputes it.

        Called by the backfill service: it can add months of pairs in one go,
        and without this the card would keep reporting the old answer until
        the hour turned -- right after the one action that was supposed to
        produce a new one.
        """
        self._irradiance_verdict_hour = None

    def _irradiance_verdict(self) -> dict[str, Any]:
        """The sensor's report card, recomputed once an hour.

        Memoised because it reads every banked pair of the epoch and the
        update cycle runs every few minutes, while the answer can only change
        when an hour closes.
        """
        hour = floor_hour(dt_util.utcnow().timestamp())
        if self._irradiance_verdict_hour == hour:
            return self._irradiance_verdict_memo

        sources = self.plant.weather_sources
        if not (sources.ghi_entity or sources.illuminance_entity):
            # Nothing to check, so nothing to say.  Reporting "not enough
            # evidence yet" to a plant that has no instrument reads as a
            # measurement that has not started, when in truth there is
            # nothing to measure -- and it would cost a pass over the pairs
            # every hour to say so.
            self._irradiance_verdict_hour = hour
            self._irradiance_verdict_memo = {"reading": "no irradiance sensor"}
            return self._irradiance_verdict_memo

        epoch = self.store.get_cursor(CURSOR_IRRADIANCE_EPOCH, default=0)
        verdict = assess_irradiance(self.store.irradiance_pairs(epoch))
        payload = verdict.as_dict()
        # What is banked but not yet paired: without it a card that says "not
        # enough evidence yet" cannot distinguish a sensor nobody has run the
        # backfill for from one that has no history at all.
        payload["hours_awaiting_reference"] = len(
            self.store.irradiance_hours_awaiting_reference(epoch, hour, 20000)
        )
        payload["hours_awaiting_cross"] = len(
            self.store.irradiance_hours_awaiting_cross(epoch, hour, 20000)
        )
        # The curve the verdict would justify.  Reported, not applied: what
        # reads it today is a card, and the shadow branch when it exists.
        payload["calibration"] = irradiance_calibration(verdict).as_dict()
        payload["epoch"] = epoch
        payload["epoch_since"] = int(
            self.store.get_cursor(CURSOR_IRRADIANCE_EPOCH_SINCE, default=0)
        )
        self._irradiance_verdict_hour = hour
        self._irradiance_verdict_memo = payload
        return payload

    def _station_air_share(self, now_ts: int) -> dict[str, float | None]:
        """Share of today's daylight intervals carrying a station air value.

        The collector writes temperature and wind, the reconstruction reads
        them back; this is the one number that shows the pipe is open.  Only
        daylight counts, for the same reason the coverage figures clamp to
        it.  None for a quantity with no sensor configured, and before
        sunrise, when there is nothing to have covered yet.
        """
        sources = self.plant.weather_sources
        wanted = {
            "temperature": (sources.temperature_entity, "temp_c"),
            "wind": (sources.wind_speed_entity, "wind_ms"),
        }
        out: dict[str, float | None] = {label: None for label in wanted}
        if not any(entity for entity, _column in wanted.values()):
            return out
        day_start, _day_end = self._local_day_bounds(
            dt_util.utc_from_timestamp(now_ts)
        )
        window = self.physics.daylight_window_for(day_start + 43200)
        start, end = clamp_to_daylight(day_start, now_ts, window)
        expected = (end - start) // INTERVAL_SECONDS
        if expected <= 0:
            return out
        rows = self.store.weather_actual_range(start, end)
        for label, (entity, column) in wanted.items():
            if not entity:
                continue
            have = sum(1 for row in rows if row[column] is not None)
            out[label] = round(min(1.0, have / expected), 3)
        return out

    def _nowcast_attributes(self) -> dict[str, Any]:
        """What the sensor contributed to the remaining forecast, or why nothing.

        A factor of 1.00 and "never ran" look identical from the outside, so the
        reason travels with it.  Kept on this one plant-level sensor and rounded
        on purpose: the forecast sensors now change every cycle rather than only
        when the source updates, and per-interval diagnostics in their large
        ``forecast`` attribute lists would multiply recorder writes.
        """
        state = self.engine.last_nowcast
        if state is None:
            return {
                "nowcast_active": False,
                "nowcast_reason": self.engine.last_nowcast_reason or None,
            }
        return {
            "nowcast_active": True,
            "nowcast_reason": None,
            # Measured clearness index the coming intervals are faded towards.
            "nowcast_kt": round(state.kt, 3),
            # Weight at the very next interval; decays to zero over the reach.
            "nowcast_weight_now": round(state.weight(300.0), 3),
            "nowcast_halflife_min": round(state.halflife_s / 60.0),
            # "calm" carries roughly twice as far as "broken"; an unknown
            # regime is treated as broken rather than guessed generously.
            "nowcast_sky": (
                "unknown"
                if state.spread is None
                else "calm"
                if state.spread <= persistence.SPREAD_SPLIT
                else "broken"
            ),
            "nowcast_spread": (
                None if state.spread is None else round(state.spread, 3)
            ),
            "nowcast_intervals": state.intervals,
            # Damping while the bias model is still thin: below 1.0 the
            # measurement is believed only in part.
            "nowcast_trust": round(state.trust, 3),
        }

    def _delivery_factor(
        self,
        group: CurtailmentGroup,
        hourly: Sequence[tuple[int, float]],
        convert: Any,
    ) -> econ.DeliveryFactor:
        """How much of this group's DC energy arrives where it can be valued.

        The measured rung is the same evidence the curve is fitted on, read as
        one load-weighted ratio.  The curve rung applies the curve to the
        forecast this group just produced, which weights it over the load
        range the group really runs at instead of reading the curve off at
        some nominal point.

        Clipping is deliberately left out of the curve rung.  An inverter that
        clips pulls its own DC input down with it, so the measured DC energy
        this factor multiplies has already lost that energy -- clipping again
        here would subtract it twice.
        """
        if group.output_path == OUTPUT_PATH_STORAGE:
            return econ.delivery_factor(
                group.output_path,
                configured_factor=(group.mppt_efficiency or 1.0)
                * group.charge_efficiency
                * group.discharge_efficiency,
            )
        if group.output_path != OUTPUT_PATH_DIRECT:
            return econ.delivery_factor(group.output_path)

        curve_factor = None
        unclipped = convert(forecast_clipping=False)
        if unclipped is not None and unclipped.curve_source != CURVE_NEUTRAL:
            dc_sum = sum(value for _ts, value in hourly if value > 0)
            if dc_sum > 0:
                curve_factor = sum(unclipped.hourly_kwh.values()) / dc_sum
        return econ.delivery_factor(
            group.output_path,
            measured=self.store.conversion_totals(group.group_id, "inverter"),
            curve_factor=curve_factor,
        )

    def _delivery_summary(
        self,
        delivery: Mapping[str, econ.DeliveryFactor],
        total: econ.Delivery | None,
    ) -> dict[str, Any]:
        """What each group's factor was, and what the plant total rests on."""
        groups: dict[str, Any] = {}
        for group in self.plant.groups:
            members = self.plant.strings_in_group(group.group_id)
            if not members:
                continue
            # Every member of a group shares its factor, so the first one
            # carries it.
            factor = delivery.get(members[0].string_id)
            if factor is None:
                continue
            entry: dict[str, Any] = {
                "factor": factor.factor,
                "basis": factor.basis,
                "path": group.output_path,
            }
            if factor.samples:
                entry["samples"] = factor.samples
            # Visible even when it lost: a group on its curve with an AC
            # sensor wired up is a question, and the refused measurement is
            # the answer.
            if factor.measured_ratio is not None:
                entry["measured_ratio"] = factor.measured_ratio
            if factor.refused is not None:
                entry["measurement_refused"] = factor.refused
            groups[group.name] = entry
        return {
            "groups": groups,
            "by_basis_kwh": total.by_basis if total is not None else {},
            "factor_total": round(total.factor, 4) if total is not None else None,
        }

    def _savings(
        self,
        now: datetime,
        day_start: int,
        now_ts: int,
        delivery: Mapping[str, econ.DeliveryFactor],
    ) -> dict[str, Any]:
        economics = self.plant.economics
        local = dt_util.as_local(now)
        month_start = int(
            local.replace(
                day=1, hour=0, minute=0, second=0, microsecond=0, fold=0
            ).timestamp()
        )
        week_start = self._local_midnight(day_start, -local.weekday())
        year_start = int(
            local.replace(
                month=1, day=1, hour=0, minute=0, second=0, microsecond=0, fold=0
            ).timestamp()
        )
        commissioning = economics.commissioning_date or local.date()
        total_start = int(
            datetime(
                commissioning.year,
                commissioning.month,
                commissioning.day,
                tzinfo=local.tzinfo,
            ).timestamp()
        )

        out: dict[str, Any] = {}
        has_grid = self.plant.plant_state.grid_power_entity is not None
        factor_of = {sid: entry.factor for sid, entry in delivery.items()}
        total_delivery: econ.Delivery | None = None
        total_totals = pricing.PricedTotals()
        priced = False
        for label, start in (
            ("today", day_start),
            ("week", week_start),
            ("month", month_start),
            ("year", year_start),
            ("total", total_start),
        ):
            # Valued on what left the plant, not on what the panels made: the
            # strings are measured on their DC side and the conversion losses
            # are real energy nobody can spend.  The delivery block still needs
            # the per-string split; the money needs the per-hour one, and the
            # two agree by construction (pinned in tests/test_store.py).
            supplied = econ.delivered(
                self.store.energy_kwh_by_string(start, now_ts), delivery
            )
            totals = self.store.priced_totals(start, now_ts, factor_of)
            if not has_grid:
                totals = pricing.without_export(totals)
            result = econ.savings_priced(totals, economics)
            out[label] = {
                "kwh": round(supplied.kwh, 3),
                # The DC side stays alongside it.  "Produced today" is a DC
                # sensor, and a savings figure quietly sitting five percent
                # under it reads as a bug unless both numbers are visible.
                "dc_kwh": round(supplied.dc_kwh, 3),
                "export_kwh": round(result.export_kwh, 3),
                "eur": round(result.saved_eur, 2),
                "eur_per_kwh": round(result.eur_per_kwh, 4),
            }
            # Only when there is something to say.  A plant with no battery and
            # a sane meter never sees either key, and its attributes stay
            # exactly as they were.
            if result.dropped_export_kwh > 0.0005:
                out[label]["export_dropped_kwh"] = round(
                    result.dropped_export_kwh, 3
                )
            if result.hours_priced:
                priced = True
                out[label]["price"] = {
                    "by_basis_kwh": result.by_price_basis_kwh,
                    "hours": result.hours,
                    "hours_recorded": result.hours_priced,
                    "import_per_kwh": (
                        None
                        if result.import_eur_per_kwh is None
                        else round(result.import_eur_per_kwh, 4)
                    ),
                    "export_per_kwh": (
                        None
                        if result.export_eur_per_kwh is None
                        else round(result.export_eur_per_kwh, 4)
                    ),
                }
            if label == "total":
                total_delivery, total_totals = supplied, totals

        out["delivery"] = self._delivery_summary(delivery, total_delivery)
        out["scenarios"] = {
            mode: round(result.saved_eur, 2)
            for mode, result in econ.scenarios_priced(total_totals, economics).items()
        }

        weights = self._weights()
        # Scaled over the period the data actually covers, not over the period
        # since commissioning.  A plant commissioned in May and given this
        # integration in August has four months nobody recorded; dividing one
        # week of savings by a third of a year understates the annual figure so
        # badly that the amortisation lands centuries out -- and, when the rate
        # gets small enough, overflows the date entirely.
        first_ts = self.store.first_hour_ts()
        measured_from = (
            commissioning
            if first_ts is None
            else max(
                commissioning,
                datetime.fromtimestamp(first_ts, tz=local.tzinfo).date(),
            )
        )
        annual = econ.annual_estimate(
            out["total"]["eur"],
            measured_from,
            local.date(),
            weights,
        )
        out["measured_from"] = measured_from.isoformat()
        out["annual_estimate_eur"] = round(annual, 2) if annual is not None else None
        # The estimate scales money by the site's clear-sky seasonality, which
        # assumes a kilowatt-hour is worth the same in December as in June.
        # Under a time-varying tariff it is not, so the figure carries a mark
        # for as long as that matters -- once a full year is on the record the
        # weighting is a no-op and the mark disappears on its own.
        if priced and econ.period_share(measured_from, local.date(), weights) < 1.0:
            out["annual_estimate_caveat"] = "time_of_use"
        out["amortisation"] = econ.amortisation(
            economics.investment_eur,
            out["total"]["eur"],
            annual,
            local.date(),
        )
        return out

    def _weights(self) -> list[float]:
        if self._monthly_weights is None:
            self._monthly_weights = self.engine.monthly_weights()
        return self._monthly_weights

    # ------------------------------------------------------------------ #
    # service entry points
    # ------------------------------------------------------------------ #

    async def async_recalculate(self) -> None:
        await self.async_fetch_weather(force=True)
        await self.async_request_refresh()

    async def async_rebase_shading(
        self,
        string_id: str,
        previous: GeometrySegment,
        until_ts: int,
        trusted: bool = False,
    ) -> dict[str, int]:
        """Carry a string's shading observations over to its corrected plane.

        The alternative to resetting the string: the rows are measurements,
        only their denominator belonged to the wrong geometry.  See
        ``ForecastEngine.rebase_shading``.
        """
        return await self.async_rebase_periods(
            string_id, [(previous, 0, until_ts)], trusted=trusted
        )

    async def async_rebase_periods(
        self,
        string_id: str,
        periods: list[tuple[GeometrySegment, int, int]],
        trusted: bool = False,
    ) -> dict[str, int]:
        """Carry each ``(plane, since, until)`` span over to the current plane.

        One pass and one refit for a whole history that was replaced at once.
        """
        now_ts = int(dt_util.utcnow().timestamp())

        def _rebase() -> dict[str, int]:
            counts = {"updated": 0, "dropped": 0, "kept": 0, "out_of_reach": 0}
            for previous, since_ts, until_ts in periods:
                part = self.engine.rebase_shading(
                    string_id, previous, until_ts, trusted=trusted, since_ts=since_ts
                )
                for key, value in part.items():
                    counts[key] = counts.get(key, 0) + value
            # The form that triggers this shows nothing back; the log is the
            # only place an owner can see whether rows were out of reach.
            _LOGGER.info("pvstrings: %s shading rows rebased: %s", string_id, counts)
            if counts["updated"] or counts["dropped"]:
                # Both branches read the one map, and neither would notice:
                # the refit trigger counts rows, and a rebase moves them
                # without adding any.
                self.engine.fit_shading(now_ts, force=True)
                if self.shadow is not None:
                    self.shadow.fit_shading(now_ts, force=True)
            return counts

        # Under the learn pass's lock: a pass collecting this string's rows
        # at the same moment would write against one plane while this reads
        # against the other.
        async with self.state_lock:
            return await self.hass.async_add_executor_job(_rebase)

    async def async_mark_outage(
        self, string_ids: list[str], start_ts: int, end_ts: int
    ) -> dict[str, int]:
        """Censor a known outage window; see ``ForecastEngine.mark_outage``."""
        now_ts = int(dt_util.utcnow().timestamp())

        def _mark() -> dict[str, int]:
            counts = self.engine.mark_outage(string_ids, start_ts, end_ts)
            _LOGGER.info(
                "pvstrings: outage marked for %s, %s..%s: %s",
                ", ".join(string_ids),
                start_ts,
                end_ts,
                counts,
            )
            if counts["shading_rows_removed"]:
                # Both branches read the one map (see async_rebase_periods).
                self.engine.fit_shading(now_ts, force=True)
                if self.shadow is not None:
                    self.shadow.fit_shading(now_ts, force=True)
            return counts

        # Same lock as the learn pass; the refresh happens outside it.
        async with self.state_lock:
            counts = await self.hass.async_add_executor_job(_mark)
        await self.async_request_refresh()
        return counts

    async def async_reset_learning(self, string_id: str | None = None) -> None:
        """Discard learned corrections -- one string's, or everything.

        The shading map is a learned correction like any other, and it is the
        one the per-string effects are calibrated against.  Clearing the
        effects while leaving the map in place is worse than clearing neither:
        the forecast keeps being multiplied down without the offsetting level
        the model had learned.  It is also the only way back from a backfill
        built on a mis-scaled sensor.

        With ``string_id``: only that string's observations and factors go --
        the repair for one corrected geometry.  Plant-scope factors, ghi_bias
        and the siblings stay; whatever the bad string leaked into the plant
        scope relearns on its own.
        """
        # Under the same lock as the learn pass: a pass that started before
        # this one would otherwise save its old model straight back, and the
        # owner would watch a reset appear not to have worked.
        async with self.state_lock:
            await self._async_reset_learning(string_id)
        # Outside it.  The refresh runs an update cycle, the update cycle
        # takes this same lock for its learn pass, and holding it across the
        # call is a deadlock that no timeout breaks -- the integration simply
        # stops updating.
        await self.async_request_refresh()

    async def _async_reset_learning(self, string_id: str | None) -> None:
        if string_id:
            await self.hass.async_add_executor_job(
                self.store.clear_effects_for_string, string_id
            )
            await self.hass.async_add_executor_job(
                self.store.clear_shading_obs, string_id
            )
            await self.hass.async_add_executor_job(
                self.store.clear_conversion_obs, string_id
            )
            # The pairs are gone; the curve already fitted from them has to
            # go with them, or the next reload brings the poisoned version
            # straight back. Its own scope and its group's.
            group = self.plant.group_of(string_id)
            await self.hass.async_add_executor_job(
                self.store.clear_effects_with_prefix,
                SCOPE_CONVERSION_CURVE,
                [f"{string_id}|"] + ([f"{group.group_id}|"] if group else []),
            )
        else:
            await self.hass.async_add_executor_job(self.store.clear_effects, None)
            await self.hass.async_add_executor_job(self.store.clear_shading_obs)
            # The curves are refitted from these every hour, so leaving them
            # would rebuild what the reset just discarded.
            await self.hass.async_add_executor_job(self.store.clear_conversion_obs)
            # And the trial's archive, because it compares two models that no
            # longer exist.  The pairs behind the curve survive -- those are
            # measurements -- so the branch derives the same curve again and
            # starts gathering afresh, which is what a reset means.
            await self.hass.async_add_executor_job(self.store.clear_experiment_hours)
            await self.hass.async_add_executor_job(
                self.store.clear_calibrated_forecasts
            )
        await self.hass.async_add_executor_job(self.engine.load_models)
        # The calibrated branch too, and not only because its models were
        # deleted with the rest: an engine held in memory would write the
        # state that was just discarded straight back on its next save.  A
        # plant-wide reset also drops the frozen curve, so the branch derives
        # a fresh one from whatever evidence survived -- which is the pairs,
        # since they are measurements and not something learned.
        self.shadow = await self.hass.async_add_executor_job(
            self.build_shadow, int(dt_util.utcnow().timestamp())
        )
