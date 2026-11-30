"""Exercise the owner conversation and scoped HA configuration through the Runtime."""

import json
from collections.abc import AsyncIterator
from typing import cast
from uuid import UUID, uuid4

import httpx
import pytest
from chatwaifu_protocol.base import JsonObject
from chatwaifu_protocol.session import GenerationState
from chatwaifu_runtime.bootstrap.container import RuntimeContainer
from chatwaifu_runtime.config.settings import Settings
from chatwaifu_runtime.conversation.models import GenerationAccepted
from chatwaifu_runtime.home_assistant.config import HomeAssistantConfig
from chatwaifu_runtime.home_assistant.service import HomeAssistantLights
from chatwaifu_runtime.main import create_app
from chatwaifu_runtime.providers.contracts import (
    LlmRequest,
    LlmResponseCompleted,
    LlmStreamEvent,
    LlmTextDelta,
    LlmToolCall,
    LlmToolCallRequested,
)
from chatwaifu_runtime.providers.model_config import ModelRoleConfig
from chatwaifu_runtime.runtime_skills.adapters import GenerationSkillContext
from fastapi.testclient import TestClient


class _LightProvider:
    kind = "demo"
    supports_tool_calling = True

    def __init__(self) -> None:
        self.calls = 0

    async def stream(self, request: LlmRequest) -> AsyncIterator[LlmStreamEvent]:
        tool = next((tool for tool in request.tools if "家庭灯光" in tool.description), None)
        if tool and not request.tool_exchanges:
            self.calls += 1
            yield LlmToolCallRequested(
                LlmToolCall("lights", tool.name, {"action": "off", "target": "所有灯"})
            )
            yield LlmResponseCompleted("tool_calls")
            return
        yield LlmTextDelta("已收到灯光状态。")
        yield LlmResponseCompleted("stop")


