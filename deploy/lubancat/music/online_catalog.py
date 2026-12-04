"""Resolve public song metadata and LRC by catalog track ID."""

import html
import re
import unicodedata
from dataclasses import dataclass
from urllib.parse import urlsplit

QQ_API = "https://c.y.qq.com"
QQ_REFERER = "https://y.qq.com/"
NETEASE = "https://music.163.com"
PROVIDERS = ("qqmusic", "netease")


@dataclass(frozen=True)
class CatalogSong:
    provider: str
    id: str
    title: str
    artists: tuple[str, ...]
    album: str
    duration_ms: int
    cover: str | None = None


def text(value):
    return html.unescape(value).strip() if isinstance(value, str) else ""


def name_key(value):
    return " ".join(unicodedata.normalize("NFKC", value).casefold().split())


def artist_keys(names):
    return {
        part.strip()
        for name in names
        for part in re.split(r"[/、;]", name_key(name))
        if part.strip()
    }


def choose_song(key, candidates):
    title, credit, album, duration = key
    expected_artists = artist_keys((credit,))
    ranked = {}
    for song in candidates:
        gap = abs(song.duration_ms - duration)
        if (
            gap > 2000
            or name_key(song.title) != name_key(title)
            or artist_keys(song.artists) != expected_artists
        ):
            continue
        score = (bool(album and name_key(album) == name_key(song.album)), -gap)
        if song.id not in ranked or ranked[song.id][0] < score:
            ranked[song.id] = (score, song)
    if not ranked:
        return None
    best = sorted(ranked.values(), key=lambda item: item[0], reverse=True)
    return best[0][1] if len(best) == 1 or best[0][0] != best[1][0] else None


def artists(entries):
    return tuple(text(item.get("name")) for item in entries if isinstance(item, dict))


def qq_songs(body):
    for item in body.get("data", {}).get("song", {}).get("list", []):
        song_id = item.get("songmid", "")
        seconds = item.get("interval")
        if not isinstance(song_id, str) or not re.fullmatch(r"[A-Za-z0-9]+", song_id):
            continue
        if not isinstance(seconds, int) or seconds <= 0:
            continue
        album_id = item.get("albummid", "")
        cover = (
            f"https://y.gtimg.cn/music/photo_new/T002R300x300M000{album_id}.jpg"
            if isinstance(album_id, str) and re.fullmatch(r"[A-Za-z0-9]+", album_id)
            else None
        )
        yield CatalogSong(
            "qqmusic",
            song_id,
            text(item.get("songname")),
            artists(item.get("singer", [])),
            text(item.get("albumname")),
            seconds * 1000,
            cover,
        )


def netease_songs(body):
    for item in body.get("result", {}).get("songs", []):
        song_id = item.get("id")
        duration = item.get("duration")
        if not isinstance(song_id, int) or not isinstance(duration, int) or duration <= 0:
            continue
        yield CatalogSong(
            "netease",
            str(song_id),
            text(item.get("name")),
            artists(item.get("artists", [])),
            text(item.get("album", {}).get("name")),
            duration,
        )


def search_song(provider, key, request):
    query = f"{key[0]} {key[1]}"
    if provider == "qqmusic":
        data = request(
            QQ_API + "/soso/fcgi-bin/search_for_qq_cp",
            {"w": query, "p": 1, "n": 18, "format": "json"},
            QQ_REFERER,
        )
        return choose_song(key, qq_songs(data))
    data = request(
        NETEASE + "/api/search/get/web",
        {"s": query, "type": 1, "limit": 18},
        NETEASE + "/",
    )
    return choose_song(key, netease_songs(data))


@dataclass(frozen=True)
class CatalogLyrics:
    lrc: str
    translated: str
    yrc: str = ""
    yrc_translated: str = ""


def song_lyrics(song, request):
    if song.provider == "qqmusic":
        data = request(
            QQ_API + "/lyric/fcgi-bin/fcg_query_lyric_new.fcg",
            {"songmid": song.id, "format": "json", "nobase64": 1},
            QQ_REFERER,
        )
        return CatalogLyrics(text(data.get("lyric")), text(data.get("trans")))
    data = request(
        NETEASE + "/api/song/lyric",
        {"id": song.id, "lv": -1, "tv": -1, "yv": -1, "ytv": -1},
        NETEASE + "/",
    )

    def part(key):
        item = data.get(key)
        return text(item.get("lyric")) if isinstance(item, dict) else ""

    return CatalogLyrics(part("lrc"), part("tlyric"), part("yrc"), part("ytlrc"))


def song_cover(song, request):
    if song.provider == "qqmusic":
        return song.cover
    data = request(
        NETEASE + "/api/song/detail/",
        {"ids": f"[{song.id}]"},
        NETEASE + "/",
    )
    for item in data.get("songs", []):
        if str(item.get("id")) != song.id:
            continue
        url = urlsplit(text(item.get("album", {}).get("picUrl")))
        if url.scheme in ("https", "http") and re.fullmatch(r"p\d+\.music\.126\.net", url.netloc):
            return url._replace(scheme="https", query="param=480y480", fragment="").geturl()
    return None
