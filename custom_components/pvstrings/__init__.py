"""The pvstrings integration.

Per-string PV forecasting: physics first, learned correction of the residual.

A config entry is one plant.  Subentries are strings and curtailment groups, so
adding a string never rewrites the plant's configuration and every string gets
its own device.
"""

from __future__ import annotations

import logging
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

import voluptuous as vol
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import ATTR_DEVICE_ID, Platform
from homeassistant.core import HomeAssistant, ServiceCall, SupportsResponse
from homeassistant.exceptions import ConfigEntryNotReady, ServiceValidationError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo
from homeassistant.util import dt as dt_util

from .const import (
    ATTR_CONFIG_ENTRY_ID,
    ATTR_STRING_ID,
    CONF_ALBEDO,
    CONF_AZIMUTH,
    CONF_AC_POWER_ENTITY,
    CONF_BATTERY_COUPLED,
    CONF_CHARGE_EFFICIENCY,
    CONF_CURVE_LEARNING,
    CONF_CURVE_MAX_DEVIATION,
    CONF_CURVE_MIN_SAMPLES,
    CONF_CUSTOM_CURVE,
    CONF_DISCHARGE_EFFICIENCY,
    CONF_FORECAST_CLIPPING,
    CONF_INVERTER_MODEL,
    CONF_MPPT_EFFICIENCY,
    CONF_MPPT_OUTPUT,
    CONF_OUTPUT_PATH,
    INVERTER_MODELS,
    OUTPUT_PATH_NONE,
    CONF_BATTERY_POWER,
    CONF_BATTERY_SOC,
    CONF_CHARGE_LIMIT,
    CONF_BATTERY_TEMP,
    CONF_COLD_BELOW,
    DEFAULT_COLD_BELOW_C,
    CONF_CHARGE_POWER,
    CONF_CHARGE_SIGN,
    CHARGE_SIGN_NEGATIVE,
    CONF_EXPORT_LIMIT,
    CONF_EXPORT_LIMITED,
    CONF_COMMISSIONING,
    CONF_EXPORT_PRICE_ENTITY,
    CONF_IMPORT_PRICE_ENTITY,
    CONF_ECONOMICS_MODE,
    CONF_ELEVATION,
    CONF_FEED_IN,
    CONF_FIXED_LIMIT,
    CONF_FORECAST_MODEL,
    CONF_FORECAST_SOURCE,
    CONF_GHI_ENTITY,
    CONF_GRID_POWER,
    CONF_GROUP_ID,
    CONF_HOUSE_LOAD,
    CONF_HUMIDITY_ENTITY,
    CONF_ILLUMINANCE_ENTITY,
    CONF_INVERTER_MAX_AC,
    CONF_INVESTMENT,
    CONF_KWP,
    CONF_LATITUDE,
    CONF_CALIBRATION_TRIAL,
    CONF_LEARNING_ENABLED,
    CONF_LIMIT_ABS_ENTITY,
    CONF_LIMIT_ENTITY,
    CONF_LONGITUDE,
    CONF_CHARGER_STATE,
    CONF_MAX_POWER,
    CONF_MOUNT_TYPE,
    CONF_NOTE,
    CONF_POWER_ENTITY,
    CONF_PRESSURE_ENTITY,
    CONF_PRICE,
    CONF_RAIN_ENTITY,
    CONF_RETENTION_DAYS,
    CONF_SOC_LIMIT,
    CONF_GROUP_SOC,
    CONF_STRING_EFFICIENCY,
    CONF_SYSTEM_EFFICIENCY,
    CONF_TEMP_COEFF,
    CONF_TEMPERATURE_ENTITY,
    CONF_TILT,
    CONF_TRANSPOSITION,
    CONF_WATCHDOG,
    CONF_WEATHER_ENTITY,
    CONF_WIND_ENTITY,
    DEFAULT_DB_DIR,
    DOMAIN,
    NO_GROUP,
    SERVICE_ADD_GEOMETRY,
    SERVICE_REBASE_SHADING,
    ATTR_FROM_DATE,
    SERVICE_BACKFILL,
    SERVICE_BACKFILL_IRRADIANCE,
    SERVICE_CALIBRATION_TRIAL,
    SERVICE_NEW_IRRADIANCE_SENSOR,
    SERVICE_CLEAR_PRICES,
    SERVICE_GET_DAY,
    SERVICE_GET_WEEKS,
    ATTR_DATE,
    SERVICE_MARK_OUTAGE,
    SERVICE_PURGE,
    SERVICE_RECALCULATE,
    SERVICE_RESET_LEARNING,
    SUBENTRY_GROUP,
    SUBENTRY_STRING,
)
from .card import async_register_card, async_unregister_card
from .coordinator import PvStringsCoordinator
from .core.config import (
    DEFAULT_ALBEDO,
    DEFAULT_SYSTEM_EFFICIENCY,
    DEFAULT_TEMP_COEFF,
    DEFAULT_WATCHDOG_SECONDS,
    ConfigError,
    CurtailmentGroup,
    Economics,
    GeometrySegment,
    PlantConfig,
    PlantState,
    StringConfig,
    WeatherSources,
    string_of_device,
)
from .core.store import Store
from .core.weather import effective_model

