"""Device grants and current-turn execution for the owner home skill."""

from __future__ import annotations

import asyncio
import logging
import os
import tempfile
import unicodedata
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Literal, Self
from uuid import UUID, uuid4

import httpx
from chatwaifu_protocol.base import JsonObject, JsonValue
from chatwaifu_runtime.home_assistant.catalog import (
    ENTITY_ID,
    HOUSEHOLD,
    CatalogPage,
    EntityPreference,
    HomeEntity,
    merge_legacy,
    service_area,
)
from chatwaifu_runtime.home_assistant.config import (
    HomeAction,
    HomeAssistantConfig,
    HomeDevice,
    LightAction,
)
from chatwaifu_runtime.runtime_skills.adapters import GenerationSkillContext
from chatwaifu_runtime.runtime_skills.errors import SkillExecutionError
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

if TYPE_CHECKING:
    from chatwaifu_runtime.home_assistant.routing import HomePlan, Operation


@dataclass(frozen=True)
class HomeInput:
    text: str
    previous: str | None = None
    previous_id: UUID | None = None
    presented: str = ""
    voice: bool = False


@dataclass(frozen=True)
class HomeExchange:
    turn_id: UUID
    generation_id: UUID
    expires: float
    room: str
    device_group: str
    question: str
    choices: tuple[Operation, ...]
    ask_room: bool
    voice: bool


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
    option: str | None = Field(default=None, min_length=1, max_length=128)
    hold_cool: bool = False

    @model_validator(mode="after")
    def validate_value(self) -> Self:
        value = self.value
        selectors = {"fan_speed", "vertical_swing", "horizontal_swing"}
        buttons = {"dim", "brighten", "cooler", "warmer", "toggle"}
        if self.action in selectors | buttons:
            if (
                self.mode is not None
                or value is not None
                or ((self.option is not None) != (self.action in selectors))
                or (self.hold_cool and self.action != "fan_speed")
            ):
                raise ValueError("家居动作与选项不匹配")
            return self
        if self.option is not None or self.hold_cool:
            raise ValueError("该动作不支持选项")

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
    grants: dict[str, frozenset[HomeAction]] = Field(default_factory=dict, max_length=256)
    preferences: dict[str, EntityPreference] = Field(default_factory=dict, max_length=2048)


class CatalogEdit(BaseModel):
    model_config = ConfigDict(extra="forbid")

    revision: str = Field(max_length=32)
    entity_id: str = Field(pattern=ENTITY_ID, max_length=150)
    preference: EntityPreference | None = None
    granted: frozenset[HomeAction] | None = None


def _normalized(target: str) -> str:
    return unicodedata.normalize("NFKC", target).strip().casefold()


