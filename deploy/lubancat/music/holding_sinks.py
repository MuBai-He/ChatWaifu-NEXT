"""Own the two PipeWire-Pulse holding sinks used for music handoff."""

import json
import os
import subprocess
import sys
from pathlib import Path

SINKS = ("cw2_music_airplay", "cw2_music_dlna", "cw2_music_local")


def pulse(*args):
    return subprocess.check_output(["pactl", *args], text=True, timeout=4).strip()


def stop(path):
    if not path.exists():
        return
    expected = json.loads(path.read_text())
    modules = [line.split("\t") for line in pulse("list", "short", "modules").splitlines()]
    for name, module_id in expected.items():
        if name in SINKS and any(
            entry[:2] == [module_id, "module-null-sink"] and f"sink_name={name}" in entry[2].split()
            for entry in modules
        ):
            pulse("unload-module", module_id)
    path.unlink()


def start(path):
    if path.exists():
        stop(path)
    original = pulse("get-default-sink")
    existing = {line.split()[1] for line in pulse("list", "short", "sinks").splitlines()}
    if existing.intersection(SINKS):
        raise RuntimeError("A CW2 holding sink name is already in use")
    modules = {}
    try:
        for name in SINKS:
            modules[name] = pulse(
                "load-module",
                "module-null-sink",
                f"sink_name={name}",
                "channels=2",
                "rate=48000",
                "sink_properties=priority.session=0",
            )
            path.write_text(json.dumps(modules))
        if pulse("get-default-sink") != original:
            pulse("set-default-sink", original)
    except BaseException:
        stop(path)
        raise


if __name__ == "__main__":
    os.umask(0o077)
    state_path = Path(os.environ["XDG_RUNTIME_DIR"]) / "cw2-music-holding.json"
    {"start": start, "stop": stop}[sys.argv[1]](state_path)
