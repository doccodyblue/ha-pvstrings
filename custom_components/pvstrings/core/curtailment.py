"""Detecting when a string was actually held back, and what to do about it.

Two things this module refuses to conflate:

* A **commanded limit** is not curtailment.  At a 1796 W limit with 600 W
  available, the measurement is an exact value, not a lower bound.
* Curtailment hits a **group**, shading hits a **string**.  Curtailment is not
  reproducible at the same sun position, shading is.
"""

from __future__ import annotations

import statistics
from dataclasses import dataclass
from typing import Mapping, Sequence

from .quality import VALUE_LOWER_BOUND, VALUE_MEASURED, VALUE_RECONSTRUCTED

#: How close to the limit counts as "running into the wall".
BINDING_MEASURED_MARGIN = 0.97

#: How far physics has to exceed the limit before we believe it is binding.
BINDING_PHYSICS_MARGIN = 1.05

#: Gating for peer reconstruction.
PEER_MIN_ELEVATION_DEG = 12.0
PEER_MIN_LOAD_FRACTION = 0.10
PEER_MAX_RATIO_SPREAD = 0.35
PEER_WEIGHT = 0.35


def is_binding(
    measured_w: float | None,
    limit_commanded_w: float | None,
    physics_potential_w: float | None,
) -> bool | None:
    """Was the commanded limit actually in effect?

    ``None`` means "cannot tell" -- no limit known, or no physics estimate yet.
    That is a distinct state from ``False`` and must stay distinguishable in the
    database, otherwise the learning layer cannot tell an uncensored hour from
    an unevaluated one.
    """
    if limit_commanded_w is None or measured_w is None:
        return None
    if limit_commanded_w <= 0:
        # A zero limit means the inverter is commanded off: anything it still
        # produces is by definition censored.
        return True
    if physics_potential_w is None:
        return None
    return (
        measured_w >= limit_commanded_w * BINDING_MEASURED_MARGIN
        and physics_potential_w > limit_commanded_w * BINDING_PHYSICS_MARGIN
    )


def value_kind_for(binding: bool | None) -> str:
    return VALUE_LOWER_BOUND if binding else VALUE_MEASURED


@dataclass(frozen=True, slots=True)
class PeerSample:
    """A candidate reference string for reconstruction."""

    string_id: str
    measured_w: float
    physics_w: float
    binding: bool | None
    shaded: bool = False

    @property
    def ratio(self) -> float:
        return self.measured_w / self.physics_w if self.physics_w > 0 else 0.0


@dataclass(frozen=True, slots=True)
class Reconstruction:
    value_w: float
    weight: float
    value_kind: str
    peers: tuple[str, ...]
    reason: str


def reconstruct_from_peers(
    target_physics_w: float,
    target_nameplate_w: float,
    peers: Sequence[PeerSample],
    sun_elevation_deg: float,
    target_shaded: bool = False,
    historical_ratio: float | None = None,
) -> Reconstruction | None:
    """Estimate what a curtailed string would have produced.

    This is a weak pseudo-label, never a measurement.  All of the following must
    hold, and if they do not we return ``None`` rather than guessing:

    * the sun is high enough that the ratio is stable
    * at least one peer is demonstrably unconstrained
    * both target and peer are meaningfully loaded
    * neither is known to be shaded
    * the free peers agree with each other

    When *every* group is curtailed at the same time -- a summer midday with a
    full battery and the load covered -- there is no defensible point value at
    all.  The system then keeps forecasting physically and keeps learning the
    GHI bias, but it cannot evidence the string potential.  That is a limit of
    the method, not a bug.
    """
    if sun_elevation_deg < PEER_MIN_ELEVATION_DEG:
        return None
    if target_shaded:
        return None
    if target_physics_w < target_nameplate_w * PEER_MIN_LOAD_FRACTION:
        return None

    free = [
        peer
        for peer in peers
        if peer.binding is False
        and not peer.shaded
        and peer.physics_w > 0
        and peer.measured_w > 0
    ]
    if not free:
        return None

    ratios = [peer.ratio for peer in free]
    if len(ratios) >= 2:
        spread = max(ratios) - min(ratios)
        if spread > PEER_MAX_RATIO_SPREAD:
            return None
        ratio = statistics.median(ratios)
    else:
        ratio = ratios[0]

    if historical_ratio is not None and historical_ratio > 0:
        # Calibrate against periods when both strings were demonstrably free,
        # so a permanent difference between the strings is not read as
        # curtailment relief.
        ratio *= historical_ratio

    value = target_physics_w * ratio
    weight = PEER_WEIGHT if len(free) == 1 else min(0.5, PEER_WEIGHT + 0.05 * len(free))
    return Reconstruction(
        value_w=value,
        weight=weight,
        value_kind=VALUE_RECONSTRUCTED,
        peers=tuple(peer.string_id for peer in free),
        reason=f"median of {len(free)} free peer(s)",
    )