_LOGGER = logging.getLogger(__name__)

PLATFORMS: list[Platform] = [Platform.BINARY_SENSOR, Platform.SENSOR]

type PvStringsConfigEntry = ConfigEntry[PvStringsCoordinator]

ADD_GEOMETRY_SCHEMA = vol.Schema(
    {
        vol.Required(ATTR_CONFIG_ENTRY_ID): cv.string,
        vol.Required(ATTR_STRING_ID): cv.string,
        vol.Required(CONF_AZIMUTH): vol.All(vol.Coerce(float), vol.Range(0, 360)),
        vol.Required(CONF_TILT): vol.All(vol.Coerce(float), vol.Range(0, 90)),
        vol.Required(CONF_KWP): vol.All(vol.Coerce(float), vol.Range(min=0.01)),
        vol.Optional(CONF_TEMP_COEFF): vol.All(
            vol.Coerce(float), vol.Range(-0.01, 0.0)
        ),
        vol.Optional("valid_from"): cv.date,
        vol.Optional(CONF_NOTE): cv.string,
    }
)

#: Asked by device rather than by plant and subentry ID: the owner picks the
#: string from a list instead of digging its ID out of the diagnostics.
REBASE_SHADING_SCHEMA = vol.Schema(
    {
        vol.Required(ATTR_DEVICE_ID): cv.string,
        vol.Required(CONF_AZIMUTH): vol.All(vol.Coerce(float), vol.Range(0, 360)),
        vol.Optional(CONF_TILT): vol.All(vol.Coerce(float), vol.Range(0, 90)),
        vol.Required("corrected_on"): cv.date,
    }
)

ENTRY_SERVICE_SCHEMA = vol.Schema({vol.Required(ATTR_CONFIG_ENTRY_ID): cv.string})
CLEAR_PRICES_SCHEMA = ENTRY_SERVICE_SCHEMA.extend(
    {vol.Required(ATTR_FROM_DATE): cv.date}
)

GET_DAY_SCHEMA = ENTRY_SERVICE_SCHEMA.extend({vol.Required(ATTR_DATE): cv.date})

#: A known outage window: the detectors cannot judge a frozen 0 W on a dull
#: day, the owner can.  Bounded to a month -- longer is a misconfiguration,
#: not an outage.
MARK_OUTAGE_SCHEMA = ENTRY_SERVICE_SCHEMA.extend(
    {
        vol.Required("start"): cv.datetime,
        vol.Required("end"): cv.datetime,
        vol.Optional("string_ids"): vol.All(cv.ensure_list, [cv.string]),
    }
)
MARK_OUTAGE_MAX_DAYS = 31

RESET_LEARNING_SCHEMA = ENTRY_SERVICE_SCHEMA.extend(
    {vol.Optional(ATTR_STRING_ID): cv.string}
)
#: The irradiance check has its own bounds, and they have to be the ones the
#: UI offers: a service called from a script without ``days`` would otherwise
#: reach three times as far back as the form suggests, over a period the owner
#: never said the sensor stood still for.
IRRADIANCE_BACKFILL_SCHEMA = vol.Schema(
    {
        vol.Required(ATTR_CONFIG_ENTRY_ID): cv.string,
        vol.Optional("days", default=180): vol.All(
            vol.Coerce(int), vol.Range(min=14, max=730)
        ),
    }
)

BACKFILL_SCHEMA = vol.Schema(
    {
        vol.Required(ATTR_CONFIG_ENTRY_ID): cv.string,
        # Bounded by how long shading observations survive the nightly
        # purge: offering four years would report a fine-looking result and
        # then lose half of it overnight.
        vol.Optional("days", default=540): vol.All(
            vol.Coerce(int), vol.Range(min=7, max=730)
        ),
    }
)


# --------------------------------------------------------------------------- #
# configuration assembly
# --------------------------------------------------------------------------- #


def _merged(entry: ConfigEntry) -> dict[str, Any]:
    """Options win over data -- that is what the options flow edits."""
    return {**entry.data, **entry.options}


def _parse_date(value: Any) -> date | None:
    if not value:
        return None
    if isinstance(value, date) and not isinstance(value, datetime):
        return value
    if isinstance(value, datetime):
        return value.date()
    parsed = dt_util.parse_date(str(value))
    return parsed


