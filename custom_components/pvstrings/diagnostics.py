"""Diagnostics download.

Deliberately verbose: the geometry history, the model state and the collector
counters are exactly what is needed to tell "the forecast is wrong" apart from
"the data going in is wrong", and neither is guessable from the entity states.
"""

from __future__ import annotations

import time
from typing import Any

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from . import PvStringsConfigEntry
from .const import SUBENTRY_GROUP, SUBENTRY_STRING

# Coordinates, and the one figure in the options that support never needs and
# nobody wants in a public issue.  Prices stay: a tariff question cannot be
# answered without them.  The plant name and every entity id stay too -- they
# are what the file is for -- so the issue templates say to look it over.
TO_REDACT = {"latitude", "longitude", "elevation", "investment_eur"}


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: PvStringsConfigEntry
) -> dict[str, Any]:
    coordinator = entry.runtime_data
    plant = coordinator.plant

    def collect() -> dict[str, Any]:
        return {
            "store": coordinator.store.statistics(),
            "curtail_reasons_7d": coordinator.store.curtail_reason_counts(
                int(time.time()) - 7 * 86400
            ),
            "geometry": {
                string.string_id: [
                    {
                        "valid_from_ts_utc": segment.valid_from_ts_utc,
                        "azimuth_deg": segment.azimuth_deg,
                        "tilt_deg": segment.tilt_deg,
                        "kwp": segment.kwp,
                        "temp_coeff": segment.temp_coeff,
                        "note": segment.note,
                    }
                    for segment in coordinator.store.geometry_history(string.string_id)
                ]
                for string in plant.strings
            },
            "shading_observations": {
                string.string_id: coordinator.store.shading_count(string.string_id)
                for string in plant.strings
            },
            # How much measured evidence has accumulated per conversion
            # stage -- the readiness signal for fitting curves instead of
            # asserting them.  Grouped in the executor: this table is
            # long-lived training data, not a handful of rows.
            "conversion_evidence": coordinator.store.conversion_counts(
                [
                    f"{string.string_id}|mppt"
                    for string in plant.strings
                    if string.mppt_output_entity
                ]
                + [
                    f"{group.group_id}|inverter"
                    for group in plant.groups
                    if group.ac_power_entity
                ]
            ),
            # The last day of folded hours, verbatim.  Every question about
            # why the model is not learning ends here -- coverage, quality and
            # value kind per hour per string -- and without them the diagnosis
            # is guesswork against a counter that only says "skipped".
            "recent_hours": [
                {
                    "hour": row.ts_utc,
                    "string_id": row.string_id,
                    "energy_kwh": row.energy_kwh,
                    "coverage": row.coverage,
                    "quality": row.quality,
                    "value_kind": row.value_kind,
                    "curtailed_fraction": row.curtailed_fraction,
                }
                for row in coordinator.store.hourly_range(
                    int(dt_util.utcnow().timestamp()) - 86400,
                    int(dt_util.utcnow().timestamp()),
                )
            ],
            # Which hours the learning cycle refused, and the figures that
            # decided it.  ``last_learn_cycle`` counts them by reason, which
            # is enough to know that something is being dropped and never
            # enough to know why: "ratio_out_of_range" reads the same whether
            # the kWp is wrong by a factor of ten, a restart cut an hour in
            # half, or a string really did produce what it claims.
            "recent_exclusions": coordinator.store.recent_exclusions(),
        }

    stored = await hass.async_add_executor_job(collect)
    data = coordinator.data

    return {
        "entry": {
            "title": entry.title,
            "data": async_redact_data(dict(entry.data), TO_REDACT),
            "options": async_redact_data(dict(entry.options), TO_REDACT),
        },
        "subentries": {
            subentry_id: {
                "type": subentry.subentry_type,
                "title": subentry.title,
                "data": dict(subentry.data),
            }
            for subentry_id, subentry in entry.subentries.items()
            if subentry.subentry_type in (SUBENTRY_STRING, SUBENTRY_GROUP)
        },
        "plant": {
            "strings": [
                {
                    "id": string.string_id,
                    "name": string.name,
                    "power_entity": string.power_entity,
                    "group": string.curtailment_group_id,
                    "mount_type": string.mount_type,
                    "efficiency": plant.efficiency_of(string.string_id),
                }
                for string in plant.strings
            ],
            "groups": [
                {
                    "id": group.group_id,
                    "name": group.name,
                    "has_limit": group.has_limit,
                    "battery_coupled": group.battery_coupled,
                    "battery_soc_entity": group.battery_soc_entity,
                    "export_limited": group.export_limited,
                    "charge_power_entity": group.charge_power_entity,
                    "charge_power_negative": group.charge_power_negative,
                    "charge_limit_entity": group.charge_limit_entity,
                    "battery_temperature_entity": group.battery_temperature_entity,
                    "cold_below_c": group.cold_below_c,
                    "inverter_max_ac_w": group.inverter_max_ac_w,
                    "fixed_limit_w": group.fixed_limit_w,
                    "output_path": group.output_path,
                    "inverter_model": group.inverter_model,
                    "curve_learning": group.curve_learning,
                    "forecast_clipping": group.forecast_clipping,
                    "mppt_efficiency": group.mppt_efficiency,
                    "charge_efficiency": group.charge_efficiency,
                }
                for group in plant.groups
            ],
            "forecast_source": plant.forecast_source,
            "forecast_model": plant.forecast_model,
            "forecast_model_in_use": coordinator.weather_model_in_use,
            "transposition_model": plant.transposition_model,
            "watchdog_seconds": plant.watchdog_seconds,
            "learning_enabled": plant.learning_enabled,
            "economics_mode": plant.economics.mode,
        },
        "collector": coordinator.collector.stats.as_dict(),
        "scores": data.scores if data else None,
        "model": data.model_summary if data else None,
        "last_learn_cycle": data.learn_stats if data else None,
        "weather": {
            "ok": data.weather_ok if data else None,
            "error": data.weather_error if data else None,
        },
        **stored,
    }
