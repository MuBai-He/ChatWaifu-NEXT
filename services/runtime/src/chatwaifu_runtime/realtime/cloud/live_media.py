"""Pipecat bridge for continuous OpenAI Live conversations."""

from __future__ import annotations

import asyncio
import base64
import json
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Literal, cast
from uuid import UUID, uuid4

import numpy as np
import soxr  # pyright: ignore[reportMissingTypeStubs]
from chatwaifu_protocol.base import JsonObject
from pipecat.frames.frames import (
    CancelFrame,
    EndFrame,
    Frame,
    InputAudioRawFrame,
    InterruptionFrame,
    OutputAudioRawFrame,
    OutputTransportMessageFrame,
    StartFrame,
    TTSStoppedFrame,
    VADUserStartedSpeakingFrame,
    VADUserStoppedSpeakingFrame,
)
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor

from chatwaifu_runtime.agent.tool_calling import (
    bounded_tool_result_payload,
    cancel_skill_run_safely,
    format_tool_result_payload,
)
from chatwaifu_runtime.playback.service import PlaybackService
from chatwaifu_runtime.realtime.admission import RealtimeTurnAdmissionPort
from chatwaifu_runtime.realtime.cloud.context import CloudEgressGateway
from chatwaifu_runtime.realtime.cloud.domain import RuntimeRealtimeDomainSink
from chatwaifu_runtime.realtime.cloud.live import LIVE_BACKEND, PCM_RATE, OpenAILiveSession
from chatwaifu_runtime.realtime.cloud.openai_events import object_value, string_value
from chatwaifu_runtime.realtime.contracts import VoiceTurnIdentity
from chatwaifu_runtime.realtime.pipecat.processor import build_playback_marker
from chatwaifu_runtime.runtime_skills.adapters import GenerationSkillContext
from chatwaifu_runtime.runtime_skills.agent_router import ProjectedSkillTool, project_live_tools
from chatwaifu_runtime.runtime_skills.service import RuntimeSkillService

_LOGGER = logging.getLogger(__name__)
_MAX_TRANSCRIPT = 20_000


@dataclass(slots=True)
class _SpeechSegment:
    identity: VoiceTurnIdentity
    segment_id: UUID
    start_ms: int
    end_ms: int
    last_voice_ms: int
    audio_bytes: int = 0
    continuous: bool = True
    fragments: list[tuple[int, int, str]] = field(default_factory=list[tuple[int, int, str]])


