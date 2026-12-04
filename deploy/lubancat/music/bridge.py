"""Loopback music status and optional hardware playback handoff for RK3588."""

import argparse
import base64
import binascii
import ipaddress
import json
import logging
import os
import secrets
import select
import signal
import socket
import stat
import struct
import subprocess
import threading
import time
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from control import ControlHandler, Controls, LocalLibrary, Refused
from display import Display
from metadata import MAX_ARTWORK, MediaResources
from online_catalog import PROVIDERS
from receivers import DLNA, AirPlay

LOG = logging.getLogger(__name__)


def command(*args):
    return subprocess.run(
        args, check=True, text=True, capture_output=True, timeout=3
    ).stdout.strip()


class KodiOutput:
    """Music receivers write into private sinks, with no physical output until selected."""

    def __init__(self, kodi_port, output, inputs, kodi_unit, event_port=None):
        self.kodi_port = kodi_port
        self.kodi_unit = kodi_unit
        self.event_port = event_port
        self.output = output
        self.inputs = inputs
        self.link = None

    def kodi(self, method, params=None):
        data = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}})
        with socket.create_connection(("127.0.0.1", self.kodi_port), timeout=2) as peer:
            peer.sendall(data.encode())
            deadline = time.monotonic() + 2
            buffer = bytearray()
            while len(buffer) < 64 * 1024:
                peer.settimeout(max(0.01, deadline - time.monotonic()))
                chunk = peer.recv(4096)
                if not chunk:
                    break
                buffer.extend(chunk)
                try:
                    body = json.loads(buffer)
                except (json.JSONDecodeError, UnicodeDecodeError):
                    if time.monotonic() < deadline:
                        continue
                    break
                if body.get("id") == 1 and "result" in body:
                    return body["result"]
                break
        raise ValueError(f"Kodi rejected or did not return {method}")

    def pause_kodi(self):
        unit = command(
            "systemctl",
            "--user",
            "show",
            self.kodi_unit,
            "--property=ActiveState",
            "--value",
        )
        if unit in {"inactive", "failed"}:
            return
        if unit != "active":
            raise ValueError(f"Kodi service is {unit}")
        paused_video = False
        for player in self.kodi("Player.GetActivePlayers"):
            if player.get("type") != "video":
                continue
            player_id = player["playerid"]
            properties = self.kodi(
                "Player.GetProperties", {"playerid": player_id, "properties": ["speed"]}
            )
            if properties["speed"] != 0:
                result = self.kodi("Player.PlayPause", {"playerid": player_id, "play": False})
                if result["speed"] != 0:
                    raise ValueError("Kodi did not confirm a pause")
                paused_video = True
        if paused_video and self.event_port:
            self.minimize_video_window()

    def minimize_video_window(self):
        # Kodi EventServer v2, PT_ACTION with ACTION_EXECBUILTIN. Only the
        # configured localhost EventServer receives the fixed Minimize action.
        action = b"\x01Minimize\x00"
        header = struct.pack(
            "!4sBBHIIHI10x", b"XBMC", 2, 0, 10, 1, 1, len(action), secrets.randbits(32)
        )
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as peer:
                peer.sendto(header + action, ("127.0.0.1", self.event_port))
        except OSError:
            LOG.warning("Kodi paused but its window minimize request was not sent")

    def open(self, source):
        self.close()
        self.pause_kodi()
        sink = self.inputs[source]
        output = self.output
        if output == "@DEFAULT_SINK@":
            output = command("pactl", "get-default-sink")
        if output in self.inputs.values():
            raise ValueError("The physical output cannot be a music holding sink")
        # Capture from the isolated receiver sink only after Kodi is paused.
        self.link = command(
            "pactl",
            "load-module",
            "module-loopback",
            f"source={sink}.monitor",
            f"sink={output}",
            "latency_msec=40",
            "source_dont_move=true",
            "sink_dont_move=true",
        )

    def close(self):
        if self.link is not None:
            command("pactl", "unload-module", self.link)
            self.link = None


