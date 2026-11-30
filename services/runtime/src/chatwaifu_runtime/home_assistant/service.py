"""Device grants and current-turn execution for the owner home skill."""

import asyncio
import logging
import os
import tempfile
import unicodedata
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Literal, Self
from uuid import uuid4

import httpx
from chatwaifu_protocol.base import JsonObject, JsonValue
from chatwaifu_runtime.home_assistant.config import (
    HomeAction,
    HomeAssistantConfig,
    HomeDevice,
    LightAction,
)
from chatwaifu_runtime.runtime_skills.adapters import GenerationSkillContext
from chatwaifu_runtime.runtime_skills.errors import SkillExecutionError
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

logger = logging.getLogger(__name__)

_ALL_LIGHTS = frozenset({"所有灯", "全部灯", "all lights"})
_GROUP_ACTIONS = frozenset({"read", "on", "off"})


class LightRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    target: str = Field(min_length=1, max_length=64)
    action: LightAction
    value: int | None = None

    @model_validator(mode="after")
    def validate_value(self) -> Self:
        if self.action == "brightness" and self.value is not None and 1 <= self.value <= 100:
            return self
        if self.action == "temperature" and self.value is not None and 1000 <= self.value <= 12000:
            return self
        if self.action in _GROUP_ACTIONS and self.value is None:
            return self
        raise ValueError("灯光动作与数值不匹配")


type ClimateMode = Literal["auto", "cool", "heat", "dry", "fan_only"]


class DeviceRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    target: str = Field(min_length=1, max_length=64)
    action: HomeAction
    value: int | None = None
    mode: ClimateMode | None = None

    @model_validator(mode="after")
    def validate_value(self) -> Self:
        value = self.value
        if self.action == "mode":
            if self.mode is None or value is not None:
                raise ValueError("选择空调模式时需要 mode")
            return self
        if self.mode is not None:
            raise ValueError("mode 仅适用于空调模式")
        if self.action in {"brightness", "temperature", "read", "on", "off"}:
            LightRequest.model_validate(
                {"target": self.target, "action": self.action, "value": value}
            )
        elif self.action == "setpoint" and type(value) is int and 16 <= value <= 30:
            pass
        elif self.action == "position" and type(value) is int and 0 <= value <= 100:
            pass
        elif self.action in {"open", "close", "stop"} and value is None:
            pass
        else:
            raise ValueError("家居动作与数值不匹配")
        return self


class HomeGrants(BaseModel):
    model_config = ConfigDict(extra="forbid")

    revision: str = Field(default="", max_length=32)
    grants: dict[str, frozenset[HomeAction]] = Field(default_factory=dict, max_length=48)


def _normalized(target: str) -> str:
    return unicodedata.normalize("NFKC", target).strip().casefold()


