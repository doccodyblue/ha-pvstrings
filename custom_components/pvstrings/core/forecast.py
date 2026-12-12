"""Orchestration: forecast, learning cycle and scoring.

This is where the pieces meet.  The order matters:

1. Physics turns irradiance into a per-string potential.  No training involved.
2. The GHI bias model corrects the *irradiance source* per (local hour, forecast
   horizon) -- a +1 h and a +48 h forecast do not share a bias.
3. The log-ratio model corrects whatever the physics still gets wrong, split
   into a plant-wide part and a per-string part.

The two learned layers are deliberately fed from different comparisons so they
cannot both chase the same signal:

* GHI bias learns from *forecast at horizon h* vs. *what the irradiance turned
  out to be* (a measured pyranometer if the user has one, otherwise the same
  source's newest short-horizon run for that target hour).  It never touches PV
  data, so it works from day one on a site with no history.
* The log-ratio model learns from *measured PV* vs. *physics driven by the best
  available irradiance*, i.e. at horizon ~0.  It therefore sees model error, not
  forecast error.
"""

from __future__ import annotations

import logging
import math
import zlib
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone, tzinfo
from typing import Any, Iterable, Mapping, Sequence

import numpy as np
import pandas as pd

from . import conversion
from . import curtailment as curt
from . import curve_learning
from . import persistence
from .curve_learning import LearnedCurve
from .aggregate import hourly_from_5min, interval_mid
from .config import INTERVAL_SECONDS, GeometrySegment, PlantConfig, StringConfig
from .learning import (
    SCOPE_CONVERSION_CURVE,
    SCOPE_CONVERSION_SOURCE,
    SCOPE_PLANT,
    SCOPE_STRING,
    SCOPE_STRING_DAYPART,
    GhiBiasModel,
    bias_weight,
    LogRatioModel,
    Observation,
    CURSOR_DAYPART_SCHEME,
    SEED_REF_SUFFIX,
    DAYPART_SCHEME_COARSE,
    DAYPART_SCHEME_HOURLY,
    horizon_bucket,
    part_for,
    coarse_of,
    DAYPARTS,
    HOUR_SLOTS,
    weather_class,
)
from .physics import PhysicsEngine, to_index
from .plausibility import (
    Plane,
    exceeds_ceiling,
    judgement_floor,
    plant_ceiling_w,
)
from .irradiance_check import Calibration
from .shading import METHOD_DIFFERENTIAL, ShadingModel
from .quality import (
    QUALITY_MISSING,
    QUALITY_NIGHT,
    VALUE_LOWER_BOUND,
    VALUE_MEASURED,
    assess,
)
from .store import Store

_LOGGER = logging.getLogger(__name__)

HOUR = 3600
INTERVALS_PER_HOUR = HOUR // INTERVAL_SECONDS

#: Cursor names in ``learning_cursor``.
CURSOR_HOURLY = "hourly_materialised"
CURSOR_LEARN = "model_learned"
#: Marks that the one-off backfill of the irradiance bias has run.  The key
#: carries a version: the first pass under the old key was computed but never
#: written -- ``learn`` returns before its save when no hour has closed --
#: so a plant that ran it still needs it.
CURSOR_BIAS = "ghi_bias_backfilled_v2"
#: One pass over hours learned before the outage check existed.
CURSOR_OUTAGE = "outage_rescanned_v1"
OUTAGE_RESCAN_DAYS = 7

#: How far back that backfill reaches.  The issues live exactly this long
#: (the score window plus a few days), so it costs one pass over rows that
#: are on disk regardless.
BIAS_BACKFILL_DAYS = 35

#: A forecast issued at most this far ahead of the target hour counts as the
#: "nowcast" -- our best guess at what the irradiance actually was.
NOWCAST_MAX_HORIZON_H = 2

#: Station air temperature and wind are believed inside these bounds only.
#: The collector has already normalised the units, so a value outside is a
#: sensor fault -- a vane reporting -1 m/s, a probe stuck at 85 degC -- and
#: not a unit slip.  Dropped rather than clamped: the forecast is a
#: serviceable second-best, a clamped fault is not.
MEASURED_TEMP_RANGE_C = (-40.0, 60.0)
MEASURED_WIND_RANGE_MS = (0.0, 60.0)

#: Local hour whose forecast counts as "what we said the day before".  Day-ahead
#: quality is scored against the run that stood at this time on the previous
#: day, not against a rolling lead: a rolling one draws each hour of a day from
#: a different model run, and corresponds to no moment at which anybody ever
#: looked at the forecast.  Eighteen hundred is after the day's production is
#: settled and before the evening's decisions.
DAY_AHEAD_ISSUE_HOUR_LOCAL = 18

#: Day-ahead accuracy is withheld until this many complete days are in it.  One
#: day of history yields a confident-looking percentage that describes the
#: weather of a single day, which is worse than admitting we do not know yet.
MIN_SCORED_DAYS = 3

#: Shading observations are only collected above this elevation.  Below it
#: the ratio carries more of the model's own low-sun uncertainty -- but that
#: is also where the horizon lives.  At eight degrees the first hour after
#: sunrise was never observed: a hedge, a shed or a neighbour's roof that
#: takes the low sun was invisible to the map by construction, and the
#: forecast for that hour stayed unshaded every single day.  Three degrees
#: keeps the sun out of the refraction band and leaves the noise to the beam
#: weight and the per-cell observation floor.
SHADING_MIN_ELEVATION_DEG = 3.0

#: The collector's floor on an interval's coverage.  Rows below it in the
#: table are the hourly backfill's (``BACKFILL_WEIGHT``), which is how a
#: rebase tells the two apart.
SHADING_MIN_COVERAGE = 0.8

#: Five, not two: a string whose physics runs at two thirds meets genuine
#: cloud enhancement well above 2.0, and clipping those moments would bias
#: the joint fit's moment term low.  Truly broken sensors land orders of
#: magnitude out, not here.
SHADING_MAX_RATIO = 5.0

#: Below this the two planes explain the rows equally well and the difference
#: is arithmetic.  Summed log-ratios: a single degree of azimuth over one
#: morning is several orders of magnitude above it.
SHADING_REBASE_MIN_VOTE = 1e-6

#: A rebase walks the raw history in pieces so one pvlib pass never holds
#: more than a week of five-minute intervals.
SHADING_REBASE_CHUNK_DAYS = 7

#: How much the pile of shading observations must grow before the sky map is
#: worth rebuilding.  Proportional on purpose: a two-day-old map gains half
#: its size in a morning and should follow immediately, while a mature one is
#: barely moved by the same morning and can wait for the daily refit.
SHADING_REFIT_GROWTH = 1.10

#: ...but never for a handful of rows, or a quiet winter afternoon would
#: rebuild the map every hour on a plant that has almost nothing in it.
SHADING_REFIT_MIN_NEW = 24

#: An hour needs this much of its irradiance grid present before the ceiling
#: may judge it.  The ceiling is a mean over the intervals the sensor reported,
#: while the energy it is compared against covers the whole hour -- so a sensor
#: that drops out over the bright half of an hour produces a ceiling built from
#: the dim half and convicts itself.
GHI_HOUR_MIN_COVERAGE = 0.8

METHOD_PHYSICS = "physics"
METHOD_CORRECTED = "physics+learned"


def _hour_mean(frame: pd.DataFrame, hour: int, column: str) -> float | None:
    """One cell of an hourly-mean frame, or None where the hour has no rows."""
    if hour not in frame.index:
        return None
    value = frame.at[hour, column]
    return float(value) if np.isfinite(value) else None


@dataclass(frozen=True, slots=True)
class HourForecast:
    """One forecast hour of one string."""

    ts_utc: int
    string_id: str
    potential_kwh: float
    physics_kwh: float
    #: What the physics would have said with the sky map switched off.  Kept
    #: so a dashboard can show how much of the gap to reality the map already
    #: explains -- the difference between the two curves is the shadow.
    unshaded_kwh: float
    weather: str
    part: str
    method: str
    correction: float
    #: The two corrections that happen before the log-ratio one, kept so a
    #: dashboard can show the chain instead of only its result: what the
    #: irradiance source was trusted at, and what the sky map took away.
    bias_factor: float = 1.0
    shading_factor: float = 1.0
    #: Physics over the same physics with the cells held at 25 degC: what heat
    #: did to the hour.  Below one on a hot still afternoon, above one on a
    #: cold morning.  Not a correction -- it is already inside
    #: ``physics_kwh`` -- reported so the chain can show it instead of
    #: hiding it there.
    thermal_factor: float = 1.0
    #: Irradiance-weighted mean cell temperature of the hour; None when no
    #: light reached the plane.
    cell_temp_c: float | None = None
    #: The air the cell temperature was computed from, as hourly means.
    air_temp_c: float | None = None
    wind_ms: float | None = None
    #: ``(interval_start, kWh)`` for this hour, filled only for the hours the
    #: caller asked for.  It sums to ``potential_kwh``: the same correction is
    #: applied to both, so a "how much of this hour is left" split cannot
    #: disagree with the hour it splits.  Never logged or scored -- the
    #: forecast record stays hourly.
    fine: tuple[tuple[int, float], ...] = ()

    def as_log_row(
        self,
        issued_at_utc: int,
        baseline_kwh: float | None = None,
        calibrated_kwh: float | None = None,
    ) -> tuple[Any, ...]:
        return (
            issued_at_utc,
            self.ts_utc,
            self.string_id,
            round(self.potential_kwh, 5),
            self.method,
            None if baseline_kwh is None else round(baseline_kwh, 5),
            round(self.unshaded_kwh, 5),
            None if calibrated_kwh is None else round(calibrated_kwh, 5),
        )


#: An hour counts towards the attribution only if the irradiance sensor really
#: covered it.  ``_actual_conditions`` falls back to the shortest-horizon
#: forecast run where the measurement is missing -- right for learning, useless
#: here, because it would compare a forecast against itself and report a source
#: error of zero.
CHAIN_MIN_MEASURED_SHARE = 0.8

#: The split waits for the same number of complete days the scores do.  Days
#: rather than rows, because a row is one string-hour: on a five-string plant
#: an hour-based gate would open after a single afternoon, and the first
#: figure a new installation ever saw would be one bad day's weather.

#: Why the split cannot be shown.  Both are ordinary states, not failures, and
#: saying which one applies is the difference between an empty tile and an
#: answer.
REASON_NO_IRRADIANCE_SENSOR = "no_irradiance_sensor"
REASON_COLLECTING = "collecting"


@dataclass(slots=True)
class _Attribution:
    """Sums behind the split of one score into source and chain.

    Accumulated per **day**, because that is the granularity ``wmape`` is
    published at, and a split has to be on the same scale as the number it
    splits.  Summing hourly absolute errors instead gives figures two to three
    times larger -- an hour early and an hour late cancel in a day and cannot
    cancel in an hour -- which read as a far worse plant next to the accuracy
    sensors rather than as an explanation of them.
    """

    #: ``day -> [forecast, chain, actual]`` over the hours all three cover.
    daily: dict[str, list[float]] = field(default_factory=dict)
    hours: int = 0

    def add(self, day: str, predicted: float, chain: float, actual: float) -> None:
        bucket = self.daily.setdefault(day, [0.0, 0.0, 0.0])
        bucket[0] += predicted
        bucket[1] += chain
        bucket[2] += actual
        self.hours += 1


def _hourly_profile(tally: "_ScoreTally") -> list[dict[str, Any]]:
    """The same scored pairs, folded by local hour of day instead of by day.

    Plant-wide sums over every day in the window, so a reader can see whether
    the morning runs hot and the afternoon cold -- the shape a daily WMAPE
    hides completely, and the one that decides how much margin a
    "charge before 11:00" automation needs.  Not gated on the day count: the
    ``days`` field says how thin the basis is, and thin is what a fresh
    install has to work with.  Hours without a scored pair are left out
    rather than published as zero.
    """
    return _profile_rows(tally.hourly)


def _hourly_profile_by_string(tally: "_ScoreTally") -> dict[str, list[dict[str, Any]]]:
    """The same fold per string, keyed by string_id.

    Errors of opposite sign cancel in the plant sum -- one string shaded in
    the morning, another facing east -- and only show here.  Same pairs as
    the plant profile, so per hour the strings add up to it.
    """
    return {
        string_id: _profile_rows(hours)
        for string_id, hours in sorted(tally.hourly_by_string.items())
    }


def _profile_rows(hours: Mapping[int, list[Any]]) -> list[dict[str, Any]]:
    return [
        {
            "hour": hour,
            "forecast_kwh": round(values[0], 3),
            "actual_kwh": round(values[1], 3),
            "days": len(values[2]),
        }
        for hour, values in sorted(hours.items())
    ]


def _day_ahead_history(
    tally: "_ScoreTally",
    running: tuple[str, dict[str, float]] | None = None,
) -> dict[str, Any]:
    """Day by day, what was announced the evening before and what came.

    Published because the numbers exist here first-hand.  A dashboard would
    otherwise have to reconstruct them from recorder statistics of a forecast
    entity -- which only ever worked as a side effect of a ``state_class``
    those sensors should not carry, and broke silently for anyone whose
    recorder excludes them.

    Same pairing as the score above: hours without a measurement or without a
    forecast are left out, so a day here is directly comparable to the
    accuracy figures and to ``deviation_yesterday``, not to the day total the
    forecast entity showed at the time.
    """

    def series(daily: Mapping[str, list[float]]) -> list[list[Any]]:
        return [
            [day, round(values[0], 3), round(values[1], 3)]
            for day, values in sorted(daily.items())
        ]

    plant = series(tally.daily_all)
    # Keyed by string_id rather than name: names are editable, and
    # ``strings_detail`` carries the mapping for anything that needs one.
    strings = {
        string_id: series(daily)
        for string_id, daily in sorted(tally.daily_by_string.items())
    }
    if running is not None:
        # The running day, with a null actual.  It is kept out of every score
        # -- half a measured day against a whole day's forecast is a clock
        # reading, not an error -- but it is the number a reader looks for in
        # the morning, and leaving the row out entirely reads as "nothing was
        # announced" rather than "the day is not over".
        day, sums = running
        plant.append([day, round(sum(sums.values()), 3), None])
        for string_id, value in sorted(sums.items()):
            strings.setdefault(string_id, []).append([day, round(value, 3), None])
    return {"plant": plant, "strings": strings}


@dataclass(slots=True)
class _ScoreTally:
    """Paired hours behind one score, accumulated across any number of queries.

    A rolling-lead score fills this from a single query; a day-ahead score fills
    it one local day at a time, because each day has its own issue cut-off.
    Both then hand the identical structure to the same metrics function, so the
    two figures stay comparable.
    """

    uncensored: list[tuple[float, float]] = field(default_factory=list)
    every: list[tuple[float, float]] = field(default_factory=list)
    daily_uncensored: dict[str, list[float]] = field(default_factory=dict)
    daily_all: dict[str, list[float]] = field(default_factory=dict)
    #: ``string_id -> day -> [predicted, actual]``, filled only where a caller
    #: asks for it.  The day-ahead score publishes its days; the rolling one
    #: has no reader for them.
    daily_by_string: dict[str, dict[str, list[float]]] = field(default_factory=dict)
    #: ``local hour -> [predicted, actual, {days}]``, plant-wide.  Where in
    #: the day the error sits, which no daily figure can say and which is the
    #: question behind "how much margin do I need before 11:00".
    hourly: dict[int, list[Any]] = field(default_factory=dict)
    #: ``string_id -> local hour -> [predicted, actual, {days}]``; per hour the
    #: strings add up to ``hourly``.
    hourly_by_string: dict[str, dict[int, list[Any]]] = field(default_factory=dict)
    #: The same hours again, split into what the irradiance input cost and
    #: what the chain did with it.  Only hours the sensor covered enter here,
    #: so it is a subset of the score above and never replaces it.
    attribution: _Attribution = field(default_factory=lambda: _Attribution())


@dataclass(slots=True)
class LearnStats:
    hours_materialised: int = 0
    observations_used: int = 0
    observations_skipped: int = 0
    bias_observations: int = 0
    #: Observations recovered by the one-off backfill of the bias model.
    bias_backfilled: int = 0
    shading_observations: int = 0
    ghi_hours_rejected: int = 0
    censored_hours: int = 0
    reconstructed_intervals: int = 0
    #: Conversion curves whose evidence has moved at least one point.
    curves_learned: int = 0
    #: Hours the chain was re-run for against the measured irradiance.  Zero
    #: on every plant without an irradiance sensor, which is not a fault.
    chain_hours: int = 0
    #: Why observations were skipped.  A bare count says an hour was not used
    #: and leaves you guessing which of four quite different reasons applied --
    #: which is exactly how a plant can sit at zero learned observations for
    #: days with nothing to point at.
    skipped: dict[str, int] = field(default_factory=dict)

    def skip(self, reason: str) -> None:
        self.observations_skipped += 1
        self.skipped[reason] = self.skipped.get(reason, 0) + 1

    def as_dict(self) -> dict[str, Any]:
        return {
            "hours_materialised": self.hours_materialised,
            "observations_used": self.observations_used,
            "observations_skipped": self.observations_skipped,
            "bias_observations": self.bias_observations,
            "shading_observations": self.shading_observations,
            "ghi_hours_rejected": self.ghi_hours_rejected,
            "censored_hours": self.censored_hours,
            "reconstructed_intervals": self.reconstructed_intervals,
            "skipped_because": dict(sorted(self.skipped.items())),
        }


