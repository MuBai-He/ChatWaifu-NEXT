"""A wake-only raw microphone fallback during audible speaker playback."""

import asyncio
import logging
import time
from collections import deque

import numpy as np
from audio import BYTES, open_capture, stop_process

LOG = logging.getLogger(__name__)


class PlaybackWakeFallback:
    def __init__(self, microphone, speaker, wake_word, microphone_words, speaker_words):
        self.microphone = microphone
        self.reference = f"{speaker}.monitor"
        self.wake_word = wake_word
        self.microphone_words = microphone_words
        self.speaker_words = speaker_words
        self.microphone_frames = deque(maxlen=40)
        self.reference_frames = deque(maxlen=40)
        self.speech = deque(maxlen=125)
        self.captures = []
        self.readers = []
        self.last_microphone = float("-inf")
        self.last_reference = float("-inf")
        self.last_playback = float("-inf")
        self.last_reference_wake = float("-inf")
        self.pending = None
        self.listening = False

    async def __aenter__(self):
        try:
            for source, queue in (
                (self.microphone, self.microphone_frames),
                (self.reference, self.reference_frames),
            ):
                process = await open_capture(source, pinned=True)
                self.captures.append(process)
                self.readers.append(asyncio.create_task(self.read(process.stdout, queue)))
        except BaseException:
            await self.__aexit__()
            raise
        return self

    async def __aexit__(self, *_errors):
        for task in self.readers:
            task.cancel()
        await asyncio.gather(*self.readers, return_exceptions=True)
        for process in self.captures:
            await stop_process(process, drain_stdout=True)

    async def read(self, stream, queue):
        try:
            while True:
                frame = await stream.readexactly(BYTES)
                queue.append((time.monotonic(), frame))
        except asyncio.IncompleteReadError:
            LOG.warning("Playback wake input ended; standard wake remains available")
            queue.clear()

    def idle(self):
        self.microphone_frames.clear()
        self.reference_frames.clear()
        self.speech.clear()
        self.pending = None
        self.last_playback = float("-inf")
        self.last_reference_wake = float("-inf")
        if self.listening:
            self.microphone_words.reset()
            self.speaker_words.reset()
            self.listening = False

    def update(self, clean_frame, now):
        self.speech.append((now, self.rms(clean_frame)))
        while self.reference_frames:
            at, pcm = self.reference_frames.popleft()
            self.last_reference = at
            if self.rms(pcm) >= 0.001:
                self.last_playback = at
            if at - self.last_playback <= 0.65:
                self.listening = True
                if self.speaker_words.accept(pcm, standby=True) == self.wake_word:
                    self.last_reference_wake = at
        if now - self.last_playback > 0.65 or now - self.last_reference > 0.25:
            if self.listening:
                self.idle()
            else:
                self.microphone_frames.clear()
            return False
        while self.microphone_frames:
            at, pcm = self.microphone_frames.popleft()
            self.last_microphone = at
            if self.microphone_words.accept(pcm, standby=True) == self.wake_word:
                if self.pending is None:
                    self.pending = at
        if self.pending is None:
            return False
        if now - self.last_microphone > 0.25 or now - self.pending > 0.9:
            self.pending = None
            return False
        if self.last_reference_wake >= self.pending - 1.7:
            self.pending = None
            return False
        if now - self.pending < 0.35 or self.last_reference < self.pending + 0.22:
            return False
        at, self.pending = self.pending, None
        return self.near_speech(at)

    @staticmethod
    def rms(frame):
        pcm = np.frombuffer(frame, dtype="<i2").astype(np.float32) / 32768.0
        return float(np.sqrt(np.mean(pcm * pcm)))

    def near_speech(self, at):
        background = sorted(level for when, level in self.speech if when <= at - 0.75)
        if len(background) < 12:
            return False
        threshold = max(0.00020, background[len(background) // 3] * 2.8)
        voiced = sum(level >= threshold for when, level in self.speech if at - 0.75 < when <= at)
        return voiced >= 5