def group_fully_curtailed(flags: Sequence[bool | None]) -> bool:
    """True when every string we know about is censored."""
    known = [flag for flag in flags if flag is not None]
    return bool(known) and all(known)


def curtailed_fraction(flags: Sequence[bool | None]) -> float:
    known = [flag for flag in flags if flag is not None]
    if not known:
        return 0.0
    return sum(1 for flag in known if flag) / len(known)


#: Charge-controller states in which the controller is holding a voltage rather
#: than tracking maximum power.  Whatever it harvests then is its own decision,
#: not what the sun offered.  Compared case-insensitively; anything not listed
#: -- including ``bulk``, where the controller really is taking everything --
#: yields no verdict at all rather than a guess.
CHARGER_LIMITING_STATES = frozenset(
    {"absorption", "float", "equalize", "external control", "ess", "storage"}
)

#: States in which the controller is demonstrably *not* holding back: either it
#: is tracking maximum power, or it is not running at all.
CHARGER_FREE_STATES = frozenset({"bulk", "off", "fault", "idle"})


def charger_is_limiting(state: str | None) -> bool | None:
    """Is the charge controller holding back by its own choice?

    Three answers, and the third one matters: a state this does not recognise
    returns ``None`` rather than ``False``. Makes other than Victron word these
    differently, and reading an unfamiliar word as "not limiting" would quietly
    licence every such interval to be learned as if it were a clean
    measurement.
    """
    if not state:
        return None
    text = state.strip().lower()
    if text in CHARGER_LIMITING_STATES:
        return True
    if text in CHARGER_FREE_STATES:
        return False
    return None


#: How far physics has to exceed what a full-battery group actually delivered
#: before the shortfall counts as throttling rather than measurement noise.
FULL_BATTERY_SHORTFALL = 1.10


def full_battery_binding(
    measured_sum_w: float | None,
    physics_sum_w: float | None,
    soc_pct: float | None,
    soc_limit_pct: float,
) -> bool | None:
    """Was a battery-coupled group held back because the battery was full?

    No inverter commands a limit for this.  The battery simply stops accepting
    charge, the inverter backs off to whatever the house and the feed-in path
    can take, and the strings follow it down -- so the measurement is a lower
    bound with nothing in the data to say so.  Left undetected it is learned as
    genuine underperformance, every sunny afternoon, at the same sun positions:
    precisely the signature the sky map reads as a permanent obstruction.

    A full battery alone is not enough to censor.  The strings may equally have
    been dim, and censoring a dim hour throws away a good observation.  So the
    shortfall against physics has to be real as well.

    ``None`` when the battery state is unknown -- guessing there would censor
    on no evidence at all.
    """
    if soc_pct is None or measured_sum_w is None or physics_sum_w is None:
        return None
    if soc_pct < soc_limit_pct:
        return False
    return physics_sum_w > measured_sum_w * FULL_BATTERY_SHORTFALL


