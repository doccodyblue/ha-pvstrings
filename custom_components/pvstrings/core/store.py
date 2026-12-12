"""SQLite persistence.

All timestamps are Unix epoch seconds in UTC.  Local time is derived on
display and never stored: DST creates duplicate and missing local hours, which
makes local time unusable as a primary key.

Every method here is synchronous and blocking.  The Home Assistant layer is
responsible for pushing calls into the executor -- the core must stay usable
from a plain script.
"""

from __future__ import annotations

import logging
import sqlite3
import threading
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Iterator, Mapping, Sequence

from .config import INTERVAL_SECONDS, GeometrySegment
from .pricing import PricedTotals

HOUR = 3600
#: A conversion pair thinner than this describes the gaps, not the stage: the
#: two sides are then averaged over different parts of the interval.  The same
#: floor the interval statistics use.
MIN_PAIR_COVERAGE = 0.8
from .quality import VALUE_MEASURED

#: Shading observations older than this are thinned to a quarter of their
#: density.  Recent sky deserves full resolution; last spring does not, and
#: the whole table is re-read on every refit.
SHADING_THIN_DAYS = 120

_LOGGER = logging.getLogger(__name__)

SCHEMA_VERSION = 17

_SCHEMA = """
CREATE TABLE IF NOT EXISTS string_geometry (
    string_id         TEXT    NOT NULL,
    valid_from_ts_utc INTEGER NOT NULL,
    azimuth_deg       REAL    NOT NULL,
    tilt_deg          REAL    NOT NULL,
    kwp               REAL    NOT NULL,
    temp_coeff        REAL    NOT NULL DEFAULT -0.004,
    note              TEXT,
    PRIMARY KEY (string_id, valid_from_ts_utc)
);

CREATE TABLE IF NOT EXISTS string_5min (
    ts_utc            INTEGER NOT NULL,
    string_id         TEXT    NOT NULL,
    energy_wh         REAL,
    power_mean_w      REAL,
    coverage          REAL    NOT NULL,
    sample_count      INTEGER NOT NULL,
    limit_commanded_w REAL,
    limit_binding     INTEGER,
    value_kind        TEXT    NOT NULL,
    -- Why limit_binding is 1, as curtailment.REASON_* bits; 0 judged free,
    -- NULL never judged (or judged before reasons were recorded).
    limit_reasons     INTEGER,
    PRIMARY KEY (ts_utc, string_id)
);
CREATE INDEX IF NOT EXISTS ix_string_5min_string ON string_5min (string_id, ts_utc);

-- Measured pairs across one conversion stage, for learning its efficiency
-- curve later.  Self-contained on purpose: string_5min is raw telemetry and
-- is compacted away, these are training data and outlive it.
--
-- ``members`` records which strings fed the input *at measuring time* --
-- group membership is editable, and re-deriving it later would censor a
-- pair against strings that were not in it.  ``curtailable`` records
-- whether anything could have held this scope back, which is what makes an
-- unjudged interval readable: no limit and no battery means nothing could
-- bind, otherwise a NULL verdict is unknown and the pair is unusable.
-- ``censored`` stays NULL until physics has judged, same as limit_binding.
CREATE TABLE IF NOT EXISTS conversion_5min (
    ts_utc      INTEGER NOT NULL,
    scope_id    TEXT    NOT NULL,  -- group_id (inverter) / string_id (mppt)
    stage       TEXT    NOT NULL,  -- 'inverter' | 'mppt'
    in_w        REAL,
    out_w       REAL,
    coverage    REAL    NOT NULL,
    members     TEXT    NOT NULL,  -- comma-separated string ids
    curtailable INTEGER NOT NULL,
    censored    INTEGER,
    PRIMARY KEY (ts_utc, scope_id, stage)
);
CREATE INDEX IF NOT EXISTS ix_conversion_scope
    ON conversion_5min (scope_id, stage, ts_utc);

CREATE TABLE IF NOT EXISTS weather_actual_5min (
    ts_utc       INTEGER PRIMARY KEY,
    temp_c       REAL,
    humidity_pct REAL,
    wind_ms      REAL,
    rain_mm      REAL,
    pressure_hpa REAL,
    ghi_wm2      REAL,
    lux          REAL
);

CREATE TABLE IF NOT EXISTS weather_forecast (
    issued_at_utc        INTEGER NOT NULL,
    ts_utc               INTEGER NOT NULL,
    source               TEXT    NOT NULL,
    horizon_h            INTEGER NOT NULL,
    ghi_wm2              REAL,
    dni_wm2              REAL,
    dhi_wm2              REAL,
    temp_c               REAL,
    clouds_pct           REAL,
    wind_ms              REAL,
    humidity_pct         REAL,
    rain_mm              REAL,
    rain_probability_pct REAL,
    pressure_hpa         REAL,
    components_plausible INTEGER,
    PRIMARY KEY (issued_at_utc, ts_utc, source)
);
CREATE INDEX IF NOT EXISTS ix_weather_forecast_ts ON weather_forecast (ts_utc, source);

CREATE TABLE IF NOT EXISTS plant_state_5min (
    ts_utc          INTEGER PRIMARY KEY,
    battery_soc_pct REAL,
    battery_power_w REAL,
    grid_power_w    REAL,
    house_load_w    REAL,
    -- Major currency per kWh, as the tariff stood while this interval ran.
    -- Recorded rather than derived: an hour valued at today's price is not
    -- what that hour cost.  NULL means no price sensor covered it, which is
    -- every hour on a plant with a fixed tariff and every hour before one was
    -- configured; those fall back to the configured price.  Negative is a real
    -- market state and is stored as it arrived.
    import_price_per_kwh REAL,
    export_price_per_kwh REAL
);

-- A curtailment group's own battery, where it has one.  Kept apart from
-- plant_state_5min: a site with one battery per inverter has as many of
-- these as groups, and the plant-level column stays what it always was.
-- Only read to judge whether a full battery held the group back, so it is
-- never folded into an aggregate and simply ages out with the raw rows.
CREATE TABLE IF NOT EXISTS group_state_5min (
    ts_utc          INTEGER NOT NULL,
    group_id        TEXT    NOT NULL,
    battery_soc_pct REAL,
    -- + = charging, normalised at collection; and the limit it accepted.
    charge_power_w  REAL,
    charge_limit_w  REAL,
    battery_temp_c  REAL,
    PRIMARY KEY (ts_utc, group_id)
);

CREATE TABLE IF NOT EXISTS plant_hourly (
    ts_utc          INTEGER PRIMARY KEY,
    imported_kwh    REAL,
    exported_kwh    REAL,
    house_kwh       REAL,
    battery_soc_pct REAL,
    -- The hour's time-mean of the two above.  The hour is the resolution of
    -- the record: a tariff that switches price on the half hour is valued at
    -- the hour's mean, and the additive way out would be a price_15min
    -- aggregate on this same pattern.
    import_price_per_kwh REAL,
    export_price_per_kwh REAL
);

CREATE TABLE IF NOT EXISTS string_hourly (
    ts_utc             INTEGER NOT NULL,
    string_id          TEXT    NOT NULL,
    energy_kwh         REAL,
    coverage           REAL    NOT NULL,
    curtailed_fraction REAL    NOT NULL,
    limit_min_w        REAL,
    limit_max_w        REAL,
    limit_mean_w       REAL,
    value_kind         TEXT    NOT NULL,
    quality            TEXT    NOT NULL,
    -- What the chain would have said for this hour had it known the
    -- irradiance that actually occurred: the same physics, the same map, the
    -- same learned correction, fed the measured GHI instead of the forecast
    -- one.  NULL wherever no measurement covers the hour, which is every hour
    -- on a plant without an irradiance sensor.  It is what separates "the
    -- weather forecast was wrong" from "our chain was wrong".
    chain_kwh          REAL,
    PRIMARY KEY (ts_utc, string_id)
);
CREATE INDEX IF NOT EXISTS ix_string_hourly_string ON string_hourly (string_id, ts_utc);

CREATE TABLE IF NOT EXISTS forecast_log (
    issued_at_utc INTEGER NOT NULL,
    ts_utc        INTEGER NOT NULL,
    string_id     TEXT    NOT NULL,
    potential_kwh REAL    NOT NULL,
    method        TEXT    NOT NULL,
    -- The same run with every learned layer switched off (apply_learning=False)
    -- on the same weather issue: the baseline a learning gain is measured
    -- against.  NULL on rows logged before v9.
    baseline_kwh  REAL,
    unshaded_kwh  REAL,
    PRIMARY KEY (issued_at_utc, ts_utc, string_id)
);
-- With the issue time in the key, "newest issue at or before a cut-off" is one
-- index seek per hour instead of a scan and a sort -- the pairing runs it for
-- every measured hour of every score window.
CREATE INDEX IF NOT EXISTS ix_forecast_log_issue
    ON forecast_log (ts_utc, string_id, issued_at_utc);

-- One row per closed local week, written once and never compacted: day-ahead
-- issues only live for the score window, so a week has to be persisted while
-- they still exist.  Grows by 52 small rows a year, on purpose.
CREATE TABLE IF NOT EXISTS accuracy_weekly (
    week_start      TEXT    PRIMARY KEY,
    start_ts_utc    INTEGER NOT NULL,
    end_ts_utc      INTEGER NOT NULL,
    closed_at_utc   INTEGER NOT NULL,
    backfilled      INTEGER NOT NULL,
    payload_version INTEGER NOT NULL,
    payload         TEXT    NOT NULL
);

CREATE TABLE IF NOT EXISTS shading_obs (
    ts_utc        INTEGER NOT NULL,
    string_id     TEXT    NOT NULL,
    azimuth_deg   REAL    NOT NULL,
    elevation_deg REAL    NOT NULL,
    ratio         REAL    NOT NULL,
    weight        REAL    NOT NULL,
    -- The two nuisance-term inputs of the joint fit: the denominator's watts
    -- (so a bright string outweighs a sliver of dawn when the plant-wide
    -- moment is estimated) and the beam share of the moment's irradiance (so
    -- overcast rows cannot vote a beam shadow away).  NULL on rows written
    -- before v4.
    physics_w     REAL,
    beam          REAL,
    PRIMARY KEY (ts_utc, string_id)
);

CREATE TABLE IF NOT EXISTS model_effects (
    scope      TEXT NOT NULL,
    key        TEXT NOT NULL,
    value      REAL NOT NULL DEFAULT 0.0,
    n_eff      REAL NOT NULL DEFAULT 0.0,
    updated_at INTEGER,
    PRIMARY KEY (scope, key)
);

CREATE TABLE IF NOT EXISTS ghi_bias (
    source      TEXT    NOT NULL,
    hour_local  INTEGER NOT NULL,
    horizon_bkt TEXT    NOT NULL,
    log_factor  REAL    NOT NULL DEFAULT 0.0,
    n_eff       REAL    NOT NULL DEFAULT 0.0,
    updated_at  INTEGER,
    PRIMARY KEY (source, hour_local, horizon_bkt)
);

-- The same buckets, kept as the two sums the correction is a ratio of.  A
-- separate table, not new columns: the v1 rows hold a mean of log ratios,
-- from which the sums cannot be recovered, and reading them as if they were
-- sums would invent evidence.  They stay untouched, and a bucket that has
-- not been seen since the change is simply neutral until it refills -- which
-- takes a day or two, since every issue feeds it.
CREATE TABLE IF NOT EXISTS ghi_bias_v2 (
    source       TEXT    NOT NULL,
    hour_local   INTEGER NOT NULL,
    horizon_bkt  TEXT    NOT NULL,
    measured_sum REAL    NOT NULL DEFAULT 0.0,
    forecast_sum REAL    NOT NULL DEFAULT 0.0,
    n_eff        REAL    NOT NULL DEFAULT 0.0,
    updated_at   INTEGER,
    PRIMARY KEY (source, hour_local, horizon_bkt)
);

-- What the irradiance sensor said, beside what an independent reference says
-- it should have said.  Diagnosis only: nothing in the forecast reads this.
--
-- Raw pairs rather than a fitted ratio, because the fit is the part most
-- likely to be wrong later: a station that reads low at dawn and true at noon
-- needs the curve, and a curve cannot be recovered from a stored average.
-- The reference may be NULL -- the archive lags about a week, so the measured
-- hour is banked first and the reference filled in when it arrives.
--
-- ``epoch`` is the owner's answer to "is this still the same instrument in the
-- same place": moving it, replacing it, cleaning a fouled dome or changing
-- the lux divisor all start a new one, and rows from different epochs are
-- never pooled.
CREATE TABLE IF NOT EXISTS irradiance_reference (
    ts_utc        INTEGER NOT NULL,
    epoch         INTEGER NOT NULL DEFAULT 0,
    measured_wm2  REAL    NOT NULL,
    measured_from TEXT    NOT NULL,
    reference_wm2 REAL,
    reference_src TEXT,
    -- A second product's reading of the same hour.  One reanalysis product
    -- cannot state its own error; where two disagree, at least one is wrong,
    -- and the band they disagree in keeps less of its correction.
    cross_wm2     REAL,
    cross_src     TEXT,
    fetched_at    INTEGER,
    elevation_deg REAL,
    azimuth_deg   REAL,
    air_mass      REAL,
    PRIMARY KEY (ts_utc, epoch)
);
CREATE INDEX IF NOT EXISTS ix_irradiance_reference_pending
    ON irradiance_reference (ts_utc) WHERE reference_wm2 IS NULL;
-- ``ix_irradiance_reference_cross_pending`` belongs with the ALTERs below,
-- not here: this script runs first, so on a database that predates the
-- column a partial index naming it fails -- and takes the whole setup with
-- it.

-- One row per scored hour of the calibration trial: what each branch
-- predicted, what arrived, and how clear the sky was.  Its own table because
-- the forecast log is compacted after 35 days -- of 56 trial days only 35
-- day-ahead issues would survive -- and because a quantile over the whole
-- trial cannot be rebuilt from weekly quantiles.  Never purged: it is a few
-- hundred rows a month and it is the evidence the decision rests on.
CREATE TABLE IF NOT EXISTS experiment_hours (
    ts_utc      INTEGER NOT NULL,
    string_id   TEXT    NOT NULL,
    actual_kwh  REAL,
    -- The last issue before the hour began, so the nowcast is included.
    live_kwh    REAL,
    shadow_kwh  REAL,
    -- The evening-before issue, where the bias model and the weather class
    -- dominate and the nowcast does not reach.
    live_da_kwh REAL,
    shadow_da_kwh REAL,
    -- Raw measured irradiance over clear-sky.  Raw on purpose: it has to
    -- select the same hours for both branches, and it is used by rank, which
    -- no scale error can disturb.
    clearness   REAL,
    censored    INTEGER,
    -- Which trial the row belongs to: the sensor epoch it was measured under
    -- and the curve the calibrated branch was reading with.  Without them a
    -- sensor swap or a reset would leave the old trial's hours in place and
    -- the new one's verdict would be drawn mostly from them.
    epoch       INTEGER NOT NULL DEFAULT 0,
    curve       TEXT,
    PRIMARY KEY (ts_utc, string_id)
);

CREATE TABLE IF NOT EXISTS exclusions (
    ts_utc    INTEGER NOT NULL,
    string_id TEXT    NOT NULL DEFAULT '',
    reason    TEXT    NOT NULL,
    detail    TEXT,
    PRIMARY KEY (ts_utc, string_id, reason)
);

CREATE TABLE IF NOT EXISTS learning_cursor (
    name       TEXT PRIMARY KEY,
    ts_utc     INTEGER NOT NULL
);
"""


