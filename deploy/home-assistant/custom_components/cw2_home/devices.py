"""Scoped control and state readback for climate and covers."""

import asyncio
import hmac

from aiohttp import web
from homeassistant.components.cover import CoverEntityFeature
from homeassistant.components.homeassistant.exposed_entities import async_should_expose
from homeassistant.components.http import HomeAssistantView
from homeassistant.core import callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.event import async_track_state_change_event

_MODES = {"auto", "cool", "heat", "dry", "fan_only"}
_COVER_ACTIONS = {
    "open": ("open_cover", CoverEntityFeature.OPEN),
    "close": ("close_cover", CoverEntityFeature.CLOSE),
    "stop": ("stop_cover", CoverEntityFeature.STOP),
    "position": ("set_cover_position", CoverEntityFeature.SET_POSITION),
}


def _state(domain, state):
    if state is None:
        return {"status": "unavailable"}
    modes = {"off", *_MODES} if domain == "climate" else {"open", "closed", "opening", "closing"}
    if state.state not in modes:
        return {"status": "unavailable"}
    result = {"status": "verified", "state": state.state}
    if domain == "cover":
        position = state.attributes.get("current_position")
        if type(position) is int and 0 <= position <= 100:
            result["position"] = position
    else:
        temperature = state.attributes.get("temperature")
        if type(temperature) in (int, float) and 16 <= temperature <= 30:
            result["setpoint"] = temperature
    return result


def _climate_command(state, action, value):
    modes = state.attributes.get("hvac_modes") or ()
    if action == "mode" and isinstance(value, str) and value in _MODES and value in modes:
        return "set_hvac_mode", {"hvac_mode": value}
    if action in {"on", "off"} and value is None and "off" in modes:
        return ("turn_on" if action == "on" else "turn_off"), {}
    if action == "setpoint" and type(value) is int:
        minimum = state.attributes.get("min_temp")
        maximum = state.attributes.get("max_temp")
        if type(minimum) in (int, float) and type(maximum) in (int, float):
            if max(16, minimum) <= value <= min(30, maximum):
                return "set_temperature", {"temperature": value}
    return None


def _cover_command(state, action, value):
    command = _COVER_ACTIONS.get(action)
    if command is None or not (state.attributes.get("supported_features", 0) & command[1]):
        return None
    if action == "position":
        if type(value) is int and 0 <= value <= 100:
            return command[0], {"position": value}
    elif value is None:
        return command[0], {}
    return None


def _matches(result, action, value):
    state = result.get("state")
    if state is None:
        return False
    if action == "on":
        return state in _MODES
    if action == "off":
        return state == "off"
    if action == "mode":
        return state == value
    if action == "setpoint":
        return result.get("setpoint") == value
    if action == "position":
        return result.get("position") == value and state in {"open", "closed"}
    if action == "open":
        return state == "open" and result.get("position", 100) == 100
    if action == "close":
        return state == "closed"
    return False


class DeviceView(HomeAssistantView):
    url = "/api/cw2_home/device"
    name = "api:cw2_home:device"
    requires_auth = False

    def __init__(self, hass, extra_entities=None):
        self.hass = hass
        self.extra_entities = None if extra_entities is None else frozenset(extra_entities)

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
        entities = (
            self.extra_entities
            if self.extra_entities is not None
            else data.get("extra_entities", ())
        )
        if not isinstance(entity_id, str) or entity_id not in entities:
            raise web.HTTPForbidden
        domain = entity_id.partition(".")[0]
        if domain not in {"climate", "cover"}:
            raise web.HTTPForbidden
        if not isinstance(action, str):
            raise web.HTTPBadRequest
        if not async_should_expose(self.hass, "conversation", entity_id):
            return self.json({"status": "not_exposed"})
        state = self.hass.states.get(entity_id)
        observed = _state(domain, state)
        if state is None or observed["status"] == "unavailable":
            return self.json(observed)
        if action == "read":
            if value is not None:
                raise web.HTTPBadRequest
            return self.json(observed)
        prepare_command = _climate_command if domain == "climate" else _cover_command
        command = prepare_command(state, action, value)
        if command is None:
            return self.json({"status": "unsupported"})
        if _matches(observed, action, value):
            return self.json(observed)
        changed = asyncio.Event()

        @callback
        def state_changed(_event):
            changed.set()

        unsubscribe = async_track_state_change_event(self.hass, [entity_id], state_changed)
        cover_result = None
        before = observed
        try:
            async with asyncio.timeout(3):
                await self.hass.services.async_call(
                    domain, command[0], {"entity_id": entity_id, **command[1]}, blocking=True
                )
                while True:
                    changed.clear()
                    observed = _state(domain, self.hass.states.get(entity_id))
                    if _matches(observed, action, value):
                        return self.json(observed)
                    if domain == "cover" and observed["status"] == "verified":
                        if (
                            action == "stop"
                            and observed["state"] in {"open", "closed"}
                            and before["state"] in {"opening", "closing"}
                        ):
                            return self.json(observed)
                        moving = observed["state"] in {"opening", "closing"}
                        if action == "stop":
                            cover_result = {"status": "accepted"}
                        elif moving and (
                            action == "position"
                            or (action == "open" and observed["state"] == "opening")
                            or (action == "close" and observed["state"] == "closing")
                        ):
                            cover_result = {**observed, "status": "moving"}
                    await changed.wait()
        except TimeoutError:
            return self.json(cover_result or {"status": "unconfirmed"})
        except HomeAssistantError:
            return self.json({"status": "unconfirmed"})
        finally:
            unsubscribe()