class Music:
    def __init__(self, output=None, resources=None, library=None):
        self.output = output
        self.library = library
        self.resources = resources if resources is not None else MediaResources()
        self.change = threading.Condition()
        self.sequence = 0
        self.payload = None
        self.active = None
        self.audible = None
        self.previous = {}
        self.versions = {}

    def update(self, data):
        state = data["state"]
        phase = state["phase"]
        source = data["source"]
        session = state.get("sessionId", state.get("lastSessionId"))
        key = (source, data["epoch"], session)
        with self.change:
            epoch, revision = data["epoch"], data["revision"]
            known_epoch, known_revision = self.versions.get(source, (None, 0))
            if known_epoch == epoch and known_revision >= revision:
                return
            self.versions[source] = (epoch, revision)
            previous = self.previous.get(source)
            if phase != "unavailable":
                self.previous[source] = (key, phase)
            # Recovery and metadata updates cannot reclaim an output taken by a newer source.
            if phase == "playing" and previous != (key, phase):
                if self.library and self.active and self.active[0] == "cw2" and source != "cw2":
                    self.library.end()
                self.active = key
            if self.active != key:
                return
            try:
                target = key if phase == "playing" else None
                if self.output and target != self.audible:
                    if target:
                        self.output.open(source)
                        LOG.info("Opened music output for %s", source)
                    else:
                        self.output.close()
                    self.audible = target
            except (OSError, ValueError, subprocess.SubprocessError) as error:
                LOG.warning("Music output handoff failed: %s", type(error).__name__)
                state = {"phase": "unavailable", "lastSessionId": session}
                data = {**data, "state": state}
            self._publish(data)
            if state["phase"] == "ended":
                # Keep the end event for connected viewers. New readers see no active session.
                self.active = None

    def _publish(self, data):
        self.payload = (
            data if data["state"]["phase"] == "unavailable" else self.resources.bind(data)
        )
        self.sequence += 1
        self.change.notify_all()

    def current(self):
        return self.payload if self.active else None


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def do_POST(self):
        host = self.headers.get("Host", "")
        if (
            self.path != "/display/v1/client"
            or self.headers.get("X-CW2-Kiosk") != "1"
            or host.partition(":")[0] != "127.0.0.1"
            or self.headers.get("Origin", "http://" + host) != "http://" + host
        ):
            self.send_error(404)
            return
        try:
            size = int(self.headers.get("Content-Length", "0"))
            if not 0 < size <= 256:
                raise ValueError
            self.connection.settimeout(3)
            body = json.loads(self.rfile.read(size))
            if not isinstance(body, dict) or not isinstance(body.get("page"), str):
                raise ValueError
            ack = body.get("ack")
            if ack is not None and not isinstance(ack, str):
                raise ValueError
            reply = self.server.display.heartbeat(body["page"], ack)
        except (OSError, ValueError):
            self.send_error(400)
            return
        payload = json.dumps(reply).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def do_GET(self):
        music = self.server.music
        if self.path == "/music/v1/now-playing":
            with music.change:
                data = json.dumps(music.current()).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        elif self.path == "/music/v1/events":
            if not self.server.subscribers.acquire(blocking=False):
                self.send_error(503)
                return
            try:
                self.events(music)
            except (BrokenPipeError, ConnectionResetError, TimeoutError):
                pass
            finally:
                self.server.subscribers.release()
        elif self.path.startswith(("/music/v1/lyrics/", "/music/v1/artwork/")):
            self.asset(music)
        else:
            self.send_error(404)

    def asset(self, music):
        with music.change:
            binding = music.resources.bindings.get(self.path)
        if binding is None:
            self.send_error(404)
            return
        try:
            content_type, data = music.resources.resolve(binding)
        except (OSError, ValueError, TypeError):
            self.send_error(503)
            return
        with music.change:
            current = music.resources.bindings.get(self.path) == binding
        if not current or content_type is None or data is None:
            self.send_error(404)
            return
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        try:
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def events(self, music):
        self.close_connection = True
        self.connection.settimeout(5)
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Accel-Buffering", "no")
        self.send_header("Connection", "close")
        self.end_headers()
        with music.change:
            sequence, initial = music.sequence, music.current()
        self.send_snapshot(initial)
        while not self.server.stop.is_set():
            with music.change:
                changed = music.change.wait_for(
                    lambda seen=sequence: music.sequence != seen or self.server.stop.is_set(),
                    timeout=10,
                )
                sequence, data = music.sequence, music.payload
            if changed:
                self.send_snapshot(data)
            else:
                self.wfile.write(b": keepalive\n\n")
            self.wfile.flush()

    def send_snapshot(self, data):
        self.wfile.write(f"data: {json.dumps(data)}\n\n".encode())
        self.wfile.flush()

    def log_message(self, *_args):
        pass


