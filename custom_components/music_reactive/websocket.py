"""Websocket commands the desktop client uses (on HA's own websocket API)."""

from __future__ import annotations

import base64
import binascii
import math
from collections.abc import Callable
from typing import Any

import numpy as np
import voluptuous as vol
from homeassistant.components import websocket_api
from homeassistant.core import HomeAssistant, callback

from .colour import Frame, option
from .const import CONF_LIGHT, DOMAIN, MAX_DELAY, OPT_ENABLED
from .session import Session, light_entries
from .songs import BLOCK, OVERLAP

MAX_AHEAD = MAX_DELAY / 1000  # seconds


def _up_to(most: float) -> Callable[[Any], float]:
    """A number from 0 to `most`; anything outside is cut off."""

    def check(value: Any) -> float:
        try:
            number = float(value)
        except (TypeError, ValueError) as e:
            raise vol.Invalid("not a number") from e
        if math.isnan(number):
            raise vol.Invalid("not a number")
        return max(0.0, min(number, most))

    return check


_UNIT = _up_to(1.0)
_AHEAD = _up_to(MAX_AHEAD)
_NAME = vol.All(str, lambda name: name.strip()[:200])


def _sound(value: Any) -> np.ndarray:
    """Blocks of sound: 8 bytes each, in base64."""
    try:
        blocks = np.frombuffer(base64.b64decode(value, validate=True), BLOCK)
    except (binascii.Error, TypeError, ValueError) as e:
        raise vol.Invalid("not blocks of sound") from e
    if not 0 < len(blocks) <= OVERLAP:
        raise vol.Invalid(f"1 to {OVERLAP} blocks of sound expected")
    return blocks


@callback
def async_register(hass: HomeAssistant) -> None:
    websocket_api.async_register_command(hass, ws_start)
    websocket_api.async_register_command(hass, ws_frame)
    websocket_api.async_register_command(hass, ws_playing)
    websocket_api.async_register_command(hass, ws_calibrate)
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

    known_songs in the result says whether the client should send fingerprints of the sound with its
    frames, and the title with music_reactive/playing. An event {"known_songs": bool} follows if it changes.
    {"early": bool} tells whether the song is known, so that the lights get their commands early.

    An event {"calibrate": true} asks the client to play a steady click and to answer with
    music_reactive/calibrate. {"calibrate": false} ends that.
    """
    msg_id = msg["id"]
    if hass.data[DOMAIN].get("stopping"):
        connection.send_error(msg_id, "stopping", "Home Assistant is shutting down")
        return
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

    @callback
    def notify(event: dict[str, Any]) -> None:
        connection.send_message(websocket_api.event_message(msg_id, event))

    session = Session(hass, msg_id, msg["client_name"], on_end, notify)
    session.connection = connection
    hass.data[DOMAIN]["session"] = session
    connection.subscriptions[msg_id] = lambda: session.end("disconnected")
    lights = [e.data[CONF_LIGHT] for e in light_entries(hass) if option(e.options, OPT_ENABLED)]
    result = {
        "session_id": msg_id,
        "lights": lights,
        "fps": 20,
        "max_ahead": MAX_AHEAD,
        "known_songs": session.known_songs,
    }
    connection.send_result(msg_id, result)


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
        vol.Optional("a", default=0.0): _AHEAD,
        vol.Optional("c", default=False): bool,
        vol.Optional("s"): _sound,
        vol.Optional("t", default=0.0): _AHEAD,
    }
)
@callback
def ws_frame(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    """One analysis frame. Fire-and-forget: no reply unless the session is gone.

    s holds the sound since the last frame, for recognising songs. Its newest block is t seconds old.
    """
    session = _own_session(hass, connection, msg["session_id"])
    if session is None:
        connection.send_error(msg["id"], "no_session", "No such session; start a new one")
        return
    frame = Frame(intensity=msg["i"], freq=msg["f"], beat=msg["b"], bass=msg.get("l"))
    session.frame(frame, ahead=msg["a"], click=msg["c"], sound=msg.get("s"), age=msg["t"])


@websocket_api.require_admin
@websocket_api.websocket_command(
    {
        vol.Required("type"): "music_reactive/playing",
        vol.Required("session_id"): int,
        vol.Optional("title", default=""): _NAME,
        vol.Optional("artist", default=""): _NAME,
    }
)
@callback
def ws_playing(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    """What is playing on the client's computer. Without a title: nothing, or a player that doesn't say."""
    session = _own_session(hass, connection, msg["session_id"])
    if session is None:
        connection.send_error(msg["id"], "no_session", "No such session; start a new one")
        return
    session.playing(msg["title"], msg["artist"])
    connection.send_result(msg["id"])


@websocket_api.require_admin
@websocket_api.websocket_command(
    {
        vol.Required("type"): "music_reactive/calibrate",
        vol.Required("session_id"): int,
        vol.Required("active"): bool,
    }
)
@callback
def ws_calibrate(
    hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]
) -> None:
    """The answer to {"calibrate": true}: whether the click is playing.

    From then on the frames are flashes, marked with c and sent ahead of the clicks.
    With active false later on, the client gives up.
    """
    session = _own_session(hass, connection, msg["session_id"])
    if session is None:
        connection.send_error(msg["id"], "no_session", "No such session; start a new one")
        return
    session.client_calibrates(msg["active"])
    connection.send_result(msg["id"])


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
