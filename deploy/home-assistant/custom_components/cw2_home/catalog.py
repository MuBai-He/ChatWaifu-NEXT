"""Read-only registry metadata and the explicit adapter allowlist."""

import hmac

from aiohttp import web
from homeassistant.components.homeassistant.exposed_entities import async_should_expose
from homeassistant.components.http import HomeAssistantView
from homeassistant.helpers import area_registry, device_registry, entity_registry

from .devices import _COVER_ACTIONS

SCOPED_ACTIONS = {
    "sensor": {"read"},
    "binary_sensor": {"read"},
    "switch": {"read"},
    "select": {"fan_speed", "vertical_swing", "horizontal_swing"},
    "button": {"dim", "brighten", "cooler", "warmer", "toggle"},
}


def authorize(hass, request):
    entries = hass.config_entries.async_loaded_entries("cw2_home")
    if len(entries) != 1:
        raise web.HTTPNotFound
    data = entries[0].data
    key = request.headers.get("X-CW2-Home-Key", "")
    if not key.isascii() or not hmac.compare_digest(key, data["control_key"]):
        raise web.HTTPUnauthorized
    return data


def _actions(entry, attrs, scoped):
    domain = entry.domain
    if domain == "light":
        modes = set(attrs.get("supported_color_modes") or ())
        return [
            "read",
            "on",
            "off",
            *(["brightness"] if modes - {"onoff", "unknown"} else []),
            *(["temperature"] if "color_temp" in modes else []),
        ]
    if domain == "climate":
        return ["read", "on", "off", "mode", "setpoint"]
    if domain == "cover":
        flags = attrs.get("supported_features", 0) or 0
        return ["read", *(a for a, (_, feature) in _COVER_ACTIONS.items() if flags & feature)]
    if domain == "select":
        return ["read", *([scoped] if scoped else [])]
    if domain == "button":
        return [scoped or "press"]
    if domain in {"switch", "fan", "media_player"}:
        return ["read", "on", "off"]
    return ["read"]


class CatalogView(HomeAssistantView):
    url = "/api/cw2_home/catalog"
    name = "api:cw2_home:catalog"
    requires_auth = False

    def __init__(self, hass, extras, scoped):
        self.hass = hass
        self.extras = extras
        self.scoped = scoped

    async def get(self, request):
        data = authorize(self.hass, request)
        after = request.query.get("after", "")
        if len(after) > 150:
            raise web.HTTPBadRequest
        entities = entity_registry.async_get(self.hass)
        devices = device_registry.async_get(self.hass)
        areas = area_registry.async_get(self.hass)
        ids = sorted(entity_id for entity_id in entities.entities if entity_id > after)[:201]
        items = []
        legacy_devices = self.extras if self.extras is not None else data.get("extra_entities", ())
        for entity_id in ids[:200]:
            entry = entities.async_get(entity_id)
            if entry is None:
                continue
            device = devices.async_get(entry.device_id) if entry.device_id else None
            area_id = entry.area_id or (device.area_id if device else None)
            area = areas.async_get_area(area_id) if area_id else None
            state = self.hass.states.get(entity_id)
            attrs = {**(entry.capabilities or {}), **(state.attributes if state else {})}
            scoped = self.scoped.get(entity_id)
            actions = _actions(entry, attrs, scoped)
            connected = (
                actions
                if entity_id in data["light_entities"] or entity_id in legacy_devices
                else [scoped]
                if scoped
                else []
            )
            items.append(
                {
                    "entity_id": entity_id,
                    "name": entry.name or entry.original_name or entity_id,
                    "aliases": sorted(entry.aliases)[:24],
                    "device_id": entry.device_id,
                    "device_name": (device.name_by_user or device.name) if device else None,
                    "area": area.name if area else None,
                    "area_aliases": sorted(area.aliases)[:24] if area else [],
                    "device_class": entry.device_class or entry.original_device_class,
                    "entity_category": entry.entity_category,
                    "platform": entry.platform,
                    "enabled": not entry.disabled,
                    "available": bool(state and state.state not in {"unknown", "unavailable"}),
                    "exposed": async_should_expose(self.hass, "conversation", entity_id),
                    "ha_actions": actions,
                    "connected": connected if not entry.disabled else [],
                    "options": list(attrs.get("options") or ())[:64]
                    if entry.domain == "select"
                    else [],
                }
            )
        return self.json({"items": items, "next_cursor": ids[199] if len(ids) > 200 else None})
