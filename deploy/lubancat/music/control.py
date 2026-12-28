"""Owner controls for the RK music bridge and its local file player."""

import hmac
import json
import logging
import subprocess
import time
from datetime import datetime
from http.server import BaseHTTPRequestHandler

from display import DisplayUnavailable
from receivers import Receiver, sample

LOG = logging.getLogger(__name__)
MUSIC_SUFFIXES = {".mp3", ".flac", ".wav", ".m4a", ".ogg", ".aac", ".opus", ".aiff"}
TRANSPORT = {
    "pause": ("Pause", {}),
    "resume": ("Play", {"Speed": "1"}),
    "next": ("Next", {}),
    "previous": ("Previous", {}),
}


class Refused(ValueError):
    """An operation is unavailable for the currently selected source."""


class LocalLibrary(Receiver):
    def __init__(self, root, holding_sink):
        import gi

        gi.require_version("Gst", "1.0")
        from gi.repository import Gst

        super().__init__("cw2")
        Gst.init(None)
        self.gst = Gst
        self.root = root.resolve()
        self.player = Gst.ElementFactory.make("playbin")
        sink = Gst.ElementFactory.make("pulsesink")
        blank = Gst.ElementFactory.make("fakesink")
        if not self.player or not sink or not blank:
            raise RuntimeError("The local GStreamer player could not be created")
        sink.set_property("device", holding_sink)
        self.player.set_property("audio-sink", sink)
        self.player.set_property("video-sink", blank)
        self.bus = self.player.get_bus()
        self.queue = []
        self.index = 0

    def files(self):
        if not self.root.is_dir():
            return []
        return [
            p
            for p in sorted(self.root.glob("*"))[:1000]
            if p.is_file()
            and p.suffix.casefold() in MUSIC_SUFFIXES
            and p.resolve().parent == self.root
        ]

    def pick(self, query):
        files = self.files()
        if not files:
            raise Refused("本地曲库还没有可播放的音乐")
        if not query:
            return files, 0
        search = query.casefold().strip()
        for i, path in enumerate(files):
            if path.stem.casefold() == search:
                return files, i
        matches = [i for i, path in enumerate(files) if search in path.stem.casefold()]
        if len(matches) != 1:
            raise Refused("请说出曲库里一首明确的曲名")
        return files, matches[0]

    def change_state(self, state):
        if self.player.set_state(state) == self.gst.StateChangeReturn.FAILURE:
            raise Refused("本地播放器无法切换到请求的状态")
        outcome, actual, _pending = self.player.get_state(2 * self.gst.SECOND)
        if outcome == self.gst.StateChangeReturn.FAILURE or actual != state:
            raise Refused("本地播放器没有确认切换")

    def open_track(self, index):
        self.change_state(self.gst.State.NULL)
        self.index = index
        path = self.queue[index]
        self.change_track()
        self.track["title"] = path.stem
        self.player.set_property("uri", path.as_uri())
        self.change_state(self.gst.State.PLAYING)
        self.phase = "playing"

    def start_queue(self, queue, start):
        self.start()
        self.queue = queue
        self.open_track(start)

    def operate(self, action):
        if action in {"pause", "resume"}:
            paused = action == "pause"
            self.change_state(self.gst.State.PAUSED if paused else self.gst.State.PLAYING)
            self.phase = "paused" if paused else "playing"
        else:
            index = self.index + (1 if action == "next" else -1)
            if not 0 <= index < len(self.queue):
                raise Refused("已到达本地播放队列的边界")
            self.open_track(index)

    def end(self):
        self.player.set_state(self.gst.State.NULL)
        self.phase = "ended"

    def poll(self):
        if self.phase not in {"playing", "paused"}:
            return
        gst = self.gst
        while message := self.bus.pop_filtered(
            gst.MessageType.EOS | gst.MessageType.ERROR | gst.MessageType.TAG
        ):
            if message.type == gst.MessageType.EOS:
                if self.index + 1 < len(self.queue):
                    self.open_track(self.index + 1)
                else:
                    self.end()
                return
            if message.type == gst.MessageType.ERROR:
                self.end()
                return
            tags = message.parse_tag()
            for key, field in (
                (gst.TAG_TITLE, "title"),
                (gst.TAG_ARTIST, "artist"),
                (gst.TAG_ALBUM, "album"),
            ):
                found, value = tags.get_string(key)
                if found and value:
                    self.track[field] = value.strip()[:512]
        okay, position = self.player.query_position(gst.Format.TIME)
        if okay and position >= 0:
            self.set_position(position // gst.MSECOND)
        okay, duration = self.player.query_duration(gst.Format.TIME)
        if okay and duration > 0:
            self.track["durationMs"] = duration // gst.MSECOND


def airplay_command(action):
    interface = "org.gnome.ShairportSync.RemoteControl"
    target = ("org.gnome.ShairportSync", "/org/gnome/ShairportSync", interface)
    try:
        available = (
            subprocess.check_output(
                ("busctl", "--user", "get-property", *target, "Available"),
                stderr=subprocess.DEVNULL,
                timeout=2,
                text=True,
            ).strip()
            == "b true"
        )
    except (OSError, subprocess.SubprocessError):
        available = False
    if not available:
        raise Refused("当前 AirPlay 发送端没有开放远控，请在手机上操作")
    method = {"pause": "Pause", "resume": "Play", "next": "Next", "previous": "Previous"}[action]
    try:
        subprocess.run(
            ("busctl", "--user", "call", *target, method),
            check=True,
            timeout=2,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except (OSError, subprocess.SubprocessError) as error:
        raise Refused("AirPlay 发送端没有确认远控请求") from error


class Controls:
    def __init__(self, music, dlna, library):
        self.music, self.dlna, self.library = music, dlna, library

    def operate(self, request):
        action = request.get("action")
        with self.music.change:
            snapshot = self.music.current()
            active = snapshot["state"] if snapshot else {}
            source = snapshot["source"] if snapshot else None
            if action == "status":
                return {"status": "ok", "current": snapshot}
            if action == "clock":
                now = datetime.now().astimezone()
                return {"status": "ok", "hour": now.hour, "minute": now.minute}
            if action == "list":
                return {
                    "status": "ok",
                    "tracks": [p.stem for p in self.library.files()[:40]] if self.library else [],
                }
            if action != "play_local" and action not in TRANSPORT:
                raise Refused("未知音乐操作")
            session = request.get("sessionId")
            starting_local = action == "play_local" and snapshot is None and session is None
            if not starting_local and (
                active.get("phase") not in ("playing", "paused")
                or not isinstance(session, str)
                or not session.strip()
                or active.get("sessionId") != session
            ):
                raise Refused("播放不可用、已结束或会话已变化")
            if action == "play_local":
                if not self.library:
                    raise Refused("本地曲库尚未启用")
                if source in {"airplay", "dlna"} and request.get("switch") is not True:
                    raise Refused("手机正在控制播放，请先明确说要切换到本地曲库")
                queue, start = self.library.pick(request.get("query") or "")
                try:
                    self.library.start_queue(queue, start)
                    self.music.update(self.library.snapshot())
                except (Refused, OSError, RuntimeError):
                    self.library.end()
                    raise
                current = self.music.current()
                if (
                    not current
                    or current["source"] != "cw2"
                    or current["state"]["phase"] != "playing"
                ):
                    self.library.end()
                    raise Refused("板端未确认本地音乐已开始")
                return {"status": "ok", "current": current}
            if source == "cw2" and self.library:
                self.library.operate(action)
                self.music.update(self.library.snapshot())
                return {"status": "ok", "current": self.music.current()}
            if source == "airplay":
                airplay_command(action)
            elif source == "dlna" and self.dlna:
                if action in {"next", "previous"}:
                    supports = sample(self.dlna, "GetCurrentTransportActions").get("Actions", "")
                    if action.upper() not in {
                        value.strip().upper() for value in supports.split(",")
                    }:
                        raise Refused("当前 DLNA 发送端没有提供这个操作")
                command, args = TRANSPORT[action]
                sample(self.dlna, command, args)
            else:
                raise Refused("当前播放来源没有提供这个操作")
            deadline = time.monotonic() + 2.5
            while True:
                current = self.music.current()
                observed = current["state"] if current else {}
                if (
                    observed.get("sessionId") != session
                    or observed.get("phase") not in ("playing", "paused")
                    or current["source"] != source
                ):
                    raise Refused("播放不可用、已结束或会话已变化")
                if (
                    (action == "pause" and observed["phase"] == "paused")
                    or (action == "resume" and observed["phase"] == "playing")
                    or (
                        action in {"next", "previous"}
                        and observed.get("track", {}).get("id") != active.get("track", {}).get("id")
                    )
                ):
                    return {"status": "ok", "current": current}
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise Refused("发送端没有确认操作结果")
                self.music.change.wait(remaining)


class ControlHandler(BaseHTTPRequestHandler):
    def do_POST(self):
        if self.path not in ("/control/v1/action", "/control/v1/display"):
            self.send_error(404)
            return
        if not hmac.compare_digest(
            self.headers.get("Authorization", "").encode(), self.server.auth
        ):
            self.reply(403, {"status": "forbidden"})
            return
        try:
            size = int(self.headers.get("Content-Length", "0"))
            if not 0 < size <= 4096:
                raise ValueError
            self.connection.settimeout(4)
            data = json.loads(self.rfile.read(size))
            if not isinstance(data, dict) or not isinstance(data.get("action"), str):
                raise ValueError
            if data.get("query") is not None and (
                not isinstance(data["query"], str) or len(data["query"]) > 160
            ):
                raise ValueError
        except (OSError, ValueError):
            self.reply(400, {"status": "invalid_request"})
            return
        try:
            if self.path == "/control/v1/display":
                if set(data) != {"action"} or data["action"] not in (
                    "status",
                    "enable",
                    "disable",
                    "reload",
                ):
                    self.reply(400, {"status": "invalid_request"})
                    return
                self.reply(200, self.server.display.operate(data["action"]))
            else:
                self.reply(200, self.server.controls.operate(data))
        except (Refused, DisplayUnavailable) as error:
            self.reply(409, {"status": "unavailable", "message": str(error)})
        except (OSError, ValueError, RuntimeError) as error:
            LOG.warning("Music operation failed: %s", type(error).__name__)
            self.reply(502, {"status": "unconfirmed", "message": "没有收到播放器确认"})

    def reply(self, status, item):
        payload = json.dumps(item, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, *_args):
        pass
