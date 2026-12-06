"""Sidebar panel and the websocket feed behind it."""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path
from typing import Any

import voluptuous as vol

from homeassistant.components import frontend, panel_custom, websocket_api
from homeassistant.components.http import StaticPathConfig
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.event import async_track_time_interval

from .const import DOMAIN, NAME

PANEL_URL = "loadprint"
STATIC_URL = "/loadprint_static"
FRONTEND_DIR = Path(__file__).parent / "frontend"
PUSH_INTERVAL = timedelta(seconds=2)
DATA_STATIC = f"{DOMAIN}_static_registered"


def _hub(hass: HomeAssistant):
    entries = hass.config_entries.async_loaded_entries(DOMAIN)
    return entries[0].runtime_data if entries else None


@callback
def async_setup_websocket(hass: HomeAssistant) -> None:
    websocket_api.async_register_command(hass, ws_snapshot)
    websocket_api.async_register_command(hass, ws_subscribe)


@websocket_api.websocket_command({vol.Required("type"): "loadprint/snapshot"})
@callback
def ws_snapshot(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    hub = _hub(hass)
    if hub is None:
        connection.send_error(msg["id"], "not_loaded", "Loadprint is not loaded")
        return
    connection.send_result(msg["id"], hub.snapshot())


@websocket_api.websocket_command({vol.Required("type"): "loadprint/subscribe"})
@callback
def ws_subscribe(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    """Push a snapshot now and every 2 s until the panel goes away."""

    @callback
    def _push(_now=None) -> None:
        hub = _hub(hass)
        if hub is not None:
            connection.send_message(websocket_api.event_message(msg["id"], hub.snapshot()))

    connection.subscriptions[msg["id"]] = async_track_time_interval(hass, _push, PUSH_INTERVAL)
    connection.send_result(msg["id"])
    _push()


async def async_register_panel(hass: HomeAssistant) -> None:
    if not hass.data.get(DATA_STATIC):
        await hass.http.async_register_static_paths(
            [StaticPathConfig(STATIC_URL, str(FRONTEND_DIR), cache_headers=False)]
        )
        hass.data[DATA_STATIC] = True
    version = int((FRONTEND_DIR / "loadprint-panel.js").stat().st_mtime)
    await panel_custom.async_register_panel(
        hass,
        frontend_url_path=PANEL_URL,
        webcomponent_name="loadprint-panel",
        sidebar_title=NAME,
        sidebar_icon="mdi:lightning-bolt-circle",
        module_url=f"{STATIC_URL}/loadprint-panel.js?v={version}",
        require_admin=False,
        config={},
    )


@callback
def async_unregister_panel(hass: HomeAssistant) -> None:
    frontend.async_remove_panel(hass, PANEL_URL, warn_if_unknown=False)
