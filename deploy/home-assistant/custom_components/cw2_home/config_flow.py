"""Configure one explicitly scoped CW2 connection."""

import re
from urllib.parse import urlsplit

import voluptuous as vol
from homeassistant import config_entries
from homeassistant.helpers import selector

from . import DOMAIN

_SECRET = selector.TextSelector(
    selector.TextSelectorConfig(type=selector.TextSelectorType.PASSWORD)
)

_SCHEMA = vol.Schema(
    {
        vol.Required("control_key"): _SECRET,
        vol.Required("light_entities"): str,
        vol.Optional("extra_entities", default=""): str,
        vol.Optional("assist_url", default=""): str,
        vol.Optional("assist_key", default=""): _SECRET,
        vol.Optional("assist_owner", default=""): str,
    }
)


def valid_key(value):
    return bool(re.fullmatch(r"[A-Za-z0-9]{32,128}", value))


def valid_assist_url(value):
    try:
        url = urlsplit(value)
        return (
            url.scheme == "https"
            and url.hostname
            and url.username is None
            and url.password is None
            and url.path in ("", "/")
            and not url.query
            and not url.fragment
            and (url.port is None or 1 <= url.port <= 65535)
        )
    except ValueError:
        return False


class ConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    VERSION = 1

    async def async_step_user(self, user_input=None):
        if self._async_current_entries():
            return self.async_abort(reason="already_configured")
        return await self._configure("user", user_input)

    async def async_step_reconfigure(self, user_input=None):
        return await self._configure("reconfigure", user_input)

    async def _configure(self, step_id, user_input):
        errors = {}
        if user_input is not None:
            data = {key: value.strip() for key, value in user_input.items()}
            lights = list(dict.fromkeys(v.strip() for v in data["light_entities"].split(",")))
            devices = list(
                dict.fromkeys(
                    v.strip() for v in data.get("extra_entities", "").split(",") if v.strip()
                )
            )
            if len(devices) > 16 or any(
                not re.fullmatch(r"(climate|cover)\.[a-z0-9_]{1,112}", v) for v in devices
            ):
                errors["extra_entities"] = "invalid_devices"
            if not valid_key(data["control_key"]):
                errors["control_key"] = "invalid_key"
            if not 1 <= len(lights) <= 32 or any(
                not re.fullmatch(r"light\.[a-z0-9_]{1,112}", v) for v in lights
            ):
                errors["light_entities"] = "invalid_entities"
            url, key, owner = (data[k] for k in ("assist_url", "assist_key", "assist_owner"))
            if url or key or owner:
                if not valid_assist_url(url):
                    errors["assist_url"] = "invalid_url"
                if not valid_key(key) or key == data["control_key"]:
                    errors["assist_key"] = "invalid_key"
                user = await self.hass.auth.async_get_user(owner)
                if user is None or not user.is_active or not user.is_owner:
                    errors["assist_owner"] = "invalid_owner"
            if not errors:
                config = {**data, "light_entities": lights, "extra_entities": devices}
                if step_id == "reconfigure":
                    return self.async_update_reload_and_abort(
                        self._get_reconfigure_entry(), data=config
                    )
                return self.async_create_entry(title="ChatWaifu NEXT", data=config)
        schema = _SCHEMA
        if step_id == "reconfigure":
            current = self._get_reconfigure_entry().data
            suggested = {
                **current,
                "light_entities": ", ".join(current["light_entities"]),
                "extra_entities": ", ".join(current.get("extra_entities", ())),
            }
            schema = self.add_suggested_values_to_schema(_SCHEMA, suggested)
        return self.async_show_form(step_id=step_id, data_schema=schema, errors=errors)
