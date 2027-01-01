"""Config flow: one entry per enrolled light; options are its music settings."""

from __future__ import annotations

import asyncio
import zipfile
from functools import partial
from typing import Any

import voluptuous as vol
from homeassistant.components.file_upload import process_uploaded_file
from homeassistant.config_entries import ConfigFlow, ConfigFlowResult, OptionsFlow
from homeassistant.core import callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import selector
from homeassistant.util import dt as dt_util

from .const import (
    CONF_LIGHT,
    DEFAULT_GENERAL_OPTIONS,
    DEFAULT_OPTIONS,
    DELAY_STEP,
    DOMAIN,
    GENERAL,
    MAX_DELAY,
    MAX_RATE_LIMIT,
    MODES,
    OPT_BEAT_BOOST,
    OPT_COLOR,
    OPT_CYCLE,
    OPT_DELAY,
    OPT_ENABLED,
    OPT_KNOWN_SONGS,
    OPT_MAX_BRIGHTNESS,
    OPT_MAX_RATE,
    OPT_MIN_BRIGHTNESS,
    OPT_MODE,
    OPT_SATURATION,
    OPT_SAVE_UNTITLED,
    OPT_SOURCE,
    SOURCES,
)
from .http import export_link
from .songs import Imported, Library
from .store import get_store


def _percent() -> selector.NumberSelector:
    return selector.NumberSelector(
        selector.NumberSelectorConfig(min=0, max=100, step=1, unit_of_measurement="%", mode="slider")
    )


def options_schema(current: dict[str, Any]) -> vol.Schema:
    o = {**DEFAULT_OPTIONS, **current}
    return vol.Schema(
        {
            vol.Required(OPT_MODE, default=o[OPT_MODE]): selector.SelectSelector(
                selector.SelectSelectorConfig(options=MODES, translation_key="mode")
            ),
            vol.Required(OPT_SOURCE, default=o[OPT_SOURCE]): selector.SelectSelector(
                selector.SelectSelectorConfig(options=SOURCES, translation_key="source")
            ),
            vol.Required(OPT_COLOR, default=list(o[OPT_COLOR])): selector.ColorRGBSelector(),
            vol.Required(OPT_CYCLE, default=o[OPT_CYCLE]): selector.NumberSelector(
                selector.NumberSelectorConfig(min=5, max=600, step=5, unit_of_measurement="s", mode="box")
            ),
            vol.Required(OPT_MIN_BRIGHTNESS, default=o[OPT_MIN_BRIGHTNESS]): _percent(),
            vol.Required(OPT_MAX_BRIGHTNESS, default=o[OPT_MAX_BRIGHTNESS]): _percent(),
            vol.Required(OPT_SATURATION, default=o[OPT_SATURATION]): _percent(),
            vol.Required(OPT_BEAT_BOOST, default=o[OPT_BEAT_BOOST]): _percent(),
            vol.Required(OPT_MAX_RATE, default=o[OPT_MAX_RATE]): selector.NumberSelector(
                selector.NumberSelectorConfig(min=0, max=MAX_RATE_LIMIT, step=1, mode="box")
            ),
            vol.Required(OPT_DELAY, default=o[OPT_DELAY]): selector.NumberSelector(
                selector.NumberSelectorConfig(
                    min=0, max=MAX_DELAY, step=DELAY_STEP, unit_of_measurement="ms", mode="slider"
                )
            ),
            vol.Required(OPT_ENABLED, default=o[OPT_ENABLED]): bool,
        }
    )