def test_home_turn_uses_only_granted_lights_and_scoped_assist(
    runtime_settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = HomeAssistantConfig.model_validate(
        {
            "origin": "http://192.168.1.2:8123",
            "control_key": "a" * 32,
            "assist_key": "b" * 32,
            "lights": [
                {"entity_id": "light.hall", "name": "走廊灯"},
                {"entity_id": "light.bed", "name": "床底灯", "brightness": True},
            ],
        }
    )
    app = create_app(runtime_settings.model_copy(update={"home_assistant": config}))
    container: RuntimeContainer = app.state.container
    provider = _LightProvider()
    actions: list[JsonObject] = []
    client_class = httpx.AsyncClient

    def gateway(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/cw2_home/light"
        assert request.headers["X-CW2-Home-Key"] == "a" * 32
        actions.append(cast(JsonObject, json.loads(request.content)))
        return httpx.Response(200, json={"status": "verified", "state": "off"})

    def mock_client(**kwargs: object) -> httpx.AsyncClient:
        assert kwargs == {"trust_env": False, "follow_redirects": False}
        return client_class(transport=httpx.MockTransport(gateway))

    monkeypatch.setattr("chatwaifu_runtime.home_assistant.service.httpx.AsyncClient", mock_client)

    def create_provider(_: ModelRoleConfig) -> _LightProvider:
        return provider

    monkeypatch.setattr(container.model_configurations, "create_chat_provider", create_provider)
    owner = {"Authorization": f"Bearer {container.capability_token}"}
    assist_headers = {"X-CW2-Assist-Key": "b" * 32}
    with TestClient(app) as client:
        root = "/v1/home-assistant"
        assert client.get(f"{root}/lights", headers=assist_headers).status_code == 401
        assert (
            client.post(f"{root}/assist", headers=owner, json={"text": "关所有灯"}).status_code
            == 401
        )
        assert (
            client.put(
                f"{root}/lights",
                headers=owner,
                json={"revision": "", "grants": {"light.printer": ["off"]}},
            ).status_code
            == 422
        )
        saved = client.put(
            f"{root}/lights",
            headers=owner,
            json={"revision": "", "grants": {"light.hall": ["off"]}},
        )
        assert saved.status_code == 200
        revision = saved.json()["revision"]
        session_id = client.post("/v1/sessions", headers=owner, json={}).json()["session_id"]
        accepted = client.post(
            f"/v1/sessions/{session_id}/turns",
            headers=owner,
            json={"text": "关所有灯"},
        )
        assert accepted.status_code == 202, accepted.text
        assert client.portal is not None
        turn = accepted.json()
        result = client.portal.call(
            container.conversation.wait_for_text_result,
            GenerationAccepted(
                UUID(session_id),
                UUID(turn["turn_id"]),
                UUID(turn["generation_id"]),
                uuid4(),
                GenerationState.RUNNING,
            ),
        )
        assert result == "已收到灯光状态。"
        assert actions == [{"entity_id": "light.hall", "action": "off", "value": None}]

        response = client.post(f"{root}/assist", headers=assist_headers, json={"text": "关所有灯"})
        assert response.status_code == 200, response.text
        assert actions == [{"entity_id": "light.hall", "action": "off", "value": None}] * 2

        assert (
            client.put(
                f"{root}/lights", headers=owner, json={"revision": revision, "grants": {}}
            ).status_code
            == 200
        )
        conversation_id = response.json()["conversation_id"]
        followup = client.post(
            f"{root}/assist",
            headers=assist_headers,
            json={"text": "再关一次", "conversation_id": conversation_id},
        )
        assert followup.status_code == 200, followup.text
        assert followup.json()["conversation_id"] == conversation_id
        assert len(actions) == 2
        assert provider.calls == 3


@pytest.mark.asyncio
async def test_failed_write_remains_unconfirmed_without_transport_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from chatwaifu_runtime.home_assistant.service import LightRequest

    config = HomeAssistantConfig.model_validate(
        {
            "origin": "http://192.168.1.2",
            "control_key": "a" * 32,
            "lights": [{"entity_id": "light.hall", "name": "走廊灯"}],
        }
    )
    attempts = 0
    client_class = httpx.AsyncClient

    def unavailable(_: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        raise httpx.ReadTimeout("connection lost after send")

    def mock_client(**kwargs: object) -> httpx.AsyncClient:
        assert kwargs == {"trust_env": False, "follow_redirects": False}
        return client_class(transport=httpx.MockTransport(unavailable))

    monkeypatch.setattr("chatwaifu_runtime.home_assistant.service.httpx.AsyncClient", mock_client)
    result = await HomeAssistantLights._request(  # pyright: ignore[reportPrivateUsage]
        config, config.lights[0], LightRequest(target="走廊灯", action="off")
    )
    assert result == {"status": "unconfirmed"}
    assert attempts == 1


@pytest.mark.asyncio
async def test_voice_home_authority_requires_committed_current_turn(
    runtime_settings: Settings,
) -> None:
    config = HomeAssistantConfig.model_validate(
        {
            "origin": "http://192.168.1.2",
            "control_key": "a" * 32,
            "voice_enabled": True,
            "lights": [{"entity_id": "light.hall", "name": "走廊灯"}],
        }
    )
    runtime = RuntimeContainer(runtime_settings.model_copy(update={"home_assistant": config}))
    await runtime.start()
    try:
        session = await runtime.sessions.create_session("default")
        context = GenerationSkillContext(session.session_id, uuid4(), uuid4(), "agent")
        assert context.turn_id is not None and context.generation_id is not None
        await runtime.conversation.begin_realtime_generation(
            session_id=session.session_id,
            turn_id=context.turn_id,
            generation_id=context.generation_id,
            audio_stream_id=uuid4(),
        )
        assert not await runtime.home_lights.authorize(context)
        await runtime.conversation.commit_realtime_user_transcript(
            session_id=session.session_id,
            turn_id=context.turn_id,
            generation_id=context.generation_id,
            text="关闭走廊灯",
        )
        assert await runtime.home_lights.authorize(context)
        await runtime.conversation.cancel(session.session_id)
        assert not await runtime.home_lights.authorize(context)
    finally:
        await runtime.stop()


def test_assist_reads_an_authorized_climate_without_model_tool_selection(
    runtime_settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = HomeAssistantConfig.model_validate(
        {
            "origin": "http://192.168.1.2:8123",
            "control_key": "a" * 32,
            "assist_key": "b" * 32,
            "climates": [{"entity_id": "climate.room", "name": "卧室空调", "aliases": ["空调"]}],
        }
    )
    app = create_app(runtime_settings.model_copy(update={"home_assistant": config}))
    container: RuntimeContainer = app.state.container
    client_type = httpx.AsyncClient
    requests: list[object] = []

    def gateway(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/cw2_home/device"
        requests.append(json.loads(request.content))
        return httpx.Response(200, json={"state": "cool", "setpoint": 24, "status": "verified"})

    def mock_client(**_kwargs: object) -> httpx.AsyncClient:
        return client_type(transport=httpx.MockTransport(gateway))

    monkeypatch.setattr("chatwaifu_runtime.home_assistant.service.httpx.AsyncClient", mock_client)
    with TestClient(app) as client:
        root = "/v1/home-assistant"
        owner = {"Authorization": f"Bearer {container.capability_token}"}
        assist = {"X-CW2-Assist-Key": "b" * 32}
        denied = client.post(
            f"{root}/assist", headers=assist, json={"text": "卧室空调现在设定多少度？"}
        )
        assert denied.status_code == 200
        assert requests == []
        saved = client.put(
            f"{root}/lights",
            headers=owner,
            json={"revision": "", "grants": {"climate.room": ["read"]}},
        )
        assert saved.status_code == 200
        read = client.post(f"{root}/assist", headers=assist, json={"text": "空调温度现在多少度？"})
        assert read.json()["text"] == "卧室空调制冷，设定温度24度。"
        assert requests == [{"entity_id": "climate.room", "action": "read", "value": None}]
