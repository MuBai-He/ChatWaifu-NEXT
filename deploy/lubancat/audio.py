"""PipeWire audio and the aiortc input track for the Linux voice terminal."""

import asyncio
import contextlib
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


async def pulse(*arguments):
    process = await asyncio.create_subprocess_exec(
        "pactl", *arguments, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL
    )
    try:
        async with asyncio.timeout(2):
            stdout, _ = await process.communicate()
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()
    if process.returncode:
        raise RuntimeError(f"pactl {arguments[0]} failed")
    return stdout.decode().strip()


async def stop_process(process):
    if process is not None and process.returncode is None:
        with contextlib.suppress(ProcessLookupError):
            process.kill()
        await process.wait()


class PulseAudio:
    def __init__(self, source, sink, echo_cancel):
        self.source = source
        self.sink = sink
        self.echo_cancel = echo_cancel
        self.module = None
        self.capture = None
        self.output = None

    async def __aenter__(self):
        try:
            self.sink = self.sink or await pulse("get-default-sink")
            if self.echo_cancel:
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
            self.capture = await asyncio.create_subprocess_exec(
                "parec",
                f"--device={self.source}",
                "--raw",
                "--format=s16le",
                "--rate=16000",
                "--channels=1",
                "--latency-msec=40",
                stdout=asyncio.subprocess.PIPE,
            )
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
        await self.flush()
        await stop_process(self.capture)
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
