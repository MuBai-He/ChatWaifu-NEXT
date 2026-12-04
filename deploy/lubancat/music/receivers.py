"""Normalize Shairport metadata and a local UPnP AVTransport endpoint."""

import logging
import time
import urllib.request
import uuid
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field

from metadata import MAX_ARTWORK, MAX_LYRICS, image_type

LOG = logging.getLogger(__name__)
AV_TRANSPORT = "urn:schemas-upnp-org:service:AVTransport:1"
SOAP = "http://schemas.xmlsoap.org/soap/envelope/"
MAX_XML = 256 * 1024
XML_FIELDS = {"title": "title", "artist": "artist", "album": "album"}
AIR_FIELDS = {b"minm": "title", b"asar": "artist", b"asal": "album"}


def new_id():
    return uuid.uuid4().hex


def bounded_xml(raw):
    if len(raw) > MAX_XML or b"<!doctype" in raw.lower().replace(b"\0", b""):
        raise ValueError("Unexpected UPnP XML")
    return ET.fromstring(raw)


def seconds_ms(value):
    try:
        h, m, s = value.split(":")
        result = int((int(h) * 3600 + int(m) * 60 + float(s)) * 1000)
        return result if result >= 0 else None
    except (AttributeError, ValueError, OverflowError):
        return None


def sample(endpoint, action, arguments=None):
    envelope = ET.Element(ET.QName(SOAP, "Envelope"))
    body = ET.SubElement(envelope, ET.QName(SOAP, "Body"))
    method = ET.SubElement(body, ET.QName(AV_TRANSPORT, action))
    for name, value in {"InstanceID": "0", **(arguments or {})}.items():
        ET.SubElement(method, name).text = value
    request = urllib.request.Request(
        endpoint,
        data=ET.tostring(envelope),
        headers={
            "Content-Type": 'text/xml; charset="utf-8"',
            "SOAPAction": f'"{AV_TRANSPORT}#{action}"',
        },
    )
    with urllib.request.urlopen(request, timeout=2) as response:
        root = bounded_xml(response.read(MAX_XML + 1))
    action_result = root.find(f".//{{{AV_TRANSPORT}}}{action}Response")
    if action_result is None:
        raise ValueError(f"No {action} response")
    return {child.tag.rsplit("}", 1)[-1]: child.text or "" for child in action_result}


@dataclass
class Receiver:
    source: str
    epoch: str = field(default_factory=new_id)
    revision: int = 0
    session: str | None = None
    track: dict = field(default_factory=dict)
    position: int | None = None
    phase: str = "idle"
    position_at: float | None = None
    observed_at: int | None = None

    def start(self):
        self.session = new_id()
        self.phase = "connected"
        self.change_track()

    def change_track(self):
        self.track = {"id": new_id()}
        self.position = None
        self.position_at = None
        self.observed_at = None

    def set_position(self, position):
        self.position = position
        self.position_at = time.monotonic()
        self.observed_at = int(time.time() * 1000)

    def pause(self):
        if self.phase == "playing" and self.position is not None and self.position_at is not None:
            elapsed = round((time.monotonic() - self.position_at) * 1000)
            self.set_position(
                min(self.track.get("durationMs", self.position + elapsed), self.position + elapsed)
            )
        self.phase = "paused"

    def snapshot(self):
        self.revision += 1
        state = {"phase": self.phase}
        if self.session and self.phase in {"connected", "playing", "paused", "ended"}:
            state["sessionId"] = self.session
        if self.session and self.phase == "unavailable":
            state["lastSessionId"] = self.session
        if self.phase in {"playing", "paused"}:
            state["track"] = dict(self.track)
            if self.position is not None:
                state["positionMs"] = self.position
        return {
            "version": 1,
            "source": self.source,
            "epoch": self.epoch,
            "revision": self.revision,
            "observedAtMs": self.observed_at if "positionMs" in state else int(time.time() * 1000),
            "state": state,
        }