def build_plant_config(hass: HomeAssistant, entry: ConfigEntry) -> PlantConfig:
    """Turn a config entry plus its subentries into a core ``PlantConfig``."""
    config = _merged(entry)

    groups: list[CurtailmentGroup] = []
    strings: list[StringConfig] = []

    for subentry_id, subentry in entry.subentries.items():
        data = subentry.data
        if subentry.subentry_type == SUBENTRY_GROUP:
            raw_curve = data.get(CONF_CUSTOM_CURVE)
            groups.append(
                CurtailmentGroup(
                    group_id=subentry_id,
                    name=subentry.title,
                    limit_entity=data.get(CONF_LIMIT_ENTITY) or None,
                    limit_abs_entity=data.get(CONF_LIMIT_ABS_ENTITY) or None,
                    inverter_max_ac_w=data.get(CONF_INVERTER_MAX_AC) or None,
                    fixed_limit_w=data.get(CONF_FIXED_LIMIT) or None,
                    battery_coupled=bool(data.get(CONF_BATTERY_COUPLED, False)),
                    soc_limit_pct=float(data.get(CONF_SOC_LIMIT, 100.0)),
                    battery_soc_entity=data.get(CONF_GROUP_SOC) or None,
                    export_limited=bool(data.get(CONF_EXPORT_LIMITED, False)),
                    charge_power_entity=data.get(CONF_CHARGE_POWER) or None,
                    charge_power_negative=(
                        data.get(CONF_CHARGE_SIGN) == CHARGE_SIGN_NEGATIVE
                    ),
                    charge_limit_entity=data.get(CONF_CHARGE_LIMIT) or None,
                    battery_temperature_entity=data.get(CONF_BATTERY_TEMP) or None,
                    cold_below_c=float(
                        data.get(CONF_COLD_BELOW, DEFAULT_COLD_BELOW_C)
                    ),
                    output_path=data.get(CONF_OUTPUT_PATH, OUTPUT_PATH_NONE),
                    inverter_model=data.get(CONF_INVERTER_MODEL) or None,
                    # JSON round trip turns tuples into lists; normalise back.
                    custom_curve=(
                        tuple((float(p[0]), float(p[1])) for p in raw_curve)
                        if raw_curve
                        else None
                    ),
                    forecast_clipping=bool(
                        data.get(CONF_FORECAST_CLIPPING, False)
                    ),
                    mppt_efficiency=data.get(CONF_MPPT_EFFICIENCY) or None,
                    charge_efficiency=float(
                        data.get(CONF_CHARGE_EFFICIENCY, 0.96)
                    ),
                    discharge_efficiency=float(
                        data.get(CONF_DISCHARGE_EFFICIENCY, 0.96)
                    ),
                    ac_power_entity=data.get(CONF_AC_POWER_ENTITY) or None,
                    curve_learning=bool(data.get(CONF_CURVE_LEARNING, False)),
                    curve_max_deviation_pp=float(
                        data.get(CONF_CURVE_MAX_DEVIATION, 5.0)
                    ),
                    curve_min_samples=float(
                        data.get(CONF_CURVE_MIN_SAMPLES, 50.0)
                    ),
                )
            )

    known_groups = {group.group_id for group in groups}

    for subentry_id, subentry in entry.subentries.items():
        data = subentry.data
        if subentry.subentry_type != SUBENTRY_STRING:
            continue
        group_id = data.get(CONF_GROUP_ID)
        if group_id in (NO_GROUP, "", None) or group_id not in known_groups:
            group_id = None
        strings.append(
            StringConfig(
                string_id=subentry_id,
                name=subentry.title,
                power_entity=data[CONF_POWER_ENTITY],
                curtailment_group_id=group_id,
                system_efficiency=data.get(CONF_STRING_EFFICIENCY),
                mount_type=data.get(CONF_MOUNT_TYPE, "insulated_back"),
                max_power_w=data.get(CONF_MAX_POWER) or None,
                charger_state_entity=data.get(CONF_CHARGER_STATE) or None,
                mppt_output_entity=data.get(CONF_MPPT_OUTPUT) or None,
            )
        )

    economics = Economics(
        mode=config.get(CONF_ECONOMICS_MODE, "self_consumption"),
        price_per_kwh=float(config.get(CONF_PRICE, 0.30)),
        feed_in_tariff=float(config.get(CONF_FEED_IN, 0.08)),
        investment_eur=float(config.get(CONF_INVESTMENT, 0.0)),
        commissioning_date=_parse_date(config.get(CONF_COMMISSIONING)),
        import_price_entity=config.get(CONF_IMPORT_PRICE_ENTITY) or None,
        export_price_entity=config.get(CONF_EXPORT_PRICE_ENTITY) or None,
    )

    return PlantConfig(
        name=entry.title,
        latitude=float(config.get(CONF_LATITUDE, hass.config.latitude)),
        longitude=float(config.get(CONF_LONGITUDE, hass.config.longitude)),
        elevation_m=float(config.get(CONF_ELEVATION, hass.config.elevation or 0)),
        time_zone=hass.config.time_zone or "UTC",
        albedo=float(config.get(CONF_ALBEDO, DEFAULT_ALBEDO)),
        system_efficiency=float(
            config.get(CONF_SYSTEM_EFFICIENCY, DEFAULT_SYSTEM_EFFICIENCY)
        ),
        transposition_model=config.get(CONF_TRANSPOSITION, "perez-driesse"),
        watchdog_seconds=int(config.get(CONF_WATCHDOG, DEFAULT_WATCHDOG_SECONDS)),
        forecast_source=config.get(CONF_FORECAST_SOURCE, "open_meteo"),
        forecast_model=effective_model(config.get(CONF_FORECAST_MODEL)),
        strings=tuple(strings),
        groups=tuple(groups),
        economics=economics,
        plant_state=PlantState(
            battery_soc_entity=config.get(CONF_BATTERY_SOC) or None,
            battery_power_entity=config.get(CONF_BATTERY_POWER) or None,
            grid_power_entity=config.get(CONF_GRID_POWER) or None,
            house_load_entity=config.get(CONF_HOUSE_LOAD) or None,
            # Empty means no cap known; 0 is a real setting (zero export).
            export_limit_w=(
                None
                if config.get(CONF_EXPORT_LIMIT) in (None, "")
                else float(config[CONF_EXPORT_LIMIT])
            ),
        ),
        weather_sources=WeatherSources(
            temperature_entity=config.get(CONF_TEMPERATURE_ENTITY) or None,
            humidity_entity=config.get(CONF_HUMIDITY_ENTITY) or None,
            wind_speed_entity=config.get(CONF_WIND_ENTITY) or None,
            rain_entity=config.get(CONF_RAIN_ENTITY) or None,
            pressure_entity=config.get(CONF_PRESSURE_ENTITY) or None,
            ghi_entity=config.get(CONF_GHI_ENTITY) or None,
            illuminance_entity=config.get(CONF_ILLUMINANCE_ENTITY) or None,
        ),
        learning_enabled=bool(config.get(CONF_LEARNING_ENABLED, True)),
        calibration_trial_enabled=bool(config.get(CONF_CALIBRATION_TRIAL, False)),
        retention_days=int(config.get(CONF_RETENTION_DAYS, 90)),
    )


