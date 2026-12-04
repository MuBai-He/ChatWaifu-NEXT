"""Exercise the owner conversation and scoped HA configuration through the Runtime."""

import asyncio
import json
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import cast
from uuid import UUID, uuid4

import httpx
import pytest
from chatwaifu_protocol.base import JsonObject
from chatwaifu_protocol.commands import PlaybackAckCommand, PlaybackAckPayload
from chatwaifu_protocol.session import GenerationState
from chatwaifu_protocol.skills import SkillInvocation
from chatwaifu_runtime.bootstrap.container import RuntimeContainer
from chatwaifu_runtime.config.settings import Settings
from chatwaifu_runtime.conversation.models import GenerationAccepted
from chatwaifu_runtime.home_assistant.catalog import CatalogPage
from chatwaifu_runtime.home_assistant.config import HomeAssistantConfig
from chatwaifu_runtime.home_assistant.service import CatalogEdit, HomeAssistantLights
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
        self.requests: list[int] = []
        self.last_request: LlmRequest | None = None

    async def stream(self, request: LlmRequest) -> AsyncIterator[LlmStreamEvent]:
        self.last_request = request
        self.requests.append(len(request.tools))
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


def test_ha_numeric_alias_metadata_does_not_hide_entire_catalog_page() -> None:
    page = CatalogPage.model_validate_json(
        json.dumps(
            {
                "items": [
                    {
                        "entity_id": "sensor.room_temperature",
                        "name": "房间温度",
                        "aliases": [172393221, "室温", ""],
                        "area_aliases": [9833, "卧室"],
                    }
                ],
                "next_cursor": "sensor.room_temperature",
            }
        )
    )

    assert page.items[0].aliases == ("室温",)
    assert page.items[0].area_aliases == ("卧室",)
    assert page.next_cursor == "sensor.room_temperature"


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
        if request.url.path == "/api/cw2_home/catalog":
            return httpx.Response(404)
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
        assert result == "走廊灯已关闭。床底灯，这个动作尚未授权。"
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
        assert provider.calls == 0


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
        if request.url.path == "/api/cw2_home/catalog":
            return httpx.Response(404)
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


_HA_UPWARD = "健康气流\N{FULLWIDTH LEFT PARENTHESIS}上吹\N{FULLWIDTH RIGHT PARENTHESIS}"


