"""Track-scoped artwork and lyrics for the board's loopback music API."""

import functools
import hashlib
import json
import logging
import re
import threading
import time
import unicodedata
import urllib.error
import urllib.request
from collections import OrderedDict
from urllib.parse import urlencode, urljoin, urlsplit

from online_catalog import search_song, song_cover, song_lyrics

LOG = logging.getLogger(__name__)
MAX_ARTWORK = 1024 * 1024
MAX_LYRICS = 128 * 1024
TIME = r"(\d{1,3}):([0-5]\d)(?:[.:](\d{1,3}))?"
LINE_TIME = re.compile(r"\[" + TIME + r"\]")
WORD_TIME = re.compile(r"<" + TIME + r">")
YRC_LINE = re.compile(r"^\[(\d{1,9}),\d{1,9}\]")
YRC_WORD = re.compile(r"\((\d{1,9}),(\d{1,9}),\d+\)")
LRC_OFFSET = re.compile(r"^\[offset:([+-]?\d{1,7})\]\s*$", re.M | re.I)
LRC_HEADER = re.compile(r"^\[(?:ar|al|ti|by|au|length|re|ve|offset):[^\]]*\]\s*$", re.M | re.I)


def image_type(data):
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return "image/webp"
    return None


def time_ms(match):
    minutes, seconds, fraction = match.groups()
    return (int(minutes) * 60 + int(seconds)) * 1000 + int((fraction or "").ljust(3, "0"))


def parse_lyrics(text):
    if not isinstance(text, str) or len(text) > MAX_LYRICS:
        return None
    text = text.lstrip("\ufeff").strip()
    offset_match = LRC_OFFSET.search(text)
    offset = int(offset_match[1]) if offset_match else 0
    lines = {}
    for raw in text.splitlines():
        remaining = raw.strip()
        stamps = []
        while (match := LINE_TIME.match(remaining)) is not None:
            stamps.append(time_ms(match))
            remaining = remaining[match.end() :]
        if not stamps:
            continue
        label = WORD_TIME.sub("", remaining).strip()
        words = []
        tags = list(WORD_TIME.finditer(remaining))
        if tags and not remaining[: tags[0].start()].strip() and len(stamps) == 1:
            for index, tag in enumerate(tags):
                end = tags[index + 1].start() if index + 1 < len(tags) else len(remaining)
                word = remaining[tag.end() : end]
                if word:
                    words.append({"startMs": max(0, time_ms(tag) + offset), "text": word})
        for stamp in stamps:
            if len(lines) >= 6000 or len(label) > 1000:
                continue
            start = max(0, stamp + offset)
            line = {"startMs": start, "text": label}
            if words and len(words) <= 160:
                line["words"] = words
            lines[start] = line
    if lines and any(line["text"] for line in lines.values()):
        return {"kind": "timed", "lines": [lines[start] for start in sorted(lines)]}
    plain = LRC_HEADER.sub("", text).strip()
    return {"kind": "plain", "text": plain[:40_000]} if plain and not lines else None


def normalized(value):
    return " ".join(unicodedata.normalize("NFKC", value).casefold().split())


def parse_yrc(text):
    if not text or len(text) > MAX_LYRICS:
        return None
    lines = {}
    for raw in text.splitlines():
        header = YRC_LINE.match(raw)
        if not header:
            continue
        stamps = list(YRC_WORD.finditer(raw, header.end()))
        if not stamps or len(stamps) > 160 or stamps[0].start() != header.end():
            return None
        words = []
        for index, stamp in enumerate(stamps):
            end = stamps[index + 1].start() if index + 1 < len(stamps) else len(raw)
            label = raw[stamp.end() : end]
            if label:
                words.append({"startMs": int(stamp[1]), "durationMs": int(stamp[2]), "text": label})
        label = "".join(word["text"] for word in words)
        if len(lines) >= 6000 or len(label) > 1000:
            return None
        if label.strip():
            start = int(header[1])
            lines[start] = {"startMs": start, "text": label, "words": words}
    return {"kind": "timed", "lines": [lines[start] for start in sorted(lines)]} if lines else None


def catalog_lyrics(source):
    timed_words = parse_yrc(source.yrc)
    lyrics = timed_words or parse_lyrics(source.lrc)
    if not lyrics or lyrics["kind"] != "timed":
        return lyrics
    rows = {row["startMs"]: row for row in lyrics["lines"]}
    # Prefer the translation authored against the same timing track.
    for raw in (source.yrc_translated if timed_words else "", source.translated):
        translation = parse_lyrics(raw)
        if not translation or translation["kind"] != "timed":
            continue
        for line in translation["lines"]:
            row = rows.get(line["startMs"])
            if (
                row
                and row["text"]
                and line["text"]
                and normalized(line["text"]) != normalized(row["text"])
            ):
                row.setdefault("translation", line["text"])
    return lyrics