def poll_dlna(endpoint, music, stop):
    source = DLNA(endpoint)
    while not stop.is_set():
        try:
            source.poll()
        except (OSError, ValueError, ET.ParseError):
            source.phase = "unavailable"
        music.update(source.snapshot())
        stop.wait(0.75)


def fifo_packets(fd, stop):
    buffer = bytearray()
    while not stop.is_set():
        ready, _, _ = select.select([fd], [], [], 0.75)
        if not ready:
            yield None
            continue
        buffer.extend(os.read(fd, 65536))
        while (end := buffer.find(b"</item>")) >= 0:
            frame = buffer[: end + 7]
            del buffer[: end + 7]
            start = frame.rfind(b"<item>")
            if start < 0:
                continue
            try:
                item = ET.fromstring(frame[start:])
                kind = bytes.fromhex(item.findtext("type") or "")
                code = bytes.fromhex(item.findtext("code") or "")
                value = base64.b64decode(item.findtext("data") or "")
                if len(kind) == len(code) == 4:
                    yield kind + code + value
            except (ET.ParseError, ValueError, binascii.Error):
                continue
        if len(buffer) > 2 * 1024 * 1024:
            buffer.clear()


def udp_packets(udp, stop):
    sequence = None
    total = 0
    payload = bytearray()
    stamp = 0.0
    while not stop.is_set():
        try:
            packet = udp.recv(65535)
        except TimeoutError:
            sequence = None
            yield None
            continue
        if not packet.startswith(b"ssncchnk"):
            sequence = None
            yield packet
            continue
        if len(packet) <= 24 or packet[16:24] != b"ssncPICT":
            sequence = None
            continue
        index = int.from_bytes(packet[8:12], "big")
        count = int.from_bytes(packet[12:16], "big")
        if index == 0 and 0 < count <= 2300:
            sequence, total, stamp = 0, count, time.monotonic()
            payload = bytearray(b"ssncPICT")
        if (
            index != sequence
            or count != total
            or time.monotonic() - stamp > 2
            or len(payload) + len(packet) - 24 > MAX_ARTWORK + 8
        ):
            sequence = None
            continue
        payload.extend(packet[24:])
        sequence = index + 1
        if sequence == total:
            yield bytes(payload)
            sequence = None


