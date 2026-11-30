"""Send text to the configured Xiaomi speaker using playback mode."""

import asyncio
import hmac

from aiohttp import web
from homeassistant.components.http import HomeAssistantView
from homeassistant.exceptions import HomeAssistantError


class SpeakerView(HomeAssistantView):
    url = "/api/cw2_home/speak"
    name = "api:cw2_home:speak"
    requires_auth = False

    def __init__(self, hass, entity_id):
        self.hass = hass
        self.entity_id = entity_id
        self.lock = asyncio.Lock()

    async def post(self, request):
        entries = self.hass.config_entries.async_loaded_entries("cw2_home")
        if len(entries) != 1 or not self.entity_id:
            raise web.HTTPNotFound
        key = request.headers.get("X-CW2-Home-Key", "")
        if not key.isascii() or not hmac.compare_digest(key, entries[0].data["control_key"]):
            raise web.HTTPUnauthorized
        try:
            body = await request.json()
        except ValueError:
            raise web.HTTPBadRequest from None
        if not isinstance(body, dict) or set(body) != {"text"}:
            raise web.HTTPBadRequest
        text = body["text"]
        if not isinstance(text, str) or not 1 <= len(text.strip()) <= 120:
            raise web.HTTPBadRequest
        state = self.hass.states.get(self.entity_id)
        if state is None or state.state in {"unknown", "unavailable"}:
            raise web.HTTPServiceUnavailable
        if self.lock.locked():
            raise web.HTTPTooManyRequests
        try:
            async with self.lock, asyncio.timeout(4):
                await self.hass.services.async_call(
                    "xiaomi_miot",
                    "intelligent_speaker",
                    {
                        "entity_id": self.entity_id,
                        "text": text.strip(),
                        "execute": False,
                        "silent": False,
                        "throw": True,
                    },
                    blocking=True,
                )
        except (HomeAssistantError, TimeoutError):
            raise web.HTTPServiceUnavailable from None
        return self.json({"status": "accepted"}, status_code=202)
