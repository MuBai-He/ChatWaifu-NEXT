"""PipeWire audio and the aiortc input track for the Linux voice terminal."""

import asyncio
import contextlib
import json
import logging
import time
from collections import deque
from fractions import Fraction

import av
from aiortc import MediaStreamTrack
from aiortc.mediastreams import MediaStreamError

RATE = 16_000
FRAME = 320
BYTES = FRAME * 2
SILENCE = bytes(BYTES)
LOG = logging.getLogger(__name__)
MONITOR_SOURCE = "cw2_voice_monitor_capture"
MONITOR_MIC = "cw2_voice_monitor_microphone"
MONITOR_REFERENCE = "cw2_voice_monitor_reference"


class InputTrack(MediaStreamTrack):
    kind = "audio"

    def __init__(self, buffered=()):
        super().__init__()
        self.frames = deque(buffered, maxlen=600)
        self.overrun = asyncio.Event()
        self.timestamp = 0
        self.next_frame = None

    def feed(self, frame):
        if len(self.frames) == self.frames.maxlen:
            self.overrun.set()
            return
        self.frames.append(frame)

    async def recv(self):
        if self.readyState != "live":
            raise MediaStreamError
        now = time.monotonic()
        self.next_frame = max(self.next_frame or now, now - 0.02)
        await asyncio.sleep(max(0, self.next_frame - now))
        self.next_frame += 0.02
        frame = av.AudioFrame(format="s16", layout="mono", samples=FRAME)
        frame.planes[0].update(self.frames.popleft() if self.frames else SILENCE)
        frame.pts = self.timestamp
        frame.sample_rate = RATE
        frame.time_base = Fraction(1, RATE)
        self.timestamp += FRAME
        return frame


async def audio_command(program, *arguments):
    process = await asyncio.create_subprocess_exec(
        program, *arguments, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL
    )
    try:
        async with asyncio.timeout(2):
            stdout, _ = await process.communicate()
    finally:
        if process.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                process.kill()
            await process.wait()
    if process.returncode:
        raise RuntimeError(f"{program} {arguments[0]} failed")
    return stdout.decode().strip()


async def pulse(*arguments):
    return await audio_command("pactl", *arguments)


async def stop_process(process, *, drain_stdout=False):
    if process is None or (process.returncode is not None and not drain_stdout):
        return
    if process.returncode is None:
        with contextlib.suppress(ProcessLookupError):
            process.kill()
    if drain_stdout and process.stdout is not None:
        # When a reader has stopped, asyncio may pause the pipe transport with
        # buffered PCM. Drain the terminated child's pipe before waiting for EOF.
        await process.stdout.read()
    await process.wait()


async def open_capture(source, *, pinned=False):
    options = (
        ("--property=node.dont-reconnect=true", "--property=node.dont-fallback=true")
        if pinned
        else ()
    )
    return await asyncio.create_subprocess_exec(
        "parec",
        *options,
        f"--device={source}",
        "--raw",
        "--format=s16le",
        "--rate=16000",
        "--channels=1",
        "--latency-msec=40",
        stdout=asyncio.subprocess.PIPE,
    )


def monitor_arguments(source, sink):
    fixed_target = {"node.dont-reconnect": True, "node.dont-fallback": True}
    return json.dumps(
        {
            "monitor.mode": True,
            "audio.rate": 48000,
            "audio.position": ["FL", "FR"],
            "node.latency": "480/48000",
            "capture.props": {
                **fixed_target,
                "node.name": MONITOR_MIC,
                "target.object": source,
                "audio.position": ["MONO"],
            },
            "source.props": {
                "node.name": MONITOR_SOURCE,
                "audio.position": ["MONO"],
                "priority.session": 0,
            },
            "sink.props": {
                **fixed_target,
                "node.name": MONITOR_REFERENCE,
                "target.object": sink,
            },
        },
        ensure_ascii=True,
    )


def monitor_links_ready(graph, source, sink):
    incoming = set()
    port = ""
    for line in graph.splitlines():
        if not line.startswith((" ", "	")):
            port = line.strip()
        elif (link := line.strip()).startswith("|<- "):
            incoming.add((port, link[4:]))
    return {
        (f"{MONITOR_MIC}:input_MONO", f"{source}:capture_MONO"),
        (f"{MONITOR_REFERENCE}:input_FL", f"{sink}:monitor_FL"),
        (f"{MONITOR_REFERENCE}:input_FR", f"{sink}:monitor_FR"),
    }.issubset(incoming)


