"""The group form's own battery sensor, and what it does to the soc concern."""

from __future__ import annotations

from types import SimpleNamespace

import asyncio

from custom_components.pvstrings import config_flow as cf
from custom_components.pvstrings.const import (
    CONF_BATTERY_COUPLED,
    CONF_BATTERY_SOC,
    CONF_GROUP_SOC,
)

_ENTRY_WITHOUT_SOC = SimpleNamespace(data={}, options={})
_ENTRY_WITH_SOC = SimpleNamespace(data={}, options={CONF_BATTERY_SOC: "sensor.soc"})


def _concerns(hass, entry, **data):
    return cf.group_concerns(hass, entry, {CONF_BATTERY_COUPLED: True, **data})


def test_the_group_form_offers_its_own_battery_sensor(hass):
    keys = {str(marker) for marker in cf.group_schema().schema}
    assert CONF_GROUP_SOC in keys


def test_a_coupled_group_without_any_soc_still_raises_the_concern(hass):
    assert cf.CONCERN_BATTERY_WITHOUT_SOC in _concerns(hass, _ENTRY_WITHOUT_SOC)


def test_the_groups_own_soc_satisfies_the_concern(hass):
    concerns = _concerns(hass, _ENTRY_WITHOUT_SOC, **{CONF_GROUP_SOC: "sensor.hyb"})
    assert cf.CONCERN_BATTERY_WITHOUT_SOC not in concerns


def test_the_plant_soc_still_satisfies_it(hass):
    assert cf.CONCERN_BATTERY_WITHOUT_SOC not in _concerns(hass, _ENTRY_WITH_SOC)


def test_a_group_soc_without_coupling_is_flagged(hass):
    concerns = cf.group_concerns(
        hass, _ENTRY_WITH_SOC, {CONF_BATTERY_COUPLED: False, CONF_GROUP_SOC: "sensor.hyb"}
    )
    assert cf.CONCERN_GROUP_SOC_UNUSED in concerns


def test_a_coupled_group_with_its_own_soc_raises_nothing_about_it(hass):
    concerns = _concerns(hass, _ENTRY_WITHOUT_SOC, **{CONF_GROUP_SOC: "sensor.hyb"})
    assert cf.CONCERN_GROUP_SOC_UNUSED not in concerns


def _flow(hass):
    flow = cf.GroupSubentryFlow()
    flow.hass = hass
    flow._get_entry = lambda: _ENTRY_WITHOUT_SOC
    flow.async_create_entry = lambda **kw: kw
    return flow


_SUBMITTED = {
    "name": "Deye hybrid",
    CONF_BATTERY_COUPLED: True,
    CONF_GROUP_SOC: "sensor.hyb",
    "output_path": "none",
}


def test_adding_a_group_stores_its_soc_sensor(hass):
    result = asyncio.run(_flow(hass).async_step_user(dict(_SUBMITTED)))
    assert result["title"] == "Deye hybrid"
    assert result["data"][CONF_GROUP_SOC] == "sensor.hyb"


def test_reconfiguring_a_group_stores_the_new_sensor(hass):
    flow = _flow(hass)
    subentry = SimpleNamespace(
        data={CONF_BATTERY_COUPLED: True, CONF_GROUP_SOC: "sensor.old"},
        title="Deye hybrid",
    )
    flow._get_reconfigure_subentry = lambda: subentry
    captured = {}

    def update_and_abort(entry, sub, **kw):
        captured.update(kw)
        return {"type": "abort"}

    flow.async_update_and_abort = update_and_abort
    asyncio.run(
        flow.async_step_reconfigure({**_SUBMITTED, CONF_GROUP_SOC: "sensor.new"})
    )
    assert captured["data"][CONF_GROUP_SOC] == "sensor.new"
