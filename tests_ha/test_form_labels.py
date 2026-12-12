"""Every form field is labelled where its step looks, and optional ones say so.

A field without a label shows its raw key; an optional field that does not say
so cannot be told from a required one by someone configuring by hand.  Fields
with a default (switches, numbers where 0 means "none") explain themselves.
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest
import voluptuous as vol

from custom_components.pvstrings import config_flow as cf

ROOT = Path(cf.__file__).parent
FILES = ("strings.json", "translations/en.json", "translations/de.json")
FAKE_HASS = SimpleNamespace(
    config=SimpleNamespace(latitude=53.8, longitude=9.4, elevation=5, time_zone="Europe/Berlin"),
    states=None,
)

FORMS = [
    (lambda: cf.plant_schema(FAKE_HASS), [("config", "user")]),
    (lambda: cf.plant_schema(FAKE_HASS, include_name=False), [("options", "forecast")]),
    (lambda: cf.economics_schema(), [("config", "economics"), ("options", "economics")]),
    (lambda: cf.entities_schema(), [("options", "entities")]),
    (lambda: cf.advanced_schema(), [("options", "advanced")]),
    (lambda: cf.group_schema(), [("curtailment_group", "user"), ("curtailment_group", "reconfigure")]),
    (lambda: cf.conversion_schema("direct"), [("curtailment_group", "conversion")]),
    (lambda: cf.conversion_schema("storage"), [("curtailment_group", "conversion")]),
    (lambda: cf.string_schema(FAKE_HASS, None), [("string", "user"), ("string", "reconfigure")]),
]


def _step(data: dict, where: tuple[str, str]) -> dict:
    top, step = where
    if top in ("config", "options"):
        return data[top]["step"][step]
    return data["config_subentries"][top]["step"][step]


def _cases():
    for build, places in FORMS:
        for marker in build().schema:
            for where in places:
                for name in FILES:
                    yield pytest.param(marker, where, name, id=f"{where[0]}/{where[1]}/{marker}/{name}")


@pytest.mark.parametrize(("marker", "where", "name"), list(_cases()))
def test_field_is_labelled_and_optional_ones_say_so(marker, where, name):
    data = json.loads((ROOT / name).read_text(encoding="utf-8"))
    label = _step(data, where).get("data", {}).get(str(marker))
    assert label, f"no label for {marker} in {where}"
    no_default = isinstance(marker, vol.Optional) and marker.default is vol.UNDEFINED
    if no_default:
        assert "(optional)" in label, f"{marker} is optional but labelled {label!r}"