#: Reasons an interval was censored, stored as a bitmask next to the verdict
#: (``string_5min.limit_reasons``): NULL never judged, 0 judged free.
REASON_COMMANDED = 1
REASON_TRACKER = 2
REASON_BATTERY_FULL = 4
REASON_CHARGE_LIMIT = 8
REASON_EXPORT_CAP = 16
REASON_OUTAGE = 32
REASON_MARKED = 64
REASON_BATTERY_UNCERTAIN = 128
REASON_NAMES = {
    REASON_COMMANDED: "commanded",
    REASON_TRACKER: "tracker",
    REASON_BATTERY_FULL: "battery_full",
    REASON_CHARGE_LIMIT: "charge_limit",
    REASON_EXPORT_CAP: "export_cap",
    REASON_OUTAGE: "outage",
    REASON_MARKED: "marked",
    REASON_BATTERY_UNCERTAIN: "battery_uncertain",
}

#: A battery charging this close to its limit is taking all it can.  Absolute
#: floor for small limits, share for large ones; a BMS limit hunts by a few
#: per cent and the interval mean smooths less than that away.
CHARGE_LIMIT_MARGIN_W = 150.0
CHARGE_LIMIT_MARGIN_SHARE = 0.10
#: Export counts as at the cap from this share of it, less a fixed tolerance:
#: a CT-regulated inverter hunts around the cap, and the interval mean of a
#: hunting export sits a little below it.  With a cap of 0 (zero export) the
#: tolerance is what lets "not importing" count as at the cap.
EXPORT_CAP_SHARE = 0.97
EXPORT_TOL_W = 100.0


def and3(*values: bool | None) -> bool | None:
    """Three-valued AND: any False wins, then any unknown, else True."""
    if any(v is False for v in values):
        return False
    if any(v is None for v in values):
        return None
    return True


def charge_at_limit(charge_w: float | None, limit_w: float | None) -> bool | None:
    """Is the battery charging at the limit it currently accepts?

    ``charge_w`` is positive while charging.  A negative limit is nonsense from
    a sensor and counts as unknown, not as zero.
    """
    if charge_w is None or limit_w is None or limit_w < 0:
        return None
    margin = max(CHARGE_LIMIT_MARGIN_W, limit_w * CHARGE_LIMIT_MARGIN_SHARE)
    return charge_w >= limit_w - margin


def battery_saturated(
    soc_pct: float | None,
    soc_limit_pct: float,
    charge_w: float | None,
    limit_w: float | None,
    has_charge_entities: bool,
) -> tuple[bool | None, int]:
    """Could the battery take no more?  ``(verdict, reason bit)``.

    With charge power and limit configured those decide alone, and a gap in
    either is unknown: a state of charge at 100 % while the battery still
    charges well below what it accepts is not full.  Without them the state of
    charge decides, as it always did.
    """
    if has_charge_entities:
        verdict = charge_at_limit(charge_w, limit_w)
        return verdict, REASON_CHARGE_LIMIT if verdict else 0
    if soc_pct is None:
        return None, 0
    full = soc_pct >= soc_limit_pct
    return full, REASON_BATTERY_FULL if full else 0


def headroom_unproven(
    battery: bool | None,
    has_charge_entities: bool,
    cold: bool,
    export: bool | None,
) -> bool:
    """Is a state-of-charge "not full" no evidence of room in the battery?

    Without charge sensors a battery below its full threshold only looks
    free.  A cold one may accept little or nothing at any state of charge,
    and with the export at the cap a tapering battery cannot be told from a
    cloud.  Such a battery is then treated as full, under its own reason:
    "unknown" would not help, the learning layers read it as free.  Charge
    sensors measure the limit itself and are left alone.
    """
    # "Not full" and "state of charge unknown" alike: neither shows room.
    if battery is True or has_charge_entities:
        return False
    return cold or export is True


def export_saturated(grid_w: float | None, cap_w: float) -> bool | None:
    """Is the export at the plant's cap?  ``grid_w``: + import, - export."""
    if grid_w is None:
        return None
    return -grid_w >= cap_w * EXPORT_CAP_SHARE - EXPORT_TOL_W