@dataclass(frozen=True, slots=True)
class HourlyRow:
    ts_utc: int
    string_id: str
    energy_kwh: float | None
    coverage: float
    curtailed_fraction: float
    limit_min_w: float | None
    limit_max_w: float | None
    limit_mean_w: float | None
    value_kind: str
    quality: str


class Store:
    """Thread-safe SQLite wrapper.

    A single connection guarded by a lock is enough here: writes are small and
    infrequent (one batch every five minutes), and it keeps the WAL file from
    being touched by several connections at once on network storage.
    """

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self._lock = threading.RLock()
        self._conn: sqlite3.Connection | None = None
        self._closed = False
        self._geometry_cache: dict[str, list[GeometrySegment]] = {}

    # -- lifecycle --------------------------------------------------------- #

    def connect(self) -> None:
        with self._lock:
            self._connect_locked()

    def _connect_locked(self) -> None:
        """Caller holds ``_lock``."""
        if self._closed:
            raise RuntimeError("store is closed")
        if self._conn is not None:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(
            self.path, check_same_thread=False, isolation_level=None, timeout=30.0
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA busy_timeout=30000")
        self._conn = conn
        self._migrate()

    def close(self) -> None:
        """Close for good.

        Not just "close": a late arrival -- a background fetch whose HTTP
        response came back after the entry was unloaded -- would otherwise
        find ``_conn is None``, reconnect, and leave the old coordinator
        writing to a database nobody is watching any more.
        """
        with self._lock:
            self._closed = True
            if self._conn is not None:
                self._conn.close()
                self._conn = None

    def __enter__(self) -> "Store":
        self.connect()
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    @contextmanager
    def _tx(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            # Inside the lock, both of them: checked outside it, a thread
            # could pass the check, lose the processor to a close, and
            # reconnect the store it was just told was finished.
            self._require_open()
            self._conn.execute("BEGIN")
            try:
                yield self._conn
            except Exception:
                self._conn.execute("ROLLBACK")
                raise
            self._conn.execute("COMMIT")

    def _query(self, sql: str, params: Sequence[Any] = ()) -> list[sqlite3.Row]:
        with self._lock:
            self._require_open()
            assert self._conn is not None
            return self._conn.execute(sql, params).fetchall()

    def _require_open(self) -> None:
        """Caller holds ``_lock``."""
        if self._closed:
            raise RuntimeError("store is closed")
        if self._conn is None:
            self._connect_locked()

    def _migrate(self) -> None:
        assert self._conn is not None
        pending: int | None = None
        with self._lock:
            current = self._conn.execute("PRAGMA user_version").fetchone()[0]
            self._conn.executescript(_SCHEMA)
            if current == 4:
                # v4 wrote *horizontal* beam shares; v5 stores the POA share.
                # Nulled rows take the beam_known=False path (down-weighted,
                # never inverted).  Before the version stamp, so a crash
                # cannot leave a db marked v5 with horizontal values inside.
                # Column check first: a v4 stamp without the column exists
                # when the v4 migration itself crashed mid-way.
                columns = {
                    row[1]
                    for row in self._conn.execute("PRAGMA table_info(shading_obs)")
                }
                if "beam" in columns:
                    self._conn.execute("UPDATE shading_obs SET beam = NULL")
            if current < 11:
                # Every effect below was learned against a daypart that could
                # be wrong -- see the v11 note in the changelog.  A plant far
                # enough east never reached "morning" at all and filed those
                # hours as afternoon; one far enough west did the reverse.
                # The three scopes go together because they are fitted
                # together: ``string`` learns what ``plant`` left unexplained,
                # so a misfiled plant bucket moved it too.
                #
                # Dropped rather than corrected: an effect is a decayed mean,
                # and the observations that formed it are not recoverable from
                # it.  They refill from new hours within days.  The GHI bias,
                # the shading map and the conversion curves never saw a daypart
                # and are deliberately left alone.  No migration here had
                # discarded learned state before this one -- ``reset_learning``
                # does, but that is the owner asking for it.
                #
                # Before the version stamp, so a crash cannot leave a database
                # marked v11 with the old effects still inside.  A fresh
                # database runs this too, against empty tables; guarding it
                # would be logic no test can tell apart from its absence.
                self._conn.execute(
                    "DELETE FROM model_effects WHERE scope IN (?, ?, ?)",
                    ("plant", "string", "string_daypart"),
                )
            if current < SCHEMA_VERSION:
                _LOGGER.debug(
                    "pvstrings schema %s -> %s at %s", current, SCHEMA_VERSION, self.path
                )
                pending = current
                self._conn.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
        # Unconditional, not gated on the version: the version stamp above is
        # written before the ALTERs run, so a crash between the two would
        # leave a database marked current with the columns missing -- and a
        # version-gated check would then never look again.  A PRAGMA per
        # connect is what the self-healing costs.
        with self._lock:
            columns = {
                row[1]
                for row in self._conn.execute("PRAGMA table_info(shading_obs)")
            }
            if "physics_w" not in columns:
                self._conn.execute(
                    "ALTER TABLE shading_obs ADD COLUMN physics_w REAL"
                )
            if "beam" not in columns:
                self._conn.execute("ALTER TABLE shading_obs ADD COLUMN beam REAL")
            hourly_columns = {
                row[1]
                for row in self._conn.execute("PRAGMA table_info(string_hourly)")
            }
            if "chain_kwh" not in hourly_columns:
                self._conn.execute(
                    "ALTER TABLE string_hourly ADD COLUMN chain_kwh REAL"
                )
            irradiance_columns = {
                row[1]
                for row in self._conn.execute(
                    "PRAGMA table_info(irradiance_reference)"
                )
            }
            trial_columns = {
                row[1]
                for row in self._conn.execute(
                    "PRAGMA table_info(experiment_hours)"
                )
            }
            if trial_columns:
                for column, kind in (
                    ("epoch", "INTEGER NOT NULL DEFAULT 0"),
                    ("curve", "TEXT"),
                ):
                    if column not in trial_columns:
                        self._conn.execute(
                            f"ALTER TABLE experiment_hours ADD COLUMN {column} {kind}"
                        )
            for column, kind in (("cross_wm2", "REAL"), ("cross_src", "TEXT")):
                if column not in irradiance_columns:
                    self._conn.execute(
                        f"ALTER TABLE irradiance_reference ADD COLUMN {column} {kind}"
                    )
            # Only now can a partial index name the column.  An hour that
            # already has a primary reference is invisible to the pending
            # index, so without this queue the whole back catalogue would
            # never be revisited for a second opinion.
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS ix_irradiance_reference_cross_pending"
                " ON irradiance_reference (ts_utc) WHERE cross_wm2 IS NULL"
            )
            log_columns = {
                row[1]
                for row in self._conn.execute("PRAGMA table_info(forecast_log)")
            }
            for column in ("baseline_kwh", "unshaded_kwh", "calibrated_kwh"):
                if column not in log_columns:
                    self._conn.execute(
                        f"ALTER TABLE forecast_log ADD COLUMN {column} REAL"
                    )
            # Superseded by ix_forecast_log_issue, which has it as a prefix.
            self._conn.execute("DROP INDEX IF EXISTS ix_forecast_log_ts")
            fivemin_columns = {
                row[1]
                for row in self._conn.execute("PRAGMA table_info(string_5min)")
            }
            if "limit_reasons" not in fivemin_columns:
                self._conn.execute(
                    "ALTER TABLE string_5min ADD COLUMN limit_reasons INTEGER"
                )
            group_columns = {
                row[1]
                for row in self._conn.execute(
                    "PRAGMA table_info(group_state_5min)"
                )
            }
            for column in ("charge_power_w", "charge_limit_w", "battery_temp_c"):
                if column not in group_columns:
                    self._conn.execute(
                        f"ALTER TABLE group_state_5min ADD COLUMN {column} REAL"
                    )
            for table in ("plant_state_5min", "plant_hourly"):
                plant_columns = {
                    row[1]
                    for row in self._conn.execute(f"PRAGMA table_info({table})")
                }
                for column in ("import_price_per_kwh", "export_price_per_kwh"):
                    if column not in plant_columns:
                        self._conn.execute(
                            f"ALTER TABLE {table} ADD COLUMN {column} REAL"
                        )
        if pending is not None and pending < 3:
            # ``CREATE TABLE IF NOT EXISTS`` in _SCHEMA only shapes a *new*
            # database; an existing one keeps its old columns and every insert
            # would fail on the arity.  Adding it is cheap and the old rows
            # legitimately stay NULL -- the source was never asked for it.
            with self._lock:
                columns = {
                    row[1]
                    for row in self._conn.execute(
                        "PRAGMA table_info(weather_forecast)"
                    )
                }
                if "rain_probability_pct" not in columns:
                    self._conn.execute(
                        "ALTER TABLE weather_forecast "
                        "ADD COLUMN rain_probability_pct REAL"
                    )
        if pending is not None and pending < 2:
            # plant_hourly became the source for whole-hour grid figures, and
            # those are read over the whole period since commissioning.  Without
            # this backfill an upgrading install would read zero export for all
            # of its history and its lifetime savings would jump.
            folded = self.materialise_plant_hourly()
            if folded:
                _LOGGER.info(
                    "pvstrings: folded %s existing hours into plant_hourly", folded
                )

    # -- geometry ---------------------------------------------------------- #

    def add_geometry(self, string_id: str, segment: GeometrySegment) -> None:
        """Append (or replace at the same timestamp) a validity period."""
        with self._tx() as conn:
            conn.execute(
                """
                INSERT INTO string_geometry
                    (string_id, valid_from_ts_utc, azimuth_deg, tilt_deg, kwp,
                     temp_coeff, note)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT (string_id, valid_from_ts_utc) DO UPDATE SET
                    azimuth_deg = excluded.azimuth_deg,
                    tilt_deg    = excluded.tilt_deg,
                    kwp         = excluded.kwp,
                    temp_coeff  = excluded.temp_coeff,
                    note        = excluded.note
                """,
                segment.as_row(string_id),
            )
        self._geometry_cache.pop(string_id, None)

    def replace_latest_geometry(self, string_id: str, segment: GeometrySegment) -> None:
        """Correct a typo: overwrite the newest segment instead of appending one."""
        history = self.geometry_history(string_id)
        with self._tx() as conn:
            if history:
                conn.execute(
                    "DELETE FROM string_geometry "
                    "WHERE string_id = ? AND valid_from_ts_utc = ?",
                    (string_id, history[-1].valid_from_ts_utc),
                )
            conn.execute(
                """
                INSERT INTO string_geometry
                    (string_id, valid_from_ts_utc, azimuth_deg, tilt_deg, kwp,
                     temp_coeff, note)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                segment.as_row(string_id),
            )
        self._geometry_cache.pop(string_id, None)

    def replace_all_geometry(self, string_id: str, segment: GeometrySegment) -> None:
        """The plane was always this one: every earlier period goes."""
        with self._tx() as conn:
            conn.execute("DELETE FROM string_geometry WHERE string_id = ?", (string_id,))
            conn.execute(
                """
                INSERT INTO string_geometry
                    (string_id, valid_from_ts_utc, azimuth_deg, tilt_deg, kwp,
                     temp_coeff, note)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                segment.as_row(string_id),
            )
        self._geometry_cache.pop(string_id, None)

    def delete_geometry(self, string_id: str, valid_from_ts_utc: int) -> None:
        with self._tx() as conn:
            conn.execute(
                "DELETE FROM string_geometry "
                "WHERE string_id = ? AND valid_from_ts_utc = ?",
                (string_id, valid_from_ts_utc),
            )
        self._geometry_cache.pop(string_id, None)

    def geometry_history(self, string_id: str) -> list[GeometrySegment]:
        cached = self._geometry_cache.get(string_id)
        if cached is not None:
            return cached
        rows = self._query(
            "SELECT valid_from_ts_utc, azimuth_deg, tilt_deg, kwp, temp_coeff, note "
            "FROM string_geometry WHERE string_id = ? ORDER BY valid_from_ts_utc",
            (string_id,),
        )
        history = [
            GeometrySegment(
                valid_from_ts_utc=row["valid_from_ts_utc"],
                azimuth_deg=row["azimuth_deg"],
                tilt_deg=row["tilt_deg"],
                kwp=row["kwp"],
                temp_coeff=row["temp_coeff"],
                note=row["note"],
            )
            for row in rows
        ]
        self._geometry_cache[string_id] = history
        return history

    def geometry_at(self, string_id: str, ts_utc: int) -> GeometrySegment | None:
        """The segment in force at ``ts_utc``.

        Never take "the current configuration" for a past timestamp -- that is
        exactly the silent, season-travelling error this project exists to
        remove.
        """
        best: GeometrySegment | None = None
        for segment in self.geometry_history(string_id):
            if segment.valid_from_ts_utc <= ts_utc:
                best = segment
            else:
                break
        if best is None:
            # Before the first recorded segment we fall back to the earliest
            # one rather than refusing: better a slightly wrong old geometry
            # than a hole in the history.
            history = self.geometry_history(string_id)
            best = history[0] if history else None
        return best

    def known_string_ids(self) -> list[str]:
        return [
            row["string_id"]
            for row in self._query(
                "SELECT DISTINCT string_id FROM string_geometry ORDER BY string_id"
            )
        ]

    # -- five-minute data -------------------------------------------------- #

    def upsert_5min(self, rows: Iterable[tuple[Any, ...]]) -> int:
        """``(ts_utc, string_id, energy_wh, power_mean_w, coverage, sample_count,
        limit_commanded_w, limit_binding, value_kind)``"""
        payload = list(rows)
        if not payload:
            return 0
        with self._tx() as conn:
            conn.executemany(
                """
                INSERT INTO string_5min
                    (ts_utc, string_id, energy_wh, power_mean_w, coverage,
                     sample_count, limit_commanded_w, limit_binding, value_kind)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT (ts_utc, string_id) DO UPDATE SET
                    energy_wh         = excluded.energy_wh,
                    power_mean_w      = excluded.power_mean_w,
                    coverage          = excluded.coverage,
                    sample_count      = excluded.sample_count,
                    limit_commanded_w = excluded.limit_commanded_w,
                    -- A re-flushed interval is judged again, except one the
                    -- owner marked as an outage (64): no detector could
                    -- restore that mark.  Detected outages are re-detected.
                    limit_binding     = CASE WHEN COALESCE(limit_reasons, 0) & 64
                                             THEN limit_binding
                                             ELSE excluded.limit_binding END,
                    value_kind        = CASE WHEN COALESCE(limit_reasons, 0) & 64
                                             THEN value_kind
                                             ELSE excluded.value_kind END,
                    limit_reasons     = CASE WHEN COALESCE(limit_reasons, 0) & 64
                                             THEN limit_reasons
                                             ELSE NULL END
                """,
                payload,
            )
        return len(payload)

    def fivemin_range(
        self, string_id: str, start_ts: int, end_ts: int
    ) -> list[sqlite3.Row]:
        return self._query(
            "SELECT * FROM string_5min "
            "WHERE string_id = ? AND ts_utc >= ? AND ts_utc < ? ORDER BY ts_utc",
            (string_id, start_ts, end_ts),
        )

    def measured_5min_range(self, start_ts: int, end_ts: int) -> list[sqlite3.Row]:
        """Clean, uncensored, well-covered intervals across every string.

        The filters live in SQL so that a plausibility check over a long window
        does not have to pull rows it will throw away.  Night needs no filter
        of its own: in the dark the power is zero, and zero production can
        never exceed a ceiling.
        """
        return self._query(
            "SELECT ts_utc, string_id, power_mean_w FROM string_5min "
            "WHERE ts_utc >= ? AND ts_utc < ? "
            "AND power_mean_w IS NOT NULL AND value_kind = ? "
            "AND coverage >= 0.8 AND COALESCE(limit_binding, 0) = 0 "
            "ORDER BY ts_utc",
            (start_ts, end_ts, VALUE_MEASURED),
        )

    def _hour_split(self, start_ts: int, end_ts: int) -> tuple[int, int]:
        """Whole-hour span inside a window, as ``(first_hour, last_hour_end)``.

        ``last_hour_end <= first_hour`` means the window contains no whole hour
        at all -- the caller must then read raw rows over the *whole* window
        and not treat the ends as two separate pieces, or a sub-hour window
        gets counted twice.
        """
        return -(-start_ts // HOUR) * HOUR, end_ts // HOUR * HOUR

    def _raw_energy_wh(
        self, start_ts: int, end_ts: int, string_id: str | None
    ) -> float:
        if end_ts <= start_ts:
            return 0.0
        sql = (
            "SELECT COALESCE(SUM(energy_wh), 0) AS wh FROM string_5min "
            "WHERE ts_utc >= ? AND ts_utc < ?"
        )
        params: list[Any] = [start_ts, end_ts]
        if string_id:
            sql += " AND string_id = ?"
            params.append(string_id)
        return float(self._query(sql, params)[0]["wh"])

    def first_hour_ts(self) -> int | None:
        """The earliest hour the plant has any measurement for.

        Not the same thing as the commissioning date, and the difference is the
        point: a plant commissioned in May and given this integration in August
        has four months of production nobody recorded.  Scaling what *was*
        recorded up to a year using the period since commissioning divides a
        week of savings by a third of a year.
        """
        rows = self._query("SELECT MIN(ts_utc) AS first FROM string_hourly")
        return None if not rows or rows[0]["first"] is None else int(rows[0]["first"])

    def energy_kwh_between(
        self, start_ts: int, end_ts: int, string_id: str | None = None
    ) -> float:
        """Produced energy in a window.

        Whole hours come from ``string_hourly`` where that row exists, so raw
        data can be discarded without the lifetime totals shrinking.  Hours
        that have *not* been folded up yet still fall back to the raw rows --
        treating a missing aggregate as zero would make today's production
        collapse whenever the learning cycle stalls, while the collector keeps
        recording perfectly good data.
        """
        first_hour, last_hour_end = self._hour_split(start_ts, end_ts)
        if last_hour_end <= first_hour:
            return self._raw_energy_wh(start_ts, end_ts, string_id) / 1000.0

        sql = (
            "SELECT ts_utc, COALESCE(SUM(energy_kwh), 0) AS kwh FROM string_hourly "
            "WHERE ts_utc >= ? AND ts_utc < ?"
        )
        params: list[Any] = [first_hour, last_hour_end]
        if string_id:
            sql += " AND string_id = ?"
            params.append(string_id)
        sql += " GROUP BY ts_utc"
        folded = {int(r["ts_utc"]): float(r["kwh"]) for r in self._query(sql, params)}

        total = sum(folded.values())
        for hour in range(first_hour, last_hour_end, HOUR):
            if hour not in folded:
                total += self._raw_energy_wh(hour, hour + HOUR, string_id) / 1000.0

        total += self._raw_energy_wh(start_ts, first_hour, string_id) / 1000.0
        total += self._raw_energy_wh(last_hour_end, end_ts, string_id) / 1000.0
        return total

    def energy_kwh_by_string(self, start_ts: int, end_ts: int) -> dict[str, float]:
        """The same window as ``energy_kwh_between``, split per string.

        Hourly aggregates where they exist, raw rows where they do not -- but
        the "where" is decided per *string and hour*, not per hour.  A string
        whose data arrived after its hour was folded (a late backfill, a
        sensor that came back) has no aggregate row while its siblings do, and
        judging by the hour alone would drop it silently.

        Two queries rather than one per hour: the raw table only ever holds
        the retention window, so reading all of it at once is bounded by what
        compaction has left, while the per-hour loop grew with the length of
        the window and ran thousands of queries for a lifetime total.

        The split is what the savings calculation needs -- each string leaves
        the plant through its group's own path, and a plant total cannot be
        converted after the fact without assuming they all share one.
        """
        first_hour, last_hour_end = self._hour_split(start_ts, end_ts)
        if last_hour_end <= first_hour:
            return {
                string_id: wh / 1000.0
                for string_id, wh in self._raw_energy_wh_by_string(
                    start_ts, end_ts
                ).items()
            }

        totals: dict[str, float] = {}
        folded: set[tuple[int, str]] = set()
        for row in self._query(
            "SELECT ts_utc, string_id, COALESCE(SUM(energy_kwh), 0) AS kwh "
            "FROM string_hourly WHERE ts_utc >= ? AND ts_utc < ? "
            "GROUP BY ts_utc, string_id",
            (first_hour, last_hour_end),
        ):
            key = str(row["string_id"])
            folded.add((int(row["ts_utc"]), key))
            totals[key] = totals.get(key, 0.0) + float(row["kwh"])

        for row in self._query(
            "SELECT CAST(ts_utc / ? AS INTEGER) * ? AS hour, string_id, "
            "COALESCE(SUM(energy_wh), 0) AS wh FROM string_5min "
            "WHERE ts_utc >= ? AND ts_utc < ? GROUP BY hour, string_id",
            (HOUR, HOUR, first_hour, last_hour_end),
        ):
            key = str(row["string_id"])
            if (int(row["hour"]), key) not in folded:
                totals[key] = totals.get(key, 0.0) + float(row["wh"]) / 1000.0

        self._add_wh(totals, self._raw_energy_wh_by_string(start_ts, first_hour))
        self._add_wh(totals, self._raw_energy_wh_by_string(last_hour_end, end_ts))
        return totals

    @staticmethod
    def _add_wh(totals: dict[str, float], raw_wh: Mapping[str, float]) -> None:
        for string_id, wh in raw_wh.items():
            totals[string_id] = totals.get(string_id, 0.0) + wh / 1000.0

    def _raw_energy_wh_by_string(
        self, start_ts: int, end_ts: int
    ) -> dict[str, float]:
        if end_ts <= start_ts:
            return {}
        return {
            str(row["string_id"]): float(row["wh"])
            for row in self._query(
                "SELECT string_id, COALESCE(SUM(energy_wh), 0) AS wh "
                "FROM string_5min WHERE ts_utc >= ? AND ts_utc < ? "
                "GROUP BY string_id",
                (start_ts, end_ts),
            )
        }

    def conversion_totals(self, scope_id: str, stage: str) -> tuple[float, float, int]:
        """``(input, output, rows)`` over the clean measured pairs of a stage.

        Watt-means, not energy: every row covers the same interval, so the
        interval length cancels in the ratio of the two sums and what is left
        is the load-weighted efficiency the stage actually ran at.

        Two filters, both for the same reason -- a pair has to describe the
        stage rather than something that happened to it.  Censored rows stay
        out because a curtailed interval measures the limit, and thin rows
        stay out because the two sides are averaged over different parts of
        the interval when either side is missing samples, which shows up as
        an efficiency the stage never had.  ``coverage`` is already the
        thinner of the two halves (the collector stores the minimum).
        """
        row = self._query(
            "SELECT COALESCE(SUM(in_w), 0) AS in_w, "
            "COALESCE(SUM(out_w), 0) AS out_w, COUNT(*) AS rows "
            "FROM conversion_5min WHERE scope_id = ? AND stage = ? "
            "AND in_w > 0 AND out_w IS NOT NULL AND out_w >= 0 "
            "AND coverage >= ? AND COALESCE(censored, 1) = 0",
            (scope_id, stage, MIN_PAIR_COVERAGE),
        )[0]
        return float(row["in_w"]), float(row["out_w"]), int(row["rows"])

    def priced_totals(
        self,
        start_ts: int,
        end_ts: int,
        factors: Mapping[str, float] | None = None,
    ) -> PricedTotals:
        """Delivered energy and what it was worth, summed over a window.

        The clamp is the reason this happens in SQL.  ``min(export_h,
        delivered_h)`` summed over hours is not recoverable from window totals,
        and it is what a time-of-use split needs: an hour's self-consumption is
        what the strings made in *that* hour minus what left in *that* hour.
        Doing it per hour in Python would mean pulling years times 8760 rows on
        every refresh, because the lifetime window reaches back to
        commissioning; here SQLite clamps, multiplies and returns one row.

        Prices are never substituted here.  An hour the sensor did not cover
        comes back as unpriced energy, and ``economics`` decides that the
        configured tariff applies -- so the fallback rule sits next to the
        prose explaining it rather than buried in a query.

        ``factors`` maps string ids to their delivery factor.  A string that is
        missing counts at 1.0, mirroring ``delivered``: history outlives
        configuration, and dropping a removed string would shrink the lifetime
        figure rather than merely leave it unconverted.

        The hourly-or-raw rule is the same one ``energy_kwh_by_string`` applies
        in Python, decided per *(hour, string)*, plus raw for the two ragged
        ends.  It is written twice on purpose: the rule is load-bearing and was
        recently corrected, and a shared fragment would make both callers
        hostage to one refactor.  The equality of the two is pinned by test.
        """
        first_hour, last_hour_end = self._hour_split(start_ts, end_ts)
        pairs = list((factors or {}).items())
        params: list[Any] = []
        if pairs:
            values = ", ".join("(?, ?)" for _ in pairs)
            factor_cte = f"factor(string_id, f) AS (VALUES {values}),"
            factor_join = "LEFT JOIN factor fa ON fa.string_id = %s.string_id"
            factor_col = "COALESCE(fa.f, 1.0)"
            for string_id, value in pairs:
                params.extend((string_id, float(value)))
        else:
            factor_cte = ""
            factor_join = ""
            factor_col = "1.0"

        # A raw row counts when its hour was never folded, or when the hour
        # lies outside the whole-hour span at all -- the two ragged ends, whose
        # aggregate would cover time outside the window.
        unfolded = (
            "(r.ts_utc / {hour} * {hour} < ? OR r.ts_utc / {hour} * {hour} >= ? "
            " OR NOT EXISTS (SELECT 1 FROM {table} f2 "
            "WHERE f2.ts_utc = r.ts_utc / {hour} * {hour}{extra}))"
        )
        watt_to_kwh = INTERVAL_SECONDS / 3600.0 / 1000.0

        sql = f"""
            WITH {factor_cte}
            dc(hour, kwh) AS (
                SELECT hour, SUM(kwh) AS kwh FROM (
                    SELECT h.ts_utc AS hour,
                           COALESCE(SUM(h.energy_kwh), 0) * {factor_col} AS kwh
                      FROM string_hourly h
                      {factor_join % "h" if factor_join else ""}
                     WHERE h.ts_utc >= ? AND h.ts_utc < ?
                     GROUP BY h.ts_utc, h.string_id
                    UNION ALL
                    SELECT r.ts_utc / {HOUR} * {HOUR} AS hour,
                           COALESCE(SUM(r.energy_wh), 0) / 1000.0 * {factor_col} AS kwh
                      FROM string_5min r
                      {factor_join % "r" if factor_join else ""}
                     WHERE r.ts_utc >= ? AND r.ts_utc < ?
                       AND {unfolded.format(hour=HOUR, table="string_hourly",
                                            extra=" AND f2.string_id = r.string_id")}
                     GROUP BY hour, r.string_id
                ) GROUP BY hour
            ),
            plant(hour, exported, p_in, p_out) AS (
                SELECT ts_utc AS hour, exported_kwh,
                       import_price_per_kwh, export_price_per_kwh
                  FROM plant_hourly
                 WHERE ts_utc >= ? AND ts_utc < ?
                UNION ALL
                SELECT r.ts_utc / {HOUR} * {HOUR} AS hour,
                       -SUM(CASE WHEN r.grid_power_w < 0
                                 THEN r.grid_power_w ELSE 0 END) * {watt_to_kwh},
                       AVG(r.import_price_per_kwh), AVG(r.export_price_per_kwh)
                  FROM plant_state_5min r
                 WHERE r.ts_utc >= ? AND r.ts_utc < ?
                   AND {unfolded.format(hour=HOUR, table="plant_hourly", extra="")}
                 GROUP BY hour
            ),
            hours(hour) AS (
                SELECT hour FROM dc UNION SELECT hour FROM plant
            ),
            per_hour AS (
                SELECT COALESCE(d.kwh, 0.0) AS d,
                       COALESCE(p.exported, 0.0) AS e,
                       p.p_in AS p_in, p.p_out AS p_out
                  FROM hours h
                  LEFT JOIN dc d ON d.hour = h.hour
                  LEFT JOIN plant p ON p.hour = h.hour
            )
            SELECT
                COALESCE(SUM(d), 0)                                AS delivered,
                COALESCE(SUM(MIN(d, e)), 0)                        AS exported,
                COALESCE(SUM(d - MIN(d, e)), 0)                    AS self_used,
                COALESCE(SUM(MAX(0.0, e - d)), 0)                  AS dropped,
                COUNT(*)                                           AS hours,
                COALESCE(SUM(CASE WHEN p_in IS NOT NULL OR p_out IS NOT NULL
                                  THEN 1 ELSE 0 END), 0)           AS hours_priced,
                COALESCE(SUM(CASE WHEN p_in IS NOT NULL
                                  THEN d - MIN(d, e) ELSE 0 END), 0)      AS su_kwh,
                COALESCE(SUM(CASE WHEN p_in IS NOT NULL
                                  THEN (d - MIN(d, e)) * p_in ELSE 0 END), 0) AS su_val,
                COALESCE(SUM(CASE WHEN p_out IS NOT NULL
                                  THEN MIN(d, e) ELSE 0 END), 0)          AS ex_kwh,
                COALESCE(SUM(CASE WHEN p_out IS NOT NULL
                                  THEN MIN(d, e) * p_out ELSE 0 END), 0)  AS ex_val,
                COALESCE(SUM(CASE WHEN p_in IS NOT NULL THEN d ELSE 0 END), 0) AS din_kwh,
                COALESCE(SUM(CASE WHEN p_in IS NOT NULL
                                  THEN d * p_in ELSE 0 END), 0)           AS din_val,
                COALESCE(SUM(CASE WHEN p_out IS NOT NULL THEN d ELSE 0 END), 0) AS dout_kwh,
                COALESCE(SUM(CASE WHEN p_out IS NOT NULL
                                  THEN d * p_out ELSE 0 END), 0)          AS dout_val
              FROM per_hour
        """
        params.extend(
            (
                first_hour, last_hour_end,                       # folded strings
                start_ts, end_ts, first_hour, last_hour_end,     # raw strings
                first_hour, last_hour_end,                       # folded plant
                start_ts, end_ts, first_hour, last_hour_end,     # raw plant
            )
        )
        row = self._query(sql, params)[0]
        return PricedTotals(
            delivered_kwh=float(row["delivered"]),
            export_kwh=float(row["exported"]),
            self_used_kwh=float(row["self_used"]),
            dropped_export_kwh=float(row["dropped"]),
            hours=int(row["hours"]),
            hours_priced=int(row["hours_priced"]),
            self_used_priced_kwh=float(row["su_kwh"]),
            self_used_value=float(row["su_val"]),
            export_priced_kwh=float(row["ex_kwh"]),
            export_value=float(row["ex_val"]),
            delivered_priced_in_kwh=float(row["din_kwh"]),
            delivered_value_in=float(row["din_val"]),
            delivered_priced_out_kwh=float(row["dout_kwh"]),
            delivered_value_out=float(row["dout_val"]),
        )

    def update_curtailment_flags(
        self, rows: Iterable[tuple[Any, ...]]
    ) -> None:
        """``(limit_binding, ts_utc, string_id)`` -- set once physics is known.

        The verdict is re-evaluated whenever physics is recomputed, so it has
        to be reversible: a row previously marked ``lower_bound`` must return
        to ``measured`` when the limit turns out not to have been binding after
        all.  Otherwise a single bad physics estimate censors that interval
        permanently.  ``reconstructed`` is left alone -- that kind was not
        derived from the binding test.
        """
        payload = list(rows)
        if not payload:
            return
        # ``(binding, ts, sid)`` or ``(binding, ts, sid, reasons)``.  Without
        # reasons they follow the verdict: NULL stays NULL, 0 is judged free,
        # a censoring of unknown cause keeps whatever bits were there.
        rows4 = [
            (row[0], row[1], row[2], row[3] if len(row) > 3 else None)
            for row in payload
        ]
        with self._tx() as conn:
            conn.executemany(
                "UPDATE string_5min SET limit_binding = ?, value_kind = CASE "
                "  WHEN ? = 1 THEN 'lower_bound' "
                "  WHEN ? = 0 AND value_kind = 'lower_bound' THEN 'measured' "
                "  ELSE value_kind END, "
                "limit_reasons = CASE "
                "  WHEN ? IS NOT NULL THEN ? "
                "  WHEN ? IS NULL THEN NULL "
                "  WHEN ? = 0 THEN 0 "
                "  ELSE limit_reasons END "
                "WHERE ts_utc = ? AND string_id = ?",
                [(b, b, b, r, r, b, b, ts, sid) for b, ts, sid, r in rows4],
            )

    def set_value_kind(self, ts_utc: int, string_id: str, value_kind: str) -> None:
        with self._tx() as conn:
            conn.execute(
                "UPDATE string_5min SET value_kind = ? WHERE ts_utc = ? AND string_id = ?",
                (value_kind, ts_utc, string_id),
            )

    def interval_stats(self, string_id: str, start_ts: int, end_ts: int) -> dict[str, Any]:
        """Quality breakdown of the five-minute rows in a window.

        This is what tells "the forecast is wrong" apart from "the data going
        in is wrong", so it belongs in front of the user rather than only in a
        diagnostics download.
        """
        rows = self._query(
            "SELECT coverage, value_kind, limit_binding, sample_count "
            "FROM string_5min WHERE string_id = ? AND ts_utc >= ? AND ts_utc < ?",
            (string_id, start_ts, end_ts),
        )
        if not rows:
            return {
                "intervals": 0,
                "coverage_mean": None,
                "samples_mean": None,
                "curtailed_fraction": None,
                "value_kinds": {},
            }
        kinds: dict[str, int] = {}
        for row in rows:
            kinds[row["value_kind"]] = kinds.get(row["value_kind"], 0) + 1
        known = [r["limit_binding"] for r in rows if r["limit_binding"] is not None]
        return {
            "intervals": len(rows),
            "coverage_mean": round(
                sum(r["coverage"] for r in rows) / len(rows), 3
            ),
            "samples_mean": round(
                sum(r["sample_count"] for r in rows) / len(rows), 1
            ),
            "curtailed_fraction": (
                round(sum(1 for b in known if b) / len(known), 3) if known else None
            ),
            "value_kinds": kinds,
        }

    # -- hourly ------------------------------------------------------------ #

    def upsert_hourly(self, rows: Iterable[tuple[Any, ...]]) -> int:
        payload = list(rows)
        if not payload:
            return 0
        with self._tx() as conn:
            conn.executemany(
                """
                INSERT INTO string_hourly
                    (ts_utc, string_id, energy_kwh, coverage, curtailed_fraction,
                     limit_min_w, limit_max_w, limit_mean_w, value_kind, quality)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT (ts_utc, string_id) DO UPDATE SET
                    energy_kwh         = excluded.energy_kwh,
                    coverage           = excluded.coverage,
                    curtailed_fraction = excluded.curtailed_fraction,
                    limit_min_w        = excluded.limit_min_w,
                    limit_max_w        = excluded.limit_max_w,
                    limit_mean_w       = excluded.limit_mean_w,
                    value_kind         = excluded.value_kind,
                    quality            = excluded.quality
                """,
                payload,
            )
        return len(payload)

    def update_chain_potential(self, rows: Iterable[tuple[float, int, str]]) -> int:
        """``(chain_kwh, ts_utc, string_id)`` onto hours that already exist.

        An UPDATE rather than part of the hourly upsert: the fold writes what
        was measured, this writes what the chain would have said about it, and
        the two are computed at different points of the cycle.  Hours the fold
        has not written yet are simply not matched -- they get their value on
        the next pass, when they exist.
        """
        payload = list(rows)
        if not payload:
            return 0
        with self._tx() as conn:
            conn.executemany(
                "UPDATE string_hourly SET chain_kwh = ? "
                "WHERE ts_utc = ? AND string_id = ?",
                payload,
            )
        return len(payload)

    def hourly_range(
        self, start_ts: int, end_ts: int, string_id: str | None = None
    ) -> list[HourlyRow]:
        sql = "SELECT * FROM string_hourly WHERE ts_utc >= ? AND ts_utc < ?"
        params: list[Any] = [start_ts, end_ts]
        if string_id:
            sql += " AND string_id = ?"
            params.append(string_id)
        sql += " ORDER BY ts_utc"
        return [
            HourlyRow(
                ts_utc=row["ts_utc"],
                string_id=row["string_id"],
                energy_kwh=row["energy_kwh"],
                coverage=row["coverage"],
                curtailed_fraction=row["curtailed_fraction"],
                limit_min_w=row["limit_min_w"],
                limit_max_w=row["limit_max_w"],
                limit_mean_w=row["limit_mean_w"],
                value_kind=row["value_kind"],
                quality=row["quality"],
            )
            for row in self._query(sql, params)
        ]

    # -- weather ----------------------------------------------------------- #

    def upsert_weather_actual(self, rows: Iterable[tuple[Any, ...]]) -> None:
        payload = list(rows)
        if not payload:
            return
        with self._tx() as conn:
            conn.executemany(
                """
                INSERT INTO weather_actual_5min
                    (ts_utc, temp_c, humidity_pct, wind_ms, rain_mm, pressure_hpa,
                     ghi_wm2, lux)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT (ts_utc) DO UPDATE SET
                    temp_c       = COALESCE(excluded.temp_c, temp_c),
                    humidity_pct = COALESCE(excluded.humidity_pct, humidity_pct),
                    wind_ms      = COALESCE(excluded.wind_ms, wind_ms),
                    rain_mm      = COALESCE(excluded.rain_mm, rain_mm),
                    pressure_hpa = COALESCE(excluded.pressure_hpa, pressure_hpa),
                    ghi_wm2      = COALESCE(excluded.ghi_wm2, ghi_wm2),
                    lux          = COALESCE(excluded.lux, lux)
                """,
                payload,
            )

    def weather_actual_range(self, start_ts: int, end_ts: int) -> list[sqlite3.Row]:
        return self._query(
            "SELECT * FROM weather_actual_5min WHERE ts_utc >= ? AND ts_utc < ? "
            "ORDER BY ts_utc",
            (start_ts, end_ts),
        )

    def upsert_weather_forecast(self, rows: Iterable[tuple[Any, ...]]) -> int:
        payload = list(rows)
        if not payload:
            return 0
        with self._tx() as conn:
            conn.executemany(
                """
                INSERT INTO weather_forecast
                    (issued_at_utc, ts_utc, source, horizon_h, ghi_wm2, dni_wm2,
                     dhi_wm2, temp_c, clouds_pct, wind_ms, humidity_pct, rain_mm,
                     rain_probability_pct, pressure_hpa, components_plausible)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT (issued_at_utc, ts_utc, source) DO UPDATE SET
                    ghi_wm2              = excluded.ghi_wm2,
                    dni_wm2              = excluded.dni_wm2,
                    dhi_wm2              = excluded.dhi_wm2,
                    temp_c               = excluded.temp_c,
                    clouds_pct           = excluded.clouds_pct,
                    wind_ms              = excluded.wind_ms,
                    humidity_pct         = excluded.humidity_pct,
                    rain_mm              = excluded.rain_mm,
                    rain_probability_pct = excluded.rain_probability_pct,
                    pressure_hpa         = excluded.pressure_hpa,
                    components_plausible = excluded.components_plausible
                """,
                payload,
            )
        return len(payload)

    def latest_forecast(
        self, start_ts: int, end_ts: int, source: str
    ) -> list[sqlite3.Row]:
        """Most recently issued forecast row for every target timestamp."""
        return self._query(
            """
            SELECT f.* FROM weather_forecast f
            JOIN (
                SELECT ts_utc, MAX(issued_at_utc) AS issued
                FROM weather_forecast
                WHERE source = ? AND ts_utc >= ? AND ts_utc < ?
                GROUP BY ts_utc
            ) latest
              ON latest.ts_utc = f.ts_utc AND latest.issued = f.issued_at_utc
            WHERE f.source = ?
            ORDER BY f.ts_utc
            """,
            (source, start_ts, end_ts, source),
        )

    def weather_outlook(
        self, start_ts: int, end_ts: int, source: str
    ) -> dict[str, float | None]:
        """What the sky is expected to do over a window.

        Built on the same newest-issue-per-hour rule as :meth:`latest_forecast`
        so the outlook and the yield forecast never describe different runs.

        The rain figure is the **highest** hourly probability, not the mean:
        one hour of certain rain makes a day you plan around, and averaging it
        against twenty-three dry ones hides exactly that.  Cloud cover is a
        mean, because it is a condition rather than an event.  Rain volume is
        summed for the same reason the probability is not.

        ``None`` where the source said nothing -- an outlook of zero and an
        outlook nobody offered are different answers, and the caller has to be
        able to tell them apart.
        """
        rows = self._query(
            """
            SELECT MAX(f.rain_probability_pct) AS rain_probability_pct,
                   AVG(f.clouds_pct)           AS clouds_pct,
                   SUM(f.rain_mm)              AS rain_mm,
                   COUNT(*)                    AS hours
            FROM weather_forecast f
            JOIN (
                SELECT ts_utc, MAX(issued_at_utc) AS issued
                FROM weather_forecast
                WHERE source = ? AND ts_utc >= ? AND ts_utc < ?
                GROUP BY ts_utc
            ) latest
              ON latest.ts_utc = f.ts_utc AND latest.issued = f.issued_at_utc
            WHERE f.source = ?
            """,
            (source, start_ts, end_ts, source),
        )
        row = rows[0] if rows else None
        if row is None or not row["hours"]:
            return {"rain_probability_pct": None, "clouds_pct": None, "rain_mm": None}
        return {
            "rain_probability_pct": (
                None
                if row["rain_probability_pct"] is None
                else round(float(row["rain_probability_pct"]), 1)
            ),
            "clouds_pct": (
                None if row["clouds_pct"] is None else round(float(row["clouds_pct"]), 1)
            ),
            "rain_mm": (
                None if row["rain_mm"] is None else round(float(row["rain_mm"]), 2)
            ),
        }

    def latest_forecast_before(
        self, start_ts: int, end_ts: int, source: str, issued_before_ts: int
    ) -> list[sqlite3.Row]:
        """:meth:`latest_forecast` as it stood at one instant.

        Per target hour the newest issue at or before the cut-off -- the same
        rule, so a replay of an evening run reads exactly what a live run at
        that moment would have read.
        """
        return self._query(
            """
            SELECT f.* FROM weather_forecast f
            JOIN (
                SELECT ts_utc, MAX(issued_at_utc) AS issued
                FROM weather_forecast
                WHERE source = ? AND ts_utc >= ? AND ts_utc < ?
                  AND issued_at_utc <= ?
                GROUP BY ts_utc
            ) latest
              ON latest.ts_utc = f.ts_utc AND latest.issued = f.issued_at_utc
            WHERE f.source = ?
            ORDER BY f.ts_utc
            """,
            (source, start_ts, end_ts, issued_before_ts, source),
        )

    def forecast_for_verification(
        self, start_ts: int, end_ts: int, source: str, max_horizon_h: int = 48
    ) -> list[sqlite3.Row]:
        """All forecast issues for a past window, for bias learning."""
        return self._query(
            "SELECT * FROM weather_forecast WHERE source = ? AND ts_utc >= ? "
            "AND ts_utc < ? AND horizon_h <= ? ORDER BY ts_utc, horizon_h",
            (source, start_ts, end_ts, max_horizon_h),
        )

    # -- plant state ------------------------------------------------------- #

    def upsert_plant_state(self, rows: Iterable[tuple[Any, ...]]) -> None:
        """``(ts, soc, battery_w, grid_w, house_w, import_price, export_price)``.

        Every column merges with COALESCE: a flush in which one sensor was
        briefly unreadable must not erase what an earlier flush already knew
        about the same interval.  That matters most for the prices, which
        change rarely and would otherwise be punched full of holes by a single
        unavailable moment.
        """
        payload = list(rows)
        if not payload:
            return
        with self._tx() as conn:
            conn.executemany(
                """
                INSERT INTO plant_state_5min
                    (ts_utc, battery_soc_pct, battery_power_w, grid_power_w,
                     house_load_w, import_price_per_kwh, export_price_per_kwh)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT (ts_utc) DO UPDATE SET
                    battery_soc_pct = COALESCE(excluded.battery_soc_pct, battery_soc_pct),
                    battery_power_w = COALESCE(excluded.battery_power_w, battery_power_w),
                    grid_power_w    = COALESCE(excluded.grid_power_w, grid_power_w),
                    house_load_w    = COALESCE(excluded.house_load_w, house_load_w),
                    import_price_per_kwh =
                        COALESCE(excluded.import_price_per_kwh, import_price_per_kwh),
                    export_price_per_kwh =
                        COALESCE(excluded.export_price_per_kwh, export_price_per_kwh)
                """,
                payload,
            )

    def materialise_plant_hourly(
        self, start_ts: int | None = None, end_ts: int | None = None
    ) -> int:
        """Fold plant state into hourly energies so the raw rows can go.

        Import and export are accumulated separately rather than netted: a
        house drawing 500 W for half an hour and exporting 500 W for the other
        half nets to zero and has two very different tariff outcomes.

        With no bounds it folds everything present, which is what the schema
        migration needs -- an install upgrading from schema 1 has months of
        plant state and no aggregate, and reading that as zero export would
        silently rewrite its lifetime savings.

        The tariff prices ride along in the same statement rather than in a
        second one, and that is a compaction requirement rather than a matter
        of taste: ``compact`` drops raw plant rows as soon as an hourly row
        exists for them, so a separate price fold could arrive to find its
        source already deleted.  ``AVG`` skips NULLs, so an hour with one
        unreadable sample still gets the mean of the rest and an hour with no
        price at all stays NULL.
        """
        where, params = "", []
        if start_ts is not None:
            where += " AND ts_utc >= ?"
            params.append(start_ts // HOUR * HOUR)
        if end_ts is not None:
            where += " AND ts_utc < ?"
            params.append(end_ts)
        hours_ = INTERVAL_SECONDS / 3600.0 / 1000.0
        with self._tx() as conn:
            cursor = conn.execute(
                f"""
                INSERT INTO plant_hourly
                    (ts_utc, imported_kwh, exported_kwh, house_kwh,
                     battery_soc_pct, import_price_per_kwh, export_price_per_kwh)
                SELECT ts_utc / {HOUR} * {HOUR} AS hour,
                       SUM(CASE WHEN grid_power_w > 0 THEN grid_power_w ELSE 0 END) * ?,
                       -SUM(CASE WHEN grid_power_w < 0 THEN grid_power_w ELSE 0 END) * ?,
                       SUM(COALESCE(house_load_w, 0)) * ?,
                       AVG(battery_soc_pct),
                       AVG(import_price_per_kwh),
                       AVG(export_price_per_kwh)
                  FROM plant_state_5min
                 WHERE 1=1{where}
                 GROUP BY hour
                ON CONFLICT (ts_utc) DO UPDATE SET
                    imported_kwh    = excluded.imported_kwh,
                    exported_kwh    = excluded.exported_kwh,
                    house_kwh       = excluded.house_kwh,
                    battery_soc_pct = excluded.battery_soc_pct,
                    import_price_per_kwh = excluded.import_price_per_kwh,
                    export_price_per_kwh = excluded.export_price_per_kwh
                """,
                (hours_, hours_, hours_, *params),
            )
            return cursor.rowcount

    def clear_recorded_prices(self, from_ts: int) -> int:
        """Forget every recorded tariff price from ``from_ts`` on.

        The escape hatch for a sensor that turned out to be the wrong one, or
        to have been quietly reporting a different currency.  A wrong price is
        recorded, folded, and then the raw rows it came from are compacted
        away, so there would otherwise be no way back to the truth -- and a
        wrong money figure is one nobody spots by looking at it.

        Dropped rather than corrected: the hours fall back to the configured
        flat price, which is a stated approximation, where a rewritten one
        would be an invention.
        """
        with self._tx() as conn:
            rows = 0
            for table in ("plant_state_5min", "plant_hourly"):
                cursor = conn.execute(
                    f"UPDATE {table} SET import_price_per_kwh = NULL, "
                    "export_price_per_kwh = NULL WHERE ts_utc >= ?",
                    (from_ts,),
                )
                rows += cursor.rowcount
            return rows

    def upsert_group_state(self, rows: Iterable[tuple[Any, ...]]) -> None:
        """``(ts, group_id, soc[, charge_w, limit_w, temp_c])``, merged like the plant state.

        A NULL never overwrites a reading: an interval is written a second
        time after a restart, from empty buffers, and erasing the first
        write's value there costs a real observation.  The price is that a
        sensor swapped mid-interval can leave the old sensor's value on that
        one interval -- a reading of the battery all the same.
        """
        payload = list(rows)
        if not payload:
            return
        with self._tx() as conn:
            conn.executemany(
                """
                INSERT INTO group_state_5min
                    (ts_utc, group_id, battery_soc_pct, charge_power_w,
                     charge_limit_w, battery_temp_c)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT (ts_utc, group_id) DO UPDATE SET
                    battery_soc_pct =
                        COALESCE(excluded.battery_soc_pct, battery_soc_pct),
                    charge_power_w =
                        COALESCE(excluded.charge_power_w, charge_power_w),
                    charge_limit_w =
                        COALESCE(excluded.charge_limit_w, charge_limit_w),
                    battery_temp_c =
                        COALESCE(excluded.battery_temp_c, battery_temp_c)
                """,
                [tuple(row) + (None,) * (6 - len(row)) for row in payload],
            )

    def group_soc_series(
        self, group_id: str, start_ts: int, end_ts: int
    ) -> dict[int, float]:
        """One group's battery state of charge per five-minute interval."""
        return {
            int(row["ts_utc"]): float(row["battery_soc_pct"])
            for row in self._query(
                "SELECT ts_utc, battery_soc_pct FROM group_state_5min "
                "WHERE group_id = ? AND ts_utc >= ? AND ts_utc < ? "
                "AND battery_soc_pct IS NOT NULL",
                (group_id, start_ts, end_ts),
            )
        }

    def group_charge_series(
        self, group_id: str, start_ts: int, end_ts: int
    ) -> dict[int, tuple[float | None, float | None]]:
        """``ts -> (charge_power_w, charge_limit_w)`` for one group."""
        return {
            int(row["ts_utc"]): (
                None if row["charge_power_w"] is None else float(row["charge_power_w"]),
                None if row["charge_limit_w"] is None else float(row["charge_limit_w"]),
            )
            for row in self._query(
                "SELECT ts_utc, charge_power_w, charge_limit_w FROM group_state_5min "
                "WHERE group_id = ? AND ts_utc >= ? AND ts_utc < ?",
                (group_id, start_ts, end_ts),
            )
        }

    def curtail_reason_counts(self, since_ts: int) -> dict[str, dict[str, int]]:
        """Censored intervals per string and reason since ``since_ts``."""
        from .curtailment import REASON_NAMES

        out: dict[str, dict[str, int]] = {}
        for row in self._query(
            "SELECT string_id, limit_reasons, COUNT(*) AS n FROM string_5min "
            "WHERE ts_utc >= ? AND limit_reasons > 0 "
            "GROUP BY string_id, limit_reasons",
            (since_ts,),
        ):
            counts = out.setdefault(str(row["string_id"]), {})
            for bit, name in REASON_NAMES.items():
                if int(row["limit_reasons"]) & bit:
                    counts[name] = counts.get(name, 0) + int(row["n"])
        return out

    def group_temperature_series(
        self, group_id: str, start_ts: int, end_ts: int
    ) -> dict[int, float]:
        """Battery temperature per interval for one group, in °C."""
        return {
            int(row["ts_utc"]): float(row["battery_temp_c"])
            for row in self._query(
                "SELECT ts_utc, battery_temp_c FROM group_state_5min "
                "WHERE group_id = ? AND ts_utc >= ? AND ts_utc < ? "
                "AND battery_temp_c IS NOT NULL",
                (group_id, start_ts, end_ts),
            )
        }

    def grid_power_series(self, start_ts: int, end_ts: int) -> dict[int, float]:
        """Grid power per interval, + import / - export."""
        return {
            int(row["ts_utc"]): float(row["grid_power_w"])
            for row in self._query(
                "SELECT ts_utc, grid_power_w FROM plant_state_5min "
                "WHERE ts_utc >= ? AND ts_utc < ? AND grid_power_w IS NOT NULL",
                (start_ts, end_ts),
            )
        }

    def marked_outage_hours(
        self, start_ts: int, end_ts: int
    ) -> set[tuple[int, str]]:
        """``(hour, string_id)`` the owner marked with ``mark_outage``."""
        return {
            (int(row["ts_utc"]), str(row["string_id"]))
            for row in self._query(
                "SELECT ts_utc, string_id FROM exclusions "
                "WHERE reason = 'inverter_outage' AND detail = 'marked' "
                "AND ts_utc >= ? AND ts_utc < ?",
                (start_ts // 3600 * 3600, end_ts),
            )
        }

    def battery_soc_series(self, start_ts: int, end_ts: int) -> dict[int, float]:
        """Battery state of charge per five-minute interval.

        Used to tell a throttled interval from a dim one: once the battery is
        full there is a known mechanism holding the strings back, and a
        measurement taken through it is a lower bound rather than a reading.
        """
        return {
            int(row["ts_utc"]): float(row["battery_soc_pct"])
            for row in self._query(
                "SELECT ts_utc, battery_soc_pct FROM plant_state_5min "
                "WHERE ts_utc >= ? AND ts_utc < ? AND battery_soc_pct IS NOT NULL",
                (start_ts, end_ts),
            )
        }

    def _raw_grid_kwh(self, start_ts: int, end_ts: int) -> tuple[float, float]:
        if end_ts <= start_ts:
            return 0.0, 0.0
        rows = self._query(
            "SELECT grid_power_w FROM plant_state_5min "
            "WHERE ts_utc >= ? AND ts_utc < ? AND grid_power_w IS NOT NULL",
            (start_ts, end_ts),
        )
        scale = INTERVAL_SECONDS / 3600.0 / 1000.0
        return (
            sum(r["grid_power_w"] for r in rows if r["grid_power_w"] > 0) * scale,
            -sum(r["grid_power_w"] for r in rows if r["grid_power_w"] < 0) * scale,
        )

    def grid_energy_kwh(self, start_ts: int, end_ts: int) -> tuple[float, float]:
        """Imported and exported kWh, hourly where the aggregate exists."""
        first_hour, last_hour_end = self._hour_split(start_ts, end_ts)
        if last_hour_end <= first_hour:
            return self._raw_grid_kwh(start_ts, end_ts)

        rows = self._query(
            "SELECT ts_utc, imported_kwh, exported_kwh FROM plant_hourly "
            "WHERE ts_utc >= ? AND ts_utc < ?",
            (first_hour, last_hour_end),
        )
        folded = {int(r["ts_utc"]): r for r in rows}
        imported = sum(float(r["imported_kwh"] or 0.0) for r in rows)
        exported = sum(float(r["exported_kwh"] or 0.0) for r in rows)

        for hour in range(first_hour, last_hour_end, HOUR):
            if hour not in folded:
                i, e = self._raw_grid_kwh(hour, hour + HOUR)
                imported += i
                exported += e

        for lo, hi in ((start_ts, first_hour), (last_hour_end, end_ts)):
            i, e = self._raw_grid_kwh(lo, hi)
            imported += i
            exported += e
        return imported, exported

    # -- forecast log ------------------------------------------------------ #

    def log_forecast(self, rows: Iterable[tuple[Any, ...]]) -> int:
        """``(issued, ts, string_id, potential, method[, baseline, unshaded, calibrated])``.

        Short rows are padded with NULLs.  The conflict branch overwrites the
        optional columns as well: a later run in the same issue hour replaces
        the whole row, and a baseline from the earlier run next to a potential
        from the later one would compare different weather.  The same rule is
        why every variant has to be written in one call -- a run that omitted
        one would blank it.
        """
        payload = [tuple(row) + (None,) * (8 - len(row)) for row in rows]
        if not payload:
            return 0
        with self._tx() as conn:
            conn.executemany(
                """
                INSERT INTO forecast_log
                    (issued_at_utc, ts_utc, string_id, potential_kwh, method,
                     baseline_kwh, unshaded_kwh, calibrated_kwh)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT (issued_at_utc, ts_utc, string_id) DO UPDATE SET
                    potential_kwh = excluded.potential_kwh,
                    method        = excluded.method,
                    baseline_kwh  = excluded.baseline_kwh,
                    unshaded_kwh  = excluded.unshaded_kwh,
                    calibrated_kwh = excluded.calibrated_kwh
                """,
                payload,
            )
        return len(payload)

    #: The two pairings below differ only in how the cut-off is expressed, so
    #: they share their SQL.  ``{cutoff}`` is either an offset from the target
    #: hour or a literal timestamp; everything else -- the columns, the
    #: hindsight-proof ``<=``, the newest-issue-wins ordering -- has to stay
    #: identical, or the two scores would stop being comparable.
    #:
    #: The subquery only picks the issue; the join on the full primary key then
    #: reads every column of that one row, so the potential, the baseline and
    #: the issue time can never come from different runs.
    _FORECAST_VS_ACTUAL_SQL = """
        SELECT p.ts_utc, p.string_id, p.energy_kwh, p.quality, p.value_kind,
               p.curtailed_fraction, p.coverage, p.chain_kwh,
               f.potential_kwh, f.baseline_kwh, f.unshaded_kwh,
               f.calibrated_kwh, p.issued_at_utc
        FROM (
            SELECT h.ts_utc, h.string_id, h.energy_kwh, h.quality, h.value_kind,
                   h.curtailed_fraction, h.coverage, h.chain_kwh,
                   (SELECT f.issued_at_utc FROM forecast_log f
                     WHERE f.ts_utc = h.ts_utc
                       AND f.string_id = h.string_id
                       AND f.issued_at_utc <= {cutoff}
                     ORDER BY f.issued_at_utc DESC LIMIT 1) AS issued_at_utc
            FROM string_hourly h
            WHERE h.ts_utc >= ? AND h.ts_utc < ?
        ) p
        LEFT JOIN forecast_log f
          ON f.issued_at_utc = p.issued_at_utc
         AND f.ts_utc = p.ts_utc
         AND f.string_id = p.string_id
        ORDER BY p.ts_utc
    """

    def forecast_vs_actual(
        self, start_ts: int, end_ts: int, lead_time_h: float = 0.0
    ) -> list[sqlite3.Row]:
        """Pair measured hours with the forecast that was available beforehand.

        ``lead_time_h`` is how far ahead the forecast had to be issued.  Zero
        means "the last forecast before the hour started"; 24 scores day-ahead
        quality.  Scoring against a forecast issued *during* the hour would be
        hindsight and is not possible through this method.
        """
        lead_seconds = int(lead_time_h * 3600)
        return self._query(
            self._FORECAST_VS_ACTUAL_SQL.format(cutoff="h.ts_utc - ?"),
            (lead_seconds, start_ts, end_ts),
        )

    def forecast_vs_actual_before(
        self, start_ts: int, end_ts: int, issued_before_ts: int
    ) -> list[sqlite3.Row]:
        """Pair measured hours with the forecast as it stood at one moment.

        The sibling above asks "how far ahead was this issued", which lets
        different hours of the same day come from different model runs.  This
        one pins a single instant -- in practice the evening before -- so a
        whole day is scored against one coherent run, and against exactly the
        numbers somebody would have read off the dashboard at that time.

        A missing issue at that instant is not an error: the ordering falls
        back to the newest run before it, which is what the reader would have
        seen too.
        """
        return self._query(
            self._FORECAST_VS_ACTUAL_SQL.format(cutoff="?"),
            (issued_before_ts, start_ts, end_ts),
        )

    def forecast_log_sum(
        self, start_ts: int, end_ts: int, issued_before_ts: int
    ) -> dict[str, float]:
        """Per string, what was forecast for a window as of one instant.

        The log on its own, unpaired.  ``forecast_vs_actual_before`` cannot
        answer this for a day that is still running: it starts from the
        measured hours, so hours that have not happened yet are simply absent
        and the day would read as whatever has been produced so far.

        Per hour and string the newest issue at or before the cut-off wins --
        the same rule as the paired query, so the two agree on the days where
        both can answer.
        """
        rows = self._query(
            """
            SELECT f.string_id AS string_id, SUM(f.potential_kwh) AS kwh
              FROM forecast_log f
             WHERE f.ts_utc >= ? AND f.ts_utc < ?
               AND f.issued_at_utc = (
                    SELECT MAX(f2.issued_at_utc) FROM forecast_log f2
                     WHERE f2.ts_utc = f.ts_utc
                       AND f2.string_id = f.string_id
                       AND f2.issued_at_utc <= ?)
             GROUP BY f.string_id
            """,
            (start_ts, end_ts, issued_before_ts),
        )
        return {str(row["string_id"]): float(row["kwh"]) for row in rows}

    def forecast_log_as_of(
        self, start_ts: int, end_ts: int, issued_before_ts: int | None = None
    ) -> list[sqlite3.Row]:
        """Every logged hour of a window, as it stood before the hour or a cut-off.

        The unpaired sibling of the pairing queries: hours that were forecast
        but never measured are here too.  ``None`` means "the last issue before
        the hour started", which is what the pairing calls lead time zero.
        """
        cutoff = "f2.ts_utc" if issued_before_ts is None else "?"
        params: list[Any] = [] if issued_before_ts is None else [issued_before_ts]
        return self._query(
            f"""
            SELECT f.ts_utc, f.string_id, f.issued_at_utc, f.potential_kwh,
                   f.baseline_kwh, f.unshaded_kwh, f.calibrated_kwh
              FROM forecast_log f
             WHERE f.ts_utc >= ? AND f.ts_utc < ?
               AND f.issued_at_utc = (
                    SELECT MAX(f2.issued_at_utc) FROM forecast_log f2
                     WHERE f2.ts_utc = f.ts_utc
                       AND f2.string_id = f.string_id
                       AND f2.issued_at_utc <= {cutoff})
             ORDER BY f.ts_utc
            """,
            (start_ts, end_ts, *params),
        )

    def first_multi_issue_ts(self) -> int | None:
        """The oldest target hour that still has more than one issue.

        Before it, compaction has left only the newest issue per hour, so a
        day-ahead lookup finds nothing and must say so rather than read zero.
        """
        rows = self._query(
            "SELECT MIN(ts_utc) AS first FROM ("
            "  SELECT ts_utc FROM forecast_log GROUP BY ts_utc, string_id"
            "  HAVING COUNT(*) > 1)"
        )
        return None if not rows or rows[0]["first"] is None else int(rows[0]["first"])

    def first_ts(self, table: str) -> int | None:
        """Oldest ``ts_utc`` in one of the time-keyed tables."""
        if table not in ("string_hourly", "string_5min", "forecast_log"):
            raise ValueError(table)
        rows = self._query(f"SELECT MIN(ts_utc) AS first FROM {table}")
        return None if not rows or rows[0]["first"] is None else int(rows[0]["first"])

    def fivemin_energy(self, start_ts: int, end_ts: int) -> list[sqlite3.Row]:
        """``(ts_utc, string_id, energy_wh, limit_reasons)`` of every string."""
        return self._query(
            "SELECT ts_utc, string_id, energy_wh, limit_reasons FROM string_5min "
            "WHERE ts_utc >= ? AND ts_utc < ? ORDER BY ts_utc",
            (start_ts, end_ts),
        )

    # -- weekly accuracy --------------------------------------------------- #

    def insert_week(
        self,
        week_start: str,
        start_ts: int,
        end_ts: int,
        closed_at: int,
        backfilled: bool,
        payload_version: int,
        payload: str,
    ) -> bool:
        """Persist a closed week once.  Returns whether a row was written.

        ``INSERT OR IGNORE``: a closed week is a record of what was known at
        the time, and a second close -- after a restart, or a backfill racing a
        regular close -- must not overwrite it with a later model state.
        """
        with self._tx() as conn:
            cur = conn.execute(
                "INSERT OR IGNORE INTO accuracy_weekly "
                "(week_start, start_ts_utc, end_ts_utc, closed_at_utc, backfilled,"
                " payload_version, payload) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (week_start, start_ts, end_ts, closed_at, int(backfilled),
                 payload_version, payload),
            )
            return cur.rowcount > 0

    def weeks(self) -> list[sqlite3.Row]:
        return self._query("SELECT * FROM accuracy_weekly ORDER BY start_ts_utc")

    def last_week_end(self) -> int | None:
        rows = self._query("SELECT MAX(end_ts_utc) AS last FROM accuracy_weekly")
        return None if not rows or rows[0]["last"] is None else int(rows[0]["last"])

    # -- shading ----------------------------------------------------------- #

    def delete_shading_obs(self, keys: Iterable[tuple[int, str]]) -> int:
        """Remove the rows at ``(ts_utc, string_id)``; returns how many went."""
        payload = [(int(ts), string_id) for ts, string_id in keys]
        if not payload:
            return 0
        with self._tx() as conn:
            before = conn.total_changes
            conn.executemany(
                "DELETE FROM shading_obs WHERE ts_utc = ? AND string_id = ?",
                payload,
            )
            return conn.total_changes - before

    def add_shading_obs(self, rows: Iterable[tuple[Any, ...]]) -> None:
        # Rows written before the joint fit existed carry six fields; pad them
        # so one INSERT serves both writers instead of forking the statement.
        payload = [
            tuple(row) + (None,) * (8 - len(row)) for row in rows
        ]
        if not payload:
            return
        with self._tx() as conn:
            conn.executemany(
                """
                INSERT INTO shading_obs
                    (ts_utc, string_id, azimuth_deg, elevation_deg, ratio,
                     weight, physics_w, beam)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT (ts_utc, string_id) DO UPDATE SET
                    azimuth_deg   = excluded.azimuth_deg,
                    elevation_deg = excluded.elevation_deg,
                    ratio         = excluded.ratio,
                    weight        = excluded.weight,
                    physics_w     = excluded.physics_w,
                    beam          = excluded.beam
                """,
                payload,
            )

    def shading_rows_by_string(
        self,
    ) -> dict[str, list[tuple[Any, ...]]]:
        """Every usable observation, grouped by string, for a map refit.

        Returned as plain tuples rather than rows: the fitter is pure and must
        stay testable without a database behind it.  The trailing two fields
        are ``None`` on rows written before schema v4.
        """
        rows = self._query(
            "SELECT ts_utc, string_id, azimuth_deg, elevation_deg, ratio, "
            "weight, physics_w, beam "
            "FROM shading_obs ORDER BY string_id",
            (),
        )
        grouped: dict[str, list[tuple[Any, ...]]] = {}
        for row in rows:
            grouped.setdefault(row["string_id"], []).append(
                (
                    float(row["ts_utc"]),
                    float(row["azimuth_deg"]),
                    float(row["elevation_deg"]),
                    float(row["ratio"]),
                    float(row["weight"]),
                    None if row["physics_w"] is None else float(row["physics_w"]),
                    None if row["beam"] is None else float(row["beam"]),
                )
            )
        return grouped

    def clear_shading_obs(self, string_id: str | None = None) -> int:
        """Forget shading observations -- one string's, or every string's.

        Part of resetting the model, not a maintenance chore: the map is a
        learned correction, and leaving it in place while the per-string
        effects that offset it are wiped leaves the forecast worse than either
        state on its own.  It is also the only way back from a backfill that
        turned out to be built on a mis-scaled sensor.  Per string because
        ratios are frozen against the geometry at collect time: correcting one
        string's geometry poisons only that string's rows.
        """
        with self._tx() as conn:
            if string_id:
                cur = conn.execute(
                    "DELETE FROM shading_obs WHERE string_id = ?", (string_id,)
                )
            else:
                cur = conn.execute("DELETE FROM shading_obs")
            return cur.rowcount

    def shading_obs_range(
        self, string_id: str, start_ts: int, end_ts: int
    ) -> list[sqlite3.Row]:
        return self._query(
            "SELECT ts_utc, ratio, weight, physics_w, beam FROM shading_obs "
            "WHERE string_id = ? AND ts_utc >= ? AND ts_utc < ? ORDER BY ts_utc",
            (string_id, start_ts, end_ts),
        )

    def shading_span(self, string_id: str) -> tuple[int, int] | None:
        """First and last observation of a string, or ``None`` without any."""
        row = self._query(
            "SELECT MIN(ts_utc) AS first, MAX(ts_utc) AS last FROM shading_obs "
            "WHERE string_id = ?",
            (string_id,),
        )[0]
        if row["first"] is None:
            return None
        return int(row["first"]), int(row["last"])

    def rewrite_shading_obs(
        self,
        string_id: str,
        updates: Sequence[tuple[int, float, float, float | None]],
        drops: Sequence[int],
    ) -> None:
        """Re-express one string's observations against new physics.

        ``updates`` are ``(ts_utc, ratio, physics_w, beam)``.  One transaction:
        a string whose rows are half against the old plane and half against
        the new one fits a map that describes neither.
        """
        if not updates and not drops:
            return
        with self._tx() as conn:
            conn.executemany(
                "UPDATE shading_obs SET ratio = ?, physics_w = ?, beam = ? "
                "WHERE ts_utc = ? AND string_id = ?",
                [
                    (ratio, physics_w, beam, ts, string_id)
                    for ts, ratio, physics_w, beam in updates
                ],
            )
            conn.executemany(
                "DELETE FROM shading_obs WHERE ts_utc = ? AND string_id = ?",
                [(ts, string_id) for ts in drops],
            )

    def replace_effects(
        self, scope: str, effects: dict[str, tuple[float, float]], updated_at: int
    ) -> None:
        """Make the stored scope exactly ``effects``, in one transaction.

        ``save_effects`` only upserts, so a key that stops qualifying --
        a curve point that fell back below its evidence threshold -- would
        survive in the database and come back as "learned" on the next
        restart.  Scopes that are re-derived in full need replacement, not
        merging.
        """
        with self._tx() as conn:
            conn.execute("DELETE FROM model_effects WHERE scope = ?", (scope,))
            if effects:
                conn.executemany(
                    """
                    INSERT INTO model_effects (scope, key, value, n_eff, updated_at)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    [
                        (scope, key, value, n_eff, updated_at)
                        for key, (value, n_eff) in effects.items()
                    ],
                )

    def seed_effects(
        self,
        scopes: Mapping[str, dict[str, tuple[float, float]]],
        *,
        cursor: str,
        scheme: int,
        now_ts: int,
        replace: frozenset[str] = frozenset(),
    ) -> None:
        """Write seeded hourly rows and stamp the scheme, atomically.

        Scopes named in ``replace`` become exactly the rows given; all others
        are upserted row by row.

        The caller passes only the slots it means to (re)seed; every other row
        is left alone.  A crash leaves either none of the rows and no stamp,
        or all of them.
        """
        with self._tx() as conn:
            for scope, rows in scopes.items():
                if scope in replace:
                    conn.execute("DELETE FROM model_effects WHERE scope = ?", (scope,))
                conn.executemany(
                    "INSERT INTO model_effects (scope, key, value, n_eff, updated_at)"
                    " VALUES (?, ?, ?, ?, ?) ON CONFLICT (scope, key) DO UPDATE SET"
                    " value = excluded.value, n_eff = excluded.n_eff,"
                    " updated_at = excluded.updated_at",
                    [
                        (scope, key, value, n_eff, now_ts)
                        for key, (value, n_eff) in rows.items()
                    ],
                )
            conn.execute(
                "INSERT INTO learning_cursor (name, ts_utc) VALUES (?, ?)"
                " ON CONFLICT (name) DO UPDATE SET ts_utc = excluded.ts_utc",
                (cursor, int(scheme)),
            )

    def clear_effects_with_prefix(self, scope: str, prefixes: Sequence[str]) -> int:
        """Drop the learned points belonging to given scopes.

        Curve keys are ``scope_id|stage|load``, so a prefix identifies
        everything learned about one group or string.  Needed because
        discarding a string's training pairs without discarding what was
        already fitted from them leaves the poisoned curve in place until
        some later learn pass happens to overwrite it.
        """
        if not prefixes:
            return 0
        removed = 0
        with self._tx() as conn:
            for prefix in prefixes:
                cur = conn.execute(
                    "DELETE FROM model_effects WHERE scope = ? AND key LIKE ? || '%'",
                    (scope, prefix),
                )
                removed += cur.rowcount
        return removed

    def clear_conversion_obs(self, string_id: str | None = None) -> int:
        """Discard conversion training pairs.

        Part of resetting the model, not maintenance: the curves are refitted
        from these on every learn pass, so clearing the fitted points while
        leaving the pairs in place resets nothing -- the next hour rebuilds
        the same curve.  It is also the only way back from a mis-scaled
        output sensor.

        Per string, the string's own mppt pairs go *and* every group pair it
        contributed to: its power was part of that input sum, so a bad
        reading poisoned those too.
        """
        with self._tx() as conn:
            if string_id:
                cur = conn.execute(
                    "DELETE FROM conversion_5min WHERE scope_id = ? "
                    "OR instr(',' || members || ',', ',' || ? || ',') > 0",
                    (string_id, string_id),
                )
            else:
                cur = conn.execute("DELETE FROM conversion_5min")
            return cur.rowcount

    def clear_effects_for_string(self, string_id: str) -> None:
        """One string's learned factors; plant scope and ghi_bias stay.

        Key shapes owned by the learning layer: scope "string" keys on the
        bare id, "string_daypart" on ``id|part``.

        Every branch's copy, not only the published one's.  A branch running
        beside it holds the same string under ``string#cal`` -- and rebuilds
        itself from the database afterwards, so a scope left behind would
        walk straight back into memory and the reset would appear not to have
        worked.
        """
        with self._tx() as conn:
            conn.execute(
                "DELETE FROM model_effects"
                " WHERE (scope = 'string' OR scope LIKE 'string#%') AND key = ?",
                (string_id,),
            )
            conn.execute(
                "DELETE FROM model_effects"
                " WHERE (scope = 'string_daypart'"
                "        OR scope LIKE 'string_daypart#%'"
                "        OR scope LIKE 'string_daypart~%')"
                "   AND key LIKE ? || '|%'",
                (string_id,),
            )

    def shading_observations_by_string(self) -> dict[str, int]:
        """Counts in one query -- a dashboard should not cost one per string."""
        return {
            row["string_id"]: int(row["n"])
            for row in self._query(
                "SELECT string_id, COUNT(*) AS n FROM shading_obs GROUP BY string_id",
                (),
            )
        }

    # -- conversion stages --------------------------------------------------- #

    def upsert_conversion(self, rows: Iterable[tuple[Any, ...]]) -> None:
        """``(ts, scope_id, stage, in_w, out_w, coverage, members, curtailable)``.

        ``censored`` is left alone on conflict: physics stamps it later and a
        re-flush of the same interval must not undo that verdict.
        """
        payload = list(rows)
        if not payload:
            return
        with self._tx() as conn:
            conn.executemany(
                """
                INSERT INTO conversion_5min
                    (ts_utc, scope_id, stage, in_w, out_w, coverage,
                     members, curtailable)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT (ts_utc, scope_id, stage) DO UPDATE SET
                    in_w        = excluded.in_w,
                    out_w       = excluded.out_w,
                    coverage    = excluded.coverage,
                    members     = excluded.members,
                    curtailable = excluded.curtailable
                """,
                payload,
            )

    def mark_conversion_censored(self, start_ts: int, end_ts: int) -> int:
        """Carry the physics verdict over onto the conversion pairs.

        An interval in which any contributing string was held back says
        nothing about conversion efficiency -- the output followed a limit,
        not the input.  Judged after the fact because the collector cannot
        know it at write time.

        Membership comes from the row's own ``members``, not from current
        configuration: a group edited between measuring and learning would
        otherwise be censored against strings that never fed it.

        A pair is unusable unless every contributing string is a clean,
        judged measurement.  ``limit_binding IS NULL`` means physics has not
        decided, which is only harmless where nothing could bind anyway --
        hence the ``curtailable`` test rather than treating NULL as "free".
        """
        with self._tx() as conn:
            cur = conn.execute(
                """
                UPDATE conversion_5min SET censored = COALESCE((
                    SELECT CASE
                        -- Every contributing string must be present and
                        -- clean; a missing row is missing evidence, and a
                        -- partial input against a full output would read as
                        -- an efficiency the stage never had.
                        WHEN COUNT(*) < (
                            length(conversion_5min.members)
                            - length(replace(conversion_5min.members, ',', ''))
                            + 1
                        ) THEN 1
                        ELSE MAX(CASE
                            WHEN s.value_kind <> 'measured' THEN 1
                            WHEN s.limit_binding = 1 THEN 1
                            WHEN s.limit_binding IS NULL
                                 AND (conversion_5min.curtailable = 1
                                      OR s.limit_commanded_w IS NOT NULL) THEN 1
                            ELSE 0 END)
                    END
                      FROM string_5min s
                     WHERE s.ts_utc = conversion_5min.ts_utc
                       AND instr(
                           ',' || conversion_5min.members || ',',
                           ',' || s.string_id || ','
                       ) > 0
                ), 1)
                WHERE ts_utc >= ? AND ts_utc < ?
                """,
                (start_ts, end_ts),
            )
            return cur.rowcount

    def conversion_rows(
        self, scope_id: str | None = None, uncensored_only: bool = True
    ) -> list[tuple[Any, ...]]:
        """Training pairs, newest last.  The fit consumes these (phase 4b)."""
        # in_w > 0 belt-and-braces: the collector already refuses loadless
        # intervals, but a fit dividing by this must never see a zero.
        sql = (
            "SELECT ts_utc, scope_id, stage, in_w, out_w, coverage, censored "
            "FROM conversion_5min "
            "WHERE in_w > 0 AND out_w IS NOT NULL AND out_w >= 0"
        )
        params: list[Any] = []
        if uncensored_only:
            sql += " AND COALESCE(censored, 1) = 0"
        if scope_id:
            sql += " AND scope_id = ?"
            params.append(scope_id)
        sql += " ORDER BY ts_utc"
        return [
            (
                int(r["ts_utc"]),
                r["scope_id"],
                r["stage"],
                float(r["in_w"]),
                float(r["out_w"]),
                float(r["coverage"]),
                r["censored"],
            )
            for r in self._query(sql, params)
        ]

    def conversion_counts(
        self, expected: Iterable[str] = ()
    ) -> dict[str, dict[str, int]]:
        """Per scope: how much usable evidence has accumulated so far.

        ``expected`` seeds the configured scopes at zero so a stage that is
        set up but collecting nothing is visible.  Without it an absent key
        is indistinguishable from a stage nobody configured -- and a silent
        gap in training data is the one failure this table exists to avoid.
        """
        out: dict[str, dict[str, int]] = {
            key: {"rows": 0, "usable": 0} for key in expected
        }
        for row in self._query(
            "SELECT scope_id, stage, COUNT(*) AS n, "
            "SUM(CASE WHEN COALESCE(censored, 1) = 0 THEN 1 ELSE 0 END) AS usable "
            "FROM conversion_5min GROUP BY scope_id, stage",
            (),
        ):
            out[f"{row['scope_id']}|{row['stage']}"] = {
                "rows": int(row["n"]),
                "usable": int(row["usable"] or 0),
            }
        return out

    def shading_count(self, string_id: str | None = None) -> int:
        sql = "SELECT COUNT(*) AS n FROM shading_obs"
        params: list[Any] = []
        if string_id:
            sql += " WHERE string_id = ?"
            params.append(string_id)
        return int(self._query(sql, params)[0]["n"])

    # -- model state ------------------------------------------------------- #

    def load_effects(self, scope: str) -> dict[str, tuple[float, float]]:
        return {
            row["key"]: (row["value"], row["n_eff"])
            for row in self._query(
                "SELECT key, value, n_eff FROM model_effects WHERE scope = ?", (scope,)
            )
        }

    def save_effects(
        self, scope: str, effects: dict[str, tuple[float, float]], updated_at: int
    ) -> None:
        if not effects:
            return
        with self._tx() as conn:
            conn.executemany(
                """
                INSERT INTO model_effects (scope, key, value, n_eff, updated_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT (scope, key) DO UPDATE SET
                    value      = excluded.value,
                    n_eff      = excluded.n_eff,
                    updated_at = excluded.updated_at
                """,
                [
                    (scope, key, value, n_eff, updated_at)
                    for key, (value, n_eff) in effects.items()
                ],
            )

    def clear_effects(self, scope: str | None = None) -> None:
        with self._tx() as conn:
            if scope:
                conn.execute("DELETE FROM model_effects WHERE scope = ?", (scope,))
            else:
                conn.execute("DELETE FROM model_effects")
                conn.execute("DELETE FROM ghi_bias")
                conn.execute("DELETE FROM ghi_bias_v2")

    def load_ghi_bias(
        self, source: str
    ) -> dict[tuple[int, str], tuple[float, float, float, float]]:
        """The sums a bias bucket is built from.  v1 rows are never read here.

        A v1 row holds a mean of log ratios and its evidence count; the sums
        cannot be reconstructed from them, and treating the pair as sums would
        be inventing data.  An installation coming from v1 therefore starts
        neutral and relearns, which costs a day or two of evidence.
        """
        return {
            (row["hour_local"], row["horizon_bkt"]): (
                row["measured_sum"],
                row["forecast_sum"],
                row["n_eff"],
                float(row["updated_at"] or 0),
            )
            for row in self._query(
                "SELECT hour_local, horizon_bkt, measured_sum, forecast_sum, n_eff,"
                " updated_at FROM ghi_bias_v2 WHERE source = ?",
                (source,),
            )
        }

    def save_ghi_bias(
        self,
        source: str,
        bias: dict[tuple[int, str], tuple[float, float, float, float]],
        updated_at: int,
    ) -> None:
        """Persist the bias buckets, each with *its own* last-observed time.

        Each row carries the bucket's own stamp, because the decay runs in real
        time from the moment that bucket was last observed.  Writing the time
        of the *save* to every row instead -- which is what this did until now
        -- was invisible while a model stayed in memory, and lost a gap's worth
        of ageing on every restart: the buckets came back looking freshly
        observed, so a bucket four weeks idle returned with more evidence than
        it went in with.  ``updated_at`` is left as the caller's business; it
        is not written over a bucket's own time, not even a zero one, so that
        saving and loading cannot change what the model concludes.
        """
        if not bias:
            return
        with self._tx() as conn:
            conn.executemany(
                """
                INSERT INTO ghi_bias_v2
                    (source, hour_local, horizon_bkt, measured_sum, forecast_sum,
                     n_eff, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT (source, hour_local, horizon_bkt) DO UPDATE SET
                    measured_sum = excluded.measured_sum,
                    forecast_sum = excluded.forecast_sum,
                    n_eff        = excluded.n_eff,
                    updated_at   = excluded.updated_at
                """,
                [
                    (
                        source,
                        hour,
                        bucket,
                        measured,
                        forecast,
                        n_eff,
                        int(ts),
                    )
                    for (hour, bucket), (measured, forecast, n_eff, ts) in bias.items()
                ],
            )

    # -- bookkeeping ------------------------------------------------------- #

    def add_exclusion(
        self, ts_utc: int, reason: str, string_id: str = "", detail: str | None = None
    ) -> None:
        with self._tx() as conn:
            conn.execute(
                "INSERT INTO exclusions (ts_utc, string_id, reason, detail) "
                "VALUES (?, ?, ?, ?) ON CONFLICT DO NOTHING",
                (ts_utc, string_id, reason, detail),
            )

    def measured_ghi_hours(
        self, start_ts: int, end_ts: int, min_samples: int = 9
    ) -> dict[int, float]:
        """Closed hours of measured irradiance, as hourly means.

        Counted as well as averaged: an hour the collector only caught three
        bright samples of averages to something the sky never did, and the
        sensor check would read that as the sensor reading high.
        """
        rows = self._query(
            "SELECT (ts_utc / 3600) * 3600 AS hour, AVG(ghi_wm2) AS mean,"
            " COUNT(ghi_wm2) AS samples FROM weather_actual_5min"
            " WHERE ts_utc >= ? AND ts_utc < ? AND ghi_wm2 IS NOT NULL"
            " GROUP BY hour HAVING samples >= ? ORDER BY hour",
            (int(start_ts), int(end_ts), int(min_samples)),
        )
        return {int(row["hour"]): float(row["mean"]) for row in rows}

    def bank_irradiance_hours(self, rows: Iterable[tuple[Any, ...]]) -> int:
        """Record measured hours, reference still unknown.

        Written the moment the hour closes, long before the archive covers it.
        An existing row is never overwritten: the measurement is the ground
        truth here, and a second pass over the same hour must not disturb a
        reference already filled in beside it.
        """
        payload = list(rows)
        if not payload:
            return 0
        with self._tx() as conn:
            cur = conn.executemany(
                """
                INSERT INTO irradiance_reference
                    (ts_utc, epoch, measured_wm2, measured_from,
                     elevation_deg, azimuth_deg, air_mass)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT (ts_utc, epoch) DO NOTHING
                """,
                payload,
            )
            return cur.rowcount

    def irradiance_hours_awaiting_reference(
        self, epoch: int, before_ts: int, limit: int = 500
    ) -> list[int]:
        """Banked hours the reference has not caught up with yet, oldest first."""
        rows = self._query(
            "SELECT ts_utc FROM irradiance_reference"
            " WHERE epoch = ? AND reference_wm2 IS NULL AND ts_utc < ?"
            " ORDER BY ts_utc LIMIT ?",
            (int(epoch), int(before_ts), int(limit)),
        )
        return [int(row["ts_utc"]) for row in rows]

    def archive_experiment_hours(self, rows: Iterable[tuple[Any, ...]]) -> int:
        """Record a scored hour of the trial, or correct one already recorded.

        Replaces rather than ignores: an hour can be archived before its
        day-ahead pairing is complete, and the next pass has to be able to
        fill it in.
        """
        # Short rows carry no trial identity, which means epoch zero and no
        # curve -- the shape rows had before those columns existed.
        payload = [
            tuple(row) + ((0, None) if len(row) == 9 else ())
            for row in rows
        ]
        if not payload:
            return 0
        with self._tx() as conn:
            conn.executemany(
                """
                INSERT INTO experiment_hours
                    (ts_utc, string_id, actual_kwh, live_kwh, shadow_kwh,
                     live_da_kwh, shadow_da_kwh, clearness, censored,
                     epoch, curve)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT (ts_utc, string_id) DO UPDATE SET
                    actual_kwh    = excluded.actual_kwh,
                    live_kwh      = excluded.live_kwh,
                    shadow_kwh    = excluded.shadow_kwh,
                    live_da_kwh   = excluded.live_da_kwh,
                    shadow_da_kwh = excluded.shadow_da_kwh,
                    clearness     = excluded.clearness,
                    censored      = excluded.censored,
                    epoch         = excluded.epoch,
                    curve         = excluded.curve
                """,
                payload,
            )
        return len(payload)

    def experiment_hours(
        self,
        start_ts: int = 0,
        end_ts: int | None = None,
        epoch: int | None = None,
        curve: str | None = None,
    ) -> list[dict[str, Any]]:
        """One trial's archived hours, oldest first.

        Filtered by epoch and curve unless asked otherwise: an hour measured
        under a sensor that has since been replaced, or under a curve that has
        since been re-derived, belongs to a different experiment.  Pooling
        them would let a verdict about this week rest mostly on last month.
        """
        clauses = ["ts_utc >= ?", "ts_utc < ?"]
        params: list[Any] = [int(start_ts), 1 << 62 if end_ts is None else int(end_ts)]
        if epoch is not None:
            clauses.append("epoch = ?")
            params.append(int(epoch))
        if curve is not None:
            clauses.append("curve IS ?")
            params.append(curve)
        return [
            dict(row)
            for row in self._query(
                "SELECT * FROM experiment_hours WHERE "
                + " AND ".join(clauses)
                + " ORDER BY ts_utc",
                tuple(params),
            )
        ]

    def clear_ghi_bias(self, source: str) -> None:
        """One source's bias buckets.  Scoped, unlike ``clear_effects(None)``.

        A branch's models have to be removable without taking the published
        branch's with them -- ending a trial is not resetting the plant.
        """
        with self._tx() as conn:
            conn.execute("DELETE FROM ghi_bias_v2 WHERE source = ?", (source,))

    def clear_calibrated_forecasts(self) -> None:
        """Forget what the calibrated branch predicted.

        Kept in the same row as the published forecast, so a reset that
        cleared only the archive left them behind -- and the next archiving
        pass would stamp them with the new trial's curve.
        """
        with self._tx() as conn:
            conn.execute("UPDATE forecast_log SET calibrated_kwh = NULL")

    def clear_experiment_hours(self) -> None:
        """Drop the trial's comparison.

        Not a measurement: every row is two models' opinion of an hour, and
        after a reset neither model exists any more.  What produced the curve
        -- the irradiance pairs -- is measurement and stays.
        """
        with self._tx() as conn:
            conn.execute("DELETE FROM experiment_hours")

    def set_cursors(self, values: Mapping[str, int]) -> None:
        """Several cursors in one transaction.

        A sensor swap writes the new epoch and the moment it began.  Written
        separately, a crash between them leaves the new counter beside the old
        boundary -- and the new instrument inherits its predecessor's hours.
        """
        with self._tx() as conn:
            conn.executemany(
                "INSERT INTO learning_cursor (name, ts_utc) VALUES (?, ?)"
                " ON CONFLICT (name) DO UPDATE SET ts_utc = excluded.ts_utc",
                [(name, int(value)) for name, value in values.items()],
            )

    def irradiance_hours_awaiting_cross(
        self, epoch: int, before_ts: int, limit: int = 500
    ) -> list[int]:
        """Banked hours that have a reference but no second opinion yet.

        A separate queue on purpose: ``irradiance_hours_awaiting_reference``
        only sees rows whose primary reference is still missing, so every hour
        banked before the cross product existed would stay invisible to it
        forever -- and the whole back catalogue would never gain the one
        number that says how far the references can be trusted.
        """
        rows = self._query(
            "SELECT ts_utc FROM irradiance_reference"
            " WHERE epoch = ? AND cross_wm2 IS NULL AND ts_utc < ?"
            " ORDER BY ts_utc LIMIT ?",
            (int(epoch), int(before_ts), int(limit)),
        )
        return [int(row["ts_utc"]) for row in rows]

    def fill_irradiance_cross(self, rows: Iterable[tuple[Any, ...]]) -> int:
        """Attach a second product's reading to hours already banked.

        Refuses to write the product that is already the primary reference:
        a row whose two columns name the same source would report perfect
        agreement and hand the band a confidence nobody measured.
        """
        # The source is bound twice: once to be written, once to be compared
        # against the primary.  Building the fifth value here rather than
        # asking every caller for it keeps the guard where it cannot be
        # forgotten.
        payload = [
            (value, src, ts, epoch, src) for value, src, ts, epoch in rows
        ]
        if not payload:
            return 0
        with self._tx() as conn:
            cur = conn.executemany(
                "UPDATE irradiance_reference"
                " SET cross_wm2 = ?, cross_src = ?"
                " WHERE ts_utc = ? AND epoch = ? AND cross_wm2 IS NULL"
                "   AND reference_src IS NOT ?",
                payload,
            )
            return cur.rowcount

    def fill_irradiance_reference(self, rows: Iterable[tuple[Any, ...]]) -> int:
        """Attach the reference to hours already banked.

        Only where it is still missing: a second reference product must be
        able to disagree without silently replacing the first, and re-running
        a fetch must not turn one observation into two.
        """
        payload = list(rows)
        if not payload:
            return 0
        with self._tx() as conn:
            cur = conn.executemany(
                "UPDATE irradiance_reference"
                " SET reference_wm2 = ?, reference_src = ?, fetched_at = ?"
                " WHERE ts_utc = ? AND epoch = ? AND reference_wm2 IS NULL",
                payload,
            )
            return cur.rowcount

    def irradiance_pairs(
        self, epoch: int, min_reference_wm2: float = 60.0
    ) -> list[dict[str, Any]]:
        """Every complete pair of one epoch, for the diagnosis to fit from.

        Dim hours are excluded by the reference rather than by the
        measurement: filtering on what the sensor reported would drop exactly
        the hours where it reads lowest, which is the effect under study.
        """
        rows = self._query(
            "SELECT ts_utc, measured_wm2, reference_wm2, reference_src,"
            " cross_wm2, cross_src, elevation_deg, azimuth_deg, air_mass"
            " FROM irradiance_reference"
            " WHERE epoch = ? AND reference_wm2 IS NOT NULL AND reference_wm2 >= ?"
            " ORDER BY ts_utc",
            (int(epoch), float(min_reference_wm2)),
        )
        return [dict(row) for row in rows]

    def recent_exclusions(self, limit: int = 60) -> list[dict[str, Any]]:
        """The most recent hours the learning cycle refused, newest first.

        With the detail string, which carries the physics and measured figures
        that decided it -- the two numbers a remote diagnosis otherwise has to
        guess at.
        """
        rows = self._query(
            "SELECT ts_utc, string_id, reason, detail FROM exclusions"
            " ORDER BY ts_utc DESC LIMIT ?",
            (int(limit),),
        )
        return [
            {
                "ts_utc": int(row["ts_utc"]),
                "string_id": row["string_id"],
                "reason": row["reason"],
                "detail": row["detail"],
            }
            for row in rows
        ]

    def get_cursor(self, name: str, default: int = 0) -> int:
        rows = self._query(
            "SELECT ts_utc FROM learning_cursor WHERE name = ?", (name,)
        )
        return int(rows[0]["ts_utc"]) if rows else default

    def set_cursor(self, name: str, ts_utc: int) -> None:
        with self._tx() as conn:
            conn.execute(
                "INSERT INTO learning_cursor (name, ts_utc) VALUES (?, ?) "
                "ON CONFLICT (name) DO UPDATE SET ts_utc = excluded.ts_utc",
                (name, ts_utc),
            )

    def compact(
        self,
        now_ts: int,
        raw_days: int = 90,
        #: Forecast issues have to outlive the longest window they are scored
        #: over, or day-ahead accuracy quietly degrades: past this horizon only
        #: the newest issue per hour survives, which is the *nowcast*, and an
        #: older-issue lookup then finds nothing and drops the hour from the
        #: score without saying so.  The caller passes the value derived from
        #: its score windows; this default only has to be safe on its own.
        issue_days: int = 35,
        exclusion_days: int = 90,
        shading_days: int = 730,
    ) -> dict[str, int]:
        """Tiered retention: condense first, then discard.

        One blanket horizon over every table is the wrong shape here. The
        aggregates are small and are the memory of the system; the raw rows are
        large and stop being useful once they have been folded up. And the
        forecast tables are dominated not by target hours but by *issues* --
        the same hour re-forecast every half hour -- of which only the newest
        matters once its verification window has passed.

        Raw rows are only dropped where the corresponding aggregate row exists,
        so compaction can never quietly shrink a lifetime total.
        """
        raw_cut = now_ts - raw_days * 86400
        issue_cut = now_ts - issue_days * 86400
        deleted: dict[str, int] = {}

        with self._tx() as conn:
            # Five-minute measurements: only where the hour was folded up.
            cur = conn.execute(
                "DELETE FROM string_5min WHERE ts_utc < ? AND EXISTS ("
                "  SELECT 1 FROM string_hourly h WHERE h.string_id = string_5min.string_id"
                "    AND h.ts_utc = string_5min.ts_utc / 3600 * 3600)",
                (raw_cut,),
            )
            deleted["string_5min"] = cur.rowcount

            cur = conn.execute(
                "DELETE FROM plant_state_5min WHERE ts_utc < ? AND EXISTS ("
                "  SELECT 1 FROM plant_hourly p"
                "   WHERE p.ts_utc = plant_state_5min.ts_utc / 3600 * 3600)",
                (raw_cut,),
            )
            deleted["plant_state_5min"] = cur.rowcount

            cur = conn.execute(
                "DELETE FROM group_state_5min WHERE ts_utc < ?", (raw_cut,)
            )
            deleted["group_state_5min"] = cur.rowcount

            cur = conn.execute(
                "DELETE FROM weather_actual_5min WHERE ts_utc < ?", (raw_cut,)
            )
            deleted["weather_actual_5min"] = cur.rowcount

            # Forecast issues: past the verification window keep only the run
            # that came closest to the target hour -- the best estimate of what
            # the irradiance actually was.
            # Keep the run closest to the target hour -- the best estimate of
            # what the irradiance actually was.  Ordering by ABS() rather than
            # filtering to horizon >= 0 matters: an hour that was already past
            # when it was first fetched has *only* negative horizons, the
            # subquery would return NULL, "<> NULL" is NULL, and every row for
            # that hour would survive for ever.
            cur = conn.execute(
                "DELETE FROM weather_forecast WHERE ts_utc < ? AND issued_at_utc <> ("
                "  SELECT f.issued_at_utc FROM weather_forecast f"
                "   WHERE f.ts_utc = weather_forecast.ts_utc"
                "     AND f.source = weather_forecast.source"
                "   ORDER BY ABS(f.horizon_h) ASC, f.issued_at_utc DESC LIMIT 1)",
                (issue_cut,),
            )
            deleted["weather_forecast_issues"] = cur.rowcount

            # Forecast log: the same, keeping the last issue before the hour.
            cur = conn.execute(
                "DELETE FROM forecast_log WHERE ts_utc < ? AND issued_at_utc <> ("
                "  SELECT f.issued_at_utc FROM forecast_log f"
                "   WHERE f.ts_utc = forecast_log.ts_utc"
                "     AND f.string_id = forecast_log.string_id"
                "   ORDER BY f.issued_at_utc DESC LIMIT 1)",
                (issue_cut,),
            )
            deleted["forecast_log_issues"] = cur.rowcount

            cur = conn.execute(
                "DELETE FROM exclusions WHERE ts_utc < ?",
                (now_ts - exclusion_days * 86400,),
            )
            deleted["exclusions"] = cur.rowcount

            # Shading observations are raw material for an analysis that needs
            # a year of them, so they get a long horizon of their own rather
            # than the raw one -- but not an unbounded life.
            cur = conn.execute(
                "DELETE FROM shading_obs WHERE ts_utc < ?",
                (now_ts - shading_days * 86400,),
            )
            # Beyond a season, thin what survives.  A sky cell is described
            # just as well by every fourth interval of an old afternoon as by
            # all twelve, and keeping all of them grows the table -- which is
            # re-read in full on every refit -- without improving the map.
            #
            # Only the five-minute grid.  Backfilled rows are already one per
            # hour, a twelfth of the live density, so there is nothing in them
            # to thin -- and they sit deliberately one second off the grid, so
            # every one of them lands on the same residue and a blanket rule
            # would delete the lot rather than three quarters of it.
            cur2 = conn.execute(
                "DELETE FROM shading_obs WHERE ts_utc < ? "
                "AND ts_utc % 300 = 0 AND (ts_utc / 300) % 4 != 0",
                (now_ts - SHADING_THIN_DAYS * 86400,),
            )
            deleted["shading_obs"] = cur.rowcount + cur2.rowcount

            # Conversion pairs are training data, not telemetry: they follow
            # the shading horizon, not the raw one, and are never dropped
            # just because string_5min was compacted -- they are complete on
            # their own precisely so that can happen.
            cur = conn.execute(
                "DELETE FROM conversion_5min WHERE ts_utc < ?",
                (now_ts - shading_days * 86400,),
            )
            deleted["conversion_5min"] = cur.rowcount

            # Backstop: nothing may outlive every rule above.  The condensing
            # rules keep one row per target hour indefinitely, which is the
            # point, but only within a horizon.
            hard_cut = now_ts - max(shading_days, 2 * 365) * 86400
            for table in ("weather_forecast", "forecast_log"):
                cur = conn.execute(
                    f"DELETE FROM {table} WHERE ts_utc < ?", (hard_cut,)
                )
                deleted[f"{table}_expired"] = cur.rowcount

        return deleted

    def vacuum(self) -> None:
        """Return freed pages to the filesystem.  Blocking; call rarely."""
        with self._lock:
            self._require_open()
            assert self._conn is not None
            self._conn.execute("VACUUM")

    def statistics(self) -> dict[str, Any]:
        out: dict[str, Any] = {"path": str(self.path), "schema_version": SCHEMA_VERSION}
        for table in (
            "plant_hourly",
            "string_5min",
            "string_hourly",
            "weather_forecast",
            "weather_actual_5min",
            "plant_state_5min",
            "forecast_log",
            "accuracy_weekly",
            "shading_obs",
            "model_effects",
            "ghi_bias",
            "exclusions",
        ):
            out[table] = int(self._query(f"SELECT COUNT(*) AS n FROM {table}")[0]["n"])
        # The one number that answers "is the tariff sensor actually being
        # recorded" from a diagnostics download, without asking anybody to
        # read a database.
        out["price_hours"] = int(
            self._query(
                "SELECT COUNT(*) AS n FROM plant_hourly "
                "WHERE import_price_per_kwh IS NOT NULL "
                "   OR export_price_per_kwh IS NOT NULL"
            )[0]["n"]
        )
        try:
            out["size_bytes"] = self.path.stat().st_size
        except OSError:  # pragma: no cover - file may be gone during shutdown
            out["size_bytes"] = None
        return out


def default_value_kind() -> str:
    return VALUE_MEASURED