def seed_geometry(store: Store, entry: ConfigEntry) -> None:
    """Write an initial geometry segment for strings that have no history yet.

    Only ever seeds.  Changing a mounting angle later goes through the subentry
    reconfigure flow, which appends a new validity period instead of rewriting
    the past.
    """
    for subentry_id, subentry in entry.subentries.items():
        if subentry.subentry_type != SUBENTRY_STRING:
            continue
        if store.geometry_history(subentry_id):
            continue
        data = subentry.data
        store.add_geometry(
            subentry_id,
            GeometrySegment(
                valid_from_ts_utc=0,
                azimuth_deg=float(data[CONF_AZIMUTH]),
                tilt_deg=float(data[CONF_TILT]),
                kwp=float(data[CONF_KWP]),
                temp_coeff=float(data.get(CONF_TEMP_COEFF, DEFAULT_TEMP_COEFF)),
                note="initial configuration",
            ),
        )


def _via_plant(hass: HomeAssistant, entry: ConfigEntry) -> dict[str, Any]:
    """Hang a device under the plant device, the way this HA wants it.

    Newer Home Assistant takes the parent's registry id (``via_device_id``)
    and deprecates the identifier tuple (``via_device``), which stops working
    in 2027.8; older releases, back to the 2025.9 this integration supports,
    only know the tuple.  The plant device is created here if it does not
    exist yet -- idempotent, and the same device its own sensors attach to.
    """
    if "via_device_id" not in DeviceInfo.__annotations__:
        return {"via_device": (DOMAIN, entry.entry_id)}
    plant = dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id, **_device_kwargs(plant_device_info(entry))
    )
    return {"via_device_id": plant.id}


def _device_kwargs(info: DeviceInfo) -> dict[str, Any]:
    """DeviceInfo as registry kwargs.

    Older HA has a TypedDict; newer HA (seen on 2026.12) a dataclass whose
    unpacking is deprecated in favour of as_dict() and stops working in 2027.12.
    """
    as_dict = getattr(info, "as_dict", None)
    return as_dict() if callable(as_dict) else dict(info)


def string_device_info(
    hass: HomeAssistant, entry: ConfigEntry, string_id: str, name: str
) -> DeviceInfo:
    return DeviceInfo(
        identifiers={(DOMAIN, f"{entry.entry_id}_{string_id}")},
        name=name,
        manufacturer="pvstrings",
        model="PV string",
        **_via_plant(hass, entry),
    )


def group_device_info(
    hass: HomeAssistant, entry: ConfigEntry, group_id: str, name: str
) -> DeviceInfo:
    """A curtailment group is a real thing -- the inverter the strings sit behind.

    Given its own device rather than hung off the plant, for the same reason
    strings are: entities added against a config subentry must live on a device
    belonging to that subentry, so that removing the group takes its entities
    with it instead of leaving them orphaned.
    """
    return DeviceInfo(
        identifiers={(DOMAIN, f"{entry.entry_id}_{group_id}")},
        name=name,
        manufacturer="pvstrings",
        model="Curtailment group",
        **_via_plant(hass, entry),
    )


def plant_device_info(entry: ConfigEntry) -> DeviceInfo:
    return DeviceInfo(
        identifiers={(DOMAIN, entry.entry_id)},
        name=entry.title,
        manufacturer="pvstrings",
        model="PV plant",
        entry_type=DeviceEntryType.SERVICE,
    )


# --------------------------------------------------------------------------- #
# setup / teardown
# --------------------------------------------------------------------------- #