def _ha_inventory() -> list[dict[str, object]]:
    def entity(entity_id: str, name: str, **extra: object) -> dict[str, object]:
        return {
            "entity_id": entity_id,
            "name": name,
            "area": "卧室",
            "enabled": True,
            "available": True,
            "exposed": True,
            "ha_actions": ["read"],
            **extra,
        }

    ac: dict[str, object] = {"device_id": "ac", "device_name": "空调"}
    bar: dict[str, object] = {"device_id": "bar", "device_name": "屏幕挂灯"}
    return [
        entity(
            "climate.room",
            "Climate",
            **ac,
            ha_actions=["read", "off", "mode", "on", "setpoint"],
            connected=["read", "off", "mode", "on", "setpoint"],
        ),
        entity(
            "climate.study",
            "书房空调",
            device_id="study_ac",
            device_name="空调",
            area="书房",
            ha_actions=["read"],
            connected=["read"],
        ),
        entity(
            "select.ac_fan",
            "风速",
            **ac,
            ha_actions=["read", "fan_speed"],
            options=["高", "中", "低", "自动"],
            connected=["fan_speed"],
        ),
        entity(
            "select.ac_vertical",
            "上下摆风",
            **ac,
            ha_actions=["read", "vertical_swing"],
            options=["上下摆位置一", _HA_UPWARD, "上下摆自动"],
            connected=["vertical_swing"],
        ),
        entity(
            "button.lightbar_dimmer",
            "Lightbar Dimmer",
            **bar,
            ha_actions=["dim"],
            connected=["dim"],
        ),
        entity(
            "sensor.sht41_temperature", "卧室温度", device_class="temperature", connected=["read"]
        ),
        entity("sensor.sht41_humidity", "卧室湿度", device_class="humidity", connected=["read"]),
        entity(
            "light.main", "主灯", ha_actions=["read", "on", "off"], connected=["read", "on", "off"]
        ),
        entity(
            "light.hall",
            "走廊灯",
            ha_actions=["read", "on", "off"],
            connected=["read", "on", "off"],
        ),
        entity(
            "light.window",
            "窗边氛围灯",
            ha_actions=["read", "on", "off", "brightness", "temperature"],
            connected=["read", "on", "off", "brightness", "temperature"],
        ),
        entity(
            "light.bed",
            "床底灯",
            ha_actions=["read", "on", "off", "brightness", "temperature"],
            connected=["read", "on", "off", "brightness", "temperature"],
        ),
        entity("light.strip", "灯带 2", ha_actions=["read", "on", "off"]),
        entity("light.locked", "另一盏灯", ha_actions=["read", "off"], connected=["off"]),
        entity("light.indicator", "按键指示灯", entity_category="config", ha_actions=["off"]),
        entity(
            "light.chamber", "打印仓灯", device_name="拓竹 A1", area="打印机", ha_actions=["off"]
        ),
        entity(
            "sensor.printer_remaining_time",
            "剩余时间",
            area="打印机",
            device_id="printer",
            device_name="拓竹 A1",
            platform="bambu_lab",
            connected=["read"],
        ),
        entity(
            "sensor.ubuntu_cpu_load",
            "CPU 负载",
            area=None,
            device_id="server",
            device_name="Ubuntu Server",
            platform="glances",
            connected=["read"],
        ),
        entity(
            "cover.curtain",
            "窗帘",
            ha_actions=["read", "open", "close", "stop", "position"],
            connected=["read", "open", "close", "stop", "position"],
        ),
    ]