class HomeAssistantLights:
    def __init__(
        self,
        config: HomeAssistantConfig,
        data_dir: Path,
        current_owner_turn: Callable[[GenerationSkillContext], Awaitable[bool]],
        read_turn: Callable[[GenerationSkillContext], Awaitable[HomeInput | None]] | None = None,
    ) -> None:
        self.config = config
        self._path = data_dir / "home-assistant-light-grants.json"
        self._current_owner_turn = current_owner_turn
        self._settings_lock = asyncio.Lock()
        self._read_turn = read_turn
        self._catalog_lock = asyncio.Lock()
        self._catalog_cache: tuple[HomeEntity, ...] | None = None
        self._catalog_checked_at = float("-inf")
        self._exchanges: OrderedDict[UUID, HomeExchange] = OrderedDict()
        self._resolved_generations: OrderedDict[UUID, None] = OrderedDict()

    @property
    def configured(self) -> bool:
        return self.config.origin is not None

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

    async def _discover(self, *, refresh: bool = False) -> tuple[HomeEntity, ...] | None:
        config = self.config
        if config.origin is None or config.control_key is None:
            return None
        clock = asyncio.get_running_loop()
        async with self._catalog_lock:
            if not refresh and clock.time() - self._catalog_checked_at < 60:
                return self._catalog_cache
            cursor = ""
            items: list[HomeEntity] = []
            try:
                async with (
                    asyncio.timeout(3),
                    httpx.AsyncClient(
                        trust_env=False,
                        follow_redirects=False,
                    ) as client,
                ):
                    for _ in range(20):
                        response = await client.get(
                            config.origin.rstrip("/") + "/api/cw2_home/catalog",
                            headers={"X-CW2-Home-Key": config.control_key.get_secret_value()},
                            params={"after": cursor},
                        )
                        response.raise_for_status()
                        page = CatalogPage.model_validate_json(response.content)
                        items.extend(page.items)
                        if page.next_cursor is None:
                            self._catalog_cache = tuple(items)
                            break
                        if page.next_cursor <= cursor:
                            raise ValueError("Invalid HA catalog cursor")
                        cursor = page.next_cursor
                    else:
                        raise ValueError("HA catalog exceeds bounds")
            except (TimeoutError, httpx.HTTPError, ValueError):
                if self._catalog_cache is not None:
                    # Keep familiar names during an outage. Extended operations still
                    # pass through HA's live allowlist, exposure, and state checks.
                    logger.debug("Home Assistant catalog refresh failed")
            self._catalog_checked_at = clock.time()
            return self._catalog_cache

    async def _inventory(
        self,
        *,
        refresh: bool = False,
    ) -> tuple[tuple[HomeEntity, ...], HomeGrants]:
        discovered = await self._discover(refresh=refresh)
        grants = await asyncio.to_thread(self._read_grants)
        return merge_legacy(discovered, self.config.devices), grants

    async def catalog(self, *, refresh: bool = False) -> JsonObject:
        entities, grants = await self._inventory(refresh=refresh)
        items: list[JsonValue] = []
        for entity in entities:
            preference = grants.preferences.get(entity.entity_id, EntityPreference())
            category = preference.category or entity.category
            items.append(
                {
                    "entity_id": entity.entity_id,
                    "group": entity.display_group,
                    "group_name": entity.display_name,
                    "name": preference.name or entity.name,
                    "aliases": list[JsonValue](entity.aliases),
                    "area": service_area(entity, preference) or None,
                    "category": category,
                    "secondary": preference.priority == "secondary"
                    or (preference.priority != "favorite" and category not in HOUSEHOLD),
                    "enabled": entity.enabled,
                    "available": entity.available,
                    "exposed": entity.exposed,
                    "actions": list[JsonValue](entity.capabilities),
                    "connected": list[JsonValue](entity.connected),
                    "granted": list[JsonValue](sorted(grants.grants.get(entity.entity_id, ()))),
                    "options": list[JsonValue](entity.options),
                    "preference": preference.model_dump(mode="json"),
                }
            )
        return {
            "configured": self.configured,
            "discovery_available": self._catalog_cache is not None,
            "voice_enabled": self.config.voice_enabled,
            "assist_enabled": self.config.assist_key is not None,
            "revision": grants.revision,
            "items": items,
        }

    async def edit_catalog(self, requested: CatalogEdit) -> JsonObject:
        if not self.configured:
            raise ValueError("Home Assistant 尚未配置")
        entities, _ = await self._inventory(refresh=requested.granted is not None)
        device = next((item for item in entities if item.entity_id == requested.entity_id), None)
        if device is None or (requested.granted is None and requested.preference is None):
            raise ValueError("设备或动作已变化，请重新载入")
        async with self._settings_lock:
            current = await asyncio.to_thread(self._read_grants)
            if requested.revision != current.revision:
                raise FileExistsError("授权已变化，请重新载入")
            grants = dict(current.grants)
            preferences = dict(current.preferences)
            if requested.granted is not None:
                existing = grants.get(device.entity_id, frozenset())
                if requested.granted - existing - frozenset(device.connected):
                    raise ValueError("请先接入所选动作")
                if requested.granted:
                    grants[device.entity_id] = requested.granted
                else:
                    grants.pop(device.entity_id, None)
            if requested.preference is not None:
                if requested.preference == EntityPreference():
                    preferences.pop(device.entity_id, None)
                else:
                    preferences[device.entity_id] = requested.preference
            await self._persist(
                HomeGrants(revision=uuid4().hex, grants=grants, preferences=preferences)
            )
        return await self.catalog()

    async def _persist(self, value: HomeGrants) -> None:
        save = asyncio.create_task(asyncio.to_thread(self._save_grants, value))
        try:
            await asyncio.shield(save)
        except asyncio.CancelledError:
            await asyncio.gather(save, return_exceptions=True)
            raise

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
            retained = {
                entity: extra
                for entity, actions in current.grants.items()
                if (extra := actions - available.get(entity, frozenset()))
            }
            for entity, actions in requested.grants.items():
                retained[entity] = retained.get(entity, frozenset()) | actions
            await self._persist(
                HomeGrants(
                    revision=uuid4().hex,
                    grants=retained,
                    preferences=current.preferences,
                )
            )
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
        # Even a legacy tool projection must derive writes from the owner's committed words.
        if self._read_turn is not None:
            return await self._resolve_current_turn(context)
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
                    results.append(await self._operate(context, light, request))
            except TimeoutError:
                results.append({"device": light.name, "status": "unconfirmed"})
        return {"devices": results}

    def last_exchange(self, session: UUID) -> HomeExchange | None:
        offer = self._exchanges.get(session)
        if offer and offer.expires < asyncio.get_running_loop().time():
            del self._exchanges[session]
            return None
        return offer

    def may_recognize(self, session: UUID, text: str) -> bool:
        from chatwaifu_runtime.home_assistant.routing import home_cue

        exchange = self.last_exchange(session)
        return self.configured and (home_cue(text) or bool(exchange and exchange.question))

    def _plan(
        self, session: UUID, turn: HomeInput, entities: tuple[HomeEntity, ...], grants: HomeGrants
    ) -> HomePlan | None:
        from chatwaifu_runtime.home_assistant.catalog import normalize
        from chatwaifu_runtime.home_assistant.routing import plan_home, reply_to_offer

        offer = self.last_exchange(session)
        if (
            offer
            and offer.question
            and offer.turn_id == turn.previous_id
            and normalize(turn.presented)
            .rstrip("。?!")
            .endswith(normalize(offer.question).rstrip("。?!"))
        ):
            answer = reply_to_offer(
                turn.text,
                offer.question,
                offer.choices,
                offer.ask_room,
                entities,
                grants,
                turn.previous,
                self.config.devices,
            )
            if answer is not None:
                return answer
        focus = offer if offer and offer.turn_id == turn.previous_id and turn.presented else None
        return plan_home(
            turn.text,
            turn.previous,
            entities,
            grants,
            self.config.devices,
            previous_room=focus.room if focus else "",
            previous_group=focus.device_group if focus else "",
        )

    async def recognizes(self, context: GenerationSkillContext, turn: HomeInput) -> bool:
        if not self.may_recognize(context.session_id, turn.text):
            return False
        from chatwaifu_runtime.home_assistant.routing import home_cue

        offer = self.last_exchange(context.session_id)
        if offer and offer.turn_id not in {turn.previous_id, context.turn_id}:
            self._exchanges.pop(context.session_id, None)
            offer = None
        if not offer and not home_cue(turn.text):
            return False
        entities, grants = await self._inventory()
        matched = self._plan(context.session_id, turn, entities, grants) is not None
        if not matched and offer and offer.turn_id != context.turn_id:
            self._exchanges.pop(context.session_id, None)
        return matched

    async def _resolve_current_turn(self, context: GenerationSkillContext) -> JsonObject:
        from chatwaifu_runtime.home_assistant.routing import Operation, summarize_operation

        assert (
            self._read_turn is not None
            and context.generation_id is not None
            and context.turn_id is not None
        )
        turn = await self._read_turn(context)
        if turn is None:
            raise SkillExecutionError("stale_home_request", "这条家居请求已取消")
        if not self.may_recognize(context.session_id, turn.text):
            return {"reply": "这轮没有可执行的即时家居请求。", "devices": []}
        entities, grants = await self._inventory()
        plan = self._plan(context.session_id, turn, entities, grants)
        if plan is None:
            return {"reply": "这轮没有可执行的即时家居请求。", "devices": []}
        if context.generation_id in self._resolved_generations:
            return {"reply": "这个轮次已处理过家居请求。请以首次回执为准。", "devices": []}
        self._resolved_generations[context.generation_id] = None
        if len(self._resolved_generations) > 1024:
            self._resolved_generations.popitem(last=False)
        results: list[JsonValue] = []
        self._exchanges.pop(context.session_id, None)
        replies: list[str] = [plan.reply] if plan.reply else []
        question, choices = plan.question, plan.choices
        clock = asyncio.get_running_loop()
        deadline = clock.time() + 18
        for operation in plan.operations:
            device, request = operation.entity, operation.request
            if request.action not in device.capabilities:
                result: JsonObject = {"status": "unsupported"}
            elif request.action not in device.connected:
                result = {"status": "not_connected"}
            elif not device.enabled:
                result = {"status": "unavailable"}
            elif device.exposed is False:
                result = {"status": "not_exposed"}
            elif request.action not in grants.grants.get(device.entity_id, frozenset()):
                result = {"status": "not_granted"}
            elif clock.time() >= deadline:
                result = {"status": "not_attempted"}
            else:
                try:
                    async with asyncio.timeout_at(deadline):
                        result = await self._operate(context, device, request)
                except TimeoutError:
                    result = {"status": "unconfirmed"}
            if result.get("status") == "clarify" and request.action == "fan_speed":
                low = next(
                    (option for option in device.options if option.casefold() in {"低", "low"}),
                    None,
                )
                if low:
                    question = f"{operation.label}目前是自动风，要切到低档吗？"
                    choices = (
                        Operation(
                            device,
                            request.model_copy(update={"option": low}),
                            operation.label,
                            operation.area,
                        ),
                    )
                else:
                    replies.append("目前是自动风，未读到可选的低档。")
            else:
                replies.append(summarize_operation(operation, result))
            results.append({**result, "device": operation.label, "action": request.action})
        rooms = {op.area for op in plan.operations if op.area}
        groups = {op.entity.display_group for op in plan.operations}
        room = next(iter(rooms)) if len(rooms) == 1 else ""
        group = next(iter(groups)) if len(groups) == 1 else ""
        if (question or room or group) and await self.authorize(context):
            self._exchanges[context.session_id] = HomeExchange(
                context.turn_id,
                context.generation_id,
                clock.time() + 120,
                room,
                group,
                question,
                choices,
                plan.ask_room,
                turn.voice,
            )
            if len(self._exchanges) > 256:
                self._exchanges.popitem(last=False)
        summary = "".join(replies)
        if plan.companion and not summary:
            summary = "没有取得房间温湿度读数。"
        return {
            "reply": summary + question,
            "summary": summary,
            "question": question,
            "companion": plan.companion,
            "devices": results,
        }

    async def _operate(
        self,
        context: GenerationSkillContext,
        light: HomeDevice | HomeEntity,
        request: DeviceRequest,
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
        config: HomeAssistantConfig,
        light: HomeDevice | HomeEntity,
        request: LightRequest | DeviceRequest,
    ) -> JsonObject:
        assert config.origin is not None and config.control_key is not None
        failure = "connection_unavailable" if request.action == "read" else "unconfirmed"
        domain = light.entity_id.split(".", 1)[0]
        scoped = domain in {"sensor", "binary_sensor", "switch", "select", "button"}
        route = "scoped" if scoped else "light" if domain == "light" else "device"
        value: str | int | None = request.value
        if isinstance(request, DeviceRequest):
            value = request.mode if request.action == "mode" else request.option or request.value
        body: JsonObject = {"entity_id": light.entity_id, "action": request.action, "value": value}
        if scoped and isinstance(request, DeviceRequest):
            body["hold_cool"] = request.hold_cool
        try:
            async with asyncio.timeout(4):
                async with httpx.AsyncClient(trust_env=False, follow_redirects=False) as client:
                    response = await client.post(
                        config.origin.rstrip("/") + f"/api/cw2_home/{route}",
                        headers={"X-CW2-Home-Key": config.control_key.get_secret_value()},
                        json=body,
                    )
                    if response.status_code in {403, 404}:
                        return {"status": "not_connected"}
                    response.raise_for_status()
                    model = (
                        _ScopedResult
                        if scoped
                        else _LightResult
                        if domain == "light"
                        else _DeviceResult
                    )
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


class _ScopedResult(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    status: Literal[
        "verified",
        "accepted",
        "unavailable",
        "unconfirmed",
        "unsupported",
        "not_exposed",
        "clarify",
        "mode_mismatch",
        "mode_changed",
    ]
    reading: float | str | None = None
    unit: str | None = Field(default=None, max_length=128)
    option: str | None = Field(default=None, max_length=128)
