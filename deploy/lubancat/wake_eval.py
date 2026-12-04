"""Record labelled C310 clips and replay them through the standby detector."""

import argparse
import asyncio
import json
import os
import tempfile
import time
import tomllib
import wave
from pathlib import Path

import numpy as np
from audio import BYTES, FRAME, RATE, PulseAudio
from wake import WAKE, WakeWords


async def record_clip(source, path, seconds):
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        raise FileExistsError(path)
    async with PulseAudio(source, sink=None, echo_cancel=False) as audio:
        capture = audio.capture.stdout
        async with asyncio.timeout(3):
            first_frame = await capture.readexactly(BYTES)
        with tempfile.NamedTemporaryFile(dir=path.parent, suffix=".part") as file:
            with wave.open(file, "wb") as output:
                output.setparams((1, 2, RATE, 0, "NONE", "not compressed"))
                output.writeframes(first_frame)
                print(f"录音中 · {seconds} 秒 · {path.name}", flush=True)
                remaining = RATE * seconds - FRAME
                while remaining:
                    frames = min(RATE, remaining)
                    async with asyncio.timeout(3):
                        output.writeframes(await capture.readexactly(frames * 2))
                    remaining -= frames
            os.link(file.name, path)
    print(f"已保存 {path}", flush=True)


def record(args, config):
    # Keep local voice samples and labels readable by the terminal user only.
    os.umask(0o077)
    if args.trials == 1:
        asyncio.run(record_clip(config["source"], args.output, args.seconds))
        return
    for index in range(1, args.trials + 1):
        input(f"第 {index}/{args.trials} 次。按 Enter，看到「录音中」后说话。")
        asyncio.run(record_clip(config["source"], args.output / f"{index:03}.wav", args.seconds))


def replay(detector, path):
    detector.reset()
    hits = []
    frames = 0
    peak = sum_square = 0.0
    started = time.perf_counter()
    with wave.open(str(path), "rb") as audio:
        if (audio.getnchannels(), audio.getsampwidth(), audio.getframerate()) != (1, 2, RATE):
            raise ValueError(f"{path} must be mono PCM16 WAV at {RATE} Hz")
        expected_frames = audio.getnframes()
        if expected_frames == 0:
            raise ValueError(f"{path} is empty")
        while pcm := audio.readframes(FRAME):
            values = np.frombuffer(pcm, "<i2").astype(np.float64) / 32768
            sum_square += float(values @ values)
            peak = max(peak, float(np.max(np.abs(values))))
            frames += len(values)
            if detector.accept(pcm.ljust(BYTES, b"\0"), standby=True) == WAKE:
                hits.append(round(frames / RATE, 3))
    if frames != expected_frames:
        raise ValueError(f"{path} is truncated")
    return {
        "seconds": frames / RATE,
        "hit_seconds_from_clip_start": hits,
        "peak_dbfs": round(20 * np.log10(peak), 1) if peak else None,
        "rms_dbfs": round(10 * np.log10(sum_square / frames), 1) if sum_square else None,
        "replay_wall_seconds": time.perf_counter() - started,
    }


def score(args, config):
    if args.raw:
        config["wake_gain"] = False
    for name in ("model", "keywords", "wake_model_suffix", "wake_denoise_model"):
        value = getattr(args, name)
        if value is not None:
            config[name] = value
    detector = WakeWords(config)
    groups = {}
    for label in ("positive", "negative"):
        root = args.corpus / label
        for path in sorted(root.rglob("*.wav")):
            row = replay(detector, path)
            condition = path.parent.relative_to(root).as_posix()
            groups.setdefault((label, condition), {})[path.name] = row
    if not groups:
        raise ValueError("Expected WAV files under positive/ or negative/ in the corpus")
    summaries = []
    for (label, condition), clips in groups.items():
        duration = sum(row["seconds"] for row in clips.values())
        hit_counts = [len(row["hit_seconds_from_clip_start"]) for row in clips.values()]
        stats = {
            "label": label,
            "condition": condition,
            "clips": len(clips),
            "audio_seconds": round(duration, 3),
            "replay_wall_rtf": round(
                sum(row["replay_wall_seconds"] for row in clips.values()) / duration, 4
            ),
            "results": clips,
        }
        if label == "positive":
            stats["hits"] = sum(count > 0 for count in hit_counts)
            stats["recall"] = round(stats["hits"] / len(clips), 4)
        else:
            stats["false_wakes"] = sum(hit_counts)
            stats["false_wakes_per_hour"] = round(stats["false_wakes"] * 3600 / duration, 3)
        summaries.append(stats)
    fields = (
        "model",
        "keywords",
        "wake_model_suffix",
        "wake_denoise_model",
        "wake_gain",
        "standby_wake_model",
    )
    settings = {key: config[key] for key in fields if key in config}
    print(json.dumps({"settings": settings, "groups": summaries}, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", required=True, type=Path, help="path to voice.toml")
    modes = parser.add_subparsers(dest="action", required=True)
    capture = modes.add_parser("record", help="capture the configured microphone locally")
    capture.add_argument("output", type=Path, help="WAV path, or directory for multiple trials")
    capture.add_argument("--seconds", type=int, default=4)
    capture.add_argument("--trials", type=int, default=1)
    replay_parser = modes.add_parser("score", help="report detections for labelled WAVs")
    replay_parser.add_argument("corpus", type=Path)
    replay_parser.add_argument("--raw", action="store_true", help="disable wake software gain")
    replay_parser.add_argument("--denoise", dest="wake_denoise_model", help="GTCRN ONNX path")
    replay_parser.add_argument("--model", help="keyword model directory")
    replay_parser.add_argument("--model-suffix", dest="wake_model_suffix")
    replay_parser.add_argument("--keywords", help="sherpa-onnx keywords file")
    args = parser.parse_args()
    config = tomllib.loads(args.config.read_text())
    if args.action == "record":
        if not 1 <= args.seconds <= 12 * 3600 or args.trials < 1:
            parser.error("seconds must be between 1 and 43200, and trials must be positive")
        record(args, config)
    else:
        score(args, config)