class PulseAudio:
    def __init__(self, source, sink, echo_cancel, echo_reference="voice_output"):
        if echo_reference not in ("voice_output", "speaker_monitor"):
            raise ValueError("echo_reference must be voice_output or speaker_monitor")
        self.source = source
        self.physical_source = source
        self.sink = sink
        self.follow_default_sink = not sink or sink == "@DEFAULT_SINK@"
        self.echo_cancel = echo_cancel
        self.echo_reference = echo_reference
        self.module = None
        self.monitor = None
        self.monitor_watch = None
        self.capture = None
        self.output = None

    async def __aenter__(self):
        try:
            use_monitor = self.echo_cancel and self.echo_reference == "speaker_monitor"
            if not self.sink or (use_monitor and self.follow_default_sink):
                self.sink = await pulse("get-default-sink")
            if use_monitor:
                try:
                    await self.start_monitor()
                except TimeoutError as error:
                    raise RuntimeError(
                        "PipeWire could not link the microphone and both speaker monitor channels"
                    ) from error
            elif self.echo_cancel:
                self.module = await pulse(
                    "load-module",
                    "module-echo-cancel",
                    f"source_master={self.source}",
                    f"sink_master={self.sink}",
                    "source_name=cw2_voice_capture",
                    "sink_name=cw2_voice_playback",
                    "aec_method=webrtc",
                    "source_dont_move=true",
                    "sink_dont_move=true",
                )
                self.source = "cw2_voice_capture"
                self.sink = "cw2_voice_playback"
            self.capture = await open_capture(self.source, pinned=self.monitor is not None)
            if self.monitor is not None:
                self.monitor_watch = asyncio.create_task(self.watch_monitor())
        except BaseException:
            await self.__aexit__()
            raise
        return self

    async def play_wake_chime(self):
        import numpy as np

        # A short bell with a soft attack, on the same echo-cancelled sink as speech.
        t = np.arange(7680) / 48_000
        envelope = np.minimum(t / 0.008, 1) * np.exp(-30 * t) * np.minimum((0.16 - t) / 0.01, 1)
        pcm = (4000 * envelope * np.sin(2 * np.pi * 880 * t)).astype("<i2").tobytes()
        process = None
        try:
            async with asyncio.timeout(2):
                process = await asyncio.create_subprocess_exec(
                    "pacat",
                    f"--device={self.sink}",
                    "--raw",
                    "--format=s16le",
                    "--rate=48000",
                    "--channels=1",
                    "--latency-msec=40",
                    "--stream-name=CW2 wake chime",
                    stdin=asyncio.subprocess.PIPE,
                )
                await process.communicate(pcm)
                if process.returncode:
                    raise RuntimeError(f"pacat exited with {process.returncode}")
        except (OSError, RuntimeError, TimeoutError) as error:
            logging.getLogger(__name__).warning("Wake chime unavailable: %s", error)
        finally:
            await stop_process(process)

    async def start_monitor(self):
        names = await pulse("list", "short", "sources")
        if any(line.split()[1:2] == [MONITOR_SOURCE] for line in names.splitlines()):
            raise RuntimeError("CW2 speaker monitor capture is already running")
        self.monitor = await asyncio.create_subprocess_exec(
            "pw-cli", "-m", stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.DEVNULL
        )
        config = monitor_arguments(self.physical_source, self.sink)
        self.monitor.stdin.write(f"load-module libpipewire-module-echo-cancel {config}\n".encode())
        await self.monitor.stdin.drain()
        async with asyncio.timeout(4):
            while self.monitor.returncode is None:
                graph = await audio_command("pw-link", "-l")
                names = await pulse("list", "short", "sources")
                source_ready = any(
                    line.split()[1:2] == [MONITOR_SOURCE] for line in names.splitlines()
                )
                if source_ready and monitor_links_ready(graph, self.physical_source, self.sink):
                    self.source = MONITOR_SOURCE
                    LOG.info("Voice echo reference uses physical output monitor %s", self.sink)
                    return
                await asyncio.sleep(0.1)
        raise RuntimeError("PipeWire speaker monitor stopped during initialization")

    async def watch_monitor(self):
        while True:
            try:
                async with asyncio.timeout(2):
                    await self.monitor.wait()
                reason = "PipeWire echo monitor exited"
                break
            except TimeoutError:
                pass
            try:
                if self.follow_default_sink and self.sink != await pulse("get-default-sink"):
                    reason = "default audio output changed"
                    break
                graph = await audio_command("pw-link", "-l")
                if not monitor_links_ready(graph, self.physical_source, self.sink):
                    reason = "speaker monitor reference or microphone link disconnected"
                    break
            except (OSError, RuntimeError, TimeoutError):
                reason = "checking speaker monitor routing failed"
                break
        LOG.warning("Restarting the voice capture after %s", reason)
        # Terminal.run sees EOF and tears down the current voice call. systemd
        # starts a fresh terminal whose monitor is paired with the new output.
        await stop_process(self.capture)

    async def write(self, frame):
        if self.output is None:
            self.output = await asyncio.create_subprocess_exec(
                "pacat",
                f"--device={self.sink}",
                "--raw",
                "--format=s16le",
                "--rate=48000",
                "--channels=1",
                "--latency-msec=40",
                stdin=asyncio.subprocess.PIPE,
            )
        self.output.stdin.write(frame)
        async with asyncio.timeout(0.3):
            await self.output.stdin.drain()

    async def flush(self):
        output, self.output = self.output, None
        await stop_process(output)

    async def __aexit__(self, *_args):
        if self.monitor_watch is not None:
            self.monitor_watch.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self.monitor_watch
        await self.flush()
        await stop_process(self.capture, drain_stdout=True)
        await stop_process(self.monitor)
        if self.module is not None:
            with contextlib.suppress(RuntimeError, TimeoutError):
                await pulse("unload-module", self.module)


class AdaptiveGain:
    """Smooth the gain on voiced frames and bound gain and peak level."""

    def __init__(self):
        self.noise = 10 ** (-46 / 20)
        self.gain = 1.0

    def process(self, frame):
        import numpy as np

        pcm = np.frombuffer(frame, dtype="<i2").astype(np.float32) / 32768
        rms = float(np.sqrt(np.mean(pcm**2)))
        voiced = rms >= max(0.004, self.noise * 2.6)
        if not voiced:
            self.noise = 0.96 * self.noise + 0.04 * rms
        target = min(10 ** (12 / 20), max(0.25, 10 ** (-23 / 20) / rms)) if voiced else 1
        step = 0.12 if target > self.gain else 0.36
        end = self.gain + step * (target - self.gain)
        gain = np.linspace(self.gain, end, FRAME, dtype=np.float32)
        self.gain = end
        if not voiced:
            gain = np.minimum(gain, 1)
        return np.rint(np.clip(pcm * gain, -0.708, 0.708) * 32768).astype("<i2").tobytes()
