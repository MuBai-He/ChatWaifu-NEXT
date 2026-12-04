"""Always-listening local wake word with on-demand Runtime media."""

import asyncio
import contextlib
import json
import logging
import re
import signal
import time
import tomllib
from collections import deque
from pathlib import Path
from uuid import UUID

import httpx
from audio import BYTES, AdaptiveGain, InputTrack, PulseAudio
from peer import Call
from playback_wake import PlaybackWakeFallback
from wake import HANG_UP, WAKE, WakeWords

LOG = logging.getLogger("chatwaifu-voice")


class Terminal:
    def __init__(self, directory, config, connection, words):
        self.directory = directory
        self.config = config
        self.words = words
        self.connection = connection
        self.gain = AdaptiveGain()
        self.past = deque(maxlen=80)
        self.call = None
        self.output = config.get("output", "local")
        self.connecting = None
        self.chime = None
        self.state = None
        self.wake_at_ms = None
        self.muted = False

    def status(self, state):
        if state == self.state:
            return
        self.state = state
        LOG.info("state=%s", state)
        target = self.directory / "voice-status.json"
        temp = target.with_suffix(".tmp")
        temp.write_text(json.dumps({"state": state, "wake_at_ms": self.wake_at_ms}))
        temp.replace(target)

    def session(self):
        # Desktop updates the file when its current owner session changes.
        try:
            session_id = (self.directory / "voice-session").read_text().strip()
        except FileNotFoundError:
            session_id = self.config.get("session_id", "")
        return str(UUID(session_id)) if session_id else None

    async def stop_call(self):
        if self.chime is not None:
            self.chime.cancel()
            await asyncio.gather(self.chime, return_exceptions=True)
            self.chime = None
        pending, self.connecting = self.connecting, None
        if pending is not None:
            pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)
        call, self.call = self.call, None
        if call is not None:
            await call.close()
        self.words.reset()
        self.past.clear()
        self.gain = AdaptiveGain()

    def connect(self, client, audio, session, engine, initial):
        call = Call(client, session, engine, InputTrack(initial), audio, self.output)
        self.call = call

        async def open_call():
            async with asyncio.timeout(18):
                await call.open()

        self.connecting = asyncio.create_task(open_call(), name=f"connect-{engine}")
        self.status("connecting")

    async def process_signals(self, client, audio, session, now):
        call = self.call
        if call is None:
            return
        if self.connecting is not None and self.connecting.done():
            self.connecting.result()
            self.connecting = None
            call.last_activity = now
            self.status("live" if call.engine == "openai_live" else "listening")
        while not call.signals.empty():
            state = call.signals.get_nowait()
            call.last_activity = now
            if state == "openai_live":
                await self.stop_call()
                if self.output == "local" and self.config.get("live_enabled", False):
                    self.connect(client, audio, session, "openai_live", ())
                else:
                    self.status("live_disabled")
                return
            if state in {"hang_up", "empty", "error"}:
                await self.stop_call()
                self.status("error" if state == "error" else "standby")
                return
            if state == "clear_playback":
                await call.interrupt_output()
                continue
            call.phase = state
            if state == "speaking_xiaoai":
                self.words.reset()
                call.input.frames.clear()
            if state == "listening":
                await call.interrupt_output()
            self.status(state)
        deadline = 30 if call.engine == "openai_live" else 8
        if call.phase in {"listening", "transcribing"}:
            deadline = 30
        if call.phase == "thinking":
            deadline = 110
        if call.phase == "speaking_xiaoai":
            deadline = 50
        if self.connecting is None and now - call.last_activity >= deadline:
            await self.stop_call()
            self.status("standby")

    async def run(self, audio, fallback=None):
        headers = {"Authorization": f"Bearer {self.connection['token']}"}
        async with httpx.AsyncClient(
            base_url=self.connection["base_url"], headers=headers, trust_env=False, timeout=12
        ) as client:
            self.status("unbound")
            session = None
            last_check = 0
            try:
                while True:
                    async with asyncio.timeout(2):
                        raw = await audio.capture.stdout.readexactly(BYTES)
                    now = time.monotonic()
                    if now - last_check >= 0.25:
                        last_check = now
                        muted = (self.directory / "voice-muted").exists()
                        selected = self.session()
                        if selected != session or muted != self.muted:
                            await self.stop_call()
                            session, self.muted = selected, muted
                            self.status("muted" if muted else "standby" if session else "unbound")
                    if fallback is not None and (self.muted or session is None or self.call):
                        fallback.idle()
                    if self.muted or session is None:
                        continue
                    keyword = (
                        None
                        if self.call and self.call.phase == "speaking_xiaoai"
                        else self.words.accept(raw, standby=self.call is None)
                    )
                    if self.call is None:
                        self.past.append(raw)
                        from_fallback = (
                            keyword != WAKE and fallback is not None and fallback.update(raw, now)
                        )
                        if keyword == WAKE or from_fallback:
                            self.wake_at_ms = time.time_ns() // 1_000_000
                            if from_fallback:
                                LOG.info("wake word detected via playback fallback")
                            else:
                                LOG.info("wake word detected")
                            initial = [self.gain.process(frame) for frame in self.past]
                            self.connect(client, audio, session, "cascade", initial)
                            self.chime = asyncio.create_task(
                                audio.play_wake_chime(), name="wake-chime"
                            )
                        continue
                    try:
                        await self.process_signals(client, audio, session, now)
                        current = self.call
                        if current is None:
                            continue
                        if keyword == HANG_UP:
                            await self.stop_call()
                            self.status("standby")
                            continue
                        if current.failed.is_set() or current.input.overrun.is_set():
                            raise RuntimeError(
                                "realtime media disconnected or input queue overflowed"
                            )
                        pcm = raw if current.engine == "openai_live" else self.gain.process(raw)
                        if current.phase != "speaking_xiaoai":
                            current.input.feed(pcm)
                    except (
                        OSError,
                        ValueError,
                        RuntimeError,
                        httpx.HTTPError,
                        TimeoutError,
                    ) as error:
                        LOG.warning("voice call failed: %s", type(error).__name__)
                        await self.stop_call()
                        self.status("error")
            finally:
                await self.stop_call()


async def main(directory):
    config = tomllib.loads((directory / "voice.toml").read_text())
    connection = json.loads((directory / "client-connection.json").read_text())
    source = config["source"]
    if re.fullmatch(r"alsa_input\.usb-046d_081b_[^\s]+", source) is None:
        raise ValueError("Set source to the Logitech C310 PipeWire node")
    words = WakeWords(config)
    terminal = Terminal(directory, config, connection, words)
    loop = asyncio.get_running_loop()
    task = asyncio.current_task()
    for signum in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(signum, task.cancel)
    try:
        async with PulseAudio(
            source,
            config.get("sink"),
            config.get("echo_cancel", True) and terminal.output == "local",
            echo_reference=config.get("echo_reference", "voice_output"),
        ) as audio:
            if config.get("wake_playback_fallback", False) and audio.monitor is not None:
                async with PlaybackWakeFallback(
                    audio.physical_source, audio.sink, WAKE, WakeWords(config), WakeWords(config)
                ) as fallback:
                    await terminal.run(audio, fallback)
            else:
                await terminal.run(audio)
    except asyncio.CancelledError:
        raise
    finally:
        terminal.status("offline")


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser()
    parser.add_argument("config_dir", type=Path)
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    with contextlib.suppress(KeyboardInterrupt, asyncio.CancelledError):
        asyncio.run(main(args.config_dir))
