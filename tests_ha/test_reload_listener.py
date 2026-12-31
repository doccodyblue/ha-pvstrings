"""A subentry edited while setup is still running must still trigger a reload.

Setup took ~40 s on a real plant; the update listener used to be registered
only at its end, so an edit inside that window reached the platforms but not
the coordinator's plant, and nothing reloaded it (seen 31.12.2026).
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import custom_components.pvstrings as pvs


def test_listener_is_registered_before_the_plant_is_built(monkeypatch):
    order: list[str] = []
    entry = SimpleNamespace(
        entry_id="E1",
        add_update_listener=lambda listener: order.append("listener") or (lambda: None),
        async_on_unload=lambda _cb: None,
    )

    def _build(_hass, _entry):
        order.append("plant")
        raise pvs.ConfigError("stop here")

    monkeypatch.setattr(pvs, "build_plant_config", _build)
    assert asyncio.run(pvs.async_setup_entry(object(), entry)) is False
    assert order == ["listener", "plant"]
