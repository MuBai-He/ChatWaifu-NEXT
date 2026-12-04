"""Loopback WebSocket -> cloud adapter -> Runtime/SQLite, without public network."""
# pyright: reportPrivateUsage=false, reportUnknownMemberType=false, reportUnknownArgumentType=false

from __future__ import annotations

import asyncio
import base64
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal
from uuid import UUID, uuid4

import pytest
from chatwaifu_protocol.commands import PlaybackAckCommand, PlaybackAckPayload
from chatwaifu_runtime.bootstrap.container import RuntimeContainer
from chatwaifu_runtime.config.settings import Settings
from chatwaifu_runtime.realtime.cloud import openai as openai_module
from chatwaifu_runtime.realtime.cloud.context import ConsentRequiredError, PolicyDeniedError
from chatwaifu_runtime.realtime.cloud.media import CloudRealtimeMediaBridge
from chatwaifu_runtime.realtime.cloud.openai import OpenAIRealtimeBackend, RealtimeSocket
from chatwaifu_runtime.realtime.cloud.openai_events import object_value
from pipecat.frames.frames import (
    Frame,
    InputAudioRawFrame,
    InterruptionFrame,
    OutputAudioRawFrame,
    OutputTransportMessageFrame,
)
from pipecat.processors.frame_processor import FrameDirection
from websockets.asyncio.server import ServerConnection, serve


def settings_for(tmp_path: Path, policy: str = "allow") -> Settings:
    return Settings.model_validate(
        {
            "config_dir": tmp_path / "config",
            "data_dir": tmp_path,
            "storage": {"database_path": tmp_path / "runtime.db"},
            "llm": {"provider": "demo"},
            "tts": {"provider": "fake"},
            "privacy": {"cloud_egress": policy},
            "realtime": {
                "connection_mode": "cloud_realtime",
                "cloud_backend": "openai",
                "openai": {"model": "test-model", "api_key": "local-test-key"},
            },
        }
    )