def test_owner_voice_inventory_and_confirmed_receipts(
    runtime_settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = HomeAssistantConfig.model_validate(
        {
            "origin": "http://192.168.1.2:8123",
            "control_key": "a" * 32,
            "voice_enabled": True,
            "lights": [
                {"entity_id": "light.main", "name": "主灯"},
                {"entity_id": "light.hall", "name": "走廊灯"},
                {
                    "entity_id": "light.window",
                    "name": "窗边氛围灯",
                    "brightness": True,
                    "temperature": True,
                },
                {
                    "entity_id": "light.bed",
                    "name": "床底灯",
                    "brightness": True,
                    "temperature": True,
                },
            ],
            "climates": [{"entity_id": "climate.room", "name": "卧室空调", "aliases": ["空调"]}],
            "covers": [{"entity_id": "cover.curtain", "name": "窗帘"}],
        }
    )
    app = create_app(runtime_settings.model_copy(update={"home_assistant": config}))
    runtime: RuntimeContainer = app.state.container
    client_type = httpx.AsyncClient
    calls: list[tuple[str, str, object]] = []
    inventory = _ha_inventory()
    extended_connected = False
    automatic_fan = False
    base_grants = {
        "light.main": ["read", "on", "off"],
        "light.hall": ["read", "on", "off"],
        "light.window": ["read", "on", "off", "brightness", "temperature"],
        "light.bed": ["read", "on", "off", "brightness", "temperature"],
        "climate.room": ["read", "on", "off", "mode", "setpoint"],
        "cover.curtain": ["read", "open", "close", "stop", "position"],
    }

    def ha(request: httpx.Request) -> httpx.Response:
        assert request.headers["X-CW2-Home-Key"] == "a" * 32
        if request.url.path.endswith("/catalog"):
            entries = [
                item
                if extended_connected or item["entity_id"] in base_grants
                else {**item, "connected": list[str]()}
                for item in inventory
            ]
            if not request.url.params.get("after"):
                return httpx.Response(200, json={"items": entries[:7], "next_cursor": "page2"})
            return httpx.Response(200, json={"items": entries[7:], "next_cursor": None})
        operation = json.loads(request.content)
        entity, action, value = (operation[k] for k in ("entity_id", "action", "value"))
        calls.append((entity, action, value))
        if automatic_fan and action == "fan_speed" and value == "lower":
            return httpx.Response(200, json={"status": "clarify"})
        result = {
            "sensor.sht41_temperature": {"reading": 23.76, "unit": "°C"},
            "sensor.sht41_humidity": {"reading": 63.41, "unit": "%"},
            "sensor.printer_remaining_time": {"reading": 0.75, "unit": "h"},
            "sensor.ubuntu_cpu_load": {"reading": 1.34},
            "climate.room": {"state": "cool", "setpoint": 25},
            "light.main": {"state": "off"},
            "light.window": {"state": "off"},
            "light.bed": {"state": "off"},
            "cover.curtain": {"state": "opening", "status": "moving"},
            "button.lightbar_dimmer": {"status": "accepted"},
            "select.ac_fan": {"option": "低" if value == "lower" else value},
            "select.ac_vertical": {"option": value},
        }[entity]
        if action == "fan_speed" and operation["hold_cool"]:
            assert entity == "select.ac_fan" and value == "lower"
        return httpx.Response(200, json={"status": "verified", **result})

    def http_client(**_: object) -> httpx.AsyncClient:
        return client_type(transport=httpx.MockTransport(ha))

    monkeypatch.setattr("chatwaifu_runtime.home_assistant.service.httpx.AsyncClient", http_client)
    owner = {"Authorization": f"Bearer {runtime.capability_token}"}
    provider = _LightProvider()

    def create_provider(_: ModelRoleConfig) -> _LightProvider:
        return provider

    monkeypatch.setattr(runtime.model_configurations, "create_chat_provider", create_provider)

    async def voice(session: UUID, text: str) -> str | None:
        accepted = await runtime.conversation.submit_voice_transcript(
            session,
            text,
            turn_id=uuid4(),
            generation_id=uuid4(),
        )
        return await runtime.conversation.wait_for_text_result(accepted)

    with TestClient(app, headers=owner) as client:
        root = "/v1/home-assistant"
        catalog = client.get(f"{root}/catalog").json()
        assert len(catalog["items"]) == len(inventory)
        assert catalog["discovery_available"]
        assert all(not item["granted"] for item in catalog["items"])
        revision = catalog["revision"]
        response = client.put(
            f"{root}/lights",
            json={
                "revision": revision,
                "grants": base_grants,
            },
        )
        assert response.status_code == 200
        revision = response.json()["revision"]
        assert client.portal is not None
        session = UUID(client.post("/v1/sessions", json={}).json()["session_id"])

        live_session = UUID(client.post("/v1/sessions", json={}).json()["session_id"])

        async def live_receipt(text: str) -> str:
            turn_id, generation_id = uuid4(), uuid4()
            await runtime.conversation.begin_realtime_generation(
                session_id=live_session,
                turn_id=turn_id,
                generation_id=generation_id,
                audio_stream_id=uuid4(),
                backend_kind="openai_live",
            )
            await runtime.conversation.commit_realtime_user_transcript(
                session_id=live_session, turn_id=turn_id, generation_id=generation_id, text=text
            )
            run = await runtime.runtime_skills.invoke(
                live_session,
                SkillInvocation(skill_id="home.light", capability="resolve", arguments={}),
                principal="character_agent",
                origin="agent",
                turn_id=turn_id,
                generation_id=generation_id,
                provider_tool_call_id=f"live-{generation_id}",
            )
            done = await runtime.runtime_skills.wait_for_terminal(run.skill_run_id)
            assert done.result is not None and isinstance(done.result.data, dict)
            reply = str(done.result.data["reply"])
            await runtime.conversation.complete_realtime_generation(
                session_id=live_session, turn_id=turn_id, generation_id=generation_id, text=reply
            )
            return reply

        def say(text: str, expected: str, expected_calls: list[tuple[str, str, object]]) -> str:
            assert client.portal is not None
            calls.clear()
            before = len(provider.requests)
            answer = client.portal.call(voice, session, text)
            schemas = provider.requests[before:]
            assert schemas == []
            assert answer and expected in answer, (text, answer)
            assert calls == expected_calls
            calls.clear()
            live_answer = client.portal.call(live_receipt, text)
            assert live_answer == answer and calls == expected_calls
            print(
                json.dumps(
                    {
                        "turn": text,
                        "cascade_model_tools": 0,
                        "live_home_receipt": live_answer,
                        "operations": calls,
                        "clarified": answer.endswith("？"),
                        "reply": answer,
                    },
                    ensure_ascii=False,
                )
            )
            return answer

        say("卧室现在多少度？湿度呢？", "尚未接入", [])
        extended_connected = True
        assert client.get(f"{root}/catalog").status_code == 200
        say("卧室现在多少度？湿度呢？", "尚未授权", [])
        assert (
            client.patch(
                f"{root}/catalog",
                json={
                    "entity_id": "light.strip",
                    "revision": revision,
                    "granted": ["off"],
                },
            ).status_code
            == 422
        )
        for entity_id, grant in [
            ("sensor.sht41_temperature", "read"),
            ("sensor.sht41_humidity", "read"),
            ("select.ac_fan", "fan_speed"),
            ("select.ac_vertical", "vertical_swing"),
            ("button.lightbar_dimmer", "dim"),
            ("sensor.printer_remaining_time", "read"),
            ("sensor.ubuntu_cpu_load", "read"),
        ]:
            response = client.patch(
                f"{root}/catalog",
                json={
                    "entity_id": entity_id,
                    "revision": revision,
                    "granted": [grant],
                },
            )
            assert response.status_code == 200, response.text
            revision = response.json()["revision"]
        # Saving from an old client may revoke legacy actions; newer grants remain.
        response = client.put(
            f"{root}/lights",
            json={
                "revision": revision,
                "grants": base_grants,
            },
        )
        assert response.status_code == 200
        revision = response.json()["revision"]
        response = client.patch(
            f"{root}/catalog",
            json={
                "entity_id": "sensor.ubuntu_cpu_load",
                "revision": revision,
                "preference": {"name": "Ubuntu 负载", "priority": "favorite"},
            },
        )
        assert response.status_code == 200
        assert (
            client.patch(
                f"{root}/catalog",
                json={
                    "entity_id": "light.strip",
                    "revision": revision,
                    "preference": {"priority": "favorite"},
                },
            ).status_code
            == 409
        )
        assert "63.41%" in say(
            "卧室现在多少度？湿度呢？",
            "23.76",
            [
                ("sensor.sht41_temperature", "read", None),
                ("sensor.sht41_humidity", "read", None),
            ],
        )
        say("那空调设的是多少度？", "设定温度25度", [("climate.room", "read", None)])
        say("把卧室空调风速调低，保持制冷。", "保持制冷", [("select.ac_fan", "fan_speed", "lower")])
        say("能不能固定向上吹？", _HA_UPWARD, [])
        say(
            "把卧室空调固定向上吹。",
            f"回读为「{_HA_UPWARD}」",
            [("select.ac_vertical", "vertical_swing", _HA_UPWARD)],
        )
        say(
            "把屏幕挂灯调暗一点。",
            "设备没有回报调节结果",
            [("button.lightbar_dimmer", "dim", None)],
        )
        say("现在亮度是多少？", "读不到当前亮度百分比", [])
        say(
            "关卧室的灯。",
            "另一盏灯，这个动作尚未授权",
            [
                ("light.main", "off", None),
                ("light.window", "off", None),
                ("light.bed", "off", None),
            ],
        )
        say("關握式的燈", "没找到", [])
        say(
            "關臥室的燈",
            "尚未授权",
            [
                ("light.main", "off", None),
                ("light.window", "off", None),
                ("light.bed", "off", None),
            ],
        )
        say("拓竹还有多久打完？", "0.75h", [("sensor.printer_remaining_time", "read", None)])
        say("Ubuntu 服务器现在负载怎么样？", "1.34", [("sensor.ubuntu_cpu_load", "read", None)])
        say("关灯。", "哪一个", [])
        say("把窗帘打开一半。", "正在打开", [("cover.curtain", "position", 50)])
        say("半小时后替我关空调。", "没有安排", [])
        assert provider.calls == 0

        async def chat(text: str) -> str:
            accepted = await runtime.conversation.submit_text(session, text)
            return await runtime.conversation.wait_for_text_result(accepted) or ""

        def speak(text: str) -> str:
            assert client.portal
            calls.clear()
            return client.portal.call(chat, text)

        assert "哪个房间" in speak("宁宁，我有点热。") and not calls
        assert "风调小一点吗" in speak("卧室")
        assert calls == [
            ("sensor.sht41_temperature", "read", None),
            ("sensor.sht41_humidity", "read", None),
        ]
        assert provider.last_request and not provider.last_request.tools
        assert "23.76" in str(provider.last_request.context) and "63.41" in str(
            provider.last_request.context
        )
        assert "低" in speak("好，调小一点。") and calls == [
            ("select.ac_fan", "fan_speed", "lower")
        ]
        speak("好，调小一点。")
        assert not calls
        assert "设定温度" in speak("卧室空调设定多少度？")
        assert "风调小一点吗" in speak("我有点热")
        assert "先不动" in speak("先别动") and not calls
        speak("好")
        assert not calls
        assert "哪个" in speak("关灯").replace("哪一个", "哪个")
        speak("第二个")
        assert calls == [("light.hall", "off", None)]
        assert "哪个房间" in speak("我在月球基地，我有点热") and not calls
        assert "风调小一点吗" in speak("卧室")
        assert "63.41%" in speak("房间湿度呢？") and calls == [
            ("sensor.sht41_humidity", "read", None)
        ]
        assert "切到" in speak("能不能固定向上吹？")
        speak("今天工作有点上火")
        assert not calls
        speak("就那个")
        assert not calls
        assert "切到" in speak("能不能固定向上吹？")
        speak("好")
        assert calls == [("select.ac_vertical", "vertical_swing", _HA_UPWARD)]

        automatic_fan = True
        assert "自动风，要切到低档吗" in speak("把卧室空调的风调小一点")
        assert "低" in speak("好") and calls == [("select.ac_fan", "fan_speed", "低")]
        assert "自动风" in speak("把卧室空调的风调小一点")
        revision = client.get(f"{root}/catalog").json()["revision"]
        assert (
            client.patch(
                f"{root}/catalog",
                json={"revision": revision, "entity_id": "select.ac_fan", "granted": []},
            ).status_code
            == 200
        )
        assert "尚未授权" in speak("好") and not calls
        assert "切到" in speak("能不能固定向上吹？")

        async def expire() -> None:
            loop = asyncio.get_running_loop()
            later = loop.time() + 121
            with monkeypatch.context() as patch:
                patch.setattr(loop, "time", lambda: later)
                assert runtime.home_lights.last_exchange(session) is None

        client.portal.call(expire)
        speak("就那个")
        assert not calls

        async def accept_spoken_offer(ack: bool) -> None:
            accepted = await runtime.conversation.submit_voice_transcript(
                session, "能不能固定向上吹？", turn_id=uuid4(), generation_id=uuid4()
            )
            assert await runtime.conversation.wait_for_text_result(accepted)
            if ack:
                segments = await runtime.playback.get_generation_segments(accepted.generation_id)
                assert segments
                for segment in segments:
                    duration = int(str(segment["duration_ms"]))
                    await runtime.playback.acknowledge(
                        PlaybackAckCommand(
                            command_id=uuid4(),
                            session_id=session,
                            generation_id=accepted.generation_id,
                            issued_at=datetime.now(UTC),
                            issuer="web-client",
                            payload=PlaybackAckPayload(
                                stream_id=UUID(str(segment["stream_id"])),
                                segment_id=UUID(str(segment["segment_id"])),
                                phase="stopped",
                                reason="ended",
                                played_pts_ms=duration,
                                buffered_ms=duration,
                                client_clock_ms=duration,
                                transport="webrtc",
                            ),
                        )
                    )
            calls.clear()
            await voice(session, "好")
            assert calls == ([("select.ac_vertical", "vertical_swing", _HA_UPWARD)] if ack else [])

        client.portal.call(accept_spoken_offer, False)
        client.portal.call(accept_spoken_offer, True)

        async def live() -> tuple[str, str]:
            turn_id, generation_id = uuid4(), uuid4()
            await runtime.conversation.begin_realtime_generation(
                session_id=session,
                turn_id=turn_id,
                generation_id=generation_id,
                audio_stream_id=uuid4(),
                backend_kind="openai_live",
            )
            await runtime.conversation.commit_realtime_user_transcript(
                session_id=session,
                turn_id=turn_id,
                generation_id=generation_id,
                text="把屏幕挂灯调暗一点。",
            )
            try:
                results: list[str] = []
                for call_id in ("live-home-first", "live-home-repeat"):
                    run = await runtime.runtime_skills.invoke(
                        session,
                        SkillInvocation(skill_id="home.light", capability="resolve", arguments={}),
                        principal="character_agent",
                        origin="agent",
                        turn_id=turn_id,
                        generation_id=generation_id,
                        provider_tool_call_id=call_id,
                    )
                    done = await runtime.runtime_skills.wait_for_terminal(run.skill_run_id)
                    assert done.result is not None and isinstance(done.result.data, dict)
                    results.append(str(done.result.data["reply"]))
                return results[0], results[1]
            finally:
                await runtime.conversation.cancel(session, "fixture_live_end")

        calls.clear()
        first, repeated = client.portal.call(live)
        assert "已发送" in first and "已处理过" in repeated
        assert calls == [("button.lightbar_dimmer", "dim", None)]


@pytest.mark.parametrize(
    "case",
    [
        "primary",
        "slow_primary",
        "invalid_opening",
        "offline",
        "slow_opening",
        "interrupt",
        "interrupt_after_opening",
    ],
)
async def test_voice_comfort_speaks_during_authorized_read(
    runtime_settings: Settings, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    config = HomeAssistantConfig.model_validate(
        {"origin": "http://192.168.1.2", "control_key": "a" * 32, "voice_enabled": True}
    )
    runtime = RuntimeContainer(runtime_settings.model_copy(update={"home_assistant": config}))
    reading, release_read, read_cancelled = asyncio.Event(), asyncio.Event(), asyncio.Event()
    choosing, release_choice, choice_finished = asyncio.Event(), asyncio.Event(), asyncio.Event()
    primary_finished = asyncio.Event()
    actions: list[tuple[str, str]] = []
    client_type = httpx.AsyncClient

    async def ha(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, json={"items": _ha_inventory(), "next_cursor": None})
        body = json.loads(request.content)
        actions.append((body["entity_id"], body["action"]))
        reading.set()
        try:
            await release_read.wait()
        except asyncio.CancelledError:
            read_cancelled.set()
            raise
        if case == "offline":
            return httpx.Response(200, json={"status": "unavailable"})
        temp = body["entity_id"] == "sensor.sht41_temperature"
        return httpx.Response(
            200,
            json={
                "status": "verified",
                "reading": 23.76 if temp else 63.41,
                "unit": "°C" if temp else "%",
            },
        )

    def client(**_: object) -> httpx.AsyncClient:
        return client_type(transport=httpx.MockTransport(ha))

    class Opening(_LightProvider):
        async def stream(self, request: LlmRequest) -> AsyncIterator[LlmStreamEvent]:
            assert not request.tools and not request.history and not request.context
            assert "卧室" not in request.user_text and "温度" not in request.user_text
            choosing.set()
            try:
                await release_choice.wait()
                yield LlmTextDelta("已打开空调" if case == "invalid_opening" else "B")
                yield LlmResponseCompleted("stop")
            finally:
                choice_finished.set()

    class Primary(_LightProvider):
        async def stream(self, request: LlmRequest) -> AsyncIterator[LlmStreamEvent]:
            assert not request.tools
            try:
                if case == "offline":
                    assert "unavailable" in str(request.context) and "23.76" not in str(
                        request.context
                    )
                    raise ConnectionError("main model unavailable")
                assert "23.76" in str(request.context)
                if case == "slow_primary":
                    yield LlmTextDelta("让我")
                    await asyncio.Future[None]()
                yield LlmTextDelta("卧室实测23.76度，湿度63.41%。")
                yield LlmResponseCompleted("stop")
            finally:
                primary_finished.set()

    def primary(_: ModelRoleConfig) -> Primary:
        return Primary()

    def opening(_: ModelRoleConfig) -> Opening:
        return Opening()

    monkeypatch.setattr("chatwaifu_runtime.home_assistant.service.httpx.AsyncClient", client)
    monkeypatch.setattr(runtime.model_configurations, "create_chat_provider", primary)
    monkeypatch.setattr(runtime.model_configurations, "voice_ack_provider", opening)
    if case == "slow_opening":
        monkeypatch.setattr("chatwaifu_runtime.conversation.comfort._ACK_TIMEOUT_SECONDS", 0.05)
    if case == "slow_primary":
        monkeypatch.setattr("chatwaifu_runtime.conversation.comfort._FACT_GRACE_SECONDS", 0.03)
    await runtime.start()
    try:
        catalog = await runtime.home_lights.catalog()
        for entity in ("sensor.sht41_temperature", "sensor.sht41_humidity"):
            catalog = await runtime.home_lights.edit_catalog(
                CatalogEdit(
                    revision=str(catalog["revision"]), entity_id=entity, granted=frozenset({"read"})
                )
            )
        session = (await runtime.sessions.create_session("default")).session_id
        stream = runtime.audio_streams.subscribe(session)
        accepted = await runtime.conversation.submit_voice_transcript(
            session, "我在卧室，我感觉有点热。", turn_id=uuid4(), generation_id=uuid4()
        )
        async with asyncio.timeout(6):
            await choosing.wait()
            await reading.wait()
            if case == "interrupt":
                await runtime.conversation.cancel(session, "voice_interrupt")
                await choice_finished.wait()
                await read_cancelled.wait()
                assert not await runtime.playback.get_generation_segments(accepted.generation_id)
                assert not primary_finished.is_set()
                return
            if case != "slow_opening":
                release_choice.set()
            first = await stream.receive()
            assert first.phase == "started" and first.segment_index == 0
            assert first.text in {"嗯，热着确实不舒服。", "有点热呀。"}
            assert not primary_finished.is_set()
            if case == "interrupt_after_opening":
                await runtime.conversation.cancel(session, "voice_interrupt")
                await read_cancelled.wait()
                segments = await runtime.playback.get_generation_segments(accepted.generation_id)
                assert all(segment["text"] == first.text for segment in segments)
                assert not primary_finished.is_set()
                return
            release_read.set()
            reply = await runtime.conversation.wait_for_text_result(accepted)
        assert reply and reply.startswith(first.text) and "让我" not in reply
        assert (
            "已打开空调" not in reply and reply.count(first.text) == 1 and primary_finished.is_set()
        )
        assert actions == [("sensor.sht41_temperature", "read"), ("sensor.sht41_humidity", "read")]
        segments = await runtime.playback.get_generation_segments(accepted.generation_id)
        assert segments[0]["text"] == first.text and len(segments) > 1
        if case == "offline":
            assert "离线" in reply and "23.76" not in reply and "63.41" not in reply
            return
        assert "23.76" in reply and "63.41" in reply
        if case == "slow_primary":
            assert "卧室温度是" in reply
        else:
            assert "卧室实测" in reply
    finally:
        release_choice.set()
        release_read.set()
        await runtime.stop()


@pytest.mark.asyncio
async def test_delayed_appliance_request_and_reminder_persist_different_results(
    runtime_settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    from chatwaifu_runtime.config.settings import PersonalAssistantConfig

    config = HomeAssistantConfig.model_validate(
        {
            "origin": "http://192.168.1.2",
            "control_key": "a" * 32,
            "voice_enabled": True,
            "climates": [{"entity_id": "climate.room", "name": "卧室空调", "aliases": ["空调"]}],
        }
    )
    runtime = RuntimeContainer(
        runtime_settings.model_copy(
            update={
                "home_assistant": config,
                "personal_assistant": PersonalAssistantConfig(enabled=True),
            }
        )
    )
    client_type = httpx.AsyncClient

    def ha(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET" and request.url.path.endswith("/catalog")
        return httpx.Response(404)

    def mock_client(**_kwargs: object) -> httpx.AsyncClient:
        return client_type(transport=httpx.MockTransport(ha))

    monkeypatch.setattr("chatwaifu_runtime.home_assistant.service.httpx.AsyncClient", mock_client)
    await runtime.start()
    try:
        service = runtime.personal_assistant.tasks
        assert service is not None
        device = await service.repository.pair("隔离提醒终端")
        session = (await runtime.sessions.create_session("default")).session_id

        class ReminderProvider:
            kind = "demo"
            supports_tool_calling = True
            tool_count = 0

            async def stream(self, request: LlmRequest) -> AsyncIterator[LlmStreamEvent]:
                if request.tool_exchanges:
                    result = request.tool_exchanges[-1].results[0]
                    assert not result.is_error and "scheduled" in str(result.content)
                    yield LlmTextDelta("已创建提醒，半小时后提醒你关空调。")
                    yield LlmResponseCompleted("stop")
                    return
                self.tool_count = len(request.tools)
                tool = next(tool for tool in request.tools if "创建定时提醒" in tool.description)
                yield LlmToolCallRequested(
                    LlmToolCall(
                        "reminder",
                        tool.name,
                        {
                            "device_id": str(device["device_id"]),
                            "title": "关空调",
                            "kind": "reminder",
                            "repeat": "none",
                            "timezone": "Asia/Shanghai",
                            "due_at": (datetime.now(UTC) + timedelta(minutes=30)).isoformat(),
                        },
                    )
                )
                yield LlmResponseCompleted("tool_calls")

        provider = ReminderProvider()

        def create_provider(_: ModelRoleConfig) -> ReminderProvider:
            return provider

        monkeypatch.setattr(runtime.model_configurations, "create_chat_provider", create_provider)

        async def voice(text: str) -> GenerationAccepted:
            return await runtime.conversation.submit_voice_transcript(
                session,
                text,
                turn_id=uuid4(),
                generation_id=uuid4(),
            )

        timed = await voice("半小时后替我关空调。")
        answer = await runtime.conversation.wait_for_text_result(timed)
        assert answer and "没有安排" in answer
        assert await service.repository.tasks() == []
        assert provider.tool_count == 0
        confirmation = runtime.event_hub.subscribe(
            lambda event: event.get("event_type") == "skill.confirmation_requested",
            queue_size=2,
        )
        try:
            reminder = await voice("半小时后提醒我关空调。")
            requested = await asyncio.wait_for(confirmation.receive(), timeout=5)
            payload = cast(dict[str, object], requested["payload"])
            assert await service.repository.tasks() == []
            await runtime.runtime_skills.decide_confirmation(
                UUID(str(payload["request_id"])), "allow_once"
            )
            answer = await runtime.conversation.wait_for_text_result(reminder)
            assert answer == "已创建提醒，半小时后提醒你关空调。"
            tasks = await service.repository.tasks()
            assert (
                len(tasks) == 1 and tasks[0]["kind"] == "reminder" and tasks[0]["title"] == "关空调"
            )
            print(
                json.dumps(
                    {
                        "turn": "半小时后提醒我关空调。",
                        "provider_tools": provider.tool_count,
                        "objects": ["reminder"],
                        "reply": answer,
                    },
                    ensure_ascii=False,
                )
            )
        finally:
            confirmation.close()
    finally:
        await runtime.stop()