def signature(track):
    title, artist = (track.get(field, "").strip() for field in ("title", "artist"))
    duration = track.get("durationMs")
    if title and artist and isinstance(duration, int) and 0 < duration <= 3600000:
        return title, artist, track.get("album", "").strip(), duration
    return None


def origin(url):
    try:
        parts = urlsplit(url)
        if (
            parts.scheme not in {"http", "https"}
            or not parts.hostname
            or parts.username is not None
            or parts.password is not None
        ):
            return None
        return parts.scheme, parts.hostname, parts.port or (443 if parts.scheme == "https" else 80)
    except ValueError:
        return None


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *_args, **_kwargs):
        return None


HTTP = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())


class MediaResources:
    def __init__(self, catalog=None, online=False, media_origins=(), providers=()):
        self.catalog = self.load_catalog(catalog)
        self.lrclib = online
        self.providers = tuple(dict.fromkeys(providers))
        self.media_origins = {origin(value) for value in media_origins}
        if None in self.media_origins:
            raise ValueError("DLNA media origins must be HTTP or HTTPS URLs with no credentials")
        self.bindings = {}
        self.online_lock = threading.Lock()
        self.online_cache = OrderedDict()
        self.next_lrclib = 0.0
        self.cached_asset = functools.lru_cache(maxsize=32)(self.resolve_asset)
        self.cached_cover = functools.lru_cache(maxsize=32)(self.catalog_cover)

    @staticmethod
    def load_catalog(path):
        entries = []
        if path is not None:
            for track in json.loads(path.read_text()):
                key = signature(track)
                lyrics = parse_lyrics(track.get("lyrics"))
                if key and lyrics:
                    entries.append((key, lyrics))
        return entries

    def sender_resource(self, track, url):
        if not url or not track.get("_uri"):
            return None
        try:
            target = urljoin(track["_uri"], url)
        except ValueError:
            return None
        sender = origin(target)
        if sender and sender == origin(track["_uri"]) and sender in self.media_origins:
            return target
        return None

    def bind(self, data):
        self.bindings = {}
        state = data["state"]
        if "track" not in state:
            return data
        track = state["track"]
        public = {key: value for key, value in track.items() if not key.startswith("_")}
        identity = (data["source"], data["epoch"], state["sessionId"], track["id"])
        local = None if track.get("_catalog_pending") else signature(track)
        if artwork := track.get("_artwork"):
            self.add(public, "artworkRef", identity, "artwork", ("image", artwork))
        elif artwork_url := self.sender_resource(track, track.get("_artwork_url")):
            self.add(public, "artworkRef", identity, "artwork", ("remote-image", artwork_url))
        elif local and self.providers:
            self.add(public, "artworkRef", identity, "artwork", ("catalog-image", local))

        if raw_lyrics := track.get("_lyrics"):
            self.add(public, "lyricsRef", identity, "lyrics", ("text", raw_lyrics))
        elif lyrics_url := self.sender_resource(track, track.get("_lyrics_url")):
            self.add(public, "lyricsRef", identity, "lyrics", ("remote-text", (lyrics_url, local)))
        elif local and (self.catalog or self.lrclib or self.providers):
            self.add(public, "lyricsRef", identity, "lyrics", ("lookup", local))
        return {**data, "state": {**state, "track": public}}

    def add(self, track, field, identity, kind, binding):
        token = hashlib.sha256(repr((identity, binding)).encode()).hexdigest()[:32]
        path = f"/music/v1/{kind}/{token}"
        self.bindings[path] = binding
        track[field] = path

    def resolve(self, binding):
        if binding[0] in {"lookup", "catalog-image", "remote-text"}:
            return self.resolve_asset(binding)
        return self.cached_asset(binding)

    def resolve_asset(self, binding):
        source, resource = binding
        if source == "image":
            return image_type(resource), resource
        if source == "remote-image":
            raw = self.download(resource, MAX_ARTWORK)
            return (image_type(raw), raw) if raw else (None, None)
        if source == "catalog-image":
            song, _ = self.online_result(resource)
            return self.cached_cover(song) if song else (None, None)
        if source == "text":
            lyrics = parse_lyrics(resource)
        elif source == "remote-text":
            url, local = resource
            raw = self.download(url, MAX_LYRICS)
            lyrics = parse_lyrics(raw.decode("utf-8", "replace")) if raw else None
            if not lyrics and local:
                lyrics = self.lookup(local)
        else:
            lyrics = self.lookup(resource)
        if not lyrics:
            return None, None
        return "application/json; charset=utf-8", json.dumps(lyrics, ensure_ascii=False).encode()

    def lookup(self, key):
        title, artist, album, duration = key
        matches = [
            (info, lyrics)
            for info, lyrics in self.catalog
            if normalized(info[0]) == normalized(title)
            and normalized(info[1]) == normalized(artist)
            and (not album or not info[2] or normalized(info[2]) == normalized(album))
            and abs(info[3] - duration) <= 2000
        ]
        if len(matches) == 1:
            return matches[0][1]
        if matches or not (self.lrclib or self.providers):
            return None
        song, lyrics = self.online_result(key)
        if song is None or lyrics is None:
            return lyrics
        return {
            **lyrics,
            "match": {
                "platform": song.provider,
                "id": song.id,
                "title": song.title,
                "artists": song.artists,
                "album": song.album,
                "durationMs": song.duration_ms,
            },
        }

    def confirms_airplay_title(self, key):
        song, _ = self.online_result(key)
        return (
            song is not None and bool(song.album) and normalized(song.album) == normalized(key[2])
        )

    def online_result(self, key):
        # The lyrics and cover endpoints can run at the same time. Share the
        # lookup and keep the association stable for the same recording.
        with self.online_lock:
            entry = self.online_cache.get(key)
            if entry and entry[0] > time.monotonic():
                self.online_cache.move_to_end(key)
                return entry[1]
            result = self.find_online(key)
            _, lyrics = result
            ttl = 3600 if lyrics and lyrics["kind"] == "timed" else 60
            self.online_cache[key] = (time.monotonic() + ttl, result)
            self.online_cache.move_to_end(key)
            if len(self.online_cache) > 48:
                self.online_cache.popitem(last=False)
            return result

    def find_online(self, key):
        first_match, plain = None, None
        for provider in self.providers:
            try:
                song = search_song(provider, key, self.catalog_json)
                if not song:
                    continue
                first_match = first_match or song
                lyrics = catalog_lyrics(song_lyrics(song, self.catalog_json))
                if lyrics and lyrics["kind"] == "timed":
                    return song, lyrics
                if lyrics and not plain:
                    plain = (song, lyrics)
            except (OSError, ValueError, TypeError, AttributeError, KeyError):
                LOG.info("Lyrics catalog lookup failed for %s", provider)
        if self.lrclib:
            try:
                lyrics = self.lookup_lrclib(key)
                if lyrics and (lyrics["kind"] == "timed" or not plain):
                    return first_match, lyrics
            except (OSError, ValueError, TypeError, AttributeError):
                LOG.info("Lyrics catalog lookup failed for LRCLIB")
        return plain or (first_match, None)

    def catalog_cover(self, song):
        try:
            cover = song_cover(song, self.catalog_json)
            return self.resolve(("remote-image", cover)) if cover else (None, None)
        except (ValueError, TypeError, AttributeError, KeyError):
            return None, None

    def catalog_json(self, url, params, referer):
        raw = self.download(url + "?" + urlencode(params), 1024 * 1024, referer)
        body = json.loads(raw) if raw else {}
        return body if isinstance(body, dict) else {}

    def lookup_lrclib(self, key):
        title, artist, album, duration = key
        if time.monotonic() < self.next_lrclib:
            return None
        query = {"track_name": title, "artist_name": artist, "duration": round(duration / 1000)}
        if album:
            query["album_name"] = album
        LOG.info("Resolving an unmatched music track through the enabled LRCLIB provider")
        try:
            raw = self.download("https://lrclib.net/api/get?" + urlencode(query), MAX_LYRICS * 2)
        except urllib.error.HTTPError as error:
            if error.code == 429:
                retry = error.headers.get("Retry-After", "60")
                self.next_lrclib = time.monotonic() + (int(retry) if retry.isdigit() else 60)
            raise
        finally:
            self.next_lrclib = max(self.next_lrclib, time.monotonic() + 0.25)
        if not raw:
            return None
        entry = json.loads(raw)
        if (
            normalized(entry.get("trackName", "")) != normalized(title)
            or normalized(entry.get("artistName", "")) != normalized(artist)
            or (album and normalized(entry.get("albumName", "")) != normalized(album))
            or abs(float(entry.get("duration", 0)) * 1000 - duration) > 2000
        ):
            return None
        return parse_lyrics(entry.get("syncedLyrics")) or parse_lyrics(entry.get("plainLyrics"))

    @staticmethod
    def download(url, limit, referer=None):
        headers = {"User-Agent": "ChatWaifu-NEXT-RK3588/1.0"}
        if referer:
            headers["Referer"] = referer
        request = urllib.request.Request(url, headers=headers)
        try:
            with HTTP.open(request, timeout=3) as response:
                raw = response.read(limit + 1)
        except urllib.error.HTTPError as error:
            if error.code == 404:
                return None
            raise
        return raw if len(raw) <= limit else None