@pytest.mark.parametrize("disconnect", [False, True])
async def test_real_websocket_turn_and_late_transcript_persist_once(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    disconnect: bool,
) -> None:
    handler_finished = asyncio.Event()
    server_writes: list[str] = []
    wire_input: list[dict[str, object]] = []
    output_pcm = b"\x01\x00" * 480

    async def handler(ws: ServerConnection) -> None:
        assert ws.request and ws.request.headers["Authorization"] == "Bearer local-test-key"
        sequence = 0

        async def send(event: dict[str, object]) -> None:
            nonlocal sequence
            sequence += 1
            await ws.send(json.dumps({"event_id": f"wire-{sequence}", **event}))

        await send({"type": "session.created", "session": {"id": "loopback", "type": "realtime"}})
        try:
            async for raw in ws:
                event = object_value(json.loads(raw))
                wire_input.append(event)
                if event["type"] == "session.update":
                    await send(
                        {
                            "type": "session.updated",
                            "session": {**object_value(event["session"]), "id": "loopback"},
                        }
                    )
                elif event["type"] == "input_audio_buffer.commit":
                    await send({"type": "input_audio_buffer.committed", "item_id": "input-one"})
                elif event["type"] == "response.create":
                    metadata = object_value(event["response"])["metadata"]
                    await send(
                        {
                            "type": "response.created",
                            "response": {"id": "response-one", "metadata": metadata},
                        }
                    )
                    await send(
                        {
                            "type": "response.output_audio.delta",
                            "response_id": "response-one",
                            "delta": base64.b64encode(output_pcm).decode(),
                        }
                    )
                    if disconnect:
                        await ws.close(code=1011)
                        return
                    await send(
                        {"type": "response.output_audio.done", "response_id": "response-one"}
                    )
                    await send(
                        {
                            "type": "response.output_audio_transcript.done",
                            "response_id": "response-one",
                            "transcript": "我在这里。",
                        }
                    )
                    await send(
                        {
                            "type": "response.done",
                            "response": {
                                "id": "response-one",
                                "status": "completed",
                                "usage": {
                                    "input_tokens": 4,
                                    "output_tokens": 6,
                                    "total_tokens": 10,
                                },
                            },
                        }
                    )
                    # Transcription is independently scheduled by the provider.
                    final: dict[str, object] = {
                        "type": "conversation.item.input_audio_transcription.completed",
                        "item_id": "input-one",
                        "transcript": "在吗",
                        "event_id": "late-user-final",
                    }
                    await send(final)
                    await send(final)
                    server_writes.append("turn_finished")
        finally:
            handler_finished.set()

    async with serve(handler, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]

        async def connector(_url: str, key: str, seconds: float) -> RealtimeSocket:
            return await openai_module._connect(f"ws://127.0.0.1:{port}/realtime", key, seconds)

        container = RuntimeContainer(settings_for(tmp_path))
        assert isinstance(container.cloud_realtime_backend, OpenAIRealtimeBackend)
        container.cloud_realtime_backend._connector = connector
        await container.start()
        bridge = None
        try:
            session = await container.sessions.create_session("default")
            assert container.cloud_realtime_factory
            bridge = await container.cloud_realtime_factory.create_bridge(session.session_id)
            media: list[bytes] = []
            interruptions: list[InterruptionFrame] = []
            playback_markers: list[dict[str, object]] = []

            async def capture(
                frame: Frame, direction: FrameDirection = FrameDirection.DOWNSTREAM
            ) -> None:
                if isinstance(frame, OutputAudioRawFrame):
                    media.append(frame.audio)
                if isinstance(frame, InterruptionFrame):
                    interruptions.append(frame)
                if isinstance(frame, OutputTransportMessageFrame) and isinstance(
                    frame.message, dict
                ):
                    playback_markers.append(frame.message)

            monkeypatch.setattr(bridge, "push_frame", capture)
            final_received = asyncio.Event()
            sink = bridge.coordinator.domain_sink
            original = sink.transcript_final

            async def final_transcript(
                sid: UUID,
                tid: UUID,
                gid: UUID,
                text: str,
                role: Literal["user", "assistant"],
                *,
                utterance_id: UUID | None = None,
            ) -> None:
                await original(sid, tid, gid, text, role, utterance_id=utterance_id)
                if role == "user":
                    final_received.set()

            monkeypatch.setattr(sink, "transcript_final", final_transcript)
            original_closed = sink.session_closed

            async def closed(sid: UUID, reason: str) -> None:
                await original_closed(sid, reason)
                if disconnect:
                    final_received.set()

            monkeypatch.setattr(sink, "session_closed", closed)
            await bridge._handle_user_speaking_started()
            identity = bridge.current_identity
            assert identity
            bridge._handle_input_audio(
                InputAudioRawFrame(audio=b"\x40\x00" * 3200, sample_rate=16_000, num_channels=1)
            )
            await bridge._handle_user_speaking_stopped()
            await asyncio.wait_for(final_received.wait(), 5)
            if not disconnect:
                for marker in playback_markers:
                    if marker.get("phase") == "buffered":
                        ack = await container.playback.acknowledge(
                            PlaybackAckCommand(
                                command_id=uuid4(),
                                session_id=session.session_id,
                                generation_id=identity.generation_id,
                                issued_at=datetime.now(UTC),
                                issuer="web-client",
                                payload=PlaybackAckPayload(
                                    stream_id=UUID(str(marker["stream_id"])),
                                    segment_id=UUID(str(marker["segment_id"])),
                                    phase="stopped",
                                    played_pts_ms=int(str(marker["duration_ms"])),
                                    buffered_ms=int(str(marker["duration_ms"])),
                                    client_clock_ms=int(str(marker["duration_ms"])),
                                    transport="webrtc",
                                    reason="ended",
                                ),
                            )
                        )
                        if ack.all_segments_completed and ack.turn_id:
                            await container.conversation.complete_realtime_generation(
                                session_id=session.session_id,
                                turn_id=ack.turn_id,
                                generation_id=identity.generation_id,
                                text=ack.spoken_text,
                            )
            await bridge.coordinator.stop()
            records = await container.database.fetchall(
                "SELECT event_type, envelope_json FROM events WHERE session_id = ?",
                (str(session.session_id),),
            )
            persisted = str([dict(row) for row in records])
            assert base64.b64encode(output_pcm).decode() not in persisted
            assert '"audio":' not in persisted
            assert sum(row["event_type"] == "cloud.egress_receipt" for row in records) == 1
            messages = await container.conversation.list_messages(session.session_id)
            if disconnect:
                result = await container.conversation_repository.generation_result(
                    identity.generation_id
                )
                assert result and result.state == "cancelled"
                assert not messages and interruptions
                assert (
                    sum(row["event_type"] == "assistant.generation_cancelled" for row in records)
                    == 1
                )
                return
            assert {(m["role"], m["committed_text"]) for m in messages} == {
                ("user", "在吗"),
                ("assistant", "我在这里。"),
            }
            assert len(messages) == 2
            result = await container.conversation_repository.generation_result(
                identity.generation_id
            )
            assert result and result.state == "completed" and result.output_text == "我在这里。"
            assert b"".join(media) == output_pcm
            assert server_writes == ["turn_finished"]
            assert [e["type"] for e in wire_input][-2:] == [
                "input_audio_buffer.commit",
                "response.create",
            ]
        finally:
            if bridge is not None:
                await bridge.coordinator.stop()
                await bridge.cleanup()
            await container.stop()
        await asyncio.wait_for(handler_finished.wait(), 2)