def is_uncensored(value_kind: str | None, curtailed_fraction: float | None) -> bool:
    """The one rule that decides whether an hour describes model quality.

    Shared by the score and by everything that republishes scored hours, so a
    dashboard's "censored" flag cannot drift from what the accuracy figures
    actually left out.
    """
    return value_kind == VALUE_MEASURED and not curtailed_fraction


def floor_hour(ts_utc: float) -> int:
    return int(ts_utc // HOUR * HOUR)


def local_midnight(ts_utc: int, days: int, tz: tzinfo) -> int:
    """Local midnight ``days`` from the one that ``ts_utc`` falls in.

    Not ``ts_utc + days * 86400``: two days a year are 23 or 25 hours long, and
    on those the fixed arithmetic lands an hour off local midnight -- so
    "yesterday" starts at 01:00 and a day's energy is summed over the wrong
    window.  Adding a ``timedelta`` of days to an aware datetime walks the
    calendar first and resolves the offset afterwards, which is the whole
    difference.
    """
    local = datetime.fromtimestamp(ts_utc, tz=tz)
    # ``fold=0`` for the zones that turn the clock back over midnight, where
    # there are two local midnights and ``replace`` would carry the fold of
    # whatever moment it was handed.  Belt and braces: adding a timedelta
    # below resets the fold anyway, so this only matters if that ever stops
    # being an addition.
    midnight = local.replace(hour=0, minute=0, second=0, microsecond=0, fold=0)
    return int((midnight + timedelta(days=days)).timestamp())


class ForecastEngine:
    """Stateful orchestrator.  One instance per config entry."""

    def __init__(
        self,
        plant: PlantConfig,
        store: Store,
        physics: PhysicsEngine | None = None,
        *,
        variant: str = "",
        calibration: Calibration | None = None,
        shadow: bool = False,
    ) -> None:
        #: Empty for the branch whose forecast is published, a short name for
        #: any branch running beside it.  Everything this engine learns is
        #: stored under a scope carrying the name, so two branches share one
        #: database without ever seeing each other's models.
        self.variant = variant
        #: A shadow branch reads the same data and learns its own models, but
        #: writes nothing the other branch also writes.  The list of what that
        #: means is in ``learn`` and at each write site; the rule is that
        #: anything describing *what happened* belongs to the live branch, and
        #: only what a branch *concluded* is its own.
        self.shadow = shadow
        #: What to multiply the sensor's readings by, or ``None`` to believe
        #: them.  Frozen for the life of the engine: a curve that moved would
        #: leave observations learned under two different meanings of the same
        #: number in one model.
        self.calibration = calibration
        self.plant = plant
        self.store = store
        self.physics = physics or PhysicsEngine(
            latitude=plant.latitude,
            longitude=plant.longitude,
            elevation_m=plant.elevation_m,
            albedo=plant.albedo,
            transposition_model=plant.transposition_model,
            time_zone=plant.time_zone,
        )
        self.model = LogRatioModel()
        #: Which buckets ``self.model`` is keyed on.  Settled by
        #: ``load_models``; hourly unless a branch still holds daypart state
        #: it has not moved yet.
        self.daypart_scheme = DAYPART_SCHEME_HOURLY
        self.ghi_bias = GhiBiasModel()
        self.shading = ShadingModel()
        self._tz = self.physics.tz
        self._monthly_weights: list[float] | None = None
        #: Memoised result of the irradiance plausibility check.  One learn
        #: cycle asks for the measured GHI three times over the same window;
        #: the check is not free and must not be counted three times either.
        self._implausible_key: tuple[int, int, str] | None = None
        self._implausible_hours: frozenset[int] = frozenset()
        self._shading_fitted_day: int | None = None
        self._shading_fitted_counts: dict[str, int] = {}
        #: Datasheet curves, injected by the integration layer (file I/O).
        self.inverter_curves: dict[str, tuple[tuple[float, float], ...]] = {}
        #: Learned conversion curves, keyed ``scope_id|stage``.
        self.curves: dict[str, LearnedCurve] = {}
        #: What the last forecast run read off the irradiance sensor, and why
        #: it read nothing when it did not.  Diagnostics only.
        self.last_nowcast: persistence.SkyState | None = None
        self.last_nowcast_reason: str = persistence.REASON_NO_SOURCE
        #: Hours this branch judged curtailed on its last learn pass, and the
        #: hours *either* branch judged so.  They differ because the verdict
        #: is computed from irradiance, and the two branches disagree about
        #: that; learning on the union keeps the comparison on one set of
        #: hours instead of measuring who compensates the other's mistake.
        self.last_window: tuple[int, int] | None = None
        #: Whether a calibrated branch is running beside this one, and its
        #: hours therefore worth keeping past the compaction.  Set by the
        #: coordinator, because only it knows.
        self.trial_archive = False
        #: Which curve the branch beside this one is reading with, so the
        #: archive can say which experiment a row belongs to.
        self.trial_curve: str | None = None
        self.own_censored: set[tuple[int, str]] = set()
        #: Dead intervals per string from the last ``evaluate_curtailment``.
        self.last_outages: dict[str, set[int]] = {}
        self.censored_hours: set[tuple[int, str]] = set()

    # ------------------------------------------------------------------ #
    # model state
    # ------------------------------------------------------------------ #

    def _ns(self, name: str) -> str:
        """This branch's name for a scope, a source or a cursor.

        The live branch keeps the bare names, so an existing database needs no
        migration and a branch that is switched off leaves nothing behind that
        the other has to skip over.
        """
        return f"{name}#{self.variant}" if self.variant else name

    def load_models(self) -> None:
        self.model = LogRatioModel.from_rows(
            plant=self.store.load_effects(self._ns(SCOPE_PLANT)),
            string=self.store.load_effects(self._ns(SCOPE_STRING)),
            string_daypart=self.store.load_effects(self._ns(SCOPE_STRING_DAYPART)),
        )
        self._move_to_hours()
        self.ghi_bias = GhiBiasModel.from_rows(
            self.store.load_ghi_bias(self._ns(self.plant.forecast_source))
        )
        self.curves = curve_learning.from_rows(
            self.store.load_effects(SCOPE_CONVERSION_CURVE),
            self._curve_priors(),
            {
                f"{group.group_id}|inverter": group.curve_max_deviation_pp
                for group in self.plant.groups
            },
            min_samples={
                f"{group.group_id}|inverter": group.curve_min_samples
                for group in self.plant.groups
            },
        )
        self.fit_shading(force=True)

    def invalidate_changed_conversion_sources(self, now_ts: int) -> list[str]:
        """Drop pairs that were measured against a different entity.

        Point a group at another AC meter and its stored pairs stop being
        comparable -- they answer a question about the old sensor.  Mixed
        into a fit they would drag every support point towards whatever
        that sensor said, permanently, since evidence ages over a year.

        Returns the groups whose history was discarded.
        """
        stored = self.store.load_effects(SCOPE_CONVERSION_SOURCE)
        current: dict[str, tuple[float, float]] = {}
        dropped: list[str] = []
        for group in self.plant.groups:
            if not group.ac_power_entity:
                continue
            fingerprint = float(
                zlib.crc32(group.ac_power_entity.encode("utf-8"))
            )
            current[group.group_id] = (fingerprint, 0.0)
            known = stored.get(group.group_id)
            if known is not None and known[0] != fingerprint:
                self.store.clear_conversion_obs(group.group_id)
                self.store.clear_effects_with_prefix(
                    SCOPE_CONVERSION_CURVE, [f"{group.group_id}|"]
                )
                dropped.append(group.group_id)
        if current != stored:
            self.store.replace_effects(
                SCOPE_CONVERSION_SOURCE, current, now_ts
            )
        return dropped

    def _curve_priors(self) -> dict[str, tuple[tuple[float, float], ...]]:
        """The configured curve per learnable scope, before any learning.

        Honours the plant-wide switch as well as the per-group one: "apply
        learned correction" off means every learned layer is off, which is
        what makes a clean physics-only comparison possible.
        """
        if not self.plant.learning_enabled:
            return {}
        out: dict[str, tuple[tuple[float, float], ...]] = {}
        for group in self.plant.groups:
            if group.output_path != "direct" or not group.curve_learning:
                continue
            curve, _source = conversion.configured_curve(
                group.inverter_model, group.custom_curve, self.inverter_curves
            )
            if curve:
                out[f"{group.group_id}|inverter"] = tuple(curve)
        return out

    def fit_curves(self, now_ts: float) -> int:
        """Correct the configured curves with the measured pairs.

        Only groups whose owner switched learning on, and only the inverter
        stage: the MPPT pairs keep accumulating, but that stage still runs
        on a flat factor and turning it into a curve is its own change.
        """
        if not self.plant.learning_enabled:
            # Leave both memory and storage as they are: switching the
            # correction off is not a reset.
            return 0
        priors = self._curve_priors()
        if not priors:
            self.curves = {}
            return 0
        fitted: dict[str, LearnedCurve] = {}
        for group in self.plant.groups:
            key = f"{group.group_id}|inverter"
            prior = priors.get(key)
            if prior is None or not group.inverter_max_ac_w:
                continue
            pairs = [
                (ts, in_w, out_w, coverage)
                for ts, _scope, stage, in_w, out_w, coverage, _c in
                self.store.conversion_rows(scope_id=group.group_id)
                # The table models the stage on purpose; a group id and a
                # string id could collide outside HA's ULID subentries.
                if stage == "inverter"
            ]
            fitted[key] = curve_learning.fit_curve(
                pairs,
                prior,
                reference_w=float(group.inverter_max_ac_w),
                now_ts=now_ts,
                max_deviation_pp=group.curve_max_deviation_pp,
                min_samples=group.curve_min_samples,
            )
        self.curves = fitted
        return sum(1 for curve in fitted.values() if curve.any_learned)

    def fit_shading(self, now_ts: float | None = None, force: bool = False) -> None:
        """Rebuild the sky maps from the raw observations.

        Refitted rather than stored: the observations are the durable thing,
        and a map derived from them can be re-cut at a different resolution
        later without a migration.  A few tens of thousands of rows group in
        milliseconds, which is nothing next to the pvlib pass it feeds.

        Refitted when the evidence has actually moved, not on a schedule.

        The cost of a refit scales with the size of the table, and in steady
        state that is one row per five-minute interval per string across the
        retention window -- hundreds of thousands of rows.  Doing it every
        daylight hour would be a visible load on a small host.  But a fixed
        daily cadence is wrong at the other end of the plant's life: a map two
        days old grows by half its size in a morning, and holding that back
        until tomorrow means a whole day of sun corrects nothing.

        Tying the trigger to *proportional* growth handles both without a
        special case.  A young map refits several times a day because a
        morning is a large fraction of what it knows; a mature one falls back
        to the daily floor because the same morning barely moves the total.
        """
        day = None if now_ts is None else int(now_ts // 86400)
        counts = self.store.shading_observations_by_string()
        fresh_day = day is None or day != self._shading_fitted_day
        # Per string, because the maps are per string.  A plant-wide total
        # would let one long-established string hold back a new or repaired
        # one: sixty fresh rows against a sibling's three thousand is not ten
        # percent of anything, and that string's map would sit idle for a day
        # while the sun crossed the sky it needs to see.
        grown = any(
            count >= self._shading_fitted_counts.get(string_id, 0)
            * SHADING_REFIT_GROWTH
            and count - self._shading_fitted_counts.get(string_id, 0)
            >= SHADING_REFIT_MIN_NEW
            for string_id, count in counts.items()
        )
        if not (force or fresh_day or grown):
            return
        self.shading = ShadingModel.fit(
            self.store.shading_rows_by_string(), now_ts=now_ts
        )
        self._shading_fitted_day = day
        self._shading_fitted_counts = dict(counts)

    def _move_to_hours(self) -> None:
        """Seed this branch's one-hour slots from its dayparts.

        Additive: missing slots are written, and the daypart rows stay in the
        same scope, frozen -- the hourly model never matches or writes them --
        so a version that still works on dayparts, installed over this one,
        finds exactly the model it left and carries on.

        Each new slot starts with the value and evidence of its daypart
        (``LogRatioModel.with_hour_slots``), so no forecast changes until a
        slot learns something of its own.  Slots the sun never reaches at the
        plant are not seeded at all.

        Coming back after such a downgrade: every seeding records the daypart
        rows it seeded from, in a scope of its own (``SEED_REF_SUFFIX``) that a
        daypart version neither knows nor touches.  A daypart row that no
        longer matches its record was learned on in between; its slots are
        seeded again from it, so the forecast carries on from the newest
        state.  A row that merely got written back unchanged keeps its slots,
        whatever the clock said.

        The rows, the records and the scheme stamp go in one transaction.  If
        that fails the branch stays on dayparts for this run and says so,
        rather than failing the setup or forecasting on half a migration.
        """
        scopes = (SCOPE_PLANT, SCOPE_STRING_DAYPART)
        refs = {
            scope: self.store.load_effects(self._ns(scope) + SEED_REF_SUFFIX)
            for scope in scopes
        }
        stale: set[str] = set()
        for scope in scopes:
            rows = getattr(self.model, scope)
            for key, effect in list(rows.items()):
                head, _, part = key.rpartition("|")
                if part not in DAYPARTS:
                    continue
                recorded = refs[scope].get(key)
                if recorded is None or recorded == effect.as_tuple():
                    continue
                for slot in HOUR_SLOTS:
                    if coarse_of(slot) == part and f"{head}|{slot}" in rows:
                        del rows[f"{head}|{slot}"]
                        stale.add(key)
        seeded = self.model.with_hour_slots(self._reachable_slots())
        writes: dict[str, dict[str, tuple[float, float]]] = {}
        for scope in scopes:
            stored = self.store.load_effects(self._ns(scope))
            writes[self._ns(scope)] = {
                key: row
                for key, row in seeded.to_rows(scope).items()
                if key.rpartition("|")[2] in HOUR_SLOTS and stored.get(key) != row
            }
            current = {
                key: row
                for key, row in self.model.to_rows(scope).items()
                if key.rpartition("|")[2] in DAYPARTS
            }
            if current != refs[scope]:
                writes[self._ns(scope) + SEED_REF_SUFFIX] = current
        cursor = self._ns(CURSOR_DAYPART_SCHEME)
        stamped = self.store.get_cursor(cursor, default=DAYPART_SCHEME_COARSE)
        # A record that has to become empty still has to be written: an
        # empty entry for a record scope means "replace with nothing".
        pending = any(
            rows or name.endswith(SEED_REF_SUFFIX) for name, rows in writes.items()
        )
        if stamped < DAYPART_SCHEME_HOURLY or pending:
            try:
                self.store.seed_effects(
                    writes,
                    cursor=cursor,
                    scheme=DAYPART_SCHEME_HOURLY,
                    now_ts=int(datetime.now(tz=timezone.utc).timestamp()),
                    replace=frozenset(
                        name for name in writes if name.endswith(SEED_REF_SUFFIX)
                    ),
                )
            except Exception:  # noqa: BLE001 - stay on the old scheme, never half-way
                _LOGGER.exception(
                    "pvstrings: %s: could not move learned factors to hours;"
                    " staying on dayparts for now",
                    self.plant.name,
                )
                self.model = LogRatioModel.from_rows(
                    plant=self.store.load_effects(self._ns(SCOPE_PLANT)),
                    string=self.store.load_effects(self._ns(SCOPE_STRING)),
                    string_daypart=self.store.load_effects(
                        self._ns(SCOPE_STRING_DAYPART)
                    ),
                )
                self.daypart_scheme = DAYPART_SCHEME_COARSE
                return
            seeded_slots = sum(
                len(rows) for name, rows in writes.items() if not name.endswith(SEED_REF_SUFFIX)
            )
            if seeded_slots:
                _LOGGER.info(
                    "pvstrings: %s%s: seeded %d hourly buckets from dayparts%s;"
                    " daypart factors kept unchanged beside them",
                    self.plant.name,
                    f" [{self.variant}]" if self.variant else "",
                    seeded_slots,
                    f" (again for {len(stale)} learned on by an older version)"
                    if stale
                    else "",
                )
        self.model = seeded
        self.daypart_scheme = DAYPART_SCHEME_HOURLY

    def _reachable_slots(self) -> tuple[str, ...]:
        """The hourly slots the sun can occupy at this latitude, with a margin.

        Longest day of the year from the sunrise equation at the solstice
        declination, plus an hour either side for refraction, elevation and
        the width of a slot.  Beyond the polar circles that is every slot.
        """
        phi = math.radians(self.plant.latitude)
        decl = math.radians(23.44)
        cos_h0 = -math.tan(abs(phi)) * math.tan(decl)
        if cos_h0 <= -1.0:
            half_day = 12.0
        else:
            half_day = math.degrees(math.acos(max(-1.0, min(1.0, cos_h0)))) / 15.0
        reach = half_day + 1.0
        return tuple(
            slot
            for slot in HOUR_SLOTS
            if int(slot[1:]) + 1 > -reach and int(slot[1:]) < reach
        )

    def save_models(self, now_ts: int) -> None:
        for scope in (SCOPE_PLANT, SCOPE_STRING, SCOPE_STRING_DAYPART):
            rows = self.model.to_rows(scope)
            if self.daypart_scheme == DAYPART_SCHEME_HOURLY:
                # The frozen daypart rows are never written back: they are
                # compared against their seeding record to notice a round trip
                # through an older version (``_move_to_hours``).
                rows = {
                    key: row
                    for key, row in rows.items()
                    if key.rpartition("|")[2] not in DAYPARTS
                }
            self.store.save_effects(self._ns(scope), rows, now_ts)
        self.store.save_ghi_bias(
            self._ns(self.plant.forecast_source), self.ghi_bias.to_rows(), now_ts
        )
        # Replace, not merge: a point that fell back below its evidence
        # threshold must disappear from the database too, or it returns as
        # "learned" after the next restart.  Skipped entirely while learning
        # is switched off -- that switch is for comparing against bare
        # physics, and it must not quietly destroy what was learned before.
        # Shared with the other branch and not irradiance-derived: the pairs
        # are electrical, measured either side of the inverter.  One owner,
        # the live branch, so a promotion cannot change what they mean.
        if self.plant.learning_enabled and not self.shadow:
            self.store.replace_effects(
                SCOPE_CONVERSION_CURVE, curve_learning.to_rows(self.curves), now_ts
            )

    # ------------------------------------------------------------------ #
    # geometry
    # ------------------------------------------------------------------ #

    def geometry_at(self, string_id: str, ts_utc: int) -> GeometrySegment | None:
        return self.store.geometry_at(string_id, ts_utc)

    def _geometry_segments(
        self, string_id: str, hours: Sequence[int]
    ) -> list[tuple[GeometrySegment, list[int]]]:
        """Group the requested hours by the geometry in force.

        Almost always a single group -- but when an adjustable mount was moved
        mid-window, the two halves must be computed against different tilts
        rather than smeared into one wrong average.
        """
        grouped: list[tuple[GeometrySegment, list[int]]] = []
        for hour in hours:
            segment = self.geometry_at(string_id, hour)
            if segment is None:
                continue
            if grouped and grouped[-1][0] == segment:
                grouped[-1][1].append(hour)
            else:
                grouped.append((segment, [hour]))
        return grouped

    # ------------------------------------------------------------------ #
    # irradiance on the five-minute grid
    # ------------------------------------------------------------------ #

    def _midpoint_index(self, start_ts: int, end_ts: int) -> pd.DatetimeIndex:
        """Interval midpoints, which is where solar position must be evaluated."""
        stamps = [
            interval_mid(ts)
            for ts in range(int(start_ts), int(end_ts), INTERVAL_SECONDS)
        ]
        return to_index(stamps)

    def _hourly_frame(self, rows: Iterable[Mapping[str, Any]]) -> pd.DataFrame:
        records = [dict(row) for row in rows]
        if not records:
            return pd.DataFrame()
        frame = pd.DataFrame.from_records(records)
        frame = frame.drop_duplicates(subset="ts_utc", keep="last")
        frame = frame.set_index("ts_utc").sort_index()
        return frame

    def _downscale(
        self,
        index: pd.DatetimeIndex,
        hourly: pd.DataFrame,
        apply_bias: bool = True,
        issued_at_utc: int | None = None,
    ) -> pd.DataFrame:
        """Spread hourly irradiance onto the five-minute grid.

        Holding GHI constant across an hour is badly wrong near sunrise and
        sunset, where the clear-sky curve moves by a factor of several within
        the hour.  Instead we hold the **clear-sky index** constant and let the
        clear-sky model supply the shape.  Temperature and wind are simply
        interpolated -- they do not have that problem.
        """
        epochs = np.array([int(value.timestamp()) for value in index])
        hour_keys = (epochs // HOUR) * HOUR

        solar_position = self.physics.solar_position(index)
        clearsky = self.physics.clearsky(index, solar_position=solar_position)

        cs_frame = pd.DataFrame(
            {
                "hour": hour_keys,
                "cs_ghi": clearsky["ghi"].to_numpy(),
                "cs_dni": clearsky["dni"].to_numpy(),
                "cs_dhi": clearsky["dhi"].to_numpy(),
            },
            index=index,
        )
        hour_means = cs_frame.groupby("hour")[["cs_ghi", "cs_dni", "cs_dhi"]].mean()

        out = pd.DataFrame(index=index)
        out["hour"] = hour_keys

        def hourly_series(column: str) -> np.ndarray:
            if column not in hourly.columns:
                return np.full(len(index), np.nan)
            return hourly[column].reindex(hour_keys).to_numpy(dtype=float)

        fc_ghi = hourly_series("ghi_wm2")
        fc_dni = hourly_series("dni_wm2")
        fc_dhi = hourly_series("dhi_wm2")

        if apply_bias and issued_at_utc is not None:
            factors = np.array(
                [
                    self._bias_factor(int(hour), issued_at_utc)
                    for hour in hour_keys
                ]
            )
            fc_ghi = fc_ghi * factors
            out["bias_factor"] = factors
            fc_dni = fc_dni * factors
            fc_dhi = fc_dhi * factors

        # An hour the source never delivered is unknown, not dark.  Turning
        # NaN into 0 W/m2 makes a short-horizon weather entity produce a
        # confident 0.00 kWh for the day after tomorrow, sitting next to a
        # correct today and indistinguishable from a genuinely dark forecast.
        if "bias_factor" not in out:
            out["bias_factor"] = np.ones(len(index))
        out["covered"] = np.isfinite(fc_ghi)

        for name, forecast, cs_column in (
            ("ghi", fc_ghi, "cs_ghi"),
            ("dni", fc_dni, "cs_dni"),
            ("dhi", fc_dhi, "cs_dhi"),
        ):
            hour_mean = hour_means[cs_column].reindex(hour_keys).to_numpy(dtype=float)
            instant = cs_frame[cs_column].to_numpy(dtype=float)
            with np.errstate(divide="ignore", invalid="ignore"):
                ratio = np.where(hour_mean > 1.0, forecast / hour_mean, 0.0)
            values = np.where(np.isfinite(ratio), ratio * instant, np.nan)
            # Below the clear-sky floor there is nothing to shape; fall back to
            # the flat hourly value rather than producing a NaN hole.
            values = np.where(hour_mean > 1.0, values, np.nan_to_num(forecast))
            out[name] = np.clip(np.nan_to_num(values), 0.0, None)

        for name, column, default in (
            ("temp_c", "temp_c", 20.0),
            ("wind_ms", "wind_ms", 1.0),
            ("clouds_pct", "clouds_pct", np.nan),
            ("rain_mm", "rain_mm", 0.0),
        ):
            series = pd.Series(hourly_series(column), index=index)
            series = series.interpolate(limit_direction="both")
            out[name] = series.fillna(default)

        out["cs_ghi"] = cs_frame["cs_ghi"]
        out["elevation"] = solar_position["apparent_elevation"].to_numpy()
        return out

    # ------------------------------------------------------------------ #
    # nowcast
    # ------------------------------------------------------------------ #

    def _sky_now(self, now_ts: int) -> tuple[persistence.SkyState | None, str]:
        """Read the last quarter hour off the sensor, or say why we cannot.

        Returns the reason alongside, because a neutral nowcast and a nowcast
        that never ran look identical from the outside, and the difference is
        the first thing anyone asks about.
        """
        sources = self.plant.weather_sources
        if not (sources.ghi_entity or sources.illuminance_entity):
            return None, persistence.REASON_NO_SOURCE
        if not self.plant.learning_enabled:
            return None, persistence.REASON_LEARNING_OFF

        end = (int(now_ts) // INTERVAL_SECONDS) * INTERVAL_SECONDS
        start = end - persistence.WINDOW_SECONDS
        if start >= end:
            return None, persistence.REASON_THIN

        # Raw for the liveness check below, believed for the clearness index:
        # a curve that climbs with the sun would turn a stuck sensor's three
        # identical readings into three different ones and let a dead
        # instrument drive the nowcast.
        raw = self._raw_measured_ghi(start, end)
        measured = self._measured_ghi(start, end)
        if raw is None or raw.empty:
            return None, persistence.REASON_NO_MEASUREMENT
        # A sensor that fell over must not leave its last factor standing.
        if int(raw.index.max()) < end - persistence.WINDOW_SECONDS:
            return None, persistence.REASON_STALE

        # Hourly weather rows are keyed on the hour, and ``_downscale`` looks
        # them up by hour key -- asking from 16:01 would miss the 16:00 row and
        # leave the nowcast silently inert rather than broken.
        rows = self.store.latest_forecast(
            floor_hour(start), floor_hour(end) + HOUR, self.plant.forecast_source
        )
        index = self._midpoint_index(start, end)
        if len(index) == 0:
            return None, persistence.REASON_THIN
        hourly = self._hourly_frame(rows)
        if hourly.empty:
            forecast = np.full(len(index), np.nan)
            clearsky = self.physics.clearsky(index)["ghi"].to_numpy()
        else:
            conditions = self._downscale(
                index, hourly, apply_bias=True, issued_at_utc=now_ts
            )
            forecast = conditions["ghi"].to_numpy()
            clearsky = conditions["cs_ghi"].to_numpy()

        epochs = np.array(
            [int(value.timestamp()) - INTERVAL_SECONDS // 2 for value in index]
        )
        aligned_raw = raw.reindex(epochs).to_numpy(dtype=float)

        # Fresh rows are not the same as a live sensor: the collector's
        # watchdog stamps every sample with the moment it looked, so an entity
        # that stopped updating still fills the window with a dead value.
        if persistence.looks_frozen(aligned_raw, clearsky):
            return None, persistence.REASON_FROZEN
        # Checked after the freeze so a stuck sensor is named as one: the
        # believed series has already dropped its stuck readings.
        if measured is None or measured.empty:
            return None, persistence.REASON_NO_MEASUREMENT
        if int(measured.index.max()) < end - persistence.WINDOW_SECONDS:
            return None, persistence.REASON_STALE
        aligned = measured.reindex(epochs).to_numpy(dtype=float)

        return persistence.sky_state(
            aligned, forecast, clearsky, bias_evidence=self._bias_evidence(now_ts)
        )

    def _bias_evidence(self, now_ts: int) -> float:
        """How much the bias model knows about the horizon the nowcast covers.

        The nowcast reaches at most two hours, so it always lands in the same
        bucket the bias model calls ``0-6h``.  Until that bucket has evidence,
        the forecast term and the measured term sit on different scales and the
        blend would step rather than correct.
        """
        hour_local = datetime.fromtimestamp(now_ts, tz=self._tz).hour
        effect = self.ghi_bias.buckets.get((hour_local, horizon_bucket(0.0)))
        return float(effect.n_eff) if effect else 0.0

    def _apply_nowcast(
        self,
        index: pd.DatetimeIndex,
        conditions: pd.DataFrame,
        state: persistence.SkyState,
        now_ts: int,
    ) -> pd.DataFrame:
        """Blend the measured clearness index into the coming intervals."""
        starts = np.array(
            [int(value.timestamp()) - INTERVAL_SECONDS // 2 for value in index],
            dtype=float,
        )
        weights = np.array(
            [state.weight(start - float(now_ts)) for start in starts]
        )
        touched = weights > 0.0
        if not touched.any():
            return conditions

        ghi = conditions["ghi"].to_numpy().copy()
        cs = conditions["cs_ghi"].to_numpy()
        blended = persistence.blend(ghi, cs, weights, state.kt)
        # Only where the source actually delivered: an hour it never covered is
        # unknown, not dark, and inventing one from a measurement of now is a
        # stronger claim than persistence supports.
        covered = conditions["covered"].to_numpy()
        touched = touched & covered
        ghi[touched] = blended[touched]
        conditions = conditions.copy()
        conditions["ghi"] = ghi

        # Re-derive the components rather than blanking them.  ``physics.run``
        # collapses per-interval plausibility into a single flag and switches
        # the whole transposition model on it, so one NaN here would change
        # yesterday and the day after tomorrow as well.
        sub_index = index[touched]
        if len(sub_index) > 0:
            position = self.physics.solar_position(sub_index)
            dni, dhi = self.physics.decompose(
                pd.Series(ghi[touched], index=sub_index), position, sub_index
            )
            dni_all = conditions["dni"].to_numpy().copy()
            dhi_all = conditions["dhi"].to_numpy().copy()
            dni_all[touched] = dni.to_numpy()
            dhi_all[touched] = dhi.to_numpy()
            conditions["dni"] = dni_all
            conditions["dhi"] = dhi_all

        conditions["nowcast_weight"] = np.where(touched, weights, 0.0)
        return conditions

    def _bias_factor(self, hour_ts: int, issued_at_utc: int) -> float:
        hour_local = datetime.fromtimestamp(hour_ts, tz=self._tz).hour
        horizon_h = max(0.0, (hour_ts - issued_at_utc) / HOUR)
        return self.ghi_bias.factor(hour_local, horizon_h)

    # ------------------------------------------------------------------ #
    # forecast
    # ------------------------------------------------------------------ #

    def forecast(
        self,
        now_ts: int,
        hours: int = 48,
        apply_learning: bool = True,
        start_ts: int | None = None,
        weather_issued_before: int | None = None,
    ) -> list[HourForecast]:
        """Per-string hourly potential over the horizon.

        ``weather_issued_before`` replays the weather as it stood at that
        instant instead of reading the newest run -- for rebuilding a baseline
        that was never logged.
        """
        # Cleared first, and before any early return: a run that produced
        # nothing must not leave the previous run's nowcast on display.
        self.last_nowcast = None
        self.last_nowcast_reason = persistence.REASON_LEARNING_OFF

        start = floor_hour(start_ts if start_ts is not None else now_ts)
        end = start + hours * HOUR
        if weather_issued_before is None:
            rows = self.store.latest_forecast(start, end, self.plant.forecast_source)
        else:
            rows = self.store.latest_forecast_before(
                start, end, self.plant.forecast_source, weather_issued_before
            )
        hourly = self._hourly_frame(rows)
        if hourly.empty:
            _LOGGER.debug("pvstrings: no weather forecast rows for %s..%s", start, end)
            return []

        index = self._midpoint_index(start, end)
        conditions = self._downscale(
            index, hourly, apply_bias=apply_learning, issued_at_utc=now_ts
        )
        # The nowcast is a learned correction like any other and answers to the
        # same gate: callers asking for bare physics (the accuracy baseline)
        # must keep getting it.
        if apply_learning:
            state, reason = self._sky_now(now_ts)
            self.last_nowcast = state
            self.last_nowcast_reason = reason
            if state is not None:
                conditions = self._apply_nowcast(index, conditions, state, now_ts)
        return self._evaluate(
            index,
            conditions,
            apply_learning=apply_learning,
            is_forecast=True,
            # Two hours, not one: sensors read with a live clock between the
            # coordinator's fifteen-minute rebuilds, so the hour can roll over
            # before the next run replaces this.
            fine_window=(floor_hour(now_ts), floor_hour(now_ts) + 2 * HOUR),
        )

    def baseline_forecast(
        self,
        now_ts: int,
        hours: int = 48,
        start_ts: int | None = None,
        weather_issued_before: int | None = None,
    ) -> dict[tuple[int, str], float]:
        """The same run with every learned layer off: what learning is measured against.

        Not "pure physics" in any stronger sense -- the same geometry, the same
        weather issue, the same tracker ceiling; only the source bias, the
        nowcast, the sky map and the log-ratio factor are left out.

        The window must be the live run's window, not just the hours that get
        logged: ``physics.run`` decides on one components flag for the whole
        series, so a shorter window can change every hour in it.

        ``forecast`` clears the nowcast state on entry, which the live run
        publishes; it is put back so a baseline never blanks those attributes.
        """
        saved = (self.last_nowcast, self.last_nowcast_reason)
        try:
            rows = self.forecast(
                now_ts,
                hours=hours,
                apply_learning=False,
                start_ts=start_ts,
                weather_issued_before=weather_issued_before,
            )
        finally:
            self.last_nowcast, self.last_nowcast_reason = saved
        return {(row.ts_utc, row.string_id): row.potential_kwh for row in rows}

    def _evaluate(
        self,
        index: pd.DatetimeIndex,
        conditions: pd.DataFrame,
        apply_learning: bool,
        is_forecast: bool,
        fine_window: tuple[int, int] | None = None,
    ) -> list[HourForecast]:
        """Run physics for every string and fold to hourly energies.

        ``fine_window`` keeps the five-minute detail of the hours inside it
        instead of discarding it with the fold.  Only the live forecast asks
        for that -- backfill and scoring work on whole hours and would pay for
        detail nobody reads.
        """
        hour_keys = conditions["hour"].to_numpy()
        covered = conditions.groupby("hour")["covered"].any()
        unique_hours = sorted(
            int(hour) for hour in {int(h) for h in hour_keys} if covered.get(hour, True)
        )
        classes = self._classify_hours(conditions)
        # Weighted by irradiance: the bias of a dark interval is real but says
        # nothing about the hour's energy, and a plain mean lets dawn dominate.
        weights = conditions["ghi"].to_numpy()
        bias_frame = pd.DataFrame(
            {
                "hour": conditions["hour"].to_numpy(),
                "w": weights,
                "wb": weights * conditions["bias_factor"].to_numpy(),
            }
        ).groupby("hour").sum()
        bias_by_hour = {
            int(hour): (row["wb"] / row["w"] if row["w"] > 0 else 1.0)
            for hour, row in bias_frame.iterrows()
        }
        # Hourly means of the air the cell temperature was computed from,
        # reported with the chain so a reader can see *why* an hour ran hot.
        air_by_hour = conditions.groupby("hour")[["temp_c", "wind_ms"]].mean()
        # Shading is a learned correction like any other, so it answers to both
        # gates: ``apply_learning`` for callers that want the bare physics --
        # the accuracy baseline, and every test that pins the chain itself --
        # and the user's own "apply learned correction" switch.  Honouring only
        # the first left a plant with learning turned off still being
        # multiplied down by a map it had been told to ignore.
        shading_position = (
            self.physics.solar_position(index)
            if apply_learning and self.plant.learning_enabled
            else None
        )

        results: list[HourForecast] = []
        for string in self.plant.strings:
            grouped = self._geometry_segments(string.string_id, unique_hours)
            if not grouped:
                _LOGGER.debug(
                    "pvstrings: no geometry for string %s, skipping",
                    string.string_id,
                )
                continue

            per_hour: dict[int, float] = {}
            per_hour_unshaded: dict[int, float] = {}
            # The same hours with the cells held at the 25 degC reference, and
            # the irradiance-weighted cell temperature that explains the gap.
            per_hour_reference: dict[int, float] = {}
            per_hour_cell_weight: dict[int, float] = {}
            per_hour_cell_sum: dict[int, float] = {}
            per_fine: dict[int, dict[int, float]] = {}
            for segment, hours_in_segment in grouped:
                mask = np.isin(hour_keys, hours_in_segment)
                if not mask.any():
                    continue
                sub_index = index[mask]
                sub = conditions.loc[mask]
                shading_factor: pd.Series | float = 1.0
                shading_scope = "total"
                if shading_position is not None:
                    sub_position = shading_position.loc[mask]
                    shading_factor = pd.Series(
                        self.shading.factors(
                            string.string_id,
                            sub_position["azimuth"].to_numpy(),
                            sub_position["apparent_elevation"].to_numpy(),
                            [value.timestamp() for value in sub_index],
                        ),
                        index=sub_index,
                    )
                    # Differential cells hold the clear-day loss; physics
                    # applies it to the POA beam component only.  Absolute
                    # envelopes already average the weather in.
                    if self.shading.method_of(string.string_id) == METHOD_DIFFERENTIAL:
                        shading_scope = "beam"
                result = self.physics.run(
                    sub_index,
                    segment,
                    ghi=pd.Series(sub["ghi"].to_numpy(), index=sub_index),
                    dni=pd.Series(sub["dni"].to_numpy(), index=sub_index),
                    dhi=pd.Series(sub["dhi"].to_numpy(), index=sub_index),
                    temp_air=pd.Series(sub["temp_c"].to_numpy(), index=sub_index),
                    wind_speed=pd.Series(sub["wind_ms"].to_numpy(), index=sub_index),
                    system_efficiency=self.plant.efficiency_of(string.string_id),
                    mount_type=string.mount_type,
                    shading_factor=shading_factor,
                    shading_scope=shading_scope,
                )
                power = result.dc_power_w.to_numpy()
                reference = result.stc_power_w.to_numpy()
                # The chain is exactly linear in the *applied* ratio -- it
                # scales the effective irradiance, and the cell temperature is
                # taken from the unscaled plane irradiance -- so dividing it
                # back out recovers the unshaded power without a second pass.
                # This has to happen *before* the ceiling: dividing an already
                # capped value would report a 430 W tracker under half shade as
                # though it could have made 860 W, when without the shadow it
                # would simply have sat on its ceiling.
                if isinstance(shading_factor, pd.Series):
                    divisor = result.shading_applied.to_numpy()
                    bare = np.divide(
                        power, divisor, out=power.copy(), where=divisor > 0.0
                    )
                    # The physics itself clips at nameplate, and that clip is
                    # the one place the chain stops being linear in the shading
                    # factor: on a bright, cold interval the shaded value is
                    # already sitting on the ceiling, so dividing it back out
                    # invents power the module could never make.  Every ceiling
                    # the shaded curve met, the bare curve meets too.
                    bare = np.minimum(bare, segment.kwp * 1000.0)
                else:
                    bare = power
                if string.max_power_w:
                    # The published forecast must respect the tracker ceiling:
                    # promising 500 W through a channel that tops out at 430 W
                    # is energy nobody can ever collect, and it would inflate
                    # every accuracy figure.  The *uncensored* physics used for
                    # the binding test stays uncapped -- see _interval_power.
                    power = np.minimum(power, string.max_power_w)
                    bare = np.minimum(bare, string.max_power_w)
                    reference = np.minimum(reference, string.max_power_w)
                energy = power * INTERVAL_SECONDS / HOUR / 1000.0
                unshaded = bare * INTERVAL_SECONDS / HOUR / 1000.0
                held = reference * INTERVAL_SECONDS / HOUR / 1000.0
                # Weighted by plane irradiance: the cell temperature of a dark
                # interval is the air temperature and says nothing about the
                # hour's energy.  An interval whose temperature is undefined
                # carries no weight rather than a zero.
                cell_raw = result.cell_temp_c.to_numpy(dtype=float)
                cell_weight = np.where(
                    np.isfinite(cell_raw),
                    np.nan_to_num(result.poa_global.to_numpy(dtype=float), nan=0.0),
                    0.0,
                )
                cell = np.nan_to_num(cell_raw, nan=0.0)
                for hour, value, bare, ref, weight, temp in zip(
                    sub["hour"].to_numpy(), energy, unshaded, held, cell_weight, cell
                ):
                    key = int(hour)
                    per_hour[key] = per_hour.get(key, 0.0) + float(value)
                    per_hour_unshaded[key] = per_hour_unshaded.get(key, 0.0) + float(
                        bare
                    )
                    per_hour_reference[key] = per_hour_reference.get(key, 0.0) + float(
                        ref
                    )
                    if weight > 0.0:
                        per_hour_cell_weight[key] = per_hour_cell_weight.get(
                            key, 0.0
                        ) + float(weight)
                        per_hour_cell_sum[key] = per_hour_cell_sum.get(
                            key, 0.0
                        ) + float(weight * temp)
                if fine_window is not None:
                    lo, hi = fine_window
                    # The index holds interval midpoints; the series is keyed
                    # on interval starts, like every other five-minute table.
                    for moment, hour, value in zip(
                        sub_index, sub["hour"].to_numpy(), energy
                    ):
                        start = int(moment.timestamp()) - INTERVAL_SECONDS // 2
                        if lo <= start < hi:
                            bucket = per_fine.setdefault(int(hour), {})
                            bucket[start] = bucket.get(start, 0.0) + float(value)

            for hour in unique_hours:
                physics_kwh = per_hour.get(hour, 0.0)
                weather, part = classes[hour]
                correction = 1.0
                method = METHOD_PHYSICS
                if apply_learning and self.plant.learning_enabled and physics_kwh > 0:
                    correction = self.model.factor(string.string_id, weather, part)
                    method = METHOD_CORRECTED
                results.append(
                    HourForecast(
                        ts_utc=hour,
                        string_id=string.string_id,
                        potential_kwh=physics_kwh * correction,
                        physics_kwh=physics_kwh,
                        unshaded_kwh=per_hour_unshaded.get(hour, physics_kwh)
                        * correction,
                        # Corrected with the same factor as the hour, so the
                        # parts still add up to the whole they split.
                        fine=tuple(
                            (start, value * correction)
                            for start, value in sorted(
                                per_fine.get(hour, {}).items()
                            )
                        ),
                        bias_factor=float(bias_by_hour.get(hour, 1.0)),
                        shading_factor=(
                            physics_kwh / per_hour_unshaded[hour]
                            if per_hour_unshaded.get(hour)
                            else 1.0
                        ),
                        thermal_factor=(
                            physics_kwh / per_hour_reference[hour]
                            if per_hour_reference.get(hour)
                            else 1.0
                        ),
                        cell_temp_c=(
                            per_hour_cell_sum[hour] / per_hour_cell_weight[hour]
                            if per_hour_cell_weight.get(hour)
                            else None
                        ),
                        air_temp_c=_hour_mean(air_by_hour, hour, "temp_c"),
                        wind_ms=_hour_mean(air_by_hour, hour, "wind_ms"),
                        weather=weather,
                        part=part,
                        method=method,
                        correction=correction,
                    )
                )
        return results

    def _classify_hours(self, conditions: pd.DataFrame) -> dict[int, tuple[str, str]]:
        """Weather class and daypart per hour."""
        frame = conditions.groupby("hour").agg(
            ghi=("ghi", "mean"),
            cs_ghi=("cs_ghi", "mean"),
            rain=("rain_mm", "max"),
            clouds=("clouds_pct", "mean"),
        )
        out: dict[int, tuple[str, str]] = {}
        hours = [int(hour) for hour in frame.index]
        if not hours:
            return out
        # One SPA call for the batch rather than one per hour.
        offsets = self.physics.hours_from_solar_noon_many(
            [hour + HOUR / 2 for hour in hours]
        )
        for hour_ts, offset, (_, row) in zip(hours, offsets, frame.iterrows()):
            kc: float | None = None
            if row["cs_ghi"] and row["cs_ghi"] > 20.0:
                kc = float(row["ghi"]) / float(row["cs_ghi"])
            clouds = None if pd.isna(row["clouds"]) else float(row["clouds"])
            rain = None if pd.isna(row["rain"]) else float(row["rain"])
            out[hour_ts] = (
                weather_class(clearsky_index=kc, clouds_pct=clouds, rain_mm=rain),
                part_for(float(offset), self.daypart_scheme),
            )
        return out

    def _fallback_class(self, hour: int) -> tuple[str, str]:
        """Weather class and bucket for an hour the conditions did not cover.

        The daypart scheme keeps its historic answer, "midday", so a plant
        that has not moved to hours behaves exactly as before.  On hours the
        slot of the hour's own midpoint is the honest answer; a fixed slot
        would file a dawn hour under noon.
        """
        if self.daypart_scheme != DAYPART_SCHEME_HOURLY:
            return "partly_cloudy", "midday"
        offset = self.physics.hours_from_solar_noon_many([hour + HOUR / 2])[0]
        return "partly_cloudy", part_for(float(offset), self.daypart_scheme)

    def log_forecast(
        self,
        issued_at_utc: int,
        rows: Sequence[HourForecast],
        baseline: Mapping[tuple[int, str], float] | None = None,
        calibrated: Mapping[tuple[int, str], float] | None = None,
    ) -> int:
        """Record the prediction so it can be scored later.

        The issue time is quantised to the hour and hours that have already
        started are dropped.  Two reasons:

        * The coordinator recomputes every fifteen minutes.  Logging each run
          under its own issue time would write four full 48-hour horizons per
          hour and turn this table into the largest thing on disk.  Quantising
          makes the later runs overwrite the earlier ones through the primary
          key.
        * With the issue quantised, a run computed at 14:10 would otherwise be
          stamped 14:00 and then look like a forecast *for* the 14:00 hour that
          predates it.  Only logging hours that have not begun makes hindsight
          structurally impossible rather than merely discouraged.
        """
        issued_hour = floor_hour(issued_at_utc)
        baseline = baseline or {}
        calibrated = calibrated or {}
        # Every variant in the same call, because the upsert writes a whole
        # row: a later run of the same issue hour that omitted one would set
        # that column back to NULL, and the hour would silently drop out of
        # the comparison.
        return self.store.log_forecast(
            [
                row.as_log_row(
                    issued_hour,
                    baseline.get((row.ts_utc, row.string_id)),
                    calibrated.get((row.ts_utc, row.string_id)),
                )
                for row in rows
                if row.ts_utc > issued_hour
            ]
        )

    # ------------------------------------------------------------------ #
    # curtailment evaluation on the five-minute grid
    # ------------------------------------------------------------------ #

    def evaluate_curtailment(
        self, start_ts: int, end_ts: int, write: bool = True
    ) -> set[tuple[int, str]]:
        """Decide, per five-minute interval, whether output was actually held back.

        Two independent ceilings can bite, and both have to be tested:

        * the **group's** inverter limit, which applies to the sum over the
          group.  Testing one string against a limit that covers three of them
          never fires, and every clipped hour would be learned as if it were
          free.
        * the **string's own tracker ceiling**.  A 1600 W micro-inverter with
          four trackers caps each channel near 430 W regardless of what the
          module could deliver.  No limit entity ever reports that, so without
          it the model concludes those strings weaken in bright sun.

        The collector cannot do any of this: it knows the commanded limit but
        not the potential.  Only once physics has run can a commanded limit be
        told apart from an effective one.
        """
        self.last_outages = {}
        # Padded by an outage run on either side, so a dead inverter whose
        # quarter hour straddles the window edge is still recognised.  Only
        # the window itself is judged and written.
        pad = curt.DEAD_MIN_INTERVALS * INTERVAL_SECONDS
        index = self._midpoint_index(start_ts - pad, end_ts + pad)
        if len(index) == 0:
            return set()
        conditions = self._actual_conditions(index, start_ts - pad, end_ts + pad)
        if conditions is None:
            return set()

        potentials, _beams = self._interval_power(index, conditions)
        rows: dict[str, dict[int, Any]] = {}
        for string in self.plant.strings:
            rows[string.string_id] = {
                int(row["ts_utc"]): row
                for row in self.store.fivemin_range(
                    string.string_id, start_ts - pad, end_ts + pad
                )
            }

        group_flags = self._group_binding(rows, potentials)
        outages = self._outages(rows, potentials)

        updates: list[tuple[int | None, int, str, int | None]] = []
        censored: set[tuple[int, str]] = set()
        outage_hours: set[tuple[int, str]] = set()
        # Outages the owner marked are never judged again: by their bit, or
        # for rows marked before reasons were recorded, by the marked
        # exclusion -- also after a re-flush reset the row.  That fallback can
        # also censor an unjudged edge interval of a marked hour; the hour is
        # excluded from learning anyway.  Detected outages are not sticky: the
        # detector runs again and better data may overturn it.
        marked_hours = self.store.marked_outage_hours(start_ts, end_ts)
        for string in self.plant.strings:
            series = potentials.get(string.string_id)
            if series is None:
                continue
            group = (
                self.plant.group(string.curtailment_group_id)
                if string.curtailment_group_id
                else None
            )
            coupled = bool(group and group.battery_coupled)
            for ts, row in rows[string.string_id].items():
                if not start_ts <= ts < end_ts:
                    continue
                reasons_now = row["limit_reasons"] if "limit_reasons" in row.keys() else None
                sticky = (reasons_now or 0) & curt.REASON_MARKED
                if sticky or (
                    row["limit_binding"] != 0
                    and reasons_now is None
                    and (int(ts) // HOUR * HOUR, string.string_id) in marked_hours
                ):
                    censored.add((int(ts) // HOUR * HOUR, string.string_id))
                    if reasons_now is None:
                        updates.append((1, ts, string.string_id, curt.REASON_MARKED))
                    continue
                physics_w = series.get(ts)
                own = curt.is_binding(
                    row["power_mean_w"], string.max_power_w, physics_w
                )
                shared, shared_bits = group_flags.get(
                    string.curtailment_group_id, {}
                ).get(ts, (None, 0))
                # Never ``False``: an outage verdict can only add censoring,
                # it must not turn an unevaluated interval into a judged one.
                dead = True if ts in outages.get(string.string_id, ()) else None
                if dead:
                    outage_hours.add((int(ts) // HOUR * HOUR, string.string_id))
                binding = curt.merge_verdicts(own, shared, coupled)
                if dead:
                    binding = True
                bits = (
                    (curt.REASON_TRACKER if own else 0)
                    | (shared_bits if shared else 0)
                    | (curt.REASON_OUTAGE if dead else 0)
                )
                if binding:
                    censored.add((int(ts) // HOUR * HOUR, string.string_id))
                if binding is None and row["limit_binding"] is None:
                    continue
                updates.append(
                    (
                        None if binding is None else int(binding),
                        ts,
                        string.string_id,
                        None if binding is None else (bits if binding else 0),
                    )
                )
        # The verdict is irradiance-derived, so the two branches disagree
        # about it -- and a branch that inherits the other's would learn a
        # throttled interval as an honest loss.  Only one branch records it;
        # both are told the union, so they learn on the same hours.
        self.last_outages = {
            string_id: {ts for ts in stamps if start_ts <= ts < end_ts}
            for string_id, stamps in outages.items()
        }
        if write:
            self.store.update_curtailment_flags(updates)
            for hour, string_id in sorted(outage_hours):
                self.store.add_exclusion(hour, "inverter_outage", string_id)
        return censored

    def mark_outage(
        self, string_ids: Iterable[str], start_ts: int, end_ts: int
    ) -> dict[str, int]:
        """Censor a known outage window the detectors could not see.

        For an outage the owner knows about (a dead bridge reporting a frozen
        0 W on a dull day, below what ``_outages`` can judge): the same marks
        ``rescan_outages`` writes -- censored rows, an exclusion per hour, the
        shading rows deleted, the hours refolded.  The caller refits the map.
        """
        pairs: list[tuple[int, str]] = []
        for string_id in string_ids:
            pairs.extend(
                (int(row["ts_utc"]), string_id)
                for row in self.store.fivemin_range(string_id, start_ts, end_ts)
            )
        if not pairs:
            return {"intervals": 0, "hours": 0, "shading_rows_removed": 0}
        self.store.update_curtailment_flags(
            (1, ts, sid, curt.REASON_MARKED) for ts, sid in pairs
        )
        hours = sorted({(ts // HOUR * HOUR, sid) for ts, sid in pairs})
        for hour, string_id in hours:
            self.store.add_exclusion(hour, "inverter_outage", string_id, "marked")
        removed = self.store.delete_shading_obs(pairs)
        for hour in sorted({hour for hour, _sid in hours}):
            self.materialise_hourly(hour, hour + HOUR)
        return {
            "intervals": len(pairs),
            "hours": len(hours),
            "shading_rows_removed": removed,
        }

    def rescan_outages(self, now_ts: int) -> int:
        """Apply the outage check to the last week already learned, once.

        The check arrived after the outage that prompted it (2 Oct 2026), so
        those hours were learned without it.  The log-ratio model had already
        declined them as ratios out of range, but the sky map took every
        interval as a shadow, and the hours count against the forecast.  This
        marks the dead intervals, refolds their hours and removes only their
        shading rows -- observations that were never measurements, not learned
        state.  Only the outage verdict is written: everything else stays as
        the learn cycle left it.  Live branch only, claimed before the work,
        same as the bias backfill.
        """
        if self.store.get_cursor(CURSOR_OUTAGE, default=0) > 0:
            return 0
        end = self.store.get_cursor(CURSOR_HOURLY, default=0)
        self.store.set_cursor(CURSOR_OUTAGE, int(now_ts))
        if end <= 0:
            return 0
        removed = 0
        start = floor_hour(end - OUTAGE_RESCAN_DAYS * 86400)
        for day_start in range(start, end, 86400):
            day_end = min(day_start + 86400, end)
            self.evaluate_curtailment(day_start, day_end, write=False)
            pairs = sorted(
                (ts, string_id)
                for string_id, stamps in self.last_outages.items()
                for ts in stamps
            )
            if not pairs:
                continue
            self.store.update_curtailment_flags(
                (1, ts, string_id, curt.REASON_OUTAGE) for ts, string_id in pairs
            )
            for hour, string_id in sorted({(ts // HOUR * HOUR, sid) for ts, sid in pairs}):
                self.store.add_exclusion(hour, "inverter_outage", string_id)
            removed += self.store.delete_shading_obs(pairs)
            for hour in sorted({ts // HOUR * HOUR for ts, _sid in pairs}):
                self.materialise_hourly(hour, hour + HOUR)
        if removed:
            self.fit_shading(now_ts, force=True)
            _LOGGER.info(
                "pvstrings: %s shading observations from inverter outages removed",
                removed,
            )
        return removed

    def _outages(
        self,
        rows: dict[str, dict[int, Any]],
        potentials: dict[str, dict[int, float]],
    ) -> dict[str, set[int]]:
        """Intervals in which an inverter converted nothing, per string.

        Judged per inverter -- the curtailment group, or the string alone
        when it has none -- and only when *every* string of it reported in
        that interval and sits dead: a grid trip silences all channels at once,
        while a shadow or snow on one string leaves its siblings alone.  The
        interval is then censored like a throttled one, which keeps it out of
        the sky map, the learned corrections and the accuracy figures.
        """
        units: dict[str, list[str]] = {}
        for string in self.plant.strings:
            unit = string.curtailment_group_id or string.string_id
            units.setdefault(unit, []).append(string.string_id)

        out: dict[str, set[int]] = {}
        for members in units.values():
            stamps = {ts for sid in members for ts in rows.get(sid, {})}
            dead_at: dict[int, bool] = {}
            for ts in stamps:
                # Every channel has to have reported: a silent sibling is no
                # evidence that the whole inverter went dark.
                dead_at[ts] = all(
                    ts in rows.get(sid, {})
                    and curt.is_dead(
                        rows[sid][ts]["power_mean_w"],
                        potentials.get(sid, {}).get(ts),
                    )
                    for sid in members
                )
            dead = curt.dead_runs(dead_at, INTERVAL_SECONDS)
            if dead:
                for sid in members:
                    out[sid] = {ts for ts in dead if ts in rows.get(sid, {})}
        return out

    @staticmethod
    def _binding_span(rows: dict[str, dict[int, Any]]) -> tuple[int, int]:
        """The interval range covered by ``rows``, as a half-open span."""
        stamps = [ts for series in rows.values() for ts in series]
        if not stamps:
            return 0, 0
        return min(stamps), max(stamps) + INTERVAL_SECONDS

    def _group_binding(
        self,
        rows: dict[str, dict[int, Any]],
        potentials: dict[str, dict[int, float]],
    ) -> dict[str, dict[int, tuple[bool | None, int]]]:
        """Per group and interval: was the group held back, and why?

        ``(verdict, reason bits)``.  Two mechanisms: a commanded inverter
        limit, and a battery-coupled group whose output had nowhere left to go
        -- the battery full or charging at its limit and, for a group that
        regulates to the plant's export cap, the export at that cap as well.
        A shortfall alone is a cloud as often as a throttle.
        """
        out: dict[str, dict[int, tuple[bool | None, int]]] = {}
        coupled = [group for group in self.plant.groups if group.battery_coupled]
        span = self._binding_span(rows) if coupled else None
        # A group with its own battery is judged by that battery; every other
        # battery-coupled group by the plant's.
        plant_soc = (
            self.store.battery_soc_series(*span)
            if any(not group.battery_soc_entity for group in coupled)
            else {}
        )
        state = self.plant.plant_state
        cap = state.export_limit_w
        export_known = cap is not None and state.grid_power_entity is not None
        grid = (
            self.store.grid_power_series(*span)
            if export_known and any(group.export_limited for group in coupled)
            else {}
        )
        for group in self.plant.groups:
            members = self.plant.strings_in_group(group.group_id)
            if not members:
                continue
            soc = (
                self.store.group_soc_series(group.group_id, *span)
                if group.battery_coupled and group.battery_soc_entity
                else plant_soc
            )
            charge = (
                self.store.group_charge_series(group.group_id, *span)
                if group.battery_coupled and group.has_charge_entities
                else {}
            )
            temps = (
                self.store.group_temperature_series(group.group_id, *span)
                if group.battery_coupled and group.battery_temperature_entity
                else None
            )
            # Without a known cap and grid the export side cannot be judged;
            # the group falls back to the battery alone, as before (the config
            # flow raises a concern for that combination).
            export_limited = group.export_limited and export_known
            stamps: set[int] = set()
            for member in members:
                stamps |= set(rows.get(member.string_id, {}))
            flags: dict[int, tuple[bool | None, int]] = {}
            for ts in stamps:
                measured = 0.0
                physics = 0.0
                limit: float | None = None
                complete = True
                for member in members:
                    row = rows.get(member.string_id, {}).get(ts)
                    power = row["power_mean_w"] if row is not None else None
                    potential = potentials.get(member.string_id, {}).get(ts)
                    if power is None or potential is None:
                        complete = False
                        break
                    measured += power
                    physics += potential
                    if row["limit_commanded_w"] is not None:
                        limit = row["limit_commanded_w"]
                if not complete:
                    # A partial sum would understate the group and hide a
                    # binding limit, so we decline to judge rather than guess.
                    flags[ts] = (None, 0)
                    continue
                commanded = curt.group_binding(measured, limit, physics)
                bits = curt.REASON_COMMANDED if commanded else 0
                if not group.battery_coupled:
                    flags[ts] = (commanded, bits)
                    continue
                charge_w, limit_w = charge.get(ts, (None, None))
                battery, battery_bit = curt.battery_saturated(
                    soc.get(ts),
                    group.soc_limit_pct,
                    charge_w,
                    limit_w,
                    group.has_charge_entities,
                )
                export = (
                    curt.export_saturated(grid.get(ts), float(cap))
                    if export_limited
                    else None
                )
                # A missing reading is not cold: a dead sensor must not censor
                # the group for as long as it stays dead.
                temp = temps.get(ts) if temps is not None else None
                cold = temp is not None and temp < group.cold_below_c
                if curt.headroom_unproven(
                    battery, group.has_charge_entities, cold, export
                ):
                    battery, battery_bit = True, curt.REASON_BATTERY_UNCERTAIN
                held = curt.sinks_binding(
                    measured, physics, battery, export, export_limited
                )
                if held:
                    bits |= battery_bit
                    if export_limited:
                        bits |= curt.REASON_EXPORT_CAP
                if commanded is True or held is True:
                    verdict: bool | None = True
                elif held is None:
                    # The battery is the likeliest brake on this group; not
                    # knowing its state is no evidence the interval was free.
                    verdict = None
                else:
                    verdict = curt.combine_binding(commanded, held)
                flags[ts] = (verdict, bits)
            out[group.group_id] = flags
        return out

    def _interval_power(
        self,
        index: pd.DatetimeIndex,
        conditions: pd.DataFrame,
        apply_shading: bool = True,
    ) -> tuple[dict[str, dict[int, float]], dict[str, dict[int, float]]]:
        """DC power and POA beam share per string per interval (start-keyed).

        Returns ``(power, beam_share)``.  ``apply_shading`` must be false
        wherever the power is the denominator of a shading observation --
        measuring the map against physics that already contains the map would
        freeze it.  The beam share is geometry-only and unaffected by the
        flag.
        """
        shading_position = (
            self.physics.solar_position(index)
            if apply_shading and self.plant.learning_enabled
            else None
        )
        epochs = [int(value.timestamp()) - INTERVAL_SECONDS // 2 for value in index]
        hour_keys = conditions["hour"].to_numpy()
        unique_hours = sorted({int(hour) for hour in hour_keys})

        out: dict[str, dict[int, float]] = {}
        beam_out: dict[str, dict[int, float]] = {}
        for string in self.plant.strings:
            grouped = self._geometry_segments(string.string_id, unique_hours)
            if not grouped:
                continue
            values: dict[int, float] = {}
            beams: dict[int, float] = {}
            for segment, hours_in_segment in grouped:
                mask = np.isin(hour_keys, hours_in_segment)
                if not mask.any():
                    continue
                sub_index = index[mask]
                sub = conditions.loc[mask]
                shading_factor: pd.Series | float = 1.0
                shading_scope = "total"
                if shading_position is not None:
                    sub_position = shading_position.loc[mask]
                    shading_factor = pd.Series(
                        self.shading.factors(
                            string.string_id,
                            sub_position["azimuth"].to_numpy(),
                            sub_position["apparent_elevation"].to_numpy(),
                            [value.timestamp() for value in sub_index],
                        ),
                        index=sub_index,
                    )
                    if (
                        self.shading.method_of(string.string_id)
                        == METHOD_DIFFERENTIAL
                    ):
                        shading_scope = "beam"
                result = self.physics.run(
                    sub_index,
                    segment,
                    ghi=pd.Series(sub["ghi"].to_numpy(), index=sub_index),
                    dni=pd.Series(sub["dni"].to_numpy(), index=sub_index),
                    dhi=pd.Series(sub["dhi"].to_numpy(), index=sub_index),
                    temp_air=pd.Series(sub["temp_c"].to_numpy(), index=sub_index),
                    wind_speed=pd.Series(sub["wind_ms"].to_numpy(), index=sub_index),
                    system_efficiency=self.plant.efficiency_of(string.string_id),
                    mount_type=string.mount_type,
                    shading_factor=shading_factor,
                    shading_scope=shading_scope,
                )
                sub_epochs = [
                    int(value.timestamp()) - INTERVAL_SECONDS // 2
                    for value in sub_index
                ]
                for ts, power, beam in zip(
                    sub_epochs,
                    result.dc_power_w.to_numpy(),
                    result.beam_share.to_numpy(),
                ):
                    values[int(ts)] = float(power)
                    beams[int(ts)] = float(beam)
            out[string.string_id] = values
            beam_out[string.string_id] = beams
        return out, beam_out

    def beam_share_now(
        self, now_ts: int
    ) -> tuple[dict[str, float], dict[str, float]]:
        """POA beam share per string for this moment: measured, and forecast.

        A differential sky map holds the clear-day loss, and what it costs now
        depends on how much of the light is direct.  The forecast knows that
        for its own intervals; a "shading now" figure has to know it too, or
        it reports the full clear-day loss under a closed cloud deck.

        *Measured* reconstructs the last quarter hour from the irradiance
        sensor -- the same window the nowcast reads, and only while the
        nowcast found it usable (fresh, not frozen, learning on).  The split
        comes from Erbs on the measured global, so under broken cloud it is an
        estimate, not a DNI reading.  *Forecast* is the source's own split for
        the running interval.  Either side is simply absent where it cannot
        be computed; a string missing from both keeps the clear-day loss.
        """
        measured: dict[str, float] = {}
        end = (int(now_ts) // INTERVAL_SECONDS) * INTERVAL_SECONDS
        if self.last_nowcast is not None:
            start = end - persistence.WINDOW_SECONDS
            # Widened to whole hours for the same reason ``_sky_now`` widens:
            # the weather rows are keyed on the hour.
            wide_start, wide_end = floor_hour(start), floor_hour(end) + HOUR
            index = self._midpoint_index(start, end)
            conditions = (
                self._actual_conditions(index, wide_start, wide_end)
                if len(index)
                else None
            )
            series = self._measured_ghi(wide_start, wide_end)
            if conditions is not None and series is not None and not series.empty:
                epochs = [
                    int(value.timestamp()) - INTERVAL_SECONDS // 2 for value in index
                ]
                seen = series.reindex(epochs).notna().to_numpy()
                # Only intervals the sensor actually covered: the rest carry
                # the forecast's global, and a split of that is not a
                # measurement.
                if seen.any():
                    measured = self._beam_by_string(index[seen], conditions.loc[seen])

        forecast: dict[str, float] = {}
        rows = self.store.latest_forecast(
            floor_hour(end), floor_hour(end) + HOUR, self.plant.forecast_source
        )
        hourly = self._hourly_frame(rows)
        if not hourly.empty:
            # The whole hour, then the running interval out of it: the
            # downscaling shapes each interval against the hour's clear-sky
            # mean, and a one-interval index would flatten that away.
            index = self._midpoint_index(floor_hour(end), floor_hour(end) + HOUR)
            conditions = self._downscale(
                index, hourly, apply_bias=True, issued_at_utc=now_ts
            )
            starts = np.array(
                [int(value.timestamp()) - INTERVAL_SECONDS // 2 for value in index]
            )
            running = (starts == end) & conditions["covered"].to_numpy()
            if running.any():
                forecast = self._beam_by_string(index[running], conditions.loc[running])
        return measured, forecast

    def _beam_by_string(
        self, index: pd.DatetimeIndex, conditions: pd.DataFrame
    ) -> dict[str, float]:
        """Beam share per string, weighted by unshaded plane-of-array light.

        Weighted by POA rather than DC power: the power carries cell
        temperature, efficiency and the module ceiling, none of which say
        anything about how the light is split.  No shading is applied -- the
        share is geometry only.  A string without geometry, or without any
        light on its plane, is left out rather than reported as zero beam,
        which would read as "no shade".
        """
        if len(index) == 0:
            return {}
        hour_keys = conditions["hour"].to_numpy()
        unique_hours = sorted({int(hour) for hour in hour_keys})
        out: dict[str, float] = {}
        for string in self.plant.strings:
            grouped = self._geometry_segments(string.string_id, unique_hours)
            weight = 0.0
            weighted = 0.0
            for segment, hours_in_segment in grouped:
                mask = np.isin(hour_keys, hours_in_segment)
                if not mask.any():
                    continue
                sub_index = index[mask]
                sub = conditions.loc[mask]
                result = self.physics.run(
                    sub_index,
                    segment,
                    ghi=pd.Series(sub["ghi"].to_numpy(), index=sub_index),
                    dni=pd.Series(sub["dni"].to_numpy(), index=sub_index),
                    dhi=pd.Series(sub["dhi"].to_numpy(), index=sub_index),
                    temp_air=pd.Series(sub["temp_c"].to_numpy(), index=sub_index),
                    wind_speed=pd.Series(sub["wind_ms"].to_numpy(), index=sub_index),
                    system_efficiency=self.plant.efficiency_of(string.string_id),
                    mount_type=string.mount_type,
                )
                poa = result.poa_global.to_numpy(dtype=float)
                beam = result.beam_share.to_numpy(dtype=float)
                ok = np.isfinite(poa) & np.isfinite(beam) & (poa > 0.0)
                weight += float(poa[ok].sum())
                weighted += float((poa[ok] * beam[ok]).sum())
            if weight > 0.0:
                out[string.string_id] = min(max(weighted / weight, 0.0), 1.0)
        return out

    def _actual_conditions(
        self, index: pd.DatetimeIndex, start_ts: int, end_ts: int
    ) -> pd.DataFrame | None:
        """Best available reconstruction of the conditions that actually occurred.

        Preference order: a measured GHI (or illuminance) sensor, then the
        source's shortest-horizon run for that hour.  Never a long-horizon
        forecast -- that would fold forecast error into the model correction.

        Air temperature and wind follow the same rule.  The cell-temperature
        model reads them, and a string on a still 35 degC afternoon runs
        several percent below the same string in a 20 degC breeze.  Left to
        the forecast, that difference lands in the learned correction as
        "weather-class weakness"; taken from the station it stays where it
        belongs, in the physics.  The forecast remains the base: a station
        value replaces it interval by interval where one exists, and a gap
        falls back rather than leaving a hole.
        """
        rows = self.store.latest_forecast(start_ts, end_ts, self.plant.forecast_source)
        hourly = self._hourly_frame(rows)
        if hourly.empty:
            return None

        conditions = self._downscale(index, hourly, apply_bias=False)
        epochs = np.array(
            [int(value.timestamp()) - INTERVAL_SECONDS // 2 for value in index]
        )
        measured = self._measured_ghi(start_ts, end_ts)
        if measured is not None and not measured.empty:
            aligned = measured.reindex(epochs)
            replace = aligned.notna().to_numpy()
            if replace.any():
                ghi = conditions["ghi"].to_numpy().copy()
                ghi[replace] = aligned.to_numpy()[replace]
                conditions["ghi"] = ghi
                # Components no longer match the measured GHI -- drop them and
                # let the physics layer decompose with Erbs instead of mixing a
                # measured global with a forecast split.
                conditions["dni"] = np.nan
                conditions["dhi"] = np.nan

        air = self._measured_air(start_ts, end_ts)
        if air is not None:
            aligned_air = air.reindex(epochs)
            for column in aligned_air.columns:
                station = aligned_air[column].to_numpy(dtype=float)
                replace = np.isfinite(station)
                if not replace.any():
                    continue
                values = conditions[column].to_numpy(dtype=float).copy()
                values[replace] = station[replace]
                conditions[column] = values
        return conditions

    def _measured_air(self, start_ts: int, end_ts: int) -> pd.DataFrame | None:
        """Station air temperature and wind, keyed by interval start.

        Only the quantities whose entity is configured *now* are returned.  A
        column left in the table by a sensor that has since been removed is
        history, not evidence -- the same rule the GHI path applies.  Missing
        cells stay ``NaN`` so the caller can fall back per interval; a frame
        with nothing usable collapses to ``None``.
        """
        sources = self.plant.weather_sources
        wanted = {
            column: bounds
            for column, entity, bounds in (
                ("temp_c", sources.temperature_entity, MEASURED_TEMP_RANGE_C),
                ("wind_ms", sources.wind_speed_entity, MEASURED_WIND_RANGE_MS),
            )
            if entity
        }
        if not wanted:
            return None
        rows = self.store.weather_actual_range(start_ts, end_ts)
        if not rows:
            return None
        frame = pd.DataFrame.from_records([dict(row) for row in rows])
        frame = frame.set_index("ts_utc").sort_index()
        out = pd.DataFrame(index=frame.index)
        for column, (low, high) in wanted.items():
            values = pd.to_numeric(frame[column], errors="coerce")
            out[column] = values.where((values >= low) & (values <= high))
        out = out.dropna(how="all")
        return out if not out.empty else None

    def _raw_measured_ghi(self, start_ts: int, end_ts: int) -> pd.Series | None:
        """Whatever the sensor reported, before it has been believed."""
        sources = self.plant.weather_sources
        if not (sources.ghi_entity or sources.illuminance_entity):
            return None
        rows = self.store.weather_actual_range(start_ts, end_ts)
        if not rows:
            return None
        values: dict[int, float] = {}
        for row in rows:
            if row["ghi_wm2"] is not None:
                values[int(row["ts_utc"])] = float(row["ghi_wm2"])
        if not values:
            return None
        return pd.Series(values).sort_index()

    def _calibrated_ghi(self, start_ts: int, end_ts: int) -> pd.Series | None:
        """The sensor's readings as this branch believes them.

        The live branch believes them as they are.  A branch carrying a curve
        scales each reading by what the curve says for the sun's height at
        that moment -- which is where the error lives, so a single factor
        would not do.

        Deliberately not inside ``_raw_measured_ghi``: the liveness check
        reads that one, and a curve rising with the morning would turn three
        identical readings from a stuck sensor into three different ones.
        """
        series = self._raw_measured_ghi(start_ts, end_ts)
        if series is None or self.calibration is None or not self.calibration.active:
            return series
        epochs = series.index.to_numpy()
        position = self.physics.solar_position(
            to_index(epochs + INTERVAL_SECONDS // 2)
        )
        elevation = position["apparent_elevation"].to_numpy()
        factors = np.array(
            [self.calibration.factor(float(value)) for value in elevation]
        )
        return series * factors

    def _believed_ghi(self, start_ts: int, end_ts: int) -> pd.Series | None:
        """The calibrated readings minus the ones a stuck sensor produced.

        A station that drops off the network leaves its last value in HA, and
        the collector's watchdog keeps writing it.  Left in, a morning of
        4.6 W/m2 reads as a black sky: the nowcast crushes the next hour, the
        learning physics sees no beam, and the bias model learns a source that
        overshoots tenfold.  Judged on the raw readings, since a curve would
        make identical values differ, and over a padded window, so a stuck
        stretch that began before ``start_ts`` is still recognised.
        """
        series = self._calibrated_ghi(start_ts, end_ts)
        if series is None or series.empty:
            return series
        pad = persistence.MIN_INTERVALS * INTERVAL_SECONDS
        raw = self._raw_measured_ghi(start_ts - pad, end_ts + pad)
        if raw is None or raw.empty:
            return series
        epochs = raw.index.to_numpy()
        clearsky = self.physics.clearsky(
            to_index(epochs + INTERVAL_SECONDS // 2)
        )["ghi"].to_numpy()
        stuck = persistence.frozen_runs(
            epochs, raw.to_numpy(dtype=float), clearsky, INTERVAL_SECONDS
        )
        if not stuck.any():
            return series
        kept = series[~series.index.isin(epochs[stuck])]
        return kept if not kept.empty else None

    def _measured_ghi(self, start_ts: int, end_ts: int) -> pd.Series | None:
        series = self._believed_ghi(start_ts, end_ts)
        if series is None:
            return None

        rejected = self.implausible_ghi_hours(start_ts, end_ts, series)
        if not rejected:
            return series
        hours = (series.index.to_numpy() // HOUR) * HOUR
        keep = ~np.isin(hours, list(rejected))
        kept = series[keep]
        return kept if not kept.empty else None

    # ------------------------------------------------------------------ #
    # irradiance plausibility
    # ------------------------------------------------------------------ #

    def implausible_ghi_hours(
        self,
        start_ts: int,
        end_ts: int,
        series: pd.Series | None = None,
    ) -> frozenset[int]:
        """Hours whose measured irradiance the array itself contradicts.

        Dropping the hour rather than correcting it is the conservative move:
        we can prove the sensor is wrong, but not by how much, and the forecast
        source is a serviceable second-best.  Silence is the common case -- a
        healthy sensor never trips this.
        """
        revision = self.calibration.revision if self.calibration else "unity"
        key = (int(start_ts), int(end_ts), revision)
        if self._implausible_key == key:
            return self._implausible_hours

        result = self._find_implausible_ghi_hours(start_ts, end_ts, series)
        self._implausible_key = key
        self._implausible_hours = result
        return result

    def _find_implausible_ghi_hours(
        self,
        start_ts: int,
        end_ts: int,
        series: pd.Series | None,
    ) -> frozenset[int]:
        if series is None:
            # The calibrated reading, not the raw one: the ceiling is the
            # energy the array actually made, and it has to be compared with
            # the irradiance this branch believes in.  Two call paths reach
            # here and they must not disagree about which number that is.
            series = self._believed_ghi(start_ts, end_ts)
        if series is None or series.empty:
            return frozenset()

        actual = self._plant_hourly_actual(start_ts, end_ts)
        if not actual:
            return frozenset()

        epochs = series.index.to_numpy()
        position = self.physics.solar_position(
            to_index(epochs + INTERVAL_SECONDS // 2)
        )
        elevation = position["apparent_elevation"].to_numpy()
        azimuth = position["azimuth"].to_numpy()
        ghi = series.to_numpy(dtype=float)
        hours = (epochs // HOUR) * HOUR

        expected_samples = HOUR // INTERVAL_SECONDS
        rejected: set[int] = set()
        for hour, per_string in actual.items():
            mask = hours == hour
            present = int(mask.sum())
            if present < expected_samples * GHI_HOUR_MIN_COVERAGE:
                # Too little of the hour was measured for its mean to stand
                # against a whole hour of energy.  Leaving the hour alone is
                # the safe outcome: an unjudged hour is still usable truth,
                # a wrongly rejected one is not.
                continue
            planes = self._planes_at(hour)
            if not planes:
                continue
            # Only strings that contributed a plane may contribute energy.  A
            # string with no geometry on record would otherwise be counted
            # against a ceiling that never made room for it, and accuse a
            # perfectly good sensor.
            measured_kwh = sum(
                kwh for string_id, kwh in per_string.items() if string_id in planes
            )
            ceiling = plant_ceiling_w(
                list(planes.values()), ghi[mask], elevation[mask], azimuth[mask]
            )
            # Both sides now describe the same, near-complete hour: the
            # coverage gate above guarantees the samples span it.
            if exceeds_ceiling(
                measured_kwh * 1000.0,
                float(np.mean(ceiling)),
                floor_w=judgement_floor(self._total_kwp()),
            ):
                rejected.add(int(hour))
        return frozenset(rejected)

    def _planes_at(self, hour: int) -> dict[str, Plane]:
        planes: dict[str, Plane] = {}
        for string in self.plant.strings:
            segment = self.geometry_at(string.string_id, hour)
            if segment is None:
                continue
            planes[string.string_id] = Plane(
                tilt_deg=segment.tilt_deg,
                azimuth_deg=segment.azimuth_deg,
                kwp=segment.kwp,
            )
        return planes

    def _plant_hourly_actual(
        self, start_ts: int, end_ts: int
    ) -> dict[int, dict[str, float]]:
        """Measured energy per hour per string, in kWh.

        Read from the five-minute rows rather than the hourly fold, and that is
        not an optimisation.  The fold is produced by the very learn cycle that
        wants this answer, one line after the check runs, so reading it here
        made the whole guard look at an empty table and quietly conclude that
        every sensor reading was fine.  The five-minute rows are written by the
        collector, independently of any cycle, so they are always already there.

        Only measured, well-covered intervals count.  A missing or censored
        string makes the sum too small, which can only ever *prevent* a
        rejection -- the safe direction for a test that overrules a sensor.
        """
        totals: dict[int, dict[str, float]] = {}
        for row in self.store.measured_5min_range(start_ts, end_ts):
            hour = int(row["ts_utc"]) // HOUR * HOUR
            bucket = totals.setdefault(hour, {})
            energy = (
                float(row["power_mean_w"]) * INTERVAL_SECONDS / HOUR / 1000.0
            )
            bucket[row["string_id"]] = bucket.get(row["string_id"], 0.0) + energy
        return totals

    # ------------------------------------------------------------------ #
    # hourly materialisation
    # ------------------------------------------------------------------ #

    def materialise_hourly(self, start_ts: int, end_ts: int) -> int:
        """Fold five-minute rows into ``string_hourly``.

        Hourly values are always derived, never measured separately, so the two
        can never drift apart.
        """
        written = 0
        payload: list[tuple[Any, ...]] = []
        for hour in range(floor_hour(start_ts), floor_hour(end_ts), HOUR):
            mid_index = to_index([hour + HOUR / 2])
            elevation = float(
                self.physics.solar_position(mid_index)["apparent_elevation"].iloc[0]
            )
            for string in self.plant.strings:
                rows = self.store.fivemin_range(
                    string.string_id, hour, hour + HOUR
                )
                if not rows:
                    continue
                folded = hourly_from_5min(
                    (
                        int(row["ts_utc"]),
                        row["energy_wh"],
                        float(row["coverage"]),
                        row["value_kind"],
                        row["limit_binding"],
                        row["limit_commanded_w"],
                    )
                    for row in rows
                )
                quality = assess(folded["coverage"], elevation).quality
                payload.append(
                    (
                        hour,
                        string.string_id,
                        folded["energy_kwh"],
                        folded["coverage"],
                        folded["curtailed_fraction"],
                        folded["limit_min_w"],
                        folded["limit_max_w"],
                        folded["limit_mean_w"],
                        folded["value_kind"],
                        quality,
                    )
                )
                written += 1
        self.store.upsert_hourly(payload)
        return written

    # ------------------------------------------------------------------ #
    # learning cycle
    # ------------------------------------------------------------------ #

    def learn_window(
        self, now_ts: int, max_hours: int = 48
    ) -> tuple[int, int] | None:
        """The hours the next learn pass would cover, without covering them.

        Separate from ``learn`` so the caller can ask both branches what they
        are about to look at and hand each the other's curtailment verdict for
        those hours -- which has to happen before either of them learns, or
        one would learn on a set of hours the other had already excluded.
        """
        last_closed = floor_hour(now_ts) - HOUR
        # Default zero, not "one hour back": on a cold start there may already
        # be days of collected data, and the ``max_hours`` clamp below is what
        # keeps the catch-up bounded.
        cursor = self.store.get_cursor(self._ns(CURSOR_LEARN), default=0)
        if cursor <= 0:
            # Cold start: look back a bounded window rather than crawling
            # whatever happens to be in the database.  A shadow branch starts
            # at the moment it was switched on instead: reaching back two days
            # would teach it hours the archive has not caught up with, and
            # "forward only" would already be broken on its first pass.
            start = (
                last_closed
                if self.shadow
                else max(0, last_closed - max_hours * HOUR)
            )
        else:
            # Warm start: continue exactly where the last run stopped.  Taking
            # max(cursor, now - max_hours) here would silently drop everything
            # older than the window after any downtime longer than it, and the
            # cursor would then jump past those hours for good.
            start = cursor
        if start > last_closed:
            return None
        # Advance by at most one window per run; the next hourly cycle picks up
        # the rest, so a long outage catches up over a few cycles instead of
        # blocking one of them for minutes.
        return start, min(last_closed + HOUR, start + max_hours * HOUR)

    def learn(self, now_ts: int, max_hours: int = 48) -> LearnStats:
        """Process every hour that has closed since the last run.

        Bounded by ``max_hours`` so a long outage cannot turn the first update
        after a restart into a multi-minute blocking job.
        """
        stats = LearnStats()
        # Before the window check below: the backfill answers a different
        # question than "what has closed since last time", and an upgrade
        # that lands between two hour boundaries would otherwise leave the
        # model empty -- and the nowcast off -- until the hour turns.
        # Live branch only.  Replaying 35 days of history through a shadow
        # branch's curve is the re-derivation this design exists to avoid --
        # and it would land on top of a model that was never empty, because
        # ``BiasBucket`` discounts an observation by its age only when the
        # timestamp is newer than the bucket's.
        if not self.shadow:
            stats.bias_backfilled = self.backfill_ghi_bias(now_ts)
            self.rescan_outages(now_ts)
        window = self.learn_window(now_ts, max_hours)
        if window is None:
            return stats
        start, end = window
        #: The hours this pass covered.  Diagnostics, and the only way to see
        #: from outside that a branch started where it said it would.
        self.last_window = window

        # Own verdict either way; only one branch records it.  The union with
        # the other branch's, which the caller supplies, is what both then
        # learn on -- see ``censored_hours``.
        self.own_censored = self.evaluate_curtailment(
            start, end, write=not self.shadow
        )
        if not self.shadow:
            # Right after the verdicts exist and while the raw rows are
            # certain to be there: a conversion pair from a curtailed interval
            # measures the limit, not the stage.  Shared with the other
            # branch, so the live one owns it.
            self.store.mark_conversion_censored(start, end)
        # Everything from here to the bias model describes *what happened*,
        # not what a branch concluded from it: the hourly fold, the chain
        # measurement, the plant aggregate.  One owner, so two branches cannot
        # write different answers to the same row.
        if not self.shadow:
            stats.hours_materialised = self.materialise_hourly(start, end)
            # After the fold, because it writes onto those rows -- and outside
            # the learning gate below, because this is a measurement of the
            # chain, not a correction to it.
            stats.chain_hours = self.store_chain_potential(start, end)
            # Must exist before compaction is allowed to drop the raw rows.
            self.store.materialise_plant_hourly(start, end)
        self._learn_ghi_bias(start, end, stats)

        if self.plant.learning_enabled:
            self._learn_effects(start, end, stats)

        # A shadow branch collects no observations of its own -- the map is
        # shared and has one author -- so its counter is always zero and this
        # trigger would never fire for it.  It still has to refit: the rows
        # underneath are the same ones, they keep growing, and a branch
        # forecasting all trial long with the map it loaded at startup would
        # lose the comparison for a reason that has nothing to do with the
        # calibration.  ``fit_shading`` decides for itself whether the
        # evidence has moved enough to be worth the work.
        if stats.shading_observations or self.shadow:
            self.fit_shading(now_ts)
        # After the censoring stamp above, so a curtailed interval cannot
        # reach the fit.  Cheap: a few thousand rows grouped in memory.  The
        # pairs are electrical and shared, so only the live branch fits them;
        # a shadow branch reads the result like any other consumer.
        if not self.shadow:
            stats.curves_learned = self.fit_curves(now_ts)
        stats.ghi_hours_rejected = len(self.implausible_ghi_hours(start, end))
        if not self.shadow and self.trial_archive:
            # After both branches have learned the window, so the union of
            # their curtailment verdicts is settled -- and only from the live
            # branch, because the archive holds one row per hour with both
            # branches in it.
            from .experiment import archive

            try:
                archive(self, start, end)
            except Exception:  # noqa: BLE001 - the archive is evidence, not forecast
                _LOGGER.exception("pvstrings: archiving trial hours failed")
        self.store.set_cursor(self._ns(CURSOR_LEARN), end)
        if not self.shadow:
            self.store.set_cursor(CURSOR_HOURLY, end)
        self.save_models(now_ts)
        return stats

    def _learn_effects(self, start_ts: int, end_ts: int, stats: LearnStats) -> None:
        index = self._midpoint_index(start_ts, end_ts)
        if len(index) == 0:
            return
        conditions = self._actual_conditions(index, start_ts, end_ts)
        if conditions is None:
            return

        classes = self._classify_hours(conditions)
        # Two passes over the same window, and they must stay two.  The shading
        # map is measured against physics that knows nothing about shading;
        # everything downstream is measured against physics that does.  Sharing
        # one pass between them would either blind the map to its own subject
        # or let the same shadow be subtracted twice.
        raw_interval, raw_beams = self._interval_power(
            index, conditions, apply_shading=False
        )
        per_interval, _shaded_beams = self._interval_power(index, conditions)
        hourly_physics = self._fold_hourly(per_interval)
        actual = {
            (row.ts_utc, row.string_id): row
            for row in self.store.hourly_range(start_ts, end_ts)
        }

        # The map is shared, so its observations have one author.  A shadow
        # branch still reads and applies the map -- scaled by its own beam
        # share, which is where part of the irradiance error reaches it.
        if not self.shadow:
            self._collect_shading(index, raw_interval, raw_beams, stats)

        for (hour, string_id), row in sorted(actual.items()):
            physics_kwh = hourly_physics.get(string_id, {}).get(hour)
            if physics_kwh is None:
                stats.skip("no_physics_row")
                continue
            if physics_kwh <= 0.0:
                # Legitimate at night, an anomaly in daylight -- and the two
                # were indistinguishable in the counter until now.
                stats.skip(
                    "night"
                    if row.quality == QUALITY_NIGHT
                    else "zero_physics_in_daylight"
                )
                continue
            if row.quality == QUALITY_NIGHT or row.energy_kwh is None:
                stats.skip("night" if row.quality == QUALITY_NIGHT else "no_energy")
                continue
            # Its own verdict, never the other branch's.  Learning on the
            # union looked like fairness -- both branches seeing one set of
            # hours -- but it changes the published model the moment a trial
            # starts beside it: an hour the live branch would have learned
            # from is discarded because a branch nobody asked about disagreed.
            # The comparison is where the two verdicts have to meet, and the
            # archive already carries their union for exactly that.
            #
            # ``own_censored`` and not just the stored kind, because the
            # stored kind is the *live* branch's conclusion: it is the one
            # that writes the stamp.  A shadow branch reading corrected
            # physics finds the limit binding where the live branch did not,
            # and without this it would learn a throttled hour as a loss of
            # the array's own -- its own verdict, computed and then ignored.
            value_kind = row.value_kind
            if self.shadow:
                # Its own verdict and nothing else.  The stored kind is the
                # live branch's conclusion -- it writes the stamp -- so a
                # branch that merely added to it could censor an hour the
                # live branch censored but it did not.  That is the same
                # asymmetry in the other direction: one branch learning from
                # fewer hours than it judged usable.
                censored = (hour, string_id) in self.own_censored
                if censored:
                    value_kind = VALUE_LOWER_BOUND
                elif value_kind == VALUE_LOWER_BOUND:
                    value_kind = VALUE_MEASURED
            if value_kind == VALUE_LOWER_BOUND:
                stats.censored_hours += 1

            quality = assess(row.coverage, 90.0, value_kind)
            if not quality.usable_for_learning:
                stats.skip("low_coverage")
                if not self.shadow:
                    self.store.add_exclusion(
                        hour,
                        "low_coverage",
                        string_id,
                        f"coverage={row.coverage:.2f}",
                    )
                continue

            weather, part = classes.get(hour) or self._fallback_class(hour)
            observation = Observation(
                string_id=string_id,
                weather=weather,
                part=part,
                measured_kwh=row.energy_kwh,
                physics_kwh=physics_kwh,
                weight=quality.weight,
                value_kind=value_kind,
            )
            declined = self.model.decline_reason(observation)
            if declined is not None:
                stats.skip(declined)
                if declined != "censored_and_consistent" and not self.shadow:
                    # Persist the numbers, not just the tally.  A counter that
                    # says "ratio_out_of_range: 4" cannot be told apart from a
                    # misconfigured kWp, a restart cutting an hour in half, or
                    # a genuinely broken sensor -- and on someone else's plant
                    # the counter is all support ever sees.  Consistent
                    # censored hours are left out: they are a healthy state and
                    # would bury the rest on any battery-coupled plant.
                    self.store.add_exclusion(
                        hour,
                        declined,
                        string_id,
                        f"physics={physics_kwh:.4f} measured={row.energy_kwh:.4f}"
                        f" ratio={row.energy_kwh / physics_kwh:.3f}"
                        f" weight={quality.weight:.2f}",
                    )
                continue
            if self.model.observe(observation):
                stats.observations_used += 1
            else:  # pragma: no cover - the two agree by construction
                stats.skip("declined")

    @staticmethod
    def _fold_hourly(
        per_interval: dict[str, dict[int, float]],
    ) -> dict[str, dict[int, float]]:
        """Interval watts -> hourly kWh, per string."""
        out: dict[str, dict[int, float]] = {}
        for string_id, values in per_interval.items():
            folded: dict[int, float] = {}
            for ts, power in values.items():
                hour = floor_hour(ts)
                folded[hour] = folded.get(hour, 0.0) + power * INTERVAL_SECONDS / HOUR / 1000.0
            out[string_id] = folded
        return out

    def _collect_shading(
        self,
        index: pd.DatetimeIndex,
        potentials: dict[str, dict[int, float]],
        beams: dict[str, dict[int, float]],
        stats: LearnStats,
    ) -> None:
        """Store raw shading observations for the sky map to be fitted from.

        Deliberately not rasterised on write: a fixed grid built from thin data
        is a lossy commitment.  Raw azimuth/elevation pairs can be binned any
        way we like once there is a year of them.

        Each row carries the physics watts and the string's POA beam share
        (from the raw, unshaded run) for the joint fit's nuisance terms.
        Recorded at collect time because the weather rows are pruned on a far
        shorter leash than the observations.
        """
        solar_position = self.physics.solar_position(index)
        epochs = [
            int(value.timestamp()) - INTERVAL_SECONDS // 2 for value in index
        ]

        payload: list[tuple[Any, ...]] = []
        for string in self.plant.strings:
            series = potentials.get(string.string_id)
            if not series:
                continue
            beam_series = beams.get(string.string_id, {})
            rows = {
                int(row["ts_utc"]): row
                for row in self.store.fivemin_range(
                    string.string_id, epochs[0], epochs[-1] + INTERVAL_SECONDS
                )
            }
            for position, ts in enumerate(epochs):
                row = rows.get(ts)
                if row is None or row["power_mean_w"] is None:
                    continue
                if row["value_kind"] != VALUE_MEASURED or row["limit_binding"]:
                    continue
                if row["coverage"] < SHADING_MIN_COVERAGE:
                    continue
                elevation = float(
                    solar_position["apparent_elevation"].iloc[position]
                )
                if elevation < SHADING_MIN_ELEVATION_DEG:
                    continue
                physics_w = series.get(ts)
                if not physics_w or physics_w <= 0:
                    continue
                ratio = float(row["power_mean_w"]) / physics_w
                if not 0.0 <= ratio <= SHADING_MAX_RATIO:
                    continue
                beam = beam_series.get(ts)
                payload.append(
                    (
                        ts,
                        string.string_id,
                        float(solar_position["azimuth"].iloc[position]),
                        elevation,
                        ratio,
                        float(row["coverage"]),
                        float(physics_w),
                        beam if beam is not None and np.isfinite(beam) else None,
                    )
                )
        self.store.add_shading_obs(payload)
        stats.shading_observations = len(payload)

    def rebase_shading(
        self,
        string_id: str,
        previous: GeometrySegment,
        until_ts: int,
        trusted: bool = False,
        since_ts: int = 0,
    ) -> dict[str, int]:
        """Re-express a string's observations after its geometry was corrected.

        A ratio is frozen against the plane the string was configured with
        when the row was collected.  Correcting that plane after the fact
        leaves every earlier row measured against the wrong one, and with a
        two-year half-life the map carries the error for as long.  The
        measurement itself is intact -- ``ratio * physics_w`` is the watts
        that were read -- so only the denominator moves, and nothing the
        plant has seen is thrown away.

        The denominator is scaled by the two planes' physics under the *same*
        conditions rather than recomputed outright.  Conditions reconstructed
        today are not the ones the collector saw -- a later weather run, a
        plausibility verdict that fell the other way -- and that difference
        cancels in the quotient where it would otherwise land in the map.

        ``until_ts`` is when the correction was made; rows from then on were
        collected against the current plane and are not read.  ``since_ts``
        is where ``previous`` began, for a history of several periods that is
        being replaced as a whole: each period is carried over on its own.  ``trusted``
        is for the caller that has just replaced the segment itself.  Anyone
        else is describing the past from memory, so the rows are asked first
        -- see ``_follows_previous`` -- and a repeated call changes nothing.
        That check guards against applying a correction twice; it is not
        proof against a plane that was never configured.

        Rows are left as they are where the conditions can no longer be
        reconstructed, and where they came from the hourly backfill, which has
        its own weather and its own service to rerun.  A row the collector
        would not have written against the current plane -- no physics, or a
        ratio outside its range -- is dropped.

        Returns counts: ``updated``, ``dropped``, ``kept``, ``out_of_reach``.
        """
        counts = {"updated": 0, "dropped": 0, "kept": 0, "out_of_reach": 0}
        history = self.store.geometry_history(string_id)
        span = self.store.shading_span(string_id)
        if not history or span is None:
            return counts
        string = self.plant.string(string_id)
        current = history[-1]
        start = max(
            floor_hour(span[0]),
            floor_hour(current.valid_from_ts_utc),
            floor_hour(since_ts),
        )
        end = min(floor_hour(span[1]) + HOUR, int(until_ts))
        #: ``(ts, ratio, stored physics, previous watts, current watts, beam)``
        #: -- the beam share already moved to the current plane.
        candidates: list[tuple[int, float, float, float, float, float]] = []
        while start < end:
            stop = min(start + SHADING_REBASE_CHUNK_DAYS * 86400, end)
            rows = [
                row
                for row in self.store.shading_obs_range(string_id, start, stop)
                if row["physics_w"] is not None
                and row["physics_w"] > 0
                and row["weight"] >= SHADING_MIN_COVERAGE
            ]
            index = self._midpoint_index(start, stop)
            conditions = (
                self._actual_conditions(index, start, stop) if rows else None
            )
            if conditions is None:
                counts["out_of_reach"] += len(rows)
            else:
                self._rebase_candidates(
                    string, previous, current, index, conditions, rows,
                    candidates, counts,
                )
            start = stop

        if not trusted and not self._follows_previous(candidates):
            counts["kept"] += len(candidates)
            return counts
        updates: list[tuple[int, float, float, float | None]] = []
        drops: list[int] = []
        for ts, ratio, stored, old_w, new_w, beam in candidates:
            if new_w <= 0:
                drops.append(ts)
                continue
            ratio = ratio * old_w / new_w
            if not 0.0 <= ratio <= SHADING_MAX_RATIO:
                drops.append(ts)
                continue
            updates.append(
                (ts, ratio, stored * new_w / old_w, beam if np.isfinite(beam) else None)
            )
        self.store.rewrite_shading_obs(string_id, updates, drops)
        counts["updated"] = len(updates)
        counts["dropped"] = len(drops)
        return counts

    @staticmethod
    def _follows_previous(
        candidates: Sequence[tuple[int, float, float, float, float, float]],
    ) -> bool:
        """Whether the rows' stored physics follows the previous plane.

        Asked of shape, not of level, and a day at a time.  Today's
        reconstruction of a day's conditions can sit off the collector's by a
        constant -- another weather run, a sensor that has since been added --
        and against a level test that offset alone picks whichever plane
        happens to be the lower one.  What an offset cannot imitate is how the
        two planes drift apart over the day, so each day's rows are centred
        first and then asked which plane leaves less unexplained.

        Rebasing mirrors every row across the two planes, so the answer flips
        with it: a second call finds the rows following the current plane and
        stops.  Planes that differ only by a factor leave nothing to ask --
        the two sums agree to rounding -- and the answer is no.
        """
        days: dict[int, list[tuple[float, float]]] = {}
        for ts, _ratio, stored, old_w, new_w, _beam in candidates:
            if new_w <= 0:
                continue
            # Against the current plane: how far off the row is, and how far
            # off it would be had it been collected against the previous one.
            days.setdefault(ts // 86400, []).append(
                (math.log(stored / new_w), math.log(old_w / new_w))
            )
        vote = 0.0
        for pairs in days.values():
            off = np.array([pair[0] for pair in pairs])
            as_previous = off - np.array([pair[1] for pair in pairs])
            vote += float(
                np.abs(as_previous - np.median(as_previous)).sum()
                - np.abs(off - np.median(off)).sum()
            )
        return vote < -SHADING_REBASE_MIN_VOTE

    def _plane_power(
        self,
        string: StringConfig,
        segment: GeometrySegment,
        index: pd.DatetimeIndex,
        conditions: pd.DataFrame,
    ) -> tuple[np.ndarray, np.ndarray]:
        """Unshaded DC watts and beam share of one plane, aligned with ``index``."""
        result = self.physics.run(
            index,
            segment,
            ghi=pd.Series(conditions["ghi"].to_numpy(), index=index),
            dni=pd.Series(conditions["dni"].to_numpy(), index=index),
            dhi=pd.Series(conditions["dhi"].to_numpy(), index=index),
            temp_air=pd.Series(conditions["temp_c"].to_numpy(), index=index),
            wind_speed=pd.Series(conditions["wind_ms"].to_numpy(), index=index),
            system_efficiency=self.plant.efficiency_of(string.string_id),
            mount_type=string.mount_type,
        )
        return (
            result.dc_power_w.to_numpy(dtype=float),
            result.beam_share.to_numpy(dtype=float),
        )

    def _rebase_candidates(
        self,
        string: StringConfig,
        previous: GeometrySegment,
        current: GeometrySegment,
        index: pd.DatetimeIndex,
        conditions: pd.DataFrame,
        rows: Sequence[Mapping[str, Any]],
        candidates: list[tuple[int, float, float, float, float, float]],
        counts: dict[str, int],
    ) -> None:
        was, was_beam = self._plane_power(string, previous, index, conditions)
        now, now_beam = self._plane_power(string, current, index, conditions)
        covered = conditions["covered"].to_numpy()
        position = {
            int(value.timestamp()) - INTERVAL_SECONDS // 2: offset
            for offset, value in enumerate(index)
        }
        for row in rows:
            ts = int(row["ts_utc"])
            offset = position.get(ts)
            # Intervals the source never covered carry filler, and physics
            # from filler says nothing about either plane.
            if offset is None or not covered[offset]:
                counts["out_of_reach"] += 1
                continue
            old_w, new_w = float(was[offset]), float(now[offset])
            if not np.isfinite(old_w) or old_w <= 0:
                # The previous plane saw no light here, so it cannot be what
                # this row was collected against.
                counts["kept"] += 1
                continue
            # Moved by the planes' difference, for the reason the watts are
            # moved by their quotient: the share as reconstructed today is not
            # the one the collector stored, and the fit weighs rows by it.
            beam = row["beam"]
            shift = float(now_beam[offset]) - float(was_beam[offset])
            candidates.append(
                (
                    ts,
                    float(row["ratio"]),
                    float(row["physics_w"]),
                    old_w,
                    new_w if np.isfinite(new_w) else 0.0,
                    float("nan")
                    if beam is None or not np.isfinite(shift)
                    else min(max(float(beam) + shift, 0.0), 1.0),
                )
            )

    def backfill_ghi_bias(self, now_ts: int) -> int:
        """Teach the bias model from the weather rows already on disk, once.

        The learn cycle only ever walks forward, so a model that starts empty
        -- a new installation, or one whose buckets changed shape -- would
        spend its first days uncorrected.  That is not only slower learning:
        the nowcast reads this model's evidence to decide how far to trust a
        measurement, so an empty bias model quietly switches the nowcast off
        as well, on exactly the plants that have the sensor to run it.

        The issues are kept for the score window anyway, so the evidence is
        already there; this pass simply reads it.  Guarded by its own cursor
        rather than by emptiness: a plant whose owner has just reset the
        learning wants an empty model, not one that refills itself from the
        history a second later.
        """
        if self.store.get_cursor(CURSOR_BIAS, default=0) > 0:
            return 0
        end = floor_hour(now_ts)
        start = end - BIAS_BACKFILL_DAYS * 86400
        # Claimed before the work, not after: two cycles can overlap around a
        # restart, and both would otherwise pass the guard and sum the same
        # history twice.  The ratio survives that -- both sums double -- but
        # the evidence count does not, and the nowcast reads it.  A crash
        # mid-pass leaves partial evidence that the normal cycle extends,
        # which is the cheaper failure.
        self.store.set_cursor(CURSOR_BIAS, end)
        stats = LearnStats()
        self._learn_ghi_bias(start, end, stats)
        if stats.bias_observations:
            # Saved here and not left to the caller: ``learn`` returns before
            # its own save whenever no hour has closed since the cursor, and
            # then a pass that ran perfectly would be lost on the next
            # restart -- with the marker already claimed, so it would never
            # run again.
            self.save_models(int(now_ts))
            _LOGGER.info(
                "pvstrings: bias model backfilled from %s past observations",
                stats.bias_observations,
            )
        return stats.bias_observations

    def _learn_ghi_bias(
        self, start_ts: int, end_ts: int, stats: LearnStats
    ) -> None:
        """Compare each forecast issue against what the irradiance turned out to be.

        Truth is a measured GHI sensor when the user has one; otherwise the
        source's own shortest-horizon run for the same target hour.  The second
        is not perfect truth, but it isolates *horizon* error, which is what the
        bias buckets are supposed to correct.
        """
        rows = self.store.forecast_for_verification(
            start_ts, end_ts, self.plant.forecast_source, max_horizon_h=72
        )
        if not rows:
            return

        by_hour: dict[int, list[Any]] = {}
        for row in rows:
            by_hour.setdefault(int(row["ts_utc"]), []).append(row)

        measured = self._measured_ghi(start_ts, end_ts)
        measured_hourly: dict[int, float] = {}
        if measured is not None and not measured.empty:
            frame = measured.to_frame("ghi")
            frame["hour"] = (frame.index // HOUR) * HOUR
            measured_hourly = {
                int(hour): float(value)
                for hour, value in frame.groupby("hour")["ghi"].mean().items()
            }

        for hour, issues in by_hour.items():
            truth = measured_hourly.get(hour)
            if truth is None:
                nowcasts = [
                    issue
                    for issue in issues
                    if issue["horizon_h"] <= NOWCAST_MAX_HORIZON_H
                    and issue["ghi_wm2"] is not None
                ]
                if not nowcasts:
                    continue
                truth = float(max(nowcasts, key=lambda r: r["issued_at_utc"])["ghi_wm2"])
            if truth <= 5.0:
                continue

            hour_local = datetime.fromtimestamp(hour, tz=self._tz).hour
            for issue in issues:
                if issue["ghi_wm2"] is None:
                    continue
                horizon = float(issue["horizon_h"])
                if horizon < 0:
                    # Issued after the hour it describes: that is an analysis,
                    # not a forecast.  It makes a fine yardstick (above) but
                    # scoring it would flatter the short-horizon buckets with
                    # hindsight.
                    continue
                if horizon <= NOWCAST_MAX_HORIZON_H and truth == issue["ghi_wm2"]:
                    continue
                if self.ghi_bias.observe(
                    hour_local=hour_local,
                    horizon_h=horizon,
                    measured_ghi=truth,
                    forecast_ghi=float(issue["ghi_wm2"]),
                    weight=bias_weight(truth),
                    # The hour the observation belongs to, so the bucket's
                    # memory runs in real time rather than in arrivals.
                    ts_utc=float(hour),
                ):
                    stats.bias_observations += 1

    # ------------------------------------------------------------------ #
    # scoring
    # ------------------------------------------------------------------ #

    def score(
        self, start_ts: int, end_ts: int, lead_time_h: float = 0.0
    ) -> dict[str, Any]:
        """WMAPE, nMAE and bias -- separately for uncensored and all hours.

        Only the uncensored figure describes model quality; the all-hours figure
        describes everyday usefulness.  Reporting a single number without saying
        which one it is, is how "78.6 % accuracy" ends up meaning nothing.
        """
        tally = _ScoreTally()
        self._tally(self.store.forecast_vs_actual(start_ts, end_ts, lead_time_h), tally)
        return {**self._scored(tally), "lead_time_h": lead_time_h}

    def score_day_ahead(self, days: int, now_ts: int) -> dict[str, Any]:
        """The same metrics, but against what we said the evening before.

        This is the figure the headline feature deserves: every published
        accuracy number until now compared an hour against the forecast issued
        minutes before it, which is a nowcast and flatters the model badly when
        the question being asked is "how much will tomorrow bring".

        Only *complete* local days count.  Half of today's production measured
        against a whole day of forecast would drag every window down for a
        reason that has nothing to do with forecast quality.
        """
        tally = _ScoreTally()
        for day_start, day_end, cutoff in self._day_ahead_windows(days, now_ts):
            self._tally(
                self.store.forecast_vs_actual_before(day_start, day_end, cutoff),
                tally,
                detailed=True,
            )

        result = self._scored(tally)
        result["issue_hour_local"] = DAY_AHEAD_ISSUE_HOUR_LOCAL
        result["history"] = _day_ahead_history(tally, self._running_day_ahead(now_ts))
        result["hourly_profile"] = _hourly_profile(tally)
        result["hourly_profile_by_string"] = _hourly_profile_by_string(tally)
        result["attribution"] = self._attribution(tally)
        if result["days_scored"] < MIN_SCORED_DAYS:
            # Silent about the number, honest about the basis: the counts stay
            # as they are so the attributes can show how far off publishing is.
            blank = dict.fromkeys(
                ("wmape", "nmae", "bias", "mae_kwh", "daily_bias_kwh")
            )
            for bucket in ("uncensored", "all_hours"):
                result[bucket] = {**result[bucket], **blank}
        return result

    def announced_kwh(self, start_ts: int, end_ts: int) -> float | None:
        """What the evening-before run said a window would bring.

        Hours without measurements are left out, as in the score: a string
        whose inverter stopped reporting produced an unknown amount, not
        nothing, and counting its forecast would read as a huge overshoot.
        """
        rows = self.store.forecast_vs_actual_before(
            start_ts, end_ts, self.day_ahead_cutoff(start_ts)
        )
        predicted = [
            row["potential_kwh"]
            for row in rows
            if row["potential_kwh"] and row["quality"] != QUALITY_MISSING
        ]
        return sum(predicted) if predicted else None

    def store_chain_potential(self, start_ts: int, end_ts: int) -> int:
        """Re-run the chain over closed hours with the irradiance that occurred.

        The published forecast carries two errors at once -- the irradiance it
        was handed, and what the chain made of it -- and no score can tell them
        apart from the outside.  Feeding the same physics, the same sky map and
        the same learned correction with the *measured* irradiance gives the
        third number that separates them: the distance to this is ours, the
        distance from the forecast to this is the source's.

        Only hours the sensor genuinely covered are written.  Without a sensor
        nothing is: ``_actual_conditions`` would fall back to the shortest
        forecast run, and the split would compare a forecast against itself and
        report a source error of nought.
        """
        measured = self._measured_ghi(start_ts, end_ts)
        if measured is None or measured.empty:
            return 0
        index = self._midpoint_index(start_ts, end_ts)
        if len(index) == 0:
            return 0
        conditions = self._actual_conditions(index, start_ts, end_ts)
        if conditions is None:
            return 0

        epochs = np.array(
            [int(value.timestamp()) - INTERVAL_SECONDS // 2 for value in index]
        )
        known = measured.reindex(epochs).notna().to_numpy()
        hour_keys = conditions["hour"].to_numpy()
        covered = {
            hour
            for hour in {int(value) for value in hour_keys}
            if known[hour_keys == hour].mean() >= CHAIN_MIN_MEASURED_SHARE
        }
        if not covered:
            return 0

        per_interval, _beams = self._interval_power(index, conditions)
        for string in self.plant.strings:
            values = per_interval.get(string.string_id)
            if not (string.max_power_w and values):
                continue
            # The published forecast respects the tracker ceiling.  A
            # counterfactual that did not would blame the chain for power the
            # channel could never have carried.
            for ts, power in values.items():
                values[ts] = min(power, string.max_power_w)

        classes = self._classify_hours(conditions)
        rows: list[tuple[float, int, str]] = []
        for string_id, hours in self._fold_hourly(per_interval).items():
            for hour, physics_kwh in hours.items():
                if hour not in covered:
                    continue
                correction = 1.0
                if self.plant.learning_enabled and physics_kwh > 0:
                    weather, part = classes.get(hour) or self._fallback_class(hour)
                    correction = self.model.factor(string_id, weather, part)
                rows.append((round(physics_kwh * correction, 4), hour, string_id))
        return self.store.update_chain_potential(rows)

    def _attribution(self, tally: "_ScoreTally") -> dict[str, Any]:
        """Split the score into "the forecast was wrong" and "we were wrong".

        Three ratios over the same days, against the measured energy and at the
        same granularity as ``wmape`` itself: what the published forecast cost
        end to end, what the chain costs when the irradiance is known, and how
        far the irradiance input alone moved the answer.  Daily rather than
        hourly on purpose -- a split that is two to three times larger than the
        number it explains reads as a worse plant instead of as an explanation.

        They are absolute errors, so the two parts do not add up to the whole:
        an over- and an under-shoot cancel in the total and cannot cancel
        here.

        Only days a measured irradiance covered enter, so while the record is
        still filling this is a smaller sample than the accuracy sensors run
        on -- ``days`` says how much smaller, and the two converge as the
        column fills.

        The chain figure flatters itself slightly: the learned correction it
        contains was fitted on these very hours. It is a regression signal for
        development, not a claim of accuracy on unseen days.
        """
        split = tally.attribution
        actual = sum(day[2] for day in split.daily.values())
        base: dict[str, Any] = {
            # String-hours, not clock hours: one row is one string in one hour,
            # which is what the score counts too.
            "samples": split.hours,
            "samples_scored": len(tally.every),
            "days": len(split.daily),
            "kwh_actual": round(actual, 3),
        }
        if len(split.daily) < MIN_SCORED_DAYS or actual <= 0:
            return {
                **base,
                "wmape_end_to_end": None,
                "wmape_chain": None,
                "wmape_source": None,
                "reason": (
                    REASON_COLLECTING
                    if self.plant.weather_sources.ghi_entity
                    or self.plant.weather_sources.illuminance_entity
                    else REASON_NO_IRRADIANCE_SENSOR
                ),
            }
        return {
            **base,
            "wmape_end_to_end": sum(
                abs(day[0] - day[2]) for day in split.daily.values()
            ) / actual,
            "wmape_chain": sum(
                abs(day[1] - day[2]) for day in split.daily.values()
            ) / actual,
            "wmape_source": sum(
                abs(day[0] - day[1]) for day in split.daily.values()
            ) / actual,
            "reason": None,
        }

    def _running_day_ahead(self, now_ts: int) -> tuple[str, dict[str, float]] | None:
        """Per string, what was announced for the day that is still running.

        ``None`` when nothing was issued before that day's cut-off, which is
        the honest answer on a fresh install and keeps the caller from
        publishing a zero that would read as a forecast of nothing.
        """
        today = datetime.fromtimestamp(now_ts, tz=self._tz).date()
        start = int(
            datetime(today.year, today.month, today.day, tzinfo=self._tz).timestamp()
        )
        nxt = today + timedelta(days=1)
        end = int(
            datetime(nxt.year, nxt.month, nxt.day, tzinfo=self._tz).timestamp()
        )
        sums = self.store.forecast_log_sum(start, end, self.day_ahead_cutoff(start))
        return (today.strftime("%Y-%m-%d"), sums) if sums else None

    def day_ahead_cutoff(self, day_start_ts: int) -> int:
        """The instant a local day's forecast is judged against.

        The evening before, at :data:`DAY_AHEAD_ISSUE_HOUR_LOCAL` local time.
        Anything issued later knows more than the reader did and would flatter
        the score.
        """
        day = datetime.fromtimestamp(day_start_ts, tz=self._tz).date()
        prev = day - timedelta(days=1)
        return int(
            datetime(
                prev.year,
                prev.month,
                prev.day,
                DAY_AHEAD_ISSUE_HOUR_LOCAL,
                tzinfo=self._tz,
            ).timestamp()
        )

    def _day_ahead_windows(
        self, days: int, now_ts: int
    ) -> Iterable[tuple[int, int, int]]:
        """``(day_start, day_end, cutoff)`` per complete local day, oldest first.

        Built from local calendar dates rather than by subtracting 86400, so the
        two days a year that are not twenty-four hours long still line up with
        the days a reader sees on the dashboard.
        """
        today = datetime.fromtimestamp(now_ts, tz=self._tz).date()
        for offset in range(days, 0, -1):
            day = today - timedelta(days=offset)
            nxt = day + timedelta(days=1)
            start = int(
                datetime(day.year, day.month, day.day, tzinfo=self._tz).timestamp()
            )
            yield (
                start,
                int(datetime(nxt.year, nxt.month, nxt.day, tzinfo=self._tz).timestamp()),
                self.day_ahead_cutoff(start),
            )

    def _tally(
        self, rows: Iterable[Any], tally: "_ScoreTally", detailed: bool = False
    ) -> None:
        """Fold paired hours into a running tally, in place.

        ``detailed`` additionally keeps what only the day-ahead score has a
        reader for: the days per string, and the split of the error into the
        irradiance input and the chain.
        """
        for row in rows:
            actual = row["energy_kwh"]
            predicted = row["potential_kwh"]
            if actual is None or predicted is None:
                continue
            if row["quality"] in (QUALITY_NIGHT, QUALITY_MISSING):
                continue
            local = datetime.fromtimestamp(int(row["ts_utc"]), tz=self._tz)
            day = local.strftime("%Y-%m-%d")
            tally.every.append((predicted, actual))
            tally.daily_all.setdefault(day, [0.0, 0.0])
            tally.daily_all[day][0] += predicted
            tally.daily_all[day][1] += actual
            if detailed:
                per_day = tally.daily_by_string.setdefault(str(row["string_id"]), {})
                bucket = per_day.setdefault(day, [0.0, 0.0])
                bucket[0] += predicted
                bucket[1] += actual
                slot = tally.hourly.setdefault(local.hour, [0.0, 0.0, set()])
                slot[0] += predicted
                slot[1] += actual
                slot[2].add(day)
                own = tally.hourly_by_string.setdefault(str(row["string_id"]), {})
                own_slot = own.setdefault(local.hour, [0.0, 0.0, set()])
                own_slot[0] += predicted
                own_slot[1] += actual
                own_slot[2].add(day)
                chain = row["chain_kwh"]
                if chain is not None:
                    # All three on the same hours, or the numbers would answer
                    # different questions and still be read side by side.
                    tally.attribution.add(day, predicted, float(chain), actual)
            if is_uncensored(row["value_kind"], row["curtailed_fraction"]):
                tally.uncensored.append((predicted, actual))
                tally.daily_uncensored.setdefault(day, [0.0, 0.0])
                tally.daily_uncensored[day][0] += predicted
                tally.daily_uncensored[day][1] += actual

    def _scored(self, tally: "_ScoreTally") -> dict[str, Any]:
        nameplate = self._total_kwp()
        return {
            "uncensored": _metrics(
                tally.uncensored, tally.daily_uncensored, nameplate
            ),
            "all_hours": _metrics(tally.every, tally.daily_all, nameplate),
            "hours_scored": len(tally.every),
            "hours_uncensored": len(tally.uncensored),
            "days_scored": len(tally.daily_all),
        }

    def _total_kwp(self) -> float:
        total = 0.0
        now = int(datetime.now(tz=timezone.utc).timestamp())
        for string in self.plant.strings:
            segment = self.geometry_at(string.string_id, now)
            if segment:
                total += segment.kwp
        return total

    def monthly_weights(self) -> list[float]:
        """Clear-sky seasonality of the plant, cached.

        Weighted by the strings' own geometry, so the seasonal extrapolation is
        right for a steep winter-facing balcony as well as a flat roof.
        """
        if self._monthly_weights is not None:
            return self._monthly_weights

        now = int(datetime.now(tz=timezone.utc).timestamp())
        weighted = np.zeros(12)
        total_kwp = 0.0
        for string in self.plant.strings:
            segment = self.geometry_at(string.string_id, now)
            if segment is None:
                continue
            share = np.array(
                self.physics.monthly_clearsky_share(
                    segment.tilt_deg, segment.azimuth_deg
                )
            )
            weighted += share * segment.kwp
            total_kwp += segment.kwp
        if total_kwp <= 0:
            self._monthly_weights = [1.0 / 12.0] * 12
        else:
            weighted /= weighted.sum()
            self._monthly_weights = [float(value) for value in weighted]
        return self._monthly_weights


def _metrics(
    pairs: Sequence[tuple[float, float]],
    daily: Mapping[str, Sequence[float]],
    nameplate_kwp: float,
) -> dict[str, float | None]:
    """Two granularities in one dict, which the callers have to keep straight.

    ``wmape`` and ``daily_bias_kwh`` are about **days**; ``bias``, ``mae_kwh``
    and ``nmae`` are means over **hours**.  Mixing them up turns "0.4 kWh too
    high" from a daily statement into an hourly one and back, so anything that
    publishes these has to say which is which.
    """
    if not pairs:
        return {
            "wmape": None,
            "nmae": None,
            "bias": None,
            "mae_kwh": None,
            "daily_bias_kwh": None,
            "n": 0,
            "days": len(daily),
        }

    abs_error = sum(abs(p - a) for p, a in pairs)
    signed_error = sum(p - a for p, a in pairs)

    daily_actual = sum(values[1] for values in daily.values())
    daily_abs = sum(abs(values[0] - values[1]) for values in daily.values())
    daily_signed = sum(values[0] - values[1] for values in daily.values())
    wmape = daily_abs / daily_actual if daily_actual > 0 else None

    nmae = abs_error / len(pairs) / nameplate_kwp if nameplate_kwp > 0 else None

    return {
        "wmape": round(wmape, 4) if wmape is not None else None,
        "nmae": round(nmae, 5) if nmae is not None else None,
        "bias": round(signed_error / len(pairs), 5),
        "mae_kwh": round(abs_error / len(pairs), 5),
        # Per day, and signed: "typically half a kilowatt-hour too optimistic"
        # is a sentence somebody can act on, which the hourly mean above is not.
        "daily_bias_kwh": round(daily_signed / len(daily), 5) if daily else None,
        "n": len(pairs),
        "days": len(daily),
    }
