"""The download of exported songs."""

from __future__ import annotations

from datetime import timedelta
from http import HTTPStatus

from aiohttp import web
from homeassistant.components.http import KEY_HASS, KEY_HASS_USER, HomeAssistantView
from homeassistant.components.http.auth import async_sign_path
from homeassistant.core import HomeAssistant, callback
from homeassistant.util import dt as dt_util

from .const import DOMAIN
from .songs import Export
from .store import get_store

VALID_FOR = timedelta(minutes=10)


@callback
def export_link(hass: HomeAssistant, slots: list[int]) -> str:
    """A link to these songs that works without logging in again, for a short while."""
    return async_sign_path(hass, f"/api/{DOMAIN}/export/{get_store(hass).offer_export(slots)}", VALID_FOR)


class ExportView(HomeAssistantView):
    """Sends songs as a zip file, one after another, without writing it to the disk."""

    url = f"/api/{DOMAIN}/export/{{key}}"
    name = f"api:{DOMAIN}:export"

    async def get(self, request: web.Request, key: str) -> web.StreamResponse:
        hass = request.app[KEY_HASS]
        if not request[KEY_HASS_USER].is_admin:
            return web.Response(status=HTTPStatus.FORBIDDEN)
        if (songs := get_store(hass).export(key)) is None:
            return web.Response(status=HTTPStatus.NOT_FOUND)
        name = f"music-reactive-songs-{dt_util.now():%Y-%m-%d}.zip"
        headers = {"Content-Type": "application/zip", "Content-Disposition": f'attachment; filename="{name}"'}
        response = web.StreamResponse(headers=headers)
        await response.prepare(request)
        file = Export()
        for song in songs:
            await response.write(await hass.async_add_executor_job(file.add, song))
        await response.write(file.close())
        await response.write_eof()
        return response