@pytest.mark.parametrize("policy", ["deny", "ask", "receipt_failure"])
async def test_real_backend_egress_gate_prevents_even_socket_connect(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    policy: str,
) -> None:
    container = RuntimeContainer(
        settings_for(tmp_path, "allow" if policy == "receipt_failure" else policy)
    )
    connects = 0

    async def forbidden(_url: str, _key: str, _seconds: float) -> RealtimeSocket:
        nonlocal connects
        connects += 1
        raise AssertionError("socket must never be opened")

    assert isinstance(container.cloud_realtime_backend, OpenAIRealtimeBackend)
    container.cloud_realtime_backend._connector = forbidden
    await container.start()
    try:
        session = await container.sessions.create_session("default")
        if policy == "receipt_failure":

            async def unavailable(*_args: object, **_kwargs: object) -> None:
                raise OSError("audit unavailable")

            monkeypatch.setattr(container.event_store, "append", unavailable)
        assert container.cloud_realtime_factory
        expected = {
            "deny": PolicyDeniedError,
            "ask": ConsentRequiredError,
            "receipt_failure": RuntimeError,
        }[policy]
        with pytest.raises(expected):
            await container.cloud_realtime_factory.create_bridge(session.session_id)
        assert connects == 0
    finally:
        await container.stop()