class LiveMediaBridge(FrameProcessor):
    def __init__(
        self,
        *,
        session: OpenAILiveSession,
        admission: RealtimeTurnAdmissionPort,
        domain_sink: RuntimeRealtimeDomainSink,
        gateway: CloudEgressGateway,
        skills: RuntimeSkillService | None,
        tools: tuple[ProjectedSkillTool, ...],
        playback: PlaybackService | None,
        home_request: Callable[[GenerationSkillContext], Awaitable[bool]] | None = None,
    ) -> None:
        super().__init__()  # pyright: ignore[reportUnknownMemberType]
        self._session = session
        self._admission = admission
        self._domain = domain_sink
        self._gateway = gateway
        self._skills = skills
        self._playback = playback
        self._segment: _SpeechSegment | None = None
        self._last_output_ms = -1
        self._output_until = 0.0
        self._waiting_for_playback: tuple[UUID, asyncio.Event] | None = None
        self._completion_token: UUID | None = None
        self._event_ids: set[str] = set()
        self._event_order: asyncio.Queue[str] = asyncio.Queue(maxsize=1024)
        self._tools = {tool.name: tool for tool in tools}
        self._home_request = home_request
        self._home_tool = next((tool for tool in tools if tool.skill_id == "home.light"), None)
        self.closed_event = asyncio.Event()
        self._input: asyncio.Queue[InputAudioRawFrame] = asyncio.Queue(maxsize=50)
        self._resampler: soxr.ResampleStream | None = None
        self._input_rate: int | None = None
        self._stream_tasks: list[asyncio.Task[None]] = []
        self._tool_task: asyncio.Task[None] | None = None
        self._cleanup_task: asyncio.Task[None] | None = None
        self._turn_lock = asyncio.Lock()
        self._identity: VoiceTurnIdentity | None = None
        self._user_fragments: list[str] = []
        self._user_chars = 0
        self._user_committed = False
        self._speaking = False
        self._last_input_end_ms = -1
        self._input_cutoff_ms = -1
        self._calls: dict[tuple[str, str], dict[str, dict[str, object]]] = {}
        self._seen_calls: dict[str, tuple[tuple[str, str], dict[str, object]]] = {}
        self._delegation_turns: dict[str, VoiceTurnIdentity] = {}
        self._active_backend_responses: dict[str, str] = {}
        self._discard_tool_runs = False
        self._messages: dict[UUID, VoiceTurnIdentity] = {}
        self.unregister_context: Callable[[], None] | None = None
        self.refresh_context: Callable[[], Awaitable[None]] | None = None

    async def process_frame(self, frame: Frame, direction: FrameDirection) -> None:
        await super().process_frame(frame, direction)
        if isinstance(frame, StartFrame):
            await self.push_frame(frame, direction)
            if self._playback is not None:
                self._completion_token = self._playback.register_completion_listener(
                    self._session.session_id, self._on_playback_complete
                )
            self._stream_tasks = [
                asyncio.create_task(self._run(self._send_audio), name="live-input"),
                asyncio.create_task(self._run(self._receive), name="live-control"),
                asyncio.create_task(self._run(self._receive_reflected), name="live-output"),
            ]
        elif isinstance(frame, InputAudioRawFrame):
            if self.closed_event.is_set():
                return
            try:
                self._input.put_nowait(frame)
            except asyncio.QueueFull:
                self.closed_event.set()
        elif isinstance(frame, VADUserStartedSpeakingFrame):
            self._speaking = True
            await self._signal("user_speaking", True)
        elif isinstance(frame, VADUserStoppedSpeakingFrame):
            self._speaking = False
            await self._signal("user_speaking", False)
        elif isinstance(frame, (EndFrame, CancelFrame)):
            await self.close_call()
            await self.push_frame(frame, direction)
        else:
            await self.push_frame(frame, direction)

    async def _run(self, run: Callable[[], Awaitable[None]]) -> None:
        try:
            await run()
        except asyncio.CancelledError:
            raise
        except Exception as error:
            _LOGGER.warning("Live media stopped: %s", type(error).__name__)
        finally:
            self.closed_event.set()

    async def _send_audio(self) -> None:
        while not self.closed_event.is_set():
            frame = await self._input.get()
            if frame.num_channels != 1 or len(frame.audio) % 2:
                raise ValueError("Invalid Live input PCM")
            if self._input_rate is None:
                self._input_rate = frame.sample_rate
                if frame.sample_rate != PCM_RATE:
                    self._resampler = soxr.ResampleStream(
                        frame.sample_rate, PCM_RATE, 1, dtype="int16"
                    )
            if frame.sample_rate != self._input_rate:
                raise ValueError("Live input sample rate changed")
            audio = frame.audio
            if self._resampler is not None:
                audio = self._resampler.resample_chunk(np.frombuffer(audio, dtype="<i2")).tobytes()
            await self._session.append_audio(audio)

    async def _receive(self) -> None:
        while not self.closed_event.is_set():
            event = await self._session.receive()
            match event.get("type"):
                case "response.event":
                    await self._on_backend_event(event)
                case "error":
                    raise RuntimeError("OpenAI Live rejected a session command")
                case "session.closed":
                    return
                case _:
                    pass

    async def _receive_reflected(self) -> None:
        while not self.closed_event.is_set():
            try:
                async with asyncio.timeout(0.8 if self._segment is not None else None):
                    event = await self._session.receive(reflected=True)
            except TimeoutError:
                async with self._turn_lock:
                    await self._finalize_segment()
                continue
            event_id = event.get("event_id")
            if isinstance(event_id, str):
                if event_id in self._event_ids:
                    continue
                if self._event_order.full():
                    self._event_ids.discard(self._event_order.get_nowait())
                self._event_ids.add(event_id)
                self._event_order.put_nowait(event_id)
            match event.get("type"):
                case "session.output_audio.delta":
                    async with self._turn_lock:
                        await self._on_audio(event)
                case "session.input_transcript.delta":
                    await self._on_transcript(event, "user")
                case "session.output_transcript.delta":
                    await self._on_transcript(event, "assistant")
                case "session.closed":
                    return
                case _:
                    pass

    async def _on_audio(self, event: dict[str, object]) -> None:
        start, end = event.get("start_ms"), event.get("end_ms")
        if type(start) is not int or type(end) is not int or end <= start:
            raise ValueError("Invalid Live reflected audio interval")
        if end <= self._last_output_ms:
            return
        if start < self._last_output_ms:
            raise ValueError("Overlapping reflected audio intervals")
        self._last_output_ms = end
        audio = base64.b64decode(string_value(event.get("delta")), validate=True)
        if not audio or len(audio) % 2 or abs(len(audio) / 48 - (end - start)) > 2:
            raise ValueError("Invalid Live output PCM")
        voiced = bool(np.max(np.abs(np.frombuffer(audio, dtype="<i2").astype(np.int32))) > 180)
        segment = self._segment
        if segment is not None and (
            start - segment.last_voice_ms >= 500 or segment.audio_bytes >= PCM_RATE * 2 * 60
        ):
            await self._finalize_segment()
            segment = None
        if segment is None:
            if not voiced:
                return
            if self._waiting_for_playback is not None:
                _, played = self._waiting_for_playback
                try:
                    async with asyncio.timeout(1.2):
                        await played.wait()
                except TimeoutError:
                    await self._reset_turn("live_playback_unconfirmed")
                self._waiting_for_playback = None
            if not self._speaking:
                await self._finish_input()
            identity = await self._turn()
            segment = _SpeechSegment(identity, uuid4(), start, start, end)
            self._segment = segment
            if self._playback is not None:
                await self._playback.register_segment(
                    session_id=identity.session_id,
                    generation_id=identity.generation_id,
                    stream_id=identity.audio_stream_id,
                    segment_id=segment.segment_id,
                    segment_index=0,
                    text="",
                    duration_ms=0,
                    duration_finalized=False,
                    transcript_finalized=False,
                )
                await self._marker(segment, "started", 0)
        segment.continuous = segment.continuous and start == segment.end_ms
        segment.end_ms = end
        if voiced:
            segment.last_voice_ms = end
        now = asyncio.get_running_loop().time()
        self._output_until = max(now, self._output_until) + len(audio) / (2 * PCM_RATE)
        if self._output_until - now > 2.5:
            raise RuntimeError("Live output exceeded the playback buffer")
        if not self.closed_event.is_set():
            await self.push_frame(OutputAudioRawFrame(audio, PCM_RATE, 1))
            segment.audio_bytes += len(audio)

    async def _marker(
        self,
        segment: _SpeechSegment,
        phase: Literal["started", "buffered"],
        duration: int,
    ) -> None:
        marker = build_playback_marker(
            {
                "stream_id": segment.identity.audio_stream_id,
                "segment_id": segment.segment_id,
                "duration_ms": duration,
            },
            segment.identity.generation_id,
            phase,
        )
        if marker is not None:
            await self.push_frame(OutputTransportMessageFrame(message=marker))

    async def _finalize_segment(self) -> None:
        segment = self._segment
        self._segment = None
        if segment is None:
            return
        await self.push_frame(TTSStoppedFrame())
        if self._playback is None:
            await self._reset_turn("live_playback_unavailable")
            return
        duration = segment.audio_bytes // 48
        text = ""
        if segment.continuous:
            text = "".join(
                fragment
                for start, end, fragment in segment.fragments
                if segment.start_ms <= start < end <= segment.end_ms
            ).strip()
        self._waiting_for_playback = (segment.identity.generation_id, asyncio.Event())
        await self._playback.finalize_segment(segment.segment_id, duration)
        await self._playback.attach_transcript(segment.segment_id, text)
        await self._marker(segment, "buffered", duration)

    async def _on_playback_complete(
        self,
        generation_id: UUID,
        turn_id: UUID | None,
        text: str,
    ) -> None:
        identity = self._identity
        waiting = self._waiting_for_playback
        if (
            self.closed_event.is_set()
            or identity is None
            or waiting is None
            or generation_id != identity.generation_id
            or generation_id != waiting[0]
            or turn_id != identity.turn_id
        ):
            return
        try:
            if text:
                await self._domain.response_completed(
                    identity.session_id,
                    identity.turn_id,
                    generation_id,
                    text,
                    playback_confirmed=True,
                )
            else:
                await self._admission.cancel_utterance(identity, "live_transcript_unconfirmed")
        finally:
            if self._identity == identity:
                self._identity = None
                self._user_committed = False
            waiting[1].set()

    async def _signal(self, kind: str, value: bool | int) -> None:
        if not self.closed_event.is_set():
            await self.push_frame(
                OutputTransportMessageFrame(
                    message={"type": "chatwaifu.live_activity", "kind": kind, "value": value}
                )
            )

    async def _turn(self) -> VoiceTurnIdentity:
        if self._identity is None:
            self._identity = await self._admission.begin_utterance(self._session.session_id)
        return self._identity

    async def _finish_input(self) -> None:
        if not self._user_fragments or self._user_committed:
            return
        identity = await self._turn()
        text = "".join(self._user_fragments).strip()
        self._user_fragments.clear()
        self._user_chars = 0
        if not text:
            return
        await self._admission.commit_user_transcript(identity, text)
        self._user_committed = True
        if self.refresh_context is not None:
            await self.refresh_context()

    async def _on_transcript(
        self, event: dict[str, object], role: Literal["user", "assistant"]
    ) -> None:
        text = event.get("delta")
        if not isinstance(text, str) or not text or len(text) > _MAX_TRANSCRIPT:
            return
        async with self._turn_lock:
            if self.closed_event.is_set():
                return
            if role == "user":
                start = event.get("start_ms")
                end = event.get("end_ms")
                if type(start) is not int or type(end) is not int or end <= self._input_cutoff_ms:
                    return
                if self._user_chars + len(text) <= _MAX_TRANSCRIPT:
                    self._user_fragments.append(text)
                    self._user_chars += len(text)
                self._last_input_end_ms = max(self._last_input_end_ms, end)
            else:
                segment = self._segment
                start, end = event.get("start_ms"), event.get("end_ms")
                if (
                    segment is not None
                    and type(start) is int
                    and type(end) is int
                    and len(segment.fragments) < 512
                ):
                    segment.fragments.append((start, end, text))
            identity = await self._turn()
            await self._domain.transcript_delta(
                identity.session_id,
                identity.turn_id,
                identity.generation_id,
                "".join(self._user_fragments) if role == "user" else text,
                role=role,
                utterance_id=identity.utterance_id,
            )

    async def _reset_turn(self, reason: str) -> None:
        if self._identity is not None:
            await self._admission.cancel_utterance(self._identity, reason)
        self._identity = None
        self._input_cutoff_ms = self._last_input_end_ms
        self._user_fragments.clear()
        self._user_chars = 0
        self._user_committed = False

    async def submit_text(self, text: str, message_id: UUID) -> VoiceTurnIdentity:
        async with self._turn_lock:
            if self.closed_event.is_set() or not self._stream_tasks:
                raise RuntimeError("Live 通话正在连接或切换")
            if message_id in self._messages:
                return self._messages[message_id]
            if self._calls or (self._tool_task is not None and not self._tool_task.done()):
                raise ValueError("宁宁正在处理工具结果，请稍后发送")
            if self._segment is not None or (
                self._waiting_for_playback is not None
                and not self._waiting_for_playback[1].is_set()
            ):
                raise ValueError("等宁宁说完这段后再发送，或先点击打断")
            await self._finish_input()
            await self._reset_turn("live_typed_input")
            identity = await self._turn()
            await self._admission.commit_user_transcript(identity, text)
            self._user_committed = True
            self._messages[message_id] = identity
            if len(self._messages) > 256:
                del self._messages[next(iter(self._messages))]
            try:
                if self.refresh_context is not None:
                    await self.refresh_context()
                await self._session.submit_text(text, message_id)
            except BaseException:
                self.closed_event.set()
                raise
            return identity

    async def _on_backend_event(self, envelope: dict[str, object]) -> None:
        delegation_id = envelope.get("delegation_id")
        if not isinstance(delegation_id, str):
            return
        event = object_value(envelope.get("event"))
        event_type = event.get("type")
        response = event.get("response")
        response_id = event.get("response_id")
        if isinstance(response, dict):
            response_id = cast(dict[str, object], response).get("id")
        active_response_id = self._active_backend_responses.get(delegation_id)
        if event_type == "response.created":
            if not self._tools or not isinstance(response_id, str):
                return
            if active_response_id not in (None, response_id):
                raise RuntimeError("Overlapping Live delegated responses")
            if delegation_id not in self._delegation_turns:
                if len(self._delegation_turns) >= 128:
                    raise RuntimeError("Live delegation correlation exhausted")
                async with self._turn_lock:
                    if not self._speaking:
                        await self._finish_input()
                    self._delegation_turns[delegation_id] = await self._turn()
            self._active_backend_responses[delegation_id] = response_id
            return
        if active_response_id is None:
            return
        if event_type == "response.output_item.done" and response_id is None:
            # Responses output-item events carry the envelope's delegation ID.
            response_id = active_response_id
        if response_id != active_response_id:
            return
        key = (delegation_id, active_response_id)
        if event_type == "response.output_item.done":
            item = object_value(event.get("item"))
            call_id = item.get("call_id")
            if item.get("type") == "function_call" and isinstance(call_id, str):
                previous = self._seen_calls.get(call_id)
                if previous is not None:
                    if previous != (key, item):
                        raise RuntimeError("Live tool call identity changed")
                    return
                if len(self._seen_calls) >= 256 or len(self._calls) >= 8:
                    raise RuntimeError("Live tool correlation exhausted")
                pending = self._calls.setdefault(key, {})
                if len(pending) >= 8:
                    raise RuntimeError("Too many Live tool calls")
                self._seen_calls[call_id] = (key, item)
                pending[call_id] = item
        elif event_type in {"response.completed", "response.failed", "response.incomplete"}:
            self._active_backend_responses.pop(delegation_id)
            pending = self._calls.pop(key, {})
            if event_type == "response.completed" and pending:
                if self._tool_task is not None and not self._tool_task.done():
                    raise RuntimeError("Overlapping Live tool responses")
                identity = self._delegation_turns.get(delegation_id)
                if identity is None:
                    raise RuntimeError("Live tool call is missing delegation identity")
                self._tool_task = asyncio.create_task(
                    self._execute_tools(identity, pending), name="live-tools"
                )
                self._tool_task.add_done_callback(self._on_tools_done)
            else:
                self._delegation_turns.pop(delegation_id, None)

    def _on_tools_done(self, task: asyncio.Task[None]) -> None:
        if not task.cancelled() and task.exception() is not None:
            self.closed_event.set()

    async def _execute_tools(
        self, identity: VoiceTurnIdentity, calls: dict[str, dict[str, object]]
    ) -> None:
        for call_id, item in calls.items():
            if self.closed_event.is_set():
                return
            result = await self._execute_tool(identity, call_id, item)
            if self.closed_event.is_set():
                return
            await self._gateway.evaluate_and_submit_tool_result(
                self._session,
                LIVE_BACKEND,
                call_id=call_id,
                output=json.dumps(result, ensure_ascii=False),
                generation_id=identity.generation_id,
            )
        if not self.closed_event.is_set():
            await self._session.continue_response()

    async def _execute_tool(
        self, identity: VoiceTurnIdentity, call_id: str, item: dict[str, object]
    ) -> object:
        name, arguments = item.get("name"), item.get("arguments")
        projection = self._tools.get(name) if isinstance(name, str) else None
        skills = self._skills
        if (
            projection is None
            or skills is None
            or not isinstance(arguments, str)
            or len(arguments) > 16_384
        ):
            return {"ok": False, "error": "Tool unavailable"}
        try:
            current = {
                (tool.skill_id, tool.capability): tool for tool in project_live_tools(skills.list())
            }.get((projection.skill_id, projection.capability))
            if current != projection:
                return {"ok": False, "error": "Tool availability changed"}
            parsed = json.loads(arguments)
            if not isinstance(parsed, dict):
                return {"ok": False, "error": "Invalid tool arguments"}
            if (
                self._home_request is not None
                and self._home_tool is not None
                and projection != self._home_tool
                and await self._home_request(
                    GenerationSkillContext(
                        identity.session_id,
                        identity.turn_id,
                        identity.generation_id,
                        "agent",
                    )
                )
            ):
                return {
                    "ok": False,
                    "error": (
                        "当前是家居请求。请调用家居能力读取这一轮的回执，"
                        "不要创建提醒或调用其他设备工具。"
                    ),
                }
            invoke = asyncio.create_task(
                skills.invoke(
                    session_id=identity.session_id,
                    invocation=projection.to_invocation(cast(JsonObject, parsed)),
                    principal="character_agent",
                    turn_id=identity.turn_id,
                    generation_id=identity.generation_id,
                    origin="agent",
                    provider_tool_call_id=call_id,
                    allow_confirmation=True,
                )
            )
            try:
                run = await asyncio.shield(invoke)
            except asyncio.CancelledError:
                # Runtime owns the confirmation after admission. Switching only stops
                # this connection's waiter. An explicit interrupt also cancels the run.
                results = await asyncio.gather(invoke, return_exceptions=True)
                admitted = results[0]
                if self._discard_tool_runs and not isinstance(admitted, BaseException):
                    await cancel_skill_run_safely(skills, admitted.skill_run_id)
                raise
            try:
                terminal = await skills.wait_for_terminal(run.skill_run_id)
            except asyncio.CancelledError:
                if self._discard_tool_runs:
                    await cancel_skill_run_safely(skills, run.skill_run_id)
                raise
            payload, summary = format_tool_result_payload(terminal)
            return bounded_tool_result_payload(payload, summary)
        except (KeyError, RuntimeError, ValueError, PermissionError):
            return {"ok": False, "error": "Runtime rejected the tool call"}

    async def interrupt_call(self) -> None:
        self._discard_tool_runs = True
        self.closed_event.set()
        await self.push_frame(InterruptionFrame())
        await self.close_call()

    async def close_call(self) -> None:
        self.closed_event.set()
        if self._cleanup_task is None:
            self._cleanup_task = asyncio.create_task(self._close(), name="live-cleanup")
        await asyncio.shield(self._cleanup_task)

    async def _close(self) -> None:
        if self._playback is not None and self._completion_token is not None:
            self._playback.unregister_completion_listener(
                self._session.session_id, self._completion_token
            )
            self._completion_token = None
        if self.unregister_context is not None:
            self.unregister_context()
            self.unregister_context = None
        tasks = [*self._stream_tasks]
        if self._tool_task is not None:
            tasks.append(self._tool_task)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        try:
            await self._reset_turn("live_connection_closed")
        finally:
            await self._session.close()

    async def cleanup(self) -> None:
        try:
            await self.close_call()
        finally:
            await super().cleanup()
