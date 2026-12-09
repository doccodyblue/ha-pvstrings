"""The group form's own battery sensor, and what it does to the soc concern."""

from __future__ import annotations

from types import SimpleNamespace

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
