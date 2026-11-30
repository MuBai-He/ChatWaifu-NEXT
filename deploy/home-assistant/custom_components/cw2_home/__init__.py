"""Home Assistant integration for scoped CW2 device control and Assist."""

import re

from homeassistant.const import Platform

from .control import LightView
from .devices import DeviceView
from .speaker import SpeakerView

DOMAIN = "cw2_home"


async def async_setup(hass, config):
    options = config.get(DOMAIN, {})
    if not isinstance(options, dict) or options.keys() - {"extra_entities", "xiaoai_speaker"}:
        return False
    extras = options.get("extra_entities")
    if extras is not None and (
        not isinstance(extras, list)
        or len(extras) > 16
        or any(
            not isinstance(entity, str)
            or not re.fullmatch(r"(climate|cover)\.[a-z0-9_]{1,112}", entity)
            for entity in extras
        )
    ):
        return False
    speaker = options.get("xiaoai_speaker")
    if speaker is not None and (
        not isinstance(speaker, str) or not re.fullmatch(r"media_player\.[a-z0-9_]{1,112}", speaker)
    ):
        return False
    hass.http.register_view(LightView(hass))
    hass.http.register_view(DeviceView(hass, extras))
    if speaker:
        hass.http.register_view(SpeakerView(hass, speaker))
    return True


async def async_setup_entry(hass, entry):
    if entry.data.get("assist_url"):
        await hass.config_entries.async_forward_entry_setups(entry, [Platform.CONVERSATION])
    return True


async def async_unload_entry(hass, entry):
    if entry.data.get("assist_url"):
        return await hass.config_entries.async_unload_platforms(entry, [Platform.CONVERSATION])
    return True