async def async_migrate_entry(
    hass: HomeAssistant, entry: PvStringsConfigEntry
) -> bool:
    """Config generations are additive; only the minor version gets stamped.

    Fields read via .get() with defaults need no rewrite, but without the
    stamp HA calls this on every start.  Refusing a future major version is
    the standard downgrade guard.
    """
    if entry.version > 1:
        return False
    if entry.minor_version < 3:
        # Minor 3 adds the optional tariff entities.  Purely additive: they are
        # read with .get() and default to absent, so nothing is rewritten and
        # the stamp exists only so HA stops calling this hook.
        hass.config_entries.async_update_entry(entry, minor_version=3)
    return True


CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)


async def async_setup(hass: HomeAssistant, config: dict[str, Any]) -> bool:
    """Register the dashboard card before any entry sets up.

    Not in ``async_setup_entry``: that runs a first refresh which can take
    minutes on a slow host, and may fail outright.  A dashboard opened in the
    meantime would find no card at all.
    """
    try:
        await async_register_card(hass)
    except Exception:  # noqa: BLE001 - the forecast does not need the card
        _LOGGER.exception("pvstrings: registering the dashboard card failed")
    return True


async def async_setup_entry(hass: HomeAssistant, entry: PvStringsConfigEntry) -> bool:
    # First, not last: setup can take most of a minute (history replay), and a
    # subentry edited in that window would otherwise land in the platforms but
    # not in the plant the coordinator was built from, with nothing to reload
    # it. A reload requested now waits for this setup and then runs. A failed
    # setup drops the listener again (HA runs async_on_unload on failure).
    entry.async_on_unload(entry.add_update_listener(_async_reload_entry))
    try:
        plant = build_plant_config(hass, entry)
    except (ConfigError, KeyError) as err:
        _LOGGER.error("pvstrings: invalid configuration: %s", err)
        return False

    db_path = Path(hass.config.path(DEFAULT_DB_DIR)) / f"{entry.entry_id}.db"
    store = Store(db_path)

    def _open() -> None:
        store.connect()
        seed_geometry(store, entry)

    try:
        await hass.async_add_executor_job(_open)
    except Exception as err:  # noqa: BLE001
        raise ConfigEntryNotReady(f"cannot open {db_path}: {err}") from err

    coordinator = PvStringsCoordinator(hass, entry, plant, store)
    if any(group.output_path != OUTPUT_PATH_NONE for group in plant.groups):
        from .core.inverter_curves import load_curves

        coordinator.inverter_curves = await hass.async_add_executor_job(
            load_curves, INVERTER_MODELS
        )
        # The engine needs the datasheet curves before load_models(), which
        # rebuilds the learned ones on top of them as priors.
        coordinator.engine.inverter_curves = coordinator.inverter_curves
    await coordinator.async_prepare(
        weather_entity=_merged(entry).get(CONF_WEATHER_ENTITY)
    )

    # First refresh must not hard-fail the setup: the physics forecast works
    # without any history, but a cold start with no weather data yet should
    # still leave the entities in place.
    await coordinator.async_config_entry_first_refresh()

    entry.runtime_data = coordinator
    # One line at startup saying what was actually set up.  A user who has to
    # ask "is it running?" should be able to answer it from the log without
    # downloading a diagnostics bundle.
    _LOGGER.info(
        "pvstrings: %s ready - %s strings, %s curtailment groups, irradiance "
        "from %s, measured irradiance sensor: %s, learned correction: %s",
        plant.name,
        len(plant.strings),
        len(plant.groups),
        plant.forecast_source,
        "yes"
        if (
            plant.weather_sources.ghi_entity
            or plant.weather_sources.illuminance_entity
        )
        else "no",
        "on" if plant.learning_enabled else "off",
    )

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    _async_register_services(hass)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: PvStringsConfigEntry) -> bool:
    unloaded = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unloaded:
        coordinator = entry.runtime_data
        await coordinator.async_shutdown()
        await hass.async_add_executor_job(coordinator.store.close)
    return unloaded


async def async_remove_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    if not hass.config_entries.async_entries(DOMAIN):
        await async_unregister_card(hass)


async def _async_reload_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    await hass.config_entries.async_reload(entry.entry_id)


async def async_remove_config_entry_device(
    hass: HomeAssistant, entry: ConfigEntry, device_entry: Any
) -> bool:
    """Allow removing a string device once its subentry is gone."""
    return not any(
        identifier[1] == f"{entry.entry_id}_{subentry_id}"
        for identifier in device_entry.identifiers
        for subentry_id in entry.subentries
    )


# --------------------------------------------------------------------------- #
# services
# --------------------------------------------------------------------------- #


def _coordinator_for(hass: HomeAssistant, entry_id: str) -> PvStringsCoordinator:
    entry = hass.config_entries.async_get_entry(entry_id)
    if entry is None or entry.domain != DOMAIN or not hasattr(entry, "runtime_data"):
        raise ServiceValidationError(f"unknown pvstrings config entry: {entry_id}")
    return entry.runtime_data