class HomeAssistantLights:
    def __init__(
        self,
        config: HomeAssistantConfig,
        data_dir: Path,
        current_owner_turn: Callable[[GenerationSkillContext], Awaitable[bool]],
    ) -> None:
        self.config = config
        self._path = data_dir / "home-assistant-light-grants.json"
        self._current_owner_turn = current_owner_turn
        self._settings_lock = asyncio.Lock()
        self._device_locks = {light.entity_id: asyncio.Lock() for light in config.devices}

    @property
    def configured(self) -> bool:
        return self.config.origin is not None and bool(self.config.devices)

    @property
    def speaker_configured(self) -> bool:
        return self.config.origin is not None and self.config.xiaoai_speaker_enabled

    async def speak(self, text: str) -> bool:
        config = self.config
        if not self.speaker_configured or config.origin is None or config.control_key is None:
            return False
        text = " ".join(text.split()).strip()
        if not text:
            return False
        spoken = text if len(text) <= 120 else f"{text[:114]}。余下见桌宠。"
        try:
            async with asyncio.timeout(5):
                async with httpx.AsyncClient(trust_env=False, follow_redirects=False) as client:
                    response = await client.post(
                        config.origin.rstrip("/") + "/api/cw2_home/speak",
                        headers={"X-CW2-Home-Key": config.control_key.get_secret_value()},
                        json={"text": spoken},
                    )
                    return response.status_code == 202
        except (TimeoutError, httpx.HTTPError):
            return False

    def _read_grants(self) -> HomeGrants:
        try:
            return HomeGrants.model_validate_json(self._path.read_bytes())
        except FileNotFoundError:
            return HomeGrants()
        except (OSError, ValidationError):
            logger.warning("Home Assistant grants could not be loaded", exc_info=True)
            raise SkillExecutionError("home_grants_unavailable", "家居授权暂不可用") from None

    def _save_grants(self, grants: HomeGrants) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=self._path.parent, delete=False) as file:
            path = Path(file.name)
            try:
                file.write(grants.model_dump_json().encode())
                file.flush()
                os.fsync(file.fileno())
                file.close()
                path.replace(self._path)
            finally:
                path.unlink(missing_ok=True)

    async def snapshot(self) -> JsonObject:
        grants = await asyncio.to_thread(self._read_grants)
        devices: list[JsonObject] = [
            {
                "entity_id": light.entity_id,
                "name": light.name,
                "actions": list[JsonValue](light.actions),
                "granted": list[JsonValue](
                    sorted(grants.grants.get(light.entity_id, frozenset()) & set(light.actions))
                ),
            }
            for light in self.config.devices
        ]
        return {
            "configured": self.configured,
            "revision": grants.revision,
            "devices": list(devices),
        }

    async def save(self, requested: HomeGrants) -> JsonObject:
        if not self.configured:
            raise ValueError("Home Assistant 尚未配置")
        available = {light.entity_id: frozenset(light.actions) for light in self.config.devices}
        if any(
            entity not in available or not actions <= available[entity]
            for entity, actions in requested.grants.items()
        ):
            raise ValueError("设备或动作已变化，请重新载入")
        async with self._settings_lock:
            current = await asyncio.to_thread(self._read_grants)
            if requested.revision != current.revision:
                raise FileExistsError("授权已变化，请重新载入")
            save = asyncio.create_task(
                asyncio.to_thread(
                    self._save_grants,
                    HomeGrants(revision=uuid4().hex, grants=requested.grants),
                )
            )
            try:
                await asyncio.shield(save)
            except asyncio.CancelledError:
                await asyncio.gather(save, return_exceptions=True)
                raise
            return await self.snapshot()

    async def authorize(self, context: GenerationSkillContext) -> bool:
        return (
            self.configured
            and context.task_id is None
            and context.origin == "agent"
            and context.turn_id is not None
            and context.generation_id is not None
            and await self._current_owner_turn(context)
        )

    async def __call__(self, context: GenerationSkillContext, arguments: JsonObject) -> JsonObject:
        try:
            request = DeviceRequest.model_validate(arguments)
        except ValidationError:
            raise SkillExecutionError(
                "invalid_light_action", "请指定设备和有效的动作数值"
            ) from None
        target = _normalized(request.target)
        group = target in _ALL_LIGHTS
        if group:
            if request.action not in _GROUP_ACTIONS:
                raise SkillExecutionError("ambiguous_light", "请指定要调节的灯")
            lights = self.config.lights
        else:
            lights = tuple(
                light
                for light in self.config.devices
                if target in {_normalized(name) for name in (light.name, *light.aliases)}
            )
            if len(lights) != 1:
                raise SkillExecutionError("ambiguous_light", "请确认要操作哪台设备")
        grants = await asyncio.to_thread(self._read_grants)
        lights = tuple(
            light
            for light in lights
            if request.action in light.actions
            and request.action in grants.grants.get(light.entity_id, frozenset())
        )
        if not lights:
            raise SkillExecutionError("light_not_granted", "该设备或动作尚未授权")
        results: list[JsonValue] = []
        clock = asyncio.get_running_loop()
        deadline = clock.time() + 19
        for light in lights:
            if clock.time() >= deadline:
                results.append({"device": light.name, "status": "not_attempted"})
                continue
            try:
                async with asyncio.timeout_at(deadline):
                    async with self._device_locks[light.entity_id]:
                        results.append(await self._operate(context, light, request))
            except TimeoutError:
                results.append({"device": light.name, "status": "unconfirmed"})
        return {"devices": results}

    async def _operate(
        self, context: GenerationSkillContext, light: HomeDevice, request: DeviceRequest
    ) -> JsonObject:
        config = self.config
        assert config.origin is not None and config.control_key is not None
        async with self._settings_lock:
            grants = await asyncio.to_thread(self._read_grants)
            if request.action not in grants.grants.get(light.entity_id, frozenset()):
                return {"device": light.name, "status": "not_granted"}
            if not await self.authorize(context):
                raise SkillExecutionError("stale_home_request", "这条家居请求已取消")
            result = await self._request(config, light, request)
        result["device"] = light.name
        return result

    @staticmethod
    async def _request(
        config: HomeAssistantConfig, light: HomeDevice, request: LightRequest | DeviceRequest
    ) -> JsonObject:
        assert config.origin is not None and config.control_key is not None
        failure: Literal["unavailable", "unconfirmed"] = (
            "unavailable" if request.action == "read" else "unconfirmed"
        )
        domain = light.entity_id.split(".", 1)[0]
        route = "light" if domain == "light" else "device"
        try:
            async with asyncio.timeout(4):
                async with httpx.AsyncClient(trust_env=False, follow_redirects=False) as client:
                    response = await client.post(
                        config.origin.rstrip("/") + f"/api/cw2_home/{route}",
                        headers={"X-CW2-Home-Key": config.control_key.get_secret_value()},
                        json={
                            "entity_id": light.entity_id,
                            "action": request.action,
                            "value": (
                                request.mode
                                if isinstance(request, DeviceRequest) and request.action == "mode"
                                else request.value
                            ),
                        },
                    )
                    response.raise_for_status()
                    model = _LightResult if domain == "light" else _DeviceResult
                    parsed = model.model_validate_json(response.content)
        except (TimeoutError, httpx.HTTPError, ValidationError):
            return {"status": failure}
        return parsed.model_dump(exclude_none=True)


class _LightResult(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    status: Literal["verified", "unavailable", "unconfirmed", "unsupported", "not_exposed"]
    state: Literal["on", "off"] | None = None
    brightness: int | None = Field(default=None, ge=1, le=100)
    temperature: int | None = Field(default=None, ge=1000, le=12000)


class _DeviceResult(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    status: Literal[
        "verified", "moving", "accepted", "unavailable", "unconfirmed", "unsupported", "not_exposed"
    ]
    state: (
        Literal[
            "off", "auto", "cool", "heat", "dry", "fan_only", "open", "closed", "opening", "closing"
        ]
        | None
    ) = None
    position: int | None = Field(default=None, ge=0, le=100)
    setpoint: float | None = Field(default=None, ge=16, le=30)
