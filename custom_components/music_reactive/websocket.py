"""Websocket commands the desktop client uses (on HA's own websocket API)."""

from __future__ import annotations

from typing import Any

import voluptuous as vol
from homeassistant.components import websocket_api
from homeassistant.core import HomeAssistant, callback

from .colour import Frame, option
from .const import CONF_LIGHT, DOMAIN, OPT_ENABLED
from .session import Session

_UNIT = vol.All(vol.Coerce(float), vol.Clamp(min=0.0, max=1.0))


@callback
def async_register(hass: HomeAssistant) -> None:
    websocket_api.async_register_command(hass, ws_start)
    websocket_api.async_register_command(hass, ws_frame)
    websocket_api.async_register_command(hass, ws_stop)


def _current(hass: HomeAssistant) -> Session | None:
    return hass.data.setdefault(DOMAIN, {}).get("session")


@websocket_api.require_admin
@websocket_api.websocket_command(
    {
        vol.Required("type"): "music_reactive/start",
        vol.Optional("client_name", default="client"): vol.All(str, vol.Length(max=64)),
    }
)
@callback
def ws_start(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    """Start a session. A new session replaces any running one (e.g. a restarted client).

    The session ends when the client sends music_reactive/stop, unsubscribes,
    disconnects, or sends no frame for SESSION_TIMEOUT seconds. An event
    {"ended": reason} is sent when it ends for any reason other than the client.
    """
    msg_id = msg["id"]
    old = _current(hass)
    if old is not None:
        old.end("replaced")

    @callback
    def on_end(reason: str) -> None:
        if hass.data[DOMAIN].get("session") is session:
            hass.data[DOMAIN]["session"] = None
        if reason == "disconnected":
            return  # HA is tearing down the connection's subscriptions itself
        connection.subscriptions.pop(msg_id, None)
        if reason != "stopped":
            connection.send_message(websocket_api.event_message(msg_id, {"ended": reason}))

    session = Session(hass, msg_id, msg["client_name"], on_end)
    session.connection = connection
    hass.data[DOMAIN]["session"] = session
    connection.subscriptions[msg_id] = lambda: session.end("disconnected")
    lights = [
        e.data[CONF_LIGHT]
        for e in hass.config_entries.async_entries(DOMAIN)
        if option(e.options, OPT_ENABLED)
    ]
    connection.send_result(msg_id, {"session_id": msg_id, "lights": lights, "fps": 20})


def _own_session(
    hass: HomeAssistant, connection: websocket_api.ActiveConnection, session_id: int
) -> Session | None:
    session = _current(hass)
    if session is None or session.session_id != session_id or session.connection is not connection:
        return None
    return session


@websocket_api.require_admin
@websocket_api.websocket_command(
    {
        vol.Required("type"): "music_reactive/frame",
        vol.Required("session_id"): int,
        vol.Required("i"): _UNIT,
        vol.Optional("f", default=0.0): _UNIT,
        vol.Optional("l"): _UNIT,
        vol.Optional("b", default=False): bool,
    }
)
@callback
def ws_frame(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    """One analysis frame. Fire-and-forget: no reply unless the session is gone."""
    session = _own_session(hass, connection, msg["session_id"])
    if session is None:
        connection.send_error(msg["id"], "no_session", "No such session; start a new one")
        return
    session.frame(Frame(intensity=msg["i"], freq=msg["f"], beat=msg["b"], bass=msg.get("l")))


@websocket_api.require_admin
@websocket_api.websocket_command(
    {vol.Required("type"): "music_reactive/stop", vol.Required("session_id"): int}
)
@callback
def ws_stop(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    """End the session and restore the lights."""
    session = _own_session(hass, connection, msg["session_id"])
    if session is not None:
        session.end("stopped")
    connection.send_result(msg["id"])
