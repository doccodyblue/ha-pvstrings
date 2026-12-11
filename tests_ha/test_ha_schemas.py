"""Every config-flow form must build, serialise and validate under real HA."""

from __future__ import annotations

import pytest
import voluptuous as vol
import voluptuous_serialize
from homeassistant.helpers import config_validation as cv

from custom_components.pvstrings import config_flow as cf


def _schemas(hass):
    return {
        "plant": cf.plant_schema(hass),
        "economics": cf.economics_schema(),
        "advanced": cf.advanced_schema(),
        "entities": cf.entities_schema(),
        "string": cf.string_schema(hass, None),
        "group": cf.group_schema(),
        "conversion_direct": cf.conversion_schema("direct"),
        "conversion_storage": cf.conversion_schema("storage"),
    }


ALL = [
    "plant",
    "economics",
    "advanced",
    "entities",
    "string",
    "group",
    "conversion_direct",
    "conversion_storage",
]


@pytest.mark.parametrize("name", ALL)
def test_schema_builds(hass, name):
    """Selector configs are validated on construction."""
    assert _schemas(hass)[name] is not None


@pytest.mark.parametrize("name", ALL)
def test_schema_serialises_for_the_frontend(hass, name):
    """This is what the REST layer does before the form ever reaches a browser."""
    voluptuous_serialize.convert(
        _schemas(hass)[name], custom_serializer=cv.custom_serializer
    )


class TestRealInput:
    def test_plant_step(self, hass):
        out = cf.plant_schema(hass)(
            {
                "name": "Beispielanlage",
                "latitude": 53.5,
                "longitude": 10.0,
                "elevation": 5,
                "forecast_source": "open_meteo",
                "forecast_model": "best_match",
            }
        )
        assert out["name"] == "Beispielanlage"

    def test_plant_step_without_optional_weather_entity(self, hass):
        """Blank must mean absent, never an empty string.

        An entity selector rejects "", so a ``default=""`` would make every
        submit fail before the user has done anything wrong.
        """
        out = cf.plant_schema(hass)(
            {
                "name": "x",
                "latitude": 0.0,
                "longitude": 0.0,
                "elevation": 0,
                "forecast_source": "open_meteo",
            }
        )
        assert "weather_entity" not in out

    def test_economics_step(self):
        out = cf.economics_schema()(
            {
                "economics_mode": "net_metering",
                "price_per_kwh": 0.38,
                "feed_in_tariff": 0.08,
                "investment_eur": 3500,
            }
        )
        assert out["economics_mode"] == "net_metering"

    def test_economics_without_commissioning_date(self):
        out = cf.economics_schema()(
            {
                "economics_mode": "self_consumption",
                "price_per_kwh": 0.30,
                "feed_in_tariff": 0.08,
            }
        )
        assert "commissioning_date" not in out

    def test_string_step(self, hass):
        out = cf.string_schema(hass, None)(
            {
                "name": "Strang 1",
                "power_entity": "sensor.mppt1_panel_power",
                "azimuth": 180,
                "tilt": 30,
                "kwp": 1.8,
                "curtailment_group_id": "__none__",
            }
        )
        assert out["kwp"] == 1.8

    def test_string_form_no_longer_offers_an_energy_sensor(self, hass):
        out = cf.string_schema(hass, None)(
            {
                "name": "Strang 3",
                "power_entity": "sensor.ch1_power",
                "azimuth": 110,
                "tilt": 27,
                "kwp": 0.475,
            }
        )
        assert "energy_entity" not in out
        keys = {str(marker) for marker in cf.string_schema(hass, None).schema}
        assert "energy_entity" not in keys

    def test_group_step(self):
        out = cf.group_schema()(
            {
                "name": "Speicher",
                "limit_entity": "number.inverter_limit_relative",
                "inverter_max_ac_w": 1600,
                "fixed_limit_w": 800,
                "battery_coupled": True,
                "soc_limit": 100,
            }
        )
        assert out["inverter_max_ac_w"] == 1600
        assert out["fixed_limit_w"] == 800

    def test_options_forecast_step_has_no_name_field(self, hass):
        """The plant name is the entry title; options cannot change it, so
        offering the field there would be a silent no-op."""
        keys = {str(key) for key in cf.plant_schema(hass, include_name=False).schema}
        assert "name" not in keys
        assert "latitude" in keys

    def test_group_step_with_no_entities_at_all(self):
        """An all-in-one plant with nothing to curtail must still validate."""
        out = cf.group_schema()({"name": "Ohne Limit"})
        assert out["name"] == "Ohne Limit"

    def test_rejects_an_out_of_range_tilt(self, hass):
        with pytest.raises(vol.Invalid):
            cf.string_schema(hass, None)(
                {
                    "name": "x",
                    "power_entity": "sensor.p",
                    "azimuth": 180,
                    "tilt": 120,
                    "kwp": 1.0,
                }
            )


class TestSelectorConstraints:
    def test_unitless_numbers_omit_the_unit(self):
        """``unit_of_measurement=None`` fails the selector schema outright."""
        selector = cf._number(0.0, 1.0, 0.01)
        assert "unit_of_measurement" not in selector.config

    def test_units_survive_when_given(self):
        assert cf._number(0, 90, 1, "°").config["unit_of_measurement"] == "°"

    def test_fine_steps_become_any(self):
        assert cf._number(-90, 90, 0.00001, "°").config["step"] == "any"


def test_an_entry_saved_with_an_energy_sensor_still_loads():
    """The field is gone; a string saved with it loads and ignores it."""
    from types import SimpleNamespace

    from custom_components.pvstrings import build_plant_config

    string = SimpleNamespace(
        subentry_type="string",
        title="Strang 1",
        data={
            "power_entity": "sensor.s1_power",
            "energy_entity": "sensor.s1_energy",
            "azimuth": 180.0,
            "tilt": 30.0,
            "kwp": 1.0,
        },
    )
    entry = SimpleNamespace(
        title="Test",
        entry_id="e1",
        data={"latitude": 53.8, "longitude": 9.4},
        options={},
        subentries={"s1": string},
    )
    fake = SimpleNamespace(
        config=SimpleNamespace(
            time_zone="Europe/Berlin", latitude=53.8, longitude=9.4, elevation=5
        )
    )
    plant = build_plant_config(fake, entry)
    assert [s.power_entity for s in plant.strings] == ["sensor.s1_power"]
    assert "sensor.s1_energy" not in plant.tracked_entities
