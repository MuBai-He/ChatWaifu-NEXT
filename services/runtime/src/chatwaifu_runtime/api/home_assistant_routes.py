"""Owner settings and a separately authenticated Home Assistant conversation endpoint."""

import asyncio
import hmac
from uuid import UUID, uuid4

from chatwaifu_protocol.base import JsonObject
from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

from chatwaifu_runtime.bootstrap.container import RuntimeContainer
from chatwaifu_runtime.conversation.models import ConversationTurnOptions
from chatwaifu_runtime.home_assistant.service import CatalogEdit, HomeGrants
from chatwaifu_runtime.runtime_skills.errors import SkillExecutionError

router = APIRouter(prefix="/v1/home-assistant", tags=["home-assistant"])
_ASSIST_OPTIONS = ConversationTurnOptions(
    origin="home_assistant",
    output_modes=frozenset({"text"}),
    allowed_skill_ids=frozenset({"home.light"}),
    contextual_skill_ids=frozenset({"home.light"}),
)


class AssistRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    text: str = Field(min_length=1, max_length=2000)
    conversation_id: str | None = Field(default=None, max_length=100)


class AssistResponse(BaseModel):
    text: str
    conversation_id: str
    continue_conversation: bool


def _runtime(request: Request) -> RuntimeContainer:
    container: RuntimeContainer = request.app.state.container
    return container


@router.get("/lights")
async def get_lights(request: Request) -> JsonObject:
    try:
        return await _runtime(request).home_lights.snapshot()
    except SkillExecutionError:
        raise HTTPException(503, "家居授权暂不可用") from None


@router.put("/lights")
async def save_lights(request: Request, body: HomeGrants) -> JsonObject:
    try:
        return await _runtime(request).home_lights.save(body)
    except ValueError as error:
        raise HTTPException(422, str(error)) from None
    except FileExistsError as error:
        raise HTTPException(409, str(error)) from None
    except (OSError, SkillExecutionError):
        raise HTTPException(503, "家居授权保存失败") from None


def _catalog_channels(container: RuntimeContainer, catalog: JsonObject) -> JsonObject:
    voice = container.realtime_configuration.current_snapshot()
    return {
        **catalog,
        "live_enabled": (
            container.settings.home_assistant.voice_enabled
            and voice.cloud_tools_enabled
            and voice.live_egress_consent
            and voice.api_key_configured
        ),
    }


@router.get("/catalog")
async def home_catalog(request: Request) -> JsonObject:
    try:
        container = _runtime(request)
        return _catalog_channels(container, await container.home_lights.catalog(refresh=True))
    except SkillExecutionError:
        raise HTTPException(503, "智能家居目录暂不可用") from None


@router.patch("/catalog")
async def edit_home_catalog(request: Request, body: CatalogEdit) -> JsonObject:
    try:
        container = _runtime(request)
        return _catalog_channels(container, await container.home_lights.edit_catalog(body))
    except ValueError as error:
        raise HTTPException(422, str(error)) from None
    except FileExistsError as error:
        raise HTTPException(409, str(error)) from None
    except (OSError, SkillExecutionError):
        raise HTTPException(503, "家居设置保存失败") from None


def _conversation_id(key: str, session_id: UUID) -> str:
    digest = hmac.digest(key.encode(), b"cw2-ha-session:" + session_id.bytes, "sha256")
    return f"{session_id.hex}.{digest.hex()}"


@router.post("/assist", response_model=AssistResponse)
async def assist(request: Request, body: AssistRequest) -> AssistResponse:
    container = _runtime(request)
    config = container.settings.home_assistant
    secret = config.assist_key
    if secret is None or not container.home_lights.configured:
        raise HTTPException(404, "HA Assist 尚未配置")
    key = secret.get_secret_value()
    supplied = request.headers.get("x-cw2-assist-key", "")
    if not supplied.isascii() or not hmac.compare_digest(supplied, key):
        raise HTTPException(401, "HA Assist 连接未授权")
    if container.characters.get(config.assist_character_id) is None:
        raise HTTPException(503, "HA Assist 角色不可用")
    if body.conversation_id is None:
        session_id = (
            await container.sessions.create_session(config.assist_character_id)
        ).session_id
    else:
        try:
            session_id = UUID(hex=body.conversation_id.partition(".")[0])
        except ValueError:
            raise HTTPException(404, "HA 会话不存在") from None
        if not body.conversation_id.isascii() or not hmac.compare_digest(
            body.conversation_id, _conversation_id(key, session_id)
        ):
            raise HTTPException(404, "HA 会话不存在")
    generation_id = uuid4()
    try:
        async with asyncio.timeout(24):
            accepted = await container.conversation.submit_text(
                session_id, body.text, options=_ASSIST_OPTIONS, generation_id=generation_id
            )
            text = await container.conversation.wait_for_text_result(accepted)
    except (TimeoutError, asyncio.CancelledError) as error:
        await container.conversation.cancel(
            session_id, "ha_assist_disconnected", expected_generation_id=generation_id
        )
        if isinstance(error, asyncio.CancelledError):
            raise
        raise HTTPException(504, "回应超时。如果发出了设备指令，请先查状态。") from None
    except (KeyError, RuntimeError, ValueError):
        raise HTTPException(409, "HA 会话暂不可用") from None
    if not text:
        raise HTTPException(409, "这轮对话未完成")
    return AssistResponse(
        text=text,
        conversation_id=_conversation_id(key, session_id),
        continue_conversation=text.rstrip().endswith(("？", "?")),
    )
