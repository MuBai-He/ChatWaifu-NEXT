"""Speaker monitor routing and capture lifecycle checks."""

import asyncio
import sys
import unittest
from struct import pack
from unittest.mock import AsyncMock, Mock, patch

from audio import PulseAudio, monitor_links_ready, stop_process
from playback_wake import PlaybackWakeFallback


class SpeakerMonitorTests(unittest.IsolatedAsyncioTestCase):
    def test_reference_needs_both_channels_on_selected_output(self):
        graph = """cw2_voice_monitor_microphone:input_MONO
  |<- c310:capture_MONO
cw2_voice_monitor_reference:input_FL
  |<- speaker:monitor_FL
cw2_voice_monitor_reference:input_FR
  |<- speaker:monitor_FR
"""
        self.assertTrue(monitor_links_ready(graph, "c310", "speaker"))
        self.assertFalse(monitor_links_ready(graph, "c310", "other-speaker"))
        self.assertFalse(
            monitor_links_ready(graph.replace("  |<- speaker:monitor_FR", ""), "c310", "speaker")
        )

    async def test_teardown_drains_buffered_pcm_after_consumer_stops(self):
        process = await asyncio.create_subprocess_exec(
            sys.executable,
            "-c",
            'import os, time; os.write(1, b"x" * 8192); os.write(2, b"ready"); time.sleep(60)',
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            limit=1024,
        )
        try:
            async with asyncio.timeout(3):
                self.assertEqual(await process.stderr.readexactly(5), b"ready")
                await stop_process(process, drain_stdout=True)
            self.assertIsNotNone(process.returncode)
        finally:
            if process.returncode is None:
                await stop_process(process, drain_stdout=True)

    def test_fallback_accepts_clean_speech_and_vetoes_speaker_wake(self):
        ordinary, hit, quiet, speech = (pack("<h", value) * 320 for value in (100, 120, 5, 40))

        def detect(pcm, **_kwargs):
            return "wake" if pcm == hit else None

        for label, speaker_replays, near_voice, expected in (
            ("near speaker", False, True, True),
            ("wake word on speaker", True, True, False),
            ("no cleaned speech", False, False, False),
        ):
            with self.subTest(label=label):
                fallback = PlaybackWakeFallback(
                    "mic", "speaker", "wake", Mock(accept=detect), Mock(accept=detect)
                )
                accepted = []
                for frame in range(125):
                    now = frame / 50
                    fallback.reference_frames.append(
                        (now, hit if speaker_replays and frame == 106 else ordinary)
                    )
                    fallback.microphone_frames.append((now, hit if frame == 100 else ordinary))
                    if fallback.update(speech if near_voice and 75 <= frame < 100 else quiet, now):
                        accepted.append(now)
                self.assertEqual(bool(accepted), expected)

    async def test_default_output_change_closes_current_capture_for_rebind(self):
        voice = PulseAudio("c310", None, True, "speaker_monitor")
        voice.sink = "speaker"
        voice.monitor = Mock(wait=AsyncMock(side_effect=TimeoutError))
        voice.capture = Mock()

        with (
            patch("audio.pulse", new=AsyncMock(return_value="other-speaker")),
            patch("audio.stop_process", new=AsyncMock()) as stop,
        ):
            await voice.watch_monitor()
            stop.assert_awaited_once_with(voice.capture)


if __name__ == "__main__":
    unittest.main()