class AirPlay(Receiver):
    def __init__(self):
        super().__init__("airplay")
        self.reset_stream_metadata()

    def reset_stream_metadata(self):
        self.batch = None
        self.track_key = None
        self.sample_rate = None
        self.pending_progress = None
        self.metadata_stamp = b""
        self.picture_stamp = None
        self.picture = None
        self.pending_picture = None
        self.stream_stopped = False
        self.lyrics_in_title = False
        self.previous_title = None
        self.catalog_metadata = None
        self.catalog_hold_until = 0.0
        self.title_updates = 0
        self.rtp_window = None
        self.rtp_timeline = 0
        self.rtp_revision = 0
        self.rtp_duration = None

    def event(self, packet):
        kind, code, value = packet[:4], packet[4:8], packet[8:]
        if kind == b"ssnc":
            self.event_transport(code, value)
        elif kind == b"core" and self.session and self.phase != "ended":
            if code == b"caps":
                self.classic_play_status(value)
                return
            target = self.batch if self.batch is not None else {}
            if code in AIR_FIELDS:
                target[AIR_FIELDS[code]] = value.decode("utf-8", "replace").strip("\0 ")[:512]
            if code == b"mper" and len(value) == 8:
                target["key"] = value.hex()
            if code == b"astm" and len(value) == 4:
                target["durationMs"] = int.from_bytes(value, "big")
            if self.batch is None and target:
                self.apply_track(target)

    def classic_play_status(self, value):
        if self.stream_stopped:
            return
        if value == b"\x02" and self.phase == "playing":
            self.pause()
        elif value == b"\x01" and self.phase == "paused":
            self.event_transport(b"prsm", b"")

    def catalog_candidate(self):
        if (
            self.lyrics_in_title
            or not self.catalog_metadata
            or self.phase not in {"playing", "paused"}
        ):
            return None
        artist, _, title = self.catalog_metadata["artist"].rpartition("/")
        duration = self.track.get("durationMs") or self.rtp_duration
        if not duration or not 0 < duration <= 3600000:
            return None
        return title.strip(), artist.strip(), self.catalog_metadata["album"], duration

    def accept_catalog_candidate(self, key):
        if key != self.catalog_candidate():
            return False
        self.lyrics_in_title = True
        self.apply_track(self.catalog_metadata.copy(), preserve_track=True)
        self.track.setdefault("durationMs", key[3])
        return True

    def normalize_lyric_title(self, incoming):
        raw_title = incoming.get("title")
        raw_artist = incoming.get("artist", "")
        album = incoming.get("album")
        artist, _, song = raw_artist.rpartition("/")
        artist, song = artist.strip(), song.strip()
        if not (raw_title and artist and song and album):
            if raw_title:
                self.previous_title = self.catalog_metadata = None
                self.catalog_hold_until = 0.0
            return False, False

        # This sender format repeats the song after the artist separator and
        # puts the current lyric in the title. The actual album can be distinct.
        # Ordinary artist credits can also contain a slash. Confirm changes on
        # the same RTP track before interpreting that case as live lyrics.
        self.catalog_metadata = incoming.copy()
        previous = self.previous_title
        group = (raw_artist, album, self.rtp_timeline)
        self.previous_title = (group, raw_title, self.rtp_revision)
        learned = False
        if not self.lyrics_in_title:
            if song == album:
                self.lyrics_in_title = True
            elif previous and previous[0] == group and raw_title != previous[1]:
                if previous[2] and previous[2] < self.rtp_revision:
                    self.title_updates += 1
                learned = self.title_updates >= 2
                self.lyrics_in_title = learned
            elif not previous or previous[0] != group:
                self.title_updates = 0
        if not self.lyrics_in_title:
            # Allow ambiguous artist/title packets to settle before sending
            # the title to a catalog, where it could be a live lyric.
            if not previous or previous[0] != group or previous[1] != raw_title:
                self.catalog_hold_until = time.monotonic() + 12
            return False, False

        self.catalog_hold_until = 0.0
        if raw_title != song:
            incoming["senderLyric"] = raw_title
        incoming["title"] = song
        incoming["artist"] = artist
        if album == song:
            del incoming["album"]
        return True, learned

    def apply_track(self, incoming, *, preserve_track=False):
        key = incoming.pop("key", None)
        if self.lyrics_in_title and self.catalog_metadata:
            if "title" not in incoming:
                self.track.update(
                    {field: value for field, value in incoming.items() if field == "durationMs"}
                )
                return
            incoming.setdefault("artist", self.catalog_metadata["artist"])
            incoming.setdefault("album", self.catalog_metadata["album"])
        live_lyrics, learned = self.normalize_lyric_title(incoming)
        if live_lyrics:
            key = self.track_key = None
        fields = ("title", "artist", "album") if live_lyrics else ("title", "artist")
        changed_fields = any(
            incoming.get(field) and self.track.get(field) not in (None, incoming[field])
            for field in fields
        )
        if not (learned or preserve_track) and (
            (key and self.track_key and key != self.track_key)
            or (not (key and key == self.track_key) and changed_fields)
        ):
            self.change_track()
            self.track_key = None
        if key:
            self.track_key = key
        if self.phase == "paused" and not changed_fields and "senderLyric" in self.track:
            incoming.pop("senderLyric", None)
        self.track.update(incoming)
        if time.monotonic() < self.catalog_hold_until:
            self.track["_catalog_pending"] = True
        else:
            self.track.pop("_catalog_pending", None)

    def apply_picture(self, picture):
        if not self.lyrics_in_title or "_artwork" not in self.track:
            self.track["_artwork"] = picture

    def event_transport(self, code, value):
        if code in {b"conn", b"pbeg"} and self.phase in {"idle", "ended", "unavailable"}:
            self.start()
            self.reset_stream_metadata()
            return
        if not self.session or self.phase == "ended":
            return
        if code == b"pbeg":
            self.stream_stopped = False
        if code == b"pffr" or (
            code in {b"pres", b"prsm"} and self.phase == "paused" and not self.stream_stopped
        ):
            self.stream_stopped = False
            if self.phase == "paused":
                self.observed_at = int(time.time() * 1000)
                self.position_at = time.monotonic()
            self.phase = "playing"
        elif code == b"paus" and self.phase == "playing":
            self.pause()
        elif code == b"pend":
            self.stream_stopped = True
            if self.phase == "playing":
                self.pause()
        elif code == b"mdst":
            self.batch = {}
        elif code == b"mden" and self.batch is not None:
            self.apply_track(self.batch)
            self.batch = None
            self.metadata_stamp = value
            if self.pending_picture and self.pending_picture[0] == value:
                self.apply_picture(self.pending_picture[1])
                self.pending_picture = None
        elif code == b"sdsc":
            fields = value.decode("ascii", "ignore").split("/")
            if len(fields) >= 2 and fields[1] in {"44100", "48000"}:
                self.sample_rate = int(fields[1])
                if self.pending_progress is not None:
                    self.progress(self.pending_progress)
                    self.pending_progress = None
        elif code == b"prgr" and self.phase != "paused" and len(value) <= 48:
            if self.sample_rate:
                self.progress(value)
            else:
                self.pending_progress = value
        elif code == b"pcst":
            self.picture_stamp = value
            self.picture = None
        elif code == b"PICT" and len(value) <= MAX_ARTWORK and image_type(value):
            if self.picture_stamp is None:
                self.apply_picture(value)
            else:
                self.picture = value
        elif code == b"pcen":
            if self.picture and self.picture_stamp == value:
                if not value or value == self.metadata_stamp:
                    self.apply_picture(self.picture)
                else:
                    self.pending_picture = (value, self.picture)
            self.picture_stamp = self.picture = None

    def progress(self, value):
        try:
            start, current, end = (int(part) for part in value.split(b"/"))
        except ValueError:
            return
        span = (end - start) & 0xFFFFFFFF
        offset = (current - start) & 0xFFFFFFFF
        if 0 <= offset <= span <= self.sample_rate * 86400:
            now = time.monotonic()
            if self.rtp_window is not None:
                old_start, old_span, old_offset, sampled_at = self.rtp_window
                start_delta = ((start - old_start + 0x80000000) & 0xFFFFFFFF) - 0x80000000
                tolerance = 2 * self.sample_rate
                # Classic senders can rebase the RTP start for every lyric.
                # Separate an advancing playback position from a fresh track.
                elapsed = round((now - sampled_at) * self.sample_rate)
                advancing = 0 < offset - old_offset <= elapsed + tolerance
                if abs(span - old_span) > tolerance or (
                    abs(start_delta) > tolerance and not advancing
                ):
                    self.rtp_timeline += 1
            self.rtp_window = (start, span, offset, now)
            self.rtp_revision += 1
            if now >= self.catalog_hold_until:
                self.track.pop("_catalog_pending", None)
            self.rtp_duration = round(span * 1000 / self.sample_rate)
            self.track["durationMs"] = self.rtp_duration
            self.set_position(round(offset * 1000 / self.sample_rate))