def sinks_binding(
    measured_sum_w: float | None,
    physics_sum_w: float | None,
    battery: bool | None,
    export: bool | None,
    export_limited: bool,
) -> bool | None:
    """Held back because every known sink was full?

    A shortfall alone is a cloud as often as a throttle; it only counts when
    the output had nowhere left to go.  For a group that regulates to the
    plant's export cap that means the battery *and* the grid.  Measured near
    physics is a valid reading whatever the sinks were doing.
    """
    if measured_sum_w is None or physics_sum_w is None:
        return None
    shortfall = physics_sum_w > measured_sum_w * FULL_BATTERY_SHORTFALL
    if not shortfall:
        return False
    if export_limited:
        return and3(battery, export)
    return battery


def merge_verdicts(
    own: bool | None, group: bool | None, battery_coupled: bool
) -> bool | None:
    """The string's verdict from its own ceiling and its group's.

    For a battery-coupled group an unknown group verdict stays unknown even
    when the string's own ceiling was not binding: the battery is the
    mechanism most likely to have held it back, and not knowing its state is
    no evidence the interval was free.
    """
    if own is True or group is True:
        return True
    if battery_coupled and group is None:
        return None
    return combine_binding(own, group)


#: An inverter that lost the grid (2 Oct 2026, Gartenhaus HMS, six hours) keeps
#: reporting its channels at a few tenths of a watt in full sun.  That is not a
#: shadow: even behind a house or under leaf shade a string keeps the diffuse
#: light, 15-20 % of physics on the reference plant.  Below this share, with
#: this much on offer, the string was not converting at all.
DEAD_SHARE = 0.02
DEAD_FLOOR_W = 2.0
DEAD_MIN_PHYSICS_W = 50.0
#: A quarter hour, so a cloud's flicker or one bad sample never qualifies.
DEAD_MIN_INTERVALS = 3


def is_dead(measured_w: float | None, physics_w: float | None) -> bool:
    """Was the string producing nothing while the sky offered plenty?"""
    if measured_w is None or physics_w is None or physics_w < DEAD_MIN_PHYSICS_W:
        return False
    return measured_w <= max(DEAD_FLOOR_W, DEAD_SHARE * physics_w)


def dead_runs(dead_at: Mapping[int, bool], step_s: int = 300) -> set[int]:
    """Intervals inside a run of at least ``DEAD_MIN_INTERVALS`` dead ones."""
    out: set[int] = set()
    run: list[int] = []
    for ts in sorted(dead_at):
        if dead_at[ts] and (not run or ts - run[-1] == step_s):
            run.append(ts)
            continue
        if len(run) >= DEAD_MIN_INTERVALS:
            out.update(run)
        run = [ts] if dead_at[ts] else []
    if len(run) >= DEAD_MIN_INTERVALS:
        out.update(run)
    return out


def combine_binding(*flags: bool | None) -> bool | None:
    """Merge several censoring verdicts for the same interval.

    A string can be held back by more than one thing at once: the group's
    inverter limit, and its own tracker ceiling.  Either is enough to make the
    measurement a lower bound.  ``None`` stays ``None`` only when *nothing*
    could be evaluated -- "unknown" and "not binding" must remain
    distinguishable in the database.
    """
    if any(flag is True for flag in flags):
        return True
    if any(flag is False for flag in flags):
        return False
    return None


def group_binding(
    measured_sum_w: float | None,
    limit_w: float | None,
    physics_sum_w: float | None,
) -> bool | None:
    """Is the *group's* shared inverter limit in effect?

    The limit applies to the inverter's total output, so it has to be tested
    against the sum over the group.  Comparing one string's power against a
    limit that covers three of them simply never fires, and every clipped hour
    would then be learned as if it were free.
    """
    return is_binding(measured_sum_w, limit_w, physics_sum_w)
