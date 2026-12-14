"""The diagnostics carry what decides a battery-coupled verdict."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import MagicMock

from custom_components.pvstrings.core.config import CurtailmentGroup
from custom_components.pvstrings.diagnostics import (
    async_get_config_entry_diagnostics,
)

#: CurtailmentGroup fields that feed the battery and export rules.
SINK_FIELDS = (
    "battery_coupled",
    "battery_soc_entity",
    "export_limited",
    "charge_power_entity",
    "charge_power_negative",
    "charge_limit_entity",
    "battery_temperature_entity",
    "cold_below_c",
)


def test_group_lists_every_sink_setting():
    group = CurtailmentGroup(
        group_id="g1",
        name="Hybrid",
        battery_coupled=True,
        battery_soc_entity="sensor.soc",
        export_limited=True,
        charge_power_entity="sensor.charge",
        charge_power_negative=True,
        charge_limit_entity="sensor.limit",
        battery_temperature_entity="sensor.temp",
        cold_below_c=7.0,
    )
    coordinator = MagicMock()
    coordinator.plant.groups = [group]
    coordinator.plant.strings = []
    coordinator.data = None
    entry = SimpleNamespace(
        runtime_data=coordinator, title="t", data={}, options={}, subentries={}
    )

    async def run_inline(func, *args):
        return func(*args)

    hass = SimpleNamespace(async_add_executor_job=run_inline)
    result = asyncio.run(async_get_config_entry_diagnostics(hass, entry))

    dumped = result["plant"]["groups"][0]
    assert {key: dumped.get(key) for key in SINK_FIELDS} == {
        key: getattr(group, key) for key in SINK_FIELDS
    }