class DLNA(Receiver):
    def __init__(self, endpoint):
        super().__init__("dlna")
        self.endpoint = endpoint
        self.track_uri = None
        self.transport = None
        self.had_playback = False

    def poll(self):
        # Media and position are optional, but a failed transport read is unavailable.
        transport = sample(self.endpoint, "GetTransportInfo").get("CurrentTransportState")
        if transport not in {
            "PLAYING",
            "PAUSED_PLAYBACK",
            "STOPPED",
            "NO_MEDIA_PRESENT",
            "TRANSITIONING",
        }:
            raise ValueError("Unsupported AVTransport state")
        info = sample(self.endpoint, "GetPositionInfo")
        if transport == "TRANSITIONING":
            return
        uri = info.get("TrackURI")
        uri = uri if uri and uri.upper() != "NOT_IMPLEMENTED" else None
        previous, self.transport = self.transport, transport
        if transport == "NO_MEDIA_PRESENT" or (transport == "STOPPED" and not uri):
            self.phase = "ended" if self.session else "idle"
            self.track_uri = None
            self.had_playback = False
            return
        changed_uri = bool(uri and uri != self.track_uri)
        if transport == "STOPPED" and self.had_playback and not changed_uri:
            # Some renderers retain TrackURI when Stop is confirmed.
            self.phase = "ended"
            self.had_playback = False
            return
        if transport == "STOPPED" and self.phase == "ended" and not changed_uri:
            return
        if not self.session or self.phase == "ended":
            self.start()
        if changed_uri:
            if self.track_uri and previous not in {None, "NO_MEDIA_PRESENT"}:
                self.change_track()
            self.track_uri = uri
            self.had_playback = False
        if transport == "STOPPED":
            self.phase = "connected"
            return
        self.had_playback = True
        self.phase = "playing" if transport == "PLAYING" else "paused"
        self.metadata(info.get("TrackMetaData", ""))
        if self.track_uri:
            self.track["_uri"] = self.track_uri
        position = seconds_ms(info.get("RelTime"))
        if position is not None:
            self.update_position(position, transport, previous)
        duration = seconds_ms(info.get("TrackDuration"))
        if duration and self.position is not None and self.position > duration:
            self.set_position(duration)
        if duration:
            self.track["durationMs"] = duration

    def update_position(self, position, transport, previous):
        if transport == previous == "PLAYING" and self.position_at is not None:
            estimate = self.position + round((time.monotonic() - self.position_at) * 1000)
            # AVTransport frequently rounds to whole seconds. Keep the existing
            # clock for those small differences, and re-anchor on a clear seek.
            if abs(position - estimate) <= 1100:
                return
        if position != self.position or transport != previous:
            self.set_position(position)

    def metadata(self, raw):
        if not raw or raw.upper() == "NOT_IMPLEMENTED":
            return
        try:
            root = bounded_xml(raw.encode())
        except (ET.ParseError, ValueError):
            return
        item = next((node for node in root.iter() if node.tag.rsplit("}", 1)[-1] == "item"), None)
        if item is None:
            return
        fields = {}
        for child in item:
            name = child.tag.rsplit("}", 1)[-1]
            value = (child.text or "").strip()
            if name in XML_FIELDS and value:
                fields[XML_FIELDS[name]] = value[:512]
            if name == "creator" and value:
                fields.setdefault("artist", value[:512])
            if name == "albumArtURI" and value and len(value) <= 2048:
                fields["_artwork_url"] = value
            if name == "lyrics" and value and len(value) <= MAX_LYRICS:
                fields["_lyrics"] = value
            if name in {"lyricsURI", "lyricsUrl"} and value and len(value) <= 2048:
                fields["_lyrics_url"] = value
        if any(
            name in fields and name in self.track and fields[name] != self.track[name]
            for name in ("title", "artist")
        ):
            self.change_track()
        self.track.update(fields)
