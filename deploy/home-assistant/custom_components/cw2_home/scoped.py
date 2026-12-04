"""Explicit sensor, climate selector, and lightbar button bindings."""

import asyncio
import math

from aiohttp import web
from homeassistant.components.homeassistant.exposed_entities import async_should_expose
from homeassistant.components.http import HomeAssistantView
from homeassistant.core import callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry
from homeassistant.helpers.event import async_track_state_change_event

from .catalog import SCOPED_ACTIONS, authorize

_FAN_LEVELS = (("低", "中", "高"), ("low", "medium", "high"))


def _field(value):
    return isinstance(value, str) and 0 < len(value) <= 128


def _read_sensor(state):
    try:
        value = float(state.state)
    except ValueError:
        value = None
    unit = state.attributes.get("unit_of_measurement")
    return {
        "status": "verified",
        "reading": value if value is not None and math.isfinite(value) else state.state[:128],
        **({"unit": unit} if _field(unit) else {}),
    }


class ScopedView(HomeAssistantView):
    url = "/api/cw2_home/scoped"
    name = "api:cw2_home:scoped"
    requires_auth = False

    def __init__(self, hass, bindings):
        self.hass = hass
        self.bindings = bindings

    async def post(self, request):
        authorize(self.hass, request)
        try:
            body = await request.json()
        except ValueError:
            raise web.HTTPBadRequest from None
        if not isinstance(body, dict) or set(body) != {"entity_id", "action", "value", "hold_cool"}:
            raise web.HTTPBadRequest
        entity_id, action, value, hold = (
            body[key] for key in ("entity_id", "action", "value", "hold_cool")
        )
        if (
            not isinstance(entity_id, str)
            or not isinstance(action, str)
            or entity_id not in self.bindings
            or self.bindings[entity_id] != action
            or action not in SCOPED_ACTIONS.get(entity_id.partition(".")[0], ())
        ):
            raise web.HTTPForbidden
        if type(hold) is not bool:
            raise web.HTTPBadRequest
        if not async_should_expose(self.hass, "conversation", entity_id):
            return self.json({"status": "not_exposed"})
        state = self.hass.states.get(entity_id)
        if state is None or state.state in {"unknown", "unavailable"}:
            return self.json({"status": "unavailable"})
        domain = state.domain
        if domain in {"sensor", "binary_sensor", "switch"}:
            if value is not None or hold:
                raise web.HTTPBadRequest
            return self.json(_read_sensor(state))
        if domain == "button":
            if value is not None or hold:
                raise web.HTTPBadRequest
            try:
                async with asyncio.timeout(3):
                    await self.hass.services.async_call(
                        "button", "press", {"entity_id": entity_id}, blocking=True
                    )
            except (HomeAssistantError, TimeoutError):
                return self.json({"status": "unconfirmed"})
            return self.json({"status": "accepted"})

        modes = state.attributes.get("options") or ()
        climate = self._climate(entity_id) if hold else None
        if hold and (action != "fan_speed" or self._mode(climate) != "cool"):
            return self.json({"status": "mode_mismatch"})
        if value == "lower" and action == "fan_speed":
            levels = next((levels for levels in _FAN_LEVELS if set(levels) <= set(modes)), ())
            if state.state not in levels:
                return self.json({"status": "clarify"})
            value = levels[max(0, levels.index(state.state) - 1)]
        if not isinstance(value, str) or value not in modes:
            return self.json({"status": "unsupported"})
        if state.state == value:
            return self.json({"status": "verified", "option": value})
        return self.json(await self._select(entity_id, value, climate))

    def _mode(self, entity_id):
        state = self.hass.states.get(entity_id) if entity_id else None
        return state.state if state else None

    def _climate(self, entity_id):
        registry = entity_registry.async_get(self.hass)
        selector = registry.async_get(entity_id)
        if selector is None or not selector.device_id:
            return None
        choices = [
            entry.entity_id
            for entry in entity_registry.async_entries_for_device(registry, selector.device_id)
            if entry.domain == "climate" and not entry.disabled
        ]
        return choices[0] if len(choices) == 1 else None

    async def _select(self, entity_id, value, climate):
        changed = asyncio.Event()

        @callback
        def state_changed(_event):
            changed.set()

        unsubscribe = async_track_state_change_event(self.hass, [entity_id], state_changed)
        try:
            async with asyncio.timeout(3):
                await self.hass.services.async_call(
                    "select",
                    "select_option",
                    {"entity_id": entity_id, "option": value},
                    blocking=True,
                )
                while True:
                    changed.clear()
                    if self._mode(entity_id) == value:
                        if climate and self._mode(climate) != "cool":
                            return {"status": "mode_changed", "option": value}
                        return {"status": "verified", "option": value}
                    await changed.wait()
        except (HomeAssistantError, TimeoutError):
            return {"status": "unconfirmed"}
        finally:
            unsubscribe()
