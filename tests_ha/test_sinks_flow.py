"""Form side of the sink rule: fields, concerns, and 0 vs empty export cap."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

from custom_components.pvstrings import build_plant_config
from custom_components.pvstrings import config_flow as cf
from custom_components.pvstrings.const import (
    CHARGE_SIGN_NEGATIVE,
    CONF_BATTERY_COUPLED,
    CONF_CHARGE_LIMIT,
    CONF_CHARGE_POWER,
    CONF_CHARGE_SIGN,
    CONF_EXPORT_LIMIT,
    CONF_EXPORT_LIMITED,
    CONF_GRID_POWER,
)

_NO_CAP = SimpleNamespace(data={}, options={})
_CAP = SimpleNamespace(data={}, options={CONF_EXPORT_LIMIT: 9680, CONF_GRID_POWER: "sensor.grid"})


def _concerns(entry, **data):
    return cf.group_concerns(None, entry, data)


def test_group_form_offers_the_new_fields():
    keys = {str(marker) for marker in cf.group_schema().schema}
    assert {CONF_EXPORT_LIMITED, CONF_CHARGE_POWER, CONF_CHARGE_SIGN, CONF_CHARGE_LIMIT} <= keys


def test_options_offer_the_export_cap():
    assert CONF_EXPORT_LIMIT in {str(m) for m in cf.entities_schema().schema}


def test_export_limited_without_cap_or_grid_is_flagged():
    data = {CONF_BATTERY_COUPLED: True, CONF_EXPORT_LIMITED: True}
    assert cf.CONCERN_EXPORT_UNKNOWN in _concerns(_NO_CAP, **data)
    assert cf.CONCERN_EXPORT_UNKNOWN not in _concerns(_CAP, **data)


def test_one_charge_entity_alone_is_flagged():
    data = {CONF_BATTERY_COUPLED: True, CONF_CHARGE_POWER: "sensor.charge"}
    assert cf.CONCERN_CHARGE_HALF in _concerns(_CAP, **data)
    data[CONF_CHARGE_LIMIT] = "sensor.limit"
    assert cf.CONCERN_CHARGE_HALF not in _concerns(_CAP, **data)


def test_battery_fields_without_coupling_are_flagged():
    data = {CONF_BATTERY_COUPLED: False, CONF_EXPORT_LIMITED: True}
    assert cf.CONCERN_BATTERY_FIELDS_UNUSED in _concerns(_CAP, **data)


def test_adding_a_group_stores_the_new_fields(hass):
    flow = cf.GroupSubentryFlow()
    flow.hass = hass
    flow._get_entry = lambda: _CAP
    flow.async_create_entry = lambda **kw: kw
    submitted = {
        "name": "Deye",
        CONF_BATTERY_COUPLED: True,
        CONF_EXPORT_LIMITED: True,
        CONF_CHARGE_POWER: "sensor.charge",
        CONF_CHARGE_SIGN: CHARGE_SIGN_NEGATIVE,
        CONF_CHARGE_LIMIT: "sensor.limit",
        "group_soc_entity": "sensor.soc",
        "output_path": "none",
    }
    result = asyncio.run(flow.async_step_user(dict(submitted)))
    for key in (CONF_EXPORT_LIMITED, CONF_CHARGE_POWER, CONF_CHARGE_SIGN, CONF_CHARGE_LIMIT):
        assert result["data"][key] == submitted[key]


def _plant(options, group_data):
    group = SimpleNamespace(subentry_type="curtailment_group", title="Deye", data=group_data)
    entry = SimpleNamespace(
        title="T", entry_id="e", data={"latitude": 53.8, "longitude": 9.4},
        options=options, subentries={"g": group},
    )
    fake = SimpleNamespace(config=SimpleNamespace(
        time_zone="Europe/Berlin", latitude=53.8, longitude=9.4, elevation=5))
    return build_plant_config(fake, entry)


def test_zero_export_is_a_cap_and_empty_is_none():
    assert _plant({CONF_EXPORT_LIMIT: 0}, {}).plant_state.export_limit_w == 0.0
    assert _plant({CONF_EXPORT_LIMIT: ""}, {}).plant_state.export_limit_w is None
    assert _plant({}, {}).plant_state.export_limit_w is None


def test_group_fields_reach_the_config_and_are_tracked():
    plant = _plant({}, {
        CONF_BATTERY_COUPLED: True, CONF_EXPORT_LIMITED: True,
        CONF_CHARGE_POWER: "sensor.charge", CONF_CHARGE_SIGN: CHARGE_SIGN_NEGATIVE,
        CONF_CHARGE_LIMIT: "sensor.limit",
    })
    group = plant.groups[0]
    assert group.export_limited and group.charge_power_negative and group.has_charge_entities
    assert {"sensor.charge", "sensor.limit"} <= set(plant.tracked_entities)


def test_an_existing_group_without_the_fields_is_unchanged():
    group = _plant({}, {CONF_BATTERY_COUPLED: True}).groups[0]
    assert not group.export_limited and not group.has_charge_entities
    assert group.charge_power_negative is False


def test_cold_threshold_defaults_to_5_degrees():
    """5 °C: LFP limits charging near 0 °C; above, it depends on the battery."""
    from custom_components.pvstrings.const import CONF_COLD_BELOW, DEFAULT_COLD_BELOW_C

    assert DEFAULT_COLD_BELOW_C == 5.0
    group = _plant({}, {CONF_BATTERY_COUPLED: True}).groups[0]
    assert group.cold_below_c == 5.0
    defaults = {str(m): m.default() for m in cf.group_schema().schema if hasattr(m, "default") and callable(m.default)}
    assert defaults[CONF_COLD_BELOW] == 5.0


def test_battery_temperature_reaches_config_and_tracking():
    from custom_components.pvstrings.const import CONF_BATTERY_TEMP, CONF_COLD_BELOW

    plant = _plant({}, {CONF_BATTERY_COUPLED: True, CONF_BATTERY_TEMP: "sensor.t", CONF_COLD_BELOW: 3})
    assert plant.groups[0].battery_temperature_entity == "sensor.t"
    assert plant.groups[0].cold_below_c == 3.0
    assert "sensor.t" in plant.tracked_entities