def read_airplay(packets, music, unit, port, catalog_worker=None):
    source = AirPlay()
    invocation = None
    checked_at = 0.0
    transport_checked_at = 0.0
    disconnected_at = None
    checked_candidate = lookup = None
    for packet in packets:
        if packet is not None:
            if packet.startswith(b"ssncconn") and source.phase in {"playing", "paused"}:
                # Shairport has granted the play lock to an incoming connection.
                source.phase = "ended"
                music.update(source.snapshot())
                disconnected_at = None
            LOG.debug(
                "Shairport event %r %s",
                packet[:8],
                packet[8:9].hex() if packet[:8] == b"corecaps" else "",
            )
            previous = (source.phase, source.track.copy(), source.position, source.session)
            source.event(packet)
            if previous != (source.phase, source.track, source.position, source.session):
                music.update(source.snapshot())
        if catalog_worker is not None:
            candidate = source.catalog_candidate()
            identity = (source.session, candidate)
            if lookup is not None and lookup.done():
                if lookup.result() and identity == checked_candidate:
                    if source.accept_catalog_candidate(candidate):
                        music.update(source.snapshot())
                lookup = None
            if lookup is None and candidate is not None and identity != checked_candidate:
                checked_candidate = identity
                lookup = catalog_worker.submit(music.resources.confirms_airplay_title, candidate)
        now = time.monotonic()
        if (
            source.phase in {"connected", "playing", "paused"}
            and now - transport_checked_at >= 0.75
        ):
            transport_checked_at = now
            try:
                connected = bool(
                    command("ss", "-Htn", "state", "established", f"( sport = :{port} )")
                )
            except (OSError, subprocess.SubprocessError):
                connected = None
            if connected is False:
                if disconnected_at is None:
                    disconnected_at = now
                elif now - disconnected_at >= 1.0:
                    source.phase = "ended"
                    music.update(source.snapshot())
                    disconnected_at = None
            else:
                disconnected_at = None
        if not unit or now - checked_at < 2:
            continue
        checked_at = now
        try:
            current = command(
                "systemctl", "--user", "show", unit, "--property=InvocationID", "--value"
            )
        except (OSError, subprocess.SubprocessError):
            current = ""
        if invocation is not None and invocation != current and source.session:
            source.phase = "unavailable"
            music.update(source.snapshot())
            source = AirPlay()
            disconnected_at = None
        invocation = current


def poll_local(music, stop):
    while not stop.is_set():
        with music.change:
            try:
                music.library.poll()
            except Refused:
                music.library.end()
            music.update(music.library.snapshot())
        stop.wait(0.5)