async def test_fresh_provider_session_restores_confirmed_turn_and_accepts_new_audio(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    wire_updates: list[str] = []
    wire_audio: list[int] = []
    sockets: list[ServerConnection] = []

    async def handler(ws: ServerConnection) -> None:
        sockets.append(ws)
        number = len(sockets)

        sequence = 0

        async def send(event: dict[str, object]) -> None:
            nonlocal sequence
            sequence += 1
            await ws.send(json.dumps({"event_id": f"wire-{number}-{sequence}", **event}))

        await send({"type": "session.created", "session": {"id": str(number), "type": "realtime"}})
        async for raw in ws:
            message = object_value(json.loads(raw))
            kind = message["type"]
            if kind == "session.update":
                payload = object_value(message["session"])
                wire_updates.append(str(payload.get("instructions", "")))
                await send({"type": "session.updated", "session": {**payload, "id": str(number)}})
            elif kind == "input_audio_buffer.append":
                wire_audio.append(number)
            elif kind == "input_audio_buffer.commit":
                await send({"type": "input_audio_buffer.committed", "item_id": f"input-{number}"})
                await send(
                    {
                        "type": "conversation.item.input_audio_transcription.completed",
                        "item_id": f"input-{number}",
                        "transcript": f"用户第{number}句",
                    }
                )
            elif kind == "response.create":
                response_id = f"response-{number}"
                await send(
                    {
                        "type": "response.created",
                        "response": {
                            "id": response_id,
                            "metadata": object_value(message["response"])["metadata"],
                        },
                    }
                )
                await send(
                    {
                        "type": "response.output_audio.delta",
                        "response_id": response_id,
                        "delta": base64.b64encode(bytes([number, 0]) * 480).decode(),
                    }
                )
                await send({"type": "response.output_audio.done", "response_id": response_id})
                await send(
                    {
                        "type": "response.output_audio_transcript.done",
                        "response_id": response_id,
                        "transcript": f"助手第{number}句",
                    }
                )
                await send(
                    {
                        "type": "response.done",
                        "response": {"id": response_id, "status": "completed"},
                    }
                )

    async with serve(handler, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]

        async def connector(_url: str, key: str, seconds: float) -> RealtimeSocket:
            return await openai_module._connect(f"ws://127.0.0.1:{port}", key, seconds)

        container = RuntimeContainer(settings_for(tmp_path))
        assert isinstance(container.cloud_realtime_backend, OpenAIRealtimeBackend)
        container.cloud_realtime_backend._connector = connector
        await container.start()
        bridges: list[CloudRealtimeMediaBridge] = []
        try:
            session = await container.sessions.create_session("default")
            assert container.cloud_realtime_factory is not None
            generation_ids = []
            for number in (1, 2):
                bridge = await container.cloud_realtime_factory.create_bridge(session.session_id)
                bridges.append(bridge)
                buffered = asyncio.Event()
                markers: list[dict[str, object]] = []
                audio: list[bytes] = []

                async def capture(
                    frame: Frame,
                    direction: FrameDirection = FrameDirection.DOWNSTREAM,
                    *,
                    audio: list[bytes] = audio,
                    markers: list[dict[str, object]] = markers,
                    buffered: asyncio.Event = buffered,
                ) -> None:
                    if isinstance(frame, OutputAudioRawFrame):
                        audio.append(frame.audio)
                    if isinstance(frame, OutputTransportMessageFrame) and isinstance(
                        frame.message, dict
                    ):
                        marker = object_value(frame.message)
                        if marker.get("phase") == "buffered":
                            markers.append(marker)
                            buffered.set()

                monkeypatch.setattr(bridge, "push_frame", capture)
                if number == 2:
                    assert "用户第1句" in wire_updates[-1]
                    assert "助手第1句" in wire_updates[-1]
                    assert wire_audio == [1, 1]
                await bridge._handle_user_speaking_started()
                identity = bridge.current_identity
                assert identity is not None
                generation_ids.append(identity.generation_id)
                bridge._handle_input_audio(
                    InputAudioRawFrame(audio=b"\x40\x00" * 3200, sample_rate=16000, num_channels=1)
                )
                await bridge._handle_user_speaking_stopped()
                await asyncio.wait_for(buffered.wait(), timeout=3)
                completed = container.event_hub.subscribe(
                    lambda event, generation_id=identity.generation_id: (
                        event.get("event_type") == "assistant.generation_completed"
                        and event.get("generation_id") == str(generation_id)
                    )
                )
                try:
                    marker = markers[-1]
                    await container.playback.acknowledge(
                        PlaybackAckCommand(
                            command_id=uuid4(),
                            session_id=session.session_id,
                            generation_id=identity.generation_id,
                            issued_at=datetime.now(UTC),
                            issuer="web-client",
                            payload=PlaybackAckPayload(
                                stream_id=UUID(str(marker["stream_id"])),
                                segment_id=UUID(str(marker["segment_id"])),
                                phase="stopped",
                                played_pts_ms=int(str(marker["duration_ms"])),
                                buffered_ms=0,
                                client_clock_ms=100,
                                transport="webrtc",
                                reason="ended",
                            ),
                        )
                    )
                    await asyncio.wait_for(completed.receive(), timeout=3)
                finally:
                    container.event_hub.unsubscribe(completed)
                assert b"".join(audio) == bytes([number, 0]) * 480
                if number == 1:
                    await sockets[0].close(code=1011)
                    await asyncio.wait_for(bridge.closed_event.wait(), timeout=3)
                await bridge.cleanup()
            assert len(set(generation_ids)) == 2
            assert wire_audio == [1, 1, 2, 2]
        finally:
            for bridge in bridges:
                await bridge.cleanup()
            await container.stop()


@pytest.mark.parametrize("home_request", [False, True], ids=["runtime-status", "home-light"])
async def test_live_continuous_input_and_reflected_playback_commit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, home_request: bool
) -> None:
    from dataclasses import replace
    from typing import cast

    import httpx
    from chatwaifu_runtime.home_assistant.config import HomeAssistantConfig
    from chatwaifu_runtime.home_assistant.service import HomeGrants
    from chatwaifu_runtime.realtime.cloud.live import LIVE_MODEL, LIVE_URL
    from chatwaifu_runtime.realtime.cloud.live_media import LiveMediaBridge
    from chatwaifu_runtime.realtime.configuration import RealtimeConfigurationUpdateRequest
    from pipecat.frames.frames import StartFrame
    from pipecat.utils.asyncio.task_manager import TaskManager

    input_received = asyncio.Event()
    reflected_ready = asyncio.Event()
    buffered = asyncio.Event()

    typed_received = asyncio.Event()
    tool_result = asyncio.Event()
    tool_continued = asyncio.Event()
    primary_types: list[str] = []
    markers: list[dict[str, object]] = []
    output: list[bytes] = []
    pcm = b"\x80\x02" * 2400

    async def handler(ws: ServerConnection) -> None:
        assert ws.request is not None
        assert ws.request.headers["Authorization"] == "Bearer local-test-key"
        if ws.request.path.endswith("/attach"):
            reflected_ready.set()
            await asyncio.wait_for(input_received.wait(), 5)
            for event in [
                {
                    "type": "session.input_transcript.delta",
                    "event_id": "u1",
                    "start_ms": 0,
                    "end_ms": 100,
                    "delta": "你在吗？",
                },
                {
                    "type": "session.output_audio.delta",
                    "start_ms": 150,
                    "end_ms": 250,
                    "delta": base64.b64encode(pcm).decode(),
                },
                {
                    "type": "session.output_transcript.delta",
                    "event_id": "a1",
                    "start_ms": 150,
                    "end_ms": 249,
                    "delta": "我在。",
                },
                {
                    "type": "session.output_transcript.delta",
                    "event_id": "a2",
                    "start_ms": 250,
                    "end_ms": 280,
                    "delta": "未送达",
                },
            ]:
                await ws.send(json.dumps(event))
            await ws.wait_closed()
            return
        status_tool = ""
        async for raw in ws:
            event = object_value(json.loads(raw))
            kind = str(event.get("type"))
            primary_types.append(kind)
            if kind == "session.start":
                startup = object_value(event["session"])
                assert startup["model"] == LIVE_MODEL and startup["store"] is False
                assert "Delegation policy:" in str(startup["instructions"])
                delegation = object_value(startup["delegation"])
                assert delegation["type"] == "responses"
                tools = cast(list[object], object_value(delegation["responses"])["tools"])
                status_tool = next(
                    str(definition["name"])
                    for tool in tools
                    if (
                        "主人当轮提及家电"
                        if home_request
                        else "Read the current local Runtime status."
                    )
                    in str((definition := object_value(tool)).get("description"))
                )
                await ws.send(
                    json.dumps(
                        {
                            "type": "session.started",
                            "session": {"id": "live_loopback", "model": LIVE_MODEL},
                        }
                    )
                )
            elif kind == "session.input_audio.append":
                assert base64.b64decode(str(event["audio"])) == pcm
                input_received.set()
            elif kind == "response.item.create":
                item = object_value(event["item"])
                if item.get("type") == "message":
                    typed_received.set()
                else:
                    assert item.get("type") == "function_call_output"
                    assert item.get("call_id") == "live-tool-call"
                    assert ("verified" if home_request else "runtime_version") in str(
                        item.get("output")
                    )
                    tool_result.set()
            elif kind == "response.create" and not tool_result.is_set():
                response = {"id": "live-backend-response"}
                call = {
                    "type": "response.output_item.done",
                    "item": {
                        "type": "function_call",
                        "call_id": "live-tool-call",
                        "name": status_tool,
                        "arguments": "{}",
                    },
                }
                for nested in [
                    {"type": "response.created", "response": response},
                    call,
                    call,
                    {"type": "response.completed", "response": response},
                ]:
                    await ws.send(
                        json.dumps(
                            {
                                "type": "response.event",
                                "delegation_id": "live-delegation",
                                "event": nested,
                            }
                        )
                    )
            elif kind == "response.create":
                tool_continued.set()
            elif kind == "session.close":
                await ws.send(json.dumps({"type": "session.closed", "usage": {"seconds": 3}}))
                return

    settings = settings_for(tmp_path)
    writes: list[object] = []
    if home_request:
        settings = settings.model_copy(
            update={
                "home_assistant": HomeAssistantConfig.model_validate(
                    {
                        "origin": "http://192.168.1.2",
                        "voice_enabled": True,
                        "control_key": "x" * 32,
                        "lights": [{"entity_id": "light.desk", "name": "桌灯"}],
                    }
                )
            }
        )
        client_type = httpx.AsyncClient

        def ha(request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith("/catalog"):
                return httpx.Response(404)
            assert request.url.path == "/api/cw2_home/light"
            writes.append(json.loads(request.content))
            return httpx.Response(200, json={"state": "off", "status": "verified"})

        def fixture_client(**_: object) -> httpx.AsyncClient:
            return client_type(transport=httpx.MockTransport(ha))

        monkeypatch.setattr(
            "chatwaifu_runtime.home_assistant.service.httpx.AsyncClient", fixture_client
        )
    container = RuntimeContainer(settings)
    if home_request:
        await container.home_lights.save(HomeGrants(grants={"light.desk": frozenset({"off"})}))
    await container.start()
    bridge: LiveMediaBridge | None = None
    assistant_delta = container.event_hub.subscribe(
        lambda event: event.get("event_type") == "assistant.text_delta"
    )
    try:
        session = await container.sessions.create_session("default")
        with pytest.raises(PermissionError):
            container.voice_media.check_engine(session.session_id, "openai_live")
        current = container.realtime_configuration.current_snapshot()
        profile = await container.realtime_configuration.update_configuration(
            RealtimeConfigurationUpdateRequest(
                expected_revision=current.revision,
                connection_mode="cascade",
                cloud_backend="openai",
                model=current.model,
                live_egress_consent=True,
                cloud_tools_enabled=True,
            ),
        )
        assert container.voice_media.check_engine(session.session_id, None) == "cascade"
        assert (
            container.voice_media.check_engine(session.session_id, "openai_live") == "openai_live"
        )

        async with serve(handler, "127.0.0.1", 0) as server:
            port = server.sockets[0].getsockname()[1]

            async def connect(url: str, key: str, seconds: float) -> RealtimeSocket:
                return await openai_module._connect(
                    url.replace(LIVE_URL, f"ws://127.0.0.1:{port}/live"), key, seconds
                )

            container.live_backend_connector = connect
            factory = container._build_cloud_bridge_factory_for_snapshot(
                replace(profile, connection_mode="cloud_realtime", cloud_backend="openai_live")
            )
            result = await factory(session.session_id)
            assert isinstance(result, LiveMediaBridge)
            bridge = result

            async def capture(
                frame: Frame, _direction: FrameDirection = FrameDirection.DOWNSTREAM
            ) -> None:
                if isinstance(frame, OutputAudioRawFrame):
                    output.append(frame.audio)
                if isinstance(frame, OutputTransportMessageFrame):
                    marker = object_value(frame.message)
                    if marker.get("phase") == "buffered":
                        markers.append(marker)
                        buffered.set()

            monkeypatch.setattr(bridge, "push_frame", capture)
            monkeypatch.setattr(bridge, "_task_manager", TaskManager())
            await bridge.process_frame(StartFrame(), FrameDirection.DOWNSTREAM)
            await asyncio.wait_for(reflected_ready.wait(), 2)
            await bridge.process_frame(
                InputAudioRawFrame(pcm, 24_000, 1), FrameDirection.DOWNSTREAM
            )
            await asyncio.wait_for(buffered.wait(), 3)
            delta = await asyncio.wait_for(assistant_delta.receive(), 2)
            assert object_value(delta["payload"])["text"] == "我在。"
            assert b"".join(output) == pcm
            history = await container.conversation.latest_confirmed_history(session.session_id)
            assert [(item.role, item.text) for item in history] == [("user", "你在吗？")]

            marker = markers[0]
            await container.playback.acknowledge(
                PlaybackAckCommand(
                    command_id=uuid4(),
                    session_id=session.session_id,
                    generation_id=UUID(str(marker["generation_id"])),
                    issued_at=datetime.now(UTC),
                    issuer="web-client",
                    payload=PlaybackAckPayload(
                        stream_id=UUID(str(marker["stream_id"])),
                        segment_id=UUID(str(marker["segment_id"])),
                        phase="stopped",
                        played_pts_ms=100,
                        buffered_ms=100,
                        client_clock_ms=100,
                        transport="webrtc",
                        reason="ended",
                    ),
                )
            )
            history = await container.conversation.latest_confirmed_history(session.session_id)
            assert [(item.role, item.text) for item in history] == [
                ("user", "你在吗？"),
                ("assistant", "我在。"),
            ]

            message_id = uuid4()
            followup = "关桌灯" if home_request else "刚才说了什么？"
            identity = await bridge.submit_text(followup, message_id)
            assert await bridge.submit_text(followup, message_id) == identity
            await asyncio.wait_for(typed_received.wait(), 2)
            await asyncio.wait_for(tool_continued.wait(), 2)
            if home_request:
                assert writes == [{"entity_id": "light.desk", "action": "off", "value": None}]
            await bridge.cleanup()
            assert primary_types.count("response.item.create") == 2
            assert primary_types.count("response.create") == 2
            assert "input_audio_buffer.commit" not in primary_types
            assert "session.close" in primary_types
    finally:
        if bridge is not None:
            await bridge.cleanup()
        await container.stop()