class MusicReactiveConfigFlow(ConfigFlow, domain=DOMAIN):
    VERSION = 1

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if user_input is not None:
            entity_id = user_input[CONF_LIGHT]
            if entity_id in self._own_lights():
                return self.async_abort(reason="own_light")
            await self.async_set_unique_id(entity_id)
            self._abort_if_unique_id_configured()
            state = self.hass.states.get(entity_id)
            title = state.name if state else entity_id
            return self.async_create_entry(
                title=title,
                data={CONF_LIGHT: entity_id},
                options=dict(DEFAULT_OPTIONS),
            )
        return self.async_show_form(
            step_id="user",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_LIGHT): selector.EntitySelector(
                        selector.EntitySelectorConfig(domain="light", exclude_entities=self._own_lights())
                    )
                }
            ),
        )

    async def async_step_system(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Add the entry with the settings for all lights. The integration starts this by itself."""
        await self.async_set_unique_id(GENERAL)
        self._abort_if_unique_id_configured()
        return self.async_create_entry(
            title="General settings", data={}, options=dict(DEFAULT_GENERAL_OPTIONS)
        )

    def _own_lights(self) -> list[str]:
        """Our own Music colour lights must not be enrolled (they would drive themselves)."""
        registry = er.async_get(self.hass)
        return [
            e.entity_id for e in registry.entities.values() if e.platform == DOMAIN and e.domain == "light"
        ]

    @staticmethod
    @callback
    def async_get_options_flow(config_entry) -> OptionsFlow:
        if config_entry.unique_id == GENERAL:
            return GeneralOptionsFlow()
        return MusicReactiveOptionsFlow()


def _song_list(library: Library) -> list[selector.SelectOptionDict]:
    """The saved songs by name. A song that was saved in parts is one line."""
    lines: dict[Any, list[int]] = {}
    for slot, song in library.songs.items():
        lines.setdefault(song.name if song.title else slot, []).append(slot)
    named, untitled = [], []
    for slots in lines.values():
        songs = [library.songs[slot] for slot in slots]
        seconds = round(sum(song.seconds for song in songs))
        length = f"{seconds // 60}:{seconds % 60:02}"
        value = ",".join(map(str, slots))
        first = songs[0]
        if first.title:
            name = f"{first.title} - {first.artist}" if first.artist else first.title
            named.append((name.casefold(), {"value": value, "label": f"{name} ({length})"}))
        else:
            when = dt_util.as_local(dt_util.utc_from_timestamp(first.used))
            untitled.append((-first.used, {"value": value, "label": f"{when:%Y-%m-%d %H:%M} ({length})"}))
    return [line for _, line in [*sorted(named, key=lambda x: x[0]), *sorted(untitled, key=lambda x: x[0])]]


def _pick_songs(library: Library) -> vol.Schema:
    songs = _song_list(library)
    mode = selector.SelectSelectorMode.LIST if len(songs) <= 50 else selector.SelectSelectorMode.DROPDOWN
    config = selector.SelectSelectorConfig(options=songs, multiple=True, mode=mode)
    return vol.Schema({vol.Optional("songs"): selector.SelectSelector(config)})


def _slots(user_input: dict[str, Any]) -> list[int]:
    return [int(slot) for line in user_input.get("songs", ()) for slot in line.split(",")]


class GeneralOptionsFlow(OptionsFlow):
    _import: asyncio.Task[Imported] | None = None
    _told = False

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        return self.async_show_menu(
            step_id="init", menu_options=["general", "songs", "export", "import", "clear"]
        )

    async def async_step_general(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if user_input is not None:
            return self.async_create_entry(data=user_input)
        options = {**DEFAULT_GENERAL_OPTIONS, **self.config_entry.options}
        schema = {vol.Required(k, default=options[k]): bool for k in (OPT_KNOWN_SONGS, OPT_SAVE_UNTITLED)}
        return self.async_show_form(step_id="general", data_schema=vol.Schema(schema))

    async def async_step_songs(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Show the saved songs, and delete the ones that are ticked."""
        store = get_store(self.hass)
        library = await store.load()
        if user_input is not None:
            if slots := _slots(user_input):
                await store.delete(slots)
            return self._unchanged()
        if not library.songs:
            return self.async_abort(reason="no_songs")
        return self.async_show_form(
            step_id="songs", data_schema=_pick_songs(library), description_placeholders=_size(library)
        )

    async def async_step_export(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Pick songs to export; none means all."""
        library = await get_store(self.hass).load()
        if user_input is not None:
            link = export_link(self.hass, _slots(user_input) or list(library.songs))
            # Without a target, the frontend would take it for one of its own pages.
            return self.async_show_form(
                step_id="download",
                description_placeholders={"link": f'<a href="{link}" target="_blank">', "end": "</a>"},
            )
        if not library.songs:
            return self.async_abort(reason="no_songs")
        return self.async_show_form(
            step_id="export", data_schema=_pick_songs(library), description_placeholders=_size(library)
        )

    async def async_step_download(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        return self._unchanged()

    async def async_step_import(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if self._import is None:
            if user_input is None:
                file = selector.FileSelector(selector.FileSelectorConfig(accept=".zip,application/zip"))
                return self.async_show_form(
                    step_id="import", data_schema=vol.Schema({vol.Required("file"): file})
                )
            get_file = partial(process_uploaded_file, self.hass, user_input["file"])
            self._import = self.hass.async_create_task(get_store(self.hass).import_file(get_file))
        if not self._import.done():
            return self.async_show_progress(
                step_id="import", progress_action="importing", progress_task=self._import
            )
        return self.async_show_progress_done(next_step_id="imported")

    async def async_step_imported(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if self._told:  # not user_input: after a quick import, that is still the one of the step before
            return self._unchanged()
        self._told = True
        try:
            result = self._import.result()
        except (OSError, ValueError, zipfile.BadZipFile):
            return self.async_abort(reason="not_an_export")
        counts = {
            "added": str(len(result.songs)),
            "known": str(result.known),
            "no_room": str(result.no_room),
            "damaged": str(result.damaged),
        }
        return self.async_show_form(step_id="imported", description_placeholders=counts)

    async def async_step_clear(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        store = get_store(self.hass)
        library = await store.load()
        if user_input is not None:
            await store.delete()
            return self._unchanged()
        if not library.songs:
            return self.async_abort(reason="no_songs")
        return self.async_show_form(step_id="clear", description_placeholders=_size(library))

    def _unchanged(self) -> ConfigFlowResult:
        return self.async_create_entry(data=dict(self.config_entry.options))


def _size(library: Library) -> dict[str, str]:
    megabytes = sum(song.size for song in library.songs.values()) / 1e6
    return {"count": str(len(_song_list(library))), "size": f"{megabytes:.1f}"}


class MusicReactiveOptionsFlow(OptionsFlow):
    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if user_input is not None:
            if user_input[OPT_MAX_BRIGHTNESS] < user_input[OPT_MIN_BRIGHTNESS]:
                return self.async_show_form(
                    step_id="init",
                    data_schema=options_schema(user_input),
                    errors={OPT_MAX_BRIGHTNESS: "max_below_min"},
                )
            for key in (
                OPT_CYCLE,
                OPT_MIN_BRIGHTNESS,
                OPT_MAX_BRIGHTNESS,
                OPT_SATURATION,
                OPT_BEAT_BOOST,
                OPT_MAX_RATE,
                OPT_DELAY,
            ):
                user_input[key] = int(user_input[key])
            user_input[OPT_COLOR] = [int(c) for c in user_input[OPT_COLOR]]
            return self.async_create_entry(data=user_input)
        return self.async_show_form(
            step_id="init", data_schema=options_schema(dict(self.config_entry.options))
        )