def serve_controls(address, port, token, controls, stop, display):
    while not stop.is_set():
        try:
            with ThreadingHTTPServer((address, port), ControlHandler) as server:
                server.timeout = 0.5
                server.auth = b"Bearer " + token
                server.controls = controls
                server.display = display
                while not stop.is_set():
                    server.handle_request()
        except OSError:
            LOG.warning("Music controls are waiting for the configured private interface")
            stop.wait(4)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--http-port", type=int, default=18783)
    parser.add_argument("--airplay-udp", type=int, default=18782)
    parser.add_argument("--airplay-port", type=int, default=5002)
    parser.add_argument("--airplay-fifo", type=Path)
    parser.add_argument("--airplay-unit", default="rk-airplay-audio.service")
    parser.add_argument("--dlna-url")
    parser.add_argument("--lyrics-catalog", type=Path)
    parser.add_argument("--lrclib", action="store_true")
    parser.add_argument("--lyrics-provider", choices=PROVIDERS, action="append", default=[])
    parser.add_argument("--dlna-media-origin", action="append", default=[])
    parser.add_argument("--control-address")
    parser.add_argument("--control-port", type=int, default=18794)
    parser.add_argument("--control-token-file", type=Path)
    parser.add_argument("--music-library", type=Path)
    parser.add_argument("--cw2-sink")
    parser.add_argument("--kodi-port", type=int)
    parser.add_argument("--kodi-event-port", type=int)
    parser.add_argument("--kodi-unit", default="rk-bili-cast.service")
    parser.add_argument("--output-sink")
    parser.add_argument("--airplay-sink")
    parser.add_argument("--dlna-sink")
    args = parser.parse_args()
    output = None
    if args.kodi_port is not None:
        if not all([args.output_sink, args.airplay_sink, args.dlna_sink]):
            parser.error("Handoff requires two isolated receiver sinks and an output sink")
        sink_names = {args.output_sink, args.airplay_sink, args.dlna_sink}
        if len(sink_names) != 3 or args.cw2_sink in sink_names:
            parser.error("Each receiver sink and the physical output must be distinct")
        output = KodiOutput(
            args.kodi_port,
            args.output_sink,
            {
                "airplay": args.airplay_sink,
                "dlna": args.dlna_sink,
                **({"cw2": args.cw2_sink} if args.cw2_sink else {}),
            },
            args.kodi_unit,
            args.kodi_event_port,
        )
    logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"))
    resources = MediaResources(
        args.lyrics_catalog, args.lrclib, args.dlna_media_origin, providers=args.lyrics_provider
    )
    if args.music_library and (not output or not args.cw2_sink):
        parser.error("A distinct local holding sink is needed for the music library")
    control_token = None
    if args.control_address:
        bind = ipaddress.ip_address(args.control_address)
        if not (bind.version == 4 and bind.is_private and not bind.is_unspecified):
            parser.error("Music controls require a specific private IPv4 address")
        if not args.control_token_file:
            parser.error("Authenticated controls require a token file")
        control_token = args.control_token_file.read_bytes().strip()
        if len(control_token) < 32:
            parser.error("The control token is too short")
    library = LocalLibrary(args.music_library, args.cw2_sink) if args.music_library else None
    music = Music(output, resources, library)
    stop = threading.Event()
    for signum in (signal.SIGTERM, signal.SIGINT):
        signal.signal(signum, lambda *_: stop.set())
    with ExitStack() as resources_stack:
        catalog_worker = (
            resources_stack.enter_context(ThreadPoolExecutor(max_workers=1))
            if args.lyrics_provider
            else None
        )
        if args.airplay_fifo:
            try:
                os.mkfifo(args.airplay_fifo, 0o600)
            except FileExistsError:
                pass
            fd = os.open(args.airplay_fifo, os.O_RDWR | os.O_NONBLOCK | os.O_NOFOLLOW)
            resources_stack.callback(os.close, fd)
            if not stat.S_ISFIFO(os.fstat(fd).st_mode):
                parser.error("AirPlay input must be a dedicated FIFO")
            packets = fifo_packets(fd, stop)
        else:
            udp = resources_stack.enter_context(socket.socket(socket.AF_INET, socket.SOCK_DGRAM))
            udp.bind(("127.0.0.1", args.airplay_udp))
            udp.settimeout(0.75)
            packets = udp_packets(udp, stop)
        with ThreadingHTTPServer(("127.0.0.1", args.http_port), Handler) as server:
            server.music, server.stop = music, stop
            server.display = Display()
            server.subscribers = threading.BoundedSemaphore(8)
            server.timeout = 0.5
            workers = [
                threading.Thread(
                    target=read_airplay,
                    args=(packets, music, args.airplay_unit, args.airplay_port, catalog_worker),
                    daemon=True,
                )
            ]
            if args.dlna_url:
                workers.append(
                    threading.Thread(
                        target=poll_dlna, args=(args.dlna_url, music, stop), daemon=True
                    )
                )
            if library:
                workers.append(threading.Thread(target=poll_local, args=(music, stop), daemon=True))
            if control_token:
                workers.append(
                    threading.Thread(
                        target=serve_controls,
                        args=(
                            args.control_address,
                            args.control_port,
                            control_token,
                            Controls(music, args.dlna_url, library),
                            stop,
                            server.display,
                        ),
                        daemon=True,
                    )
                )
            for worker in workers:
                worker.start()
            LOG.info("Music bridge listening on loopback port %s", args.http_port)
            try:
                while not stop.is_set():
                    server.handle_request()
            finally:
                stop.set()
                with music.change:
                    music.change.notify_all()
                for worker in workers:
                    worker.join()
                if library:
                    library.end()
                if output:
                    output.close()


if __name__ == "__main__":
    main()
