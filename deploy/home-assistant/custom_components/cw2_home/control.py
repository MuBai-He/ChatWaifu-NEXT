"""Allow only scoped light actions and report the state Home Assistant read back."""

import asyncio
import hmac

from aiohttp import web
from homeassistant.components.homeassistant.exposed_entities import async_should_expose
from homeassistant.components.http import HomeAssistantView
from homeassistant.const import STATE_OFF, STATE_ON
from homeassistant.core import callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.event import async_track_state_change_event


def _result(state, action):
    if state is None or state.state not in (STATE_ON, STATE_OFF):
        return {"status": "unavailable"}
    result = {"status": "verified", "state": state.state}
    if action in ("read", "brightness"):
        value = state.attributes.get("brightness")
        if type(value) is int and 1 <= value <= 255:
            result["brightness"] = max(1, round(value * 100 / 255))
    if action in ("read", "temperature"):
        value = state.attributes.get("color_temp_kelvin")
        if type(value) is int and 1000 <= value <= 12000:
            result["temperature"] = value
    return result


def _matches(result, action, value):
    if result["status"] != "verified":
        return False
    if action in ("on", "off"):
        return result.get("state") == action
    observed = result.get(action)
    tolerance = 1 if action == "brightness" else 50
    return (
        result.get("state") == STATE_ON
        and type(observed) is int
        and abs(observed - value) <= tolerance
    )


class LightView(HomeAssistantView):
    url = "/api/cw2_home/light"
    name = "api:cw2_home:light"
    # This route uses its own limited-scope credential.
    requires_auth = False

    def __init__(self, hass):
        self.hass = hass

    async def post(self, request):
        entries = self.hass.config_entries.async_loaded_entries("cw2_home")
        if len(entries) != 1:
            raise web.HTTPNotFound
        data = entries[0].data
        key = request.headers.get("X-CW2-Home-Key", "")
        if not key.isascii() or not hmac.compare_digest(key, data["control_key"]):
            raise web.HTTPUnauthorized
        try:
            body = await request.json()
        except ValueError:
            raise web.HTTPBadRequest from None
        if not isinstance(body, dict) or set(body) != {"entity_id", "action", "value"}:
            raise web.HTTPBadRequest
        entity_id, action, value = (body[k] for k in ("entity_id", "action", "value"))
        if not isinstance(entity_id, str) or entity_id not in data["light_entities"]:
            raise web.HTTPForbidden
        if not async_should_expose(self.hass, "conversation", entity_id):
            return self.json({"status": "not_exposed"})
        if action not in ("read", "on", "off", "brightness", "temperature"):
            raise web.HTTPBadRequest
        state = self.hass.states.get(entity_id)
        observed = _result(state, action)
        if state is None or observed["status"] != "verified" or action == "read":
            return self.json(observed)
        action_data = {"entity_id": entity_id}
        modes = state.attributes.get("supported_color_modes") or ()
        if action == "brightness":
            if type(value) is not int or not 1 <= value <= 100:
                raise web.HTTPBadRequest
            if not any(mode not in ("onoff", "unknown") for mode in modes):
                return self.json({"status": "unsupported"})
            action_data["brightness_pct"] = value
        elif action == "temperature":
            minimum = state.attributes.get("min_color_temp_kelvin")
            maximum = state.attributes.get("max_color_temp_kelvin")
            if (
                "color_temp" not in modes
                or type(value) is not int
                or type(minimum) is not int
                or type(maximum) is not int
                or not minimum <= value <= maximum
            ):
                return self.json({"status": "unsupported"})
            action_data["color_temp_kelvin"] = value
        elif value is not None:
            raise web.HTTPBadRequest
        if _matches(observed, action, value):
            return self.json(observed)
        changed = asyncio.Event()

        @callback
        def state_changed(_event):
            changed.set()

        unsubscribe = async_track_state_change_event(self.hass, [entity_id], state_changed)
        try:
            async with asyncio.timeout(3):
                await self.hass.services.async_call(
                    "light",
                    "turn_off" if action == "off" else "turn_on",
                    action_data,
                    blocking=True,
                )
                while True:
                    changed.clear()
                    observed = _result(self.hass.states.get(entity_id), action)
                    if _matches(observed, action, value):
                        return self.json(observed)
                    await changed.wait()
        except (HomeAssistantError, TimeoutError):
            return self.json({"status": "unconfirmed"})
        finally:
            unsubscribe()
