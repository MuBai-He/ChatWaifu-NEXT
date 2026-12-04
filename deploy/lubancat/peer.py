"""Native client for the Runtime's existing SmallWebRTC and playback contracts."""

import asyncio
import contextlib
import json
import time
from collections import deque
from datetime import UTC, datetime
from uuid import uuid4

import av
from aiortc import RTCConfiguration, RTCIceServer, RTCPeerConnection, RTCSessionDescription


class Call:
    def __init__(self, client, session, engine, input_track, audio, output="local"):
        self.client = client
        self.path = f"/v1/sessions/{session}"
        self.session = session
        self.engine = engine
        self.input = input_track
        self.audio = audio
        self.output = output
        self.peer = None
        self.pc_id = None
        self.channel = None
        self.ready = asyncio.Event()
        self.failed = asyncio.Event()
        self.signals = asyncio.Queue(maxsize=32)
        self.receipts = asyncio.Queue(maxsize=64)
        self.segments = deque()
        self.playout_ms = 0
        self.last_activity = time.monotonic()
        self.phase = "waiting"
        self.tasks = set()

    def _spawn(self, coroutine):
        task = asyncio.create_task(coroutine)
        self.tasks.add(task)

        def finished(done):
            self.tasks.discard(done)
            if not done.cancelled() and done.exception() is not None:
                self.failed.set()

        task.add_done_callback(finished)

    async def open(self, replace=None):
        config_response = await self.client.get("/v1/runtime/client-configuration")
        config_response.raise_for_status()
        config = config_response.json()
        if config["ice_transport_policy"] != "all":
            raise RuntimeError("此语音终端需要局域网 ICE 策略 all")
        ice = [
            RTCIceServer(item["urls"], item.get("username"), item.get("credential"))
            for item in config["ice_servers"]
        ]
        self.peer = peer = RTCPeerConnection(RTCConfiguration(iceServers=ice))
        peer.addTrack(self.input)
        self.channel = channel = peer.createDataChannel("chatwaifu-runtime", ordered=True)

        @peer.on("track")
        def receive(track):
            if track.kind == "audio":
                self._spawn(self._play(track))

        @peer.on("connectionstatechange")
        def connection_state():
            if peer.connectionState in {"failed", "closed"}:
                self.failed.set()

        @channel.on("open")
        def channel_open():
            self.ready.set()

        @channel.on("message")
        def message(raw):
            try:
                self._message(json.loads(raw))
            except (ValueError, KeyError, TypeError, asyncio.QueueFull):
                self.failed.set()

        await peer.setLocalDescription(await peer.createOffer())
        offer = {
            "sdp": peer.localDescription.sdp,
            "type": "offer",
            "activation_mode": "wake_word",
            "engine": self.engine,
            "voice_output": self.output,
        }
        if replace:
            offer["replace_pc_id"] = replace
        answer = await self.client.post(f"{self.path}/webrtc/offer", json=offer)
        answer.raise_for_status()
        body = answer.json()
        self.pc_id = body["pc_id"]
        await peer.setRemoteDescription(RTCSessionDescription(body["sdp"], body["type"]))
        await self.ready.wait()
        self._spawn(self._send_receipts())

    def _message(self, msg):
        if not isinstance(msg, dict):
            return
        kind = msg.get("type")
        if kind == "chatwaifu.voice_terminal":
            signal = msg.get("state")
            if signal in {
                "listening",
                "transcribing",
                "thinking",
                "openai_live",
                "hang_up",
                "empty",
                "error",
                "clear_playback",
                "speaking_xiaoai",
                "follow_up",
            }:
                self.signals.put_nowait(signal)
        elif kind == "chatwaifu.live_activity":
            if msg.get("kind") == "user_speaking":
                self.signals.put_nowait("listening" if msg.get("value") else "call")
        elif kind == "chatwaifu.playback_segment":
            self._marker(msg)

    def _marker(self, msg):
        self.last_activity = time.monotonic()
        segment_id = msg["segment_id"]
        if msg["phase"] == "started":
            if len(self.segments) >= 32:
                raise ValueError("Playback markers overflow")
            if any(s["segment_id"] == segment_id for s in self.segments):
                return
            self.segments.append({**msg, "start": None, "buffered": False, "reported": 0})
        elif msg["phase"] == "buffered":
            for segment in self.segments:
                if all(segment[k] == msg[k] for k in ("segment_id", "stream_id", "generation_id")):
                    segment.update(buffered=True, duration_ms=msg["duration_ms"])
                    break

    async def _play(self, track):
        resample = av.AudioResampler(format="s16", layout="mono", rate=48_000)
        while True:
            for frame in resample.resample(await track.recv()):
                data = bytes(frame.planes[0])[: frame.samples * 2]
                self.playout_ms += frame.samples * 1000 / frame.sample_rate
                if self.segments and self.phase != "listening":
                    await self.audio.write(data)
                    await self._advance_playback(data)

    async def _advance_playback(self, data):
        import numpy as np

        segment = self.segments[0]
        if segment["start"] is None:
            if not np.any(np.abs(np.frombuffer(data, "<i2").astype(np.int32)) > 24):
                return
            segment["start"] = self.playout_ms
            self.phase = "speaking"
            self._receipt(segment, "started", 0)
        elapsed = round(self.playout_ms - segment["start"])
        duration = segment["duration_ms"]
        # Leave time for the configured PipeWire playback buffer to drain.
        played = min(duration, max(0, elapsed - 80))
        self.last_activity = time.monotonic()
        if segment["buffered"] and elapsed >= duration + 80:
            self._receipt(segment, "stopped", duration, "ended")
            self.segments.popleft()
            if not self.segments:
                self.phase = "call" if self.engine == "openai_live" else "follow_up"
                self.signals.put_nowait(self.phase)
        elif played - segment["reported"] >= 250 and played < duration:
            segment["reported"] = played
            self._receipt(segment, "progress", played)

    def _receipt(self, segment, phase, played, reason=None):
        self.receipts.put_nowait(
            {
                "command_id": str(uuid4()),
                "schema_version": "1.0",
                "command_type": "cmd.playback.ack",
                "session_id": self.session,
                "generation_id": segment["generation_id"],
                "issuer": "desktop.voice_terminal",
                "issued_at": datetime.now(UTC).isoformat(),
                "payload": {
                    "phase": phase,
                    "stream_id": segment["stream_id"],
                    "segment_id": segment["segment_id"],
                    "played_pts_ms": played,
                    "buffered_ms": 0,
                    "client_clock_ms": int(time.monotonic() * 1000),
                    "transport": "webrtc",
                    "reason": reason,
                },
            }
        )

    async def _send_receipts(self):
        while True:
            command = await self.receipts.get()
            try:
                response = await self.client.post(f"{self.path}/playback/ack", json=command)
                if response.status_code not in {404, 409}:
                    response.raise_for_status()
            finally:
                self.receipts.task_done()

    async def interrupt_output(self):
        while self.segments:
            segment = self.segments.popleft()
            self._receipt(segment, "stopped", segment["reported"], "interrupted")
        await self.audio.flush()

    async def close(self, *, notify=True):
        self.input.stop()
        if self.peer is not None:
            await self.peer.close()
        if self.segments:
            await self.interrupt_output()
        with contextlib.suppress(TimeoutError):
            async with asyncio.timeout(0.75):
                await self.receipts.join()
        for task in list(self.tasks):
            task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)
        await self.audio.flush()
        if notify and self.pc_id is not None:
            with contextlib.suppress(Exception):
                await self.client.delete(f"{self.path}/webrtc", params={"pc_id": self.pc_id})