def _async_register_services(hass: HomeAssistant) -> None:
    if hass.services.has_service(DOMAIN, SERVICE_RECALCULATE):
        return

    async def _recalculate(call: ServiceCall) -> None:
        await _coordinator_for(
            hass, call.data[ATTR_CONFIG_ENTRY_ID]
        ).async_recalculate()

    async def _reset_learning(call: ServiceCall) -> None:
        coordinator = _coordinator_for(hass, call.data[ATTR_CONFIG_ENTRY_ID])
        # "" means the field was left empty in the UI: a full reset, per docs.
        string_id = call.data.get(ATTR_STRING_ID) or None
        if string_id is not None and string_id not in {
            s.string_id for s in coordinator.plant.strings
        }:
            raise ServiceValidationError(f"unknown string: {string_id}")
        await coordinator.async_reset_learning(string_id)

    async def _mark_outage(call: ServiceCall) -> dict[str, Any]:
        coordinator = _coordinator_for(hass, call.data[ATTR_CONFIG_ENTRY_ID])
        known = {s.string_id: s.name for s in coordinator.plant.strings}
        by_name = {name: sid for sid, name in known.items()}
        wanted = call.data.get("string_ids") or list(known)
        string_ids = []
        for item in wanted:
            sid = item if item in known else by_name.get(item)
            if sid is None:
                raise ServiceValidationError(f"unknown string: {item}")
            string_ids.append(sid)
        start = dt_util.as_utc(dt_util.as_local(call.data["start"]))
        end = dt_util.as_utc(dt_util.as_local(call.data["end"]))
        if end <= start:
            raise ServiceValidationError("end must be after start")
        if end - start > timedelta(days=MARK_OUTAGE_MAX_DAYS):
            raise ServiceValidationError(
                f"window longer than {MARK_OUTAGE_MAX_DAYS} days"
            )
        return dict(
            await coordinator.async_mark_outage(
                string_ids, int(start.timestamp()), int(end.timestamp())
            )
        )

    async def _clear_prices(call: ServiceCall) -> None:
        coordinator = _coordinator_for(hass, call.data[ATTR_CONFIG_ENTRY_ID])
        day = call.data[ATTR_FROM_DATE]
        from_ts = int(
            datetime(
                day.year, day.month, day.day, tzinfo=dt_util.get_default_time_zone()
            ).timestamp()
        )
        await hass.async_add_executor_job(
            coordinator.store.clear_recorded_prices, from_ts
        )
        await coordinator.async_request_refresh()

    async def _purge(call: ServiceCall) -> None:
        coordinator = _coordinator_for(hass, call.data[ATTR_CONFIG_ENTRY_ID])
        await hass.async_add_executor_job(
            coordinator.store.compact,
            int(dt_util.utcnow().timestamp()),
            coordinator.plant.retention_days,
        )
        await hass.async_add_executor_job(coordinator.store.vacuum)

    async def _backfill(call: ServiceCall) -> dict[str, Any]:
        from .backfill import async_backfill_shading

        coordinator = _coordinator_for(hass, call.data[ATTR_CONFIG_ENTRY_ID])
        return await async_backfill_shading(hass, coordinator, call.data["days"])

    async def _backfill_irradiance_check(call: ServiceCall) -> dict[str, Any]:
        from .backfill import async_backfill_irradiance_check

        coordinator = _coordinator_for(hass, call.data[ATTR_CONFIG_ENTRY_ID])
        return await async_backfill_irradiance_check(
            hass, coordinator, call.data["days"]
        )

    async def _new_irradiance_sensor(call: ServiceCall) -> dict[str, Any]:
        from .core.irradiance_check import (
            CURSOR_IRRADIANCE_EPOCH,
            CURSOR_IRRADIANCE_EPOCH_SINCE,
        )

        from .core.irradiance_check import SCOPE_CALIBRATION

        coordinator = _coordinator_for(hass, call.data[ATTR_CONFIG_ENTRY_ID])
        store = coordinator.store
        now = int(dt_util.utcnow().timestamp())
        bumped: dict[str, int] = {}

        def _bump() -> None:
            # Read and increment inside the guarded section: two owners
            # pressing the button together would otherwise both read the same
            # counter, both compute the same successor, and one instrument
            # change would go unrecorded.
            epoch = int(store.get_cursor(CURSOR_IRRADIANCE_EPOCH, default=0)) + 1
            bumped["epoch"] = epoch
            # Both cursors in one transaction: a crash between them would
            # leave the new counter beside the old boundary, and the new
            # instrument would inherit its predecessor's hours.
            store.set_cursors(
                {
                    CURSOR_IRRADIANCE_EPOCH: epoch,
                    CURSOR_IRRADIANCE_EPOCH_SINCE: now,
                }
            )
            # And the trial ends here.  Its curve described the old sensor,
            # and its models were learned through that curve; carrying either
            # into the new instrument's life would be reading a replacement
            # through its predecessor's correction.  The archived hours stay,
            # stamped with the epoch they were measured under, so the old
            # trial remains readable.
            store.clear_effects(SCOPE_CALIBRATION)
            for scope in ("plant#cal", "string#cal", "string_daypart#cal"):
                store.clear_effects(scope)
            store.clear_ghi_bias(f"{coordinator.plant.forecast_source}#cal")
            store.set_cursors({"model_learned#cal": 0})
            # The log holds what the old branch predicted, beside the
            # published figure. Left there, the next archiving pass would
            # stamp it with whatever curve comes next.
            store.clear_calibrated_forecasts()

        async with coordinator.state_lock:
            await hass.async_add_executor_job(_bump)
            coordinator.shadow = await hass.async_add_executor_job(
                coordinator.build_shadow, now
            )
        coordinator.invalidate_irradiance_verdict()
        return {
            "epoch": bumped["epoch"],
            "since": dt_util.utc_from_timestamp(now).isoformat(),
            "trial_restarted": coordinator.shadow is not None,
            "note": (
                "Hours measured before now stay where they are and keep their"
                " own verdict, and so does any trial that was running. The new"
                " sensor starts with no evidence, so the check says nothing"
                " about it until it has gathered some."
            ),
        }

    async def _calibration_trial(call: ServiceCall) -> dict[str, Any]:
        from .core.experiment import compare, decides, trial_reason

        from .core.irradiance_check import CURSOR_IRRADIANCE_EPOCH

        coordinator = _coordinator_for(hass, call.data[ATTR_CONFIG_ENTRY_ID])
        shadow = coordinator.shadow

        def _rows() -> list[dict[str, Any]]:
            # This trial only.  Hours measured under a sensor that has since
            # been replaced, or under a curve that has since been re-derived,
            # describe a different experiment -- and pooling them would let a
            # verdict about this week rest mostly on last month.
            epoch = int(
                coordinator.store.get_cursor(CURSOR_IRRADIANCE_EPOCH, default=0)
            )
            return coordinator.store.experiment_hours(
                epoch=epoch,
                curve=None if shadow is None else shadow.calibration.revision,
            )

        rows = await hass.async_add_executor_job(_rows)
        # The zone itself, not one offset frozen at the moment of asking: a
        # six-week autumn trial crosses the clock change, and a September noon
        # would otherwise be filed as eleven o'clock.
        zone = coordinator.engine._tz
        # Why it is not running, because "false" now covers three different
        # situations and a card cannot tell them apart: no instrument, an
        # instrument with too little evidence yet, and an owner who has not
        # switched the trial on.
        plant = coordinator.plant
        reason = trial_reason(
            running=coordinator.shadow is not None,
            has_sensor=bool(
                plant.weather_sources.ghi_entity
                or plant.weather_sources.illuminance_entity
            ),
            enabled=plant.calibration_trial_enabled,
        )

        out: dict[str, Any] = {
            "running": coordinator.shadow is not None,
            "enabled": plant.calibration_trial_enabled,
            "reason": reason,
            # The question a reader actually has, answered without inference:
            # a trial that is running is still only a trial.
            "published_branch": "live",
            "applied": False,
            "curve": (
                None
                if coordinator.shadow is None
                else coordinator.shadow.calibration.as_dict()
            ),
        }
        def _both() -> dict[str, Any]:
            # In the executor: the archive grows to hundreds of thousands of
            # rows and a dashboard asking repeatedly would fold them in the
            # event loop each time.
            done: dict[str, Any] = {}
            for horizon in ("da", "now"):
                result = compare(rows, zone, horizon)
                result["verdict"] = decides(result)
                done["day_ahead" if horizon == "da" else "short_term"] = result
            return done

        out.update(await hass.async_add_executor_job(_both))
        out["note"] = (
            "Diagnosis of a trial, not a setting. The published forecast is"
            " the live branch until the criterion in core/experiment.py says"
            " otherwise, and that criterion was written down before the trial"
            " began."
        )
        return out

    async def _get_day(call: ServiceCall) -> dict[str, Any]:
        from .core.history import day_payload

        coordinator = _coordinator_for(hass, call.data[ATTR_CONFIG_ENTRY_ID])
        day: date = call.data[ATTR_DATE]
        if day >= dt_util.now().date():
            raise ServiceValidationError(
                f"{day.isoformat()} is not a past day; today is the live forecast"
            )
        return await hass.async_add_executor_job(
            day_payload, coordinator.engine, day
        )

    async def _get_weeks(call: ServiceCall) -> dict[str, Any]:
        from .core.history import weeks_payload

        coordinator = _coordinator_for(hass, call.data[ATTR_CONFIG_ENTRY_ID])
        return await hass.async_add_executor_job(
            weeks_payload, coordinator.engine, int(dt_util.utcnow().timestamp())
        )

    async def _add_geometry(call: ServiceCall) -> None:
        coordinator = _coordinator_for(hass, call.data[ATTR_CONFIG_ENTRY_ID])
        string_id = call.data[ATTR_STRING_ID]
        if string_id not in {s.string_id for s in coordinator.plant.strings}:
            raise ServiceValidationError(f"unknown string: {string_id}")

        valid_from = call.data.get("valid_from")
        if valid_from is None:
            valid_from_ts = int(dt_util.utcnow().timestamp())
        else:
            valid_from_ts = int(
                dt_util.start_of_local_day(valid_from).timestamp()
            )

        segment = GeometrySegment(
            valid_from_ts_utc=valid_from_ts,
            azimuth_deg=call.data[CONF_AZIMUTH],
            tilt_deg=call.data[CONF_TILT],
            kwp=call.data[CONF_KWP],
            temp_coeff=call.data.get(CONF_TEMP_COEFF, DEFAULT_TEMP_COEFF),
            note=call.data.get(CONF_NOTE),
        )
        await hass.async_add_executor_job(
            coordinator.store.add_geometry, string_id, segment
        )
        await coordinator.async_request_refresh()

    async def _rebase_shading(call: ServiceCall) -> dict[str, Any]:
        device_id = call.data[ATTR_DEVICE_ID]
        device = dr.async_get(hass).async_get(device_id)
        found = None
        for entry_id in device.config_entries if device else ():
            entry = hass.config_entries.async_get_entry(entry_id)
            if entry is None or entry.domain != DOMAIN:
                continue
            string_id = string_of_device(device.identifiers, DOMAIN, entry_id)
            if string_id is None:
                continue
            coordinator = _coordinator_for(hass, entry_id)
            if string_id in {s.string_id for s in coordinator.plant.strings}:
                found = coordinator, string_id
                break
        if found is None:
            raise ServiceValidationError(f"not a pvstrings string: {device_id}")
        coordinator, string_id = found
        history = await hass.async_add_executor_job(
            coordinator.store.geometry_history, string_id
        )
        if not history:
            raise ServiceValidationError(f"no geometry recorded for: {string_id}")
        current = history[-1]
        # Only the orientation is asked for.  A plane that differed by its
        # nameplate alone leaves the rows nothing to be recognised by, and a
        # call that cannot be checked could be applied twice.
        previous = GeometrySegment(
            valid_from_ts_utc=current.valid_from_ts_utc,
            azimuth_deg=call.data[CONF_AZIMUTH],
            tilt_deg=call.data.get(CONF_TILT, current.tilt_deg),
            kwp=current.kwp,
            temp_coeff=current.temp_coeff,
        )
        # The start of that day, not its end: the rows collected that day
        # before the correction stay as they were, which costs a few hours of
        # evidence.  The end would move the rows collected after it, and those
        # are already right.
        until_ts = int(
            dt_util.start_of_local_day(call.data["corrected_on"]).timestamp()
        )
        counts = await coordinator.async_rebase_shading(
            string_id, previous, until_ts
        )
        await coordinator.async_request_refresh()
        return dict(counts)

    hass.services.async_register(
        DOMAIN, SERVICE_RECALCULATE, _recalculate, schema=ENTRY_SERVICE_SCHEMA
    )
    hass.services.async_register(
        DOMAIN, SERVICE_RESET_LEARNING, _reset_learning, schema=RESET_LEARNING_SCHEMA
    )
    hass.services.async_register(
        DOMAIN, SERVICE_PURGE, _purge, schema=ENTRY_SERVICE_SCHEMA
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_MARK_OUTAGE,
        _mark_outage,
        schema=MARK_OUTAGE_SCHEMA,
        supports_response=SupportsResponse.OPTIONAL,
    )
    hass.services.async_register(
        DOMAIN, SERVICE_CLEAR_PRICES, _clear_prices, schema=CLEAR_PRICES_SCHEMA
    )
    hass.services.async_register(
        DOMAIN, SERVICE_ADD_GEOMETRY, _add_geometry, schema=ADD_GEOMETRY_SCHEMA
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_REBASE_SHADING,
        _rebase_shading,
        schema=REBASE_SHADING_SCHEMA,
        supports_response=SupportsResponse.OPTIONAL,
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_BACKFILL,
        _backfill,
        schema=BACKFILL_SCHEMA,
        supports_response=SupportsResponse.OPTIONAL,
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_BACKFILL_IRRADIANCE,
        _backfill_irradiance_check,
        schema=IRRADIANCE_BACKFILL_SCHEMA,
        supports_response=SupportsResponse.OPTIONAL,
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_NEW_IRRADIANCE_SENSOR,
        _new_irradiance_sensor,
        schema=ENTRY_SERVICE_SCHEMA,
        supports_response=SupportsResponse.OPTIONAL,
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_CALIBRATION_TRIAL,
        _calibration_trial,
        schema=ENTRY_SERVICE_SCHEMA,
        supports_response=SupportsResponse.ONLY,
    )
    # Read-only and response-only: nothing lands in the recorder, and no admin
    # requirement -- the dashboard calls these from wall tablets.
    hass.services.async_register(
        DOMAIN,
        SERVICE_GET_DAY,
        _get_day,
        schema=GET_DAY_SCHEMA,
        supports_response=SupportsResponse.ONLY,
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_GET_WEEKS,
        _get_weeks,
        schema=ENTRY_SERVICE_SCHEMA,
        supports_response=SupportsResponse.ONLY,
    )
