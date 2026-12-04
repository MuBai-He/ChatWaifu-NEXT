"""Operator-owned Home Assistant connection and device catalog."""

import ipaddress
from typing import Annotated, ClassVar, Literal, Self
from urllib.parse import urlsplit

from chatwaifu_runtime.config.mcp_policy import private_mcp_origin
from pydantic import BaseModel, ConfigDict, Field, SecretStr, model_validator

type LightAction = Literal["read", "on", "off", "brightness", "temperature"]
type LightEntity = Annotated[str, Field(pattern=r"^light\.[a-z0-9_]+$", max_length=120)]


class HomeLight(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    entity_id: LightEntity
    name: str = Field(min_length=1, max_length=64)
    aliases: tuple[str, ...] = Field(default=(), max_length=12)
    brightness: bool = False
    temperature: bool = False

    @property
    def actions(self) -> tuple[LightAction, ...]:
        return (
            "read",
            "on",
            "off",
            *(("brightness",) if self.brightness else ()),
            *(("temperature",) if self.temperature else ()),
        )


type HomeAction = Literal[
    "read",
    "on",
    "off",
    "brightness",
    "temperature",
    "mode",
    "setpoint",
    "open",
    "close",
    "stop",
    "position",
    "fan_speed",
    "vertical_swing",
    "horizontal_swing",
    "dim",
    "brighten",
    "cooler",
    "warmer",
    "toggle",
]


class HomeClimate(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    entity_id: Annotated[str, Field(pattern=r"^climate\.[a-z0-9_]+$", max_length=120)]
    name: str = Field(min_length=1, max_length=64)
    aliases: tuple[str, ...] = Field(default=(), max_length=12)
    actions: ClassVar[tuple[HomeAction, ...]] = ("read", "on", "off", "mode", "setpoint")


class HomeCover(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    entity_id: Annotated[str, Field(pattern=r"^cover\.[a-z0-9_]+$", max_length=120)]
    name: str = Field(min_length=1, max_length=64)
    aliases: tuple[str, ...] = Field(default=(), max_length=12)
    actions: ClassVar[tuple[HomeAction, ...]] = ("read", "open", "close", "stop", "position")


type HomeDevice = HomeLight | HomeClimate | HomeCover


class HomeAssistantConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    origin: str | None = None
    control_key: SecretStr | None = Field(default=None, min_length=32, max_length=128)
    assist_key: SecretStr | None = Field(default=None, min_length=32, max_length=128)
    assist_character_id: str = "default"
    voice_enabled: bool = False
    voice_ack_model: str | None = Field(default="auto", min_length=1, max_length=256)
    xiaoai_speaker_enabled: bool = False
    lights: tuple[HomeLight, ...] = Field(default=(), max_length=32)

    climates: tuple[HomeClimate, ...] = Field(default=(), max_length=8)
    covers: tuple[HomeCover, ...] = Field(default=(), max_length=8)

    @property
    def devices(self) -> tuple[HomeDevice, ...]:
        return (*self.lights, *self.climates, *self.covers)

    @model_validator(mode="after")
    def validate_connection(self) -> Self:
        if (self.origin is None) != (self.control_key is None):
            raise ValueError("Home Assistant origin and control key must be configured together")
        if self.origin:
            # Literal addresses prevent DNS changes from redirecting the control credential.
            private_mcp_origin(self.origin)
            host = urlsplit(self.origin).hostname
            if host is None or str(ipaddress.IPv4Address(host)) != host:
                raise ValueError("Home Assistant requires a canonical private IPv4 origin")
        keys = [key.get_secret_value() for key in (self.control_key, self.assist_key) if key]
        if any(not key.isascii() or not key.isalnum() for key in keys) or len(set(keys)) != len(
            keys
        ):
            raise ValueError("Home Assistant keys must be distinct ASCII alphanumeric secrets")
        if len({device.entity_id for device in self.devices}) != len(self.devices):
            raise ValueError("Home Assistant entity IDs must be unique")
        return self
