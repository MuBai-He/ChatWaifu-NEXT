"""Regression coverage for protocol state and Kodi output ownership."""

import json
import unittest
from concurrent.futures import Future
from unittest.mock import Mock, patch
from urllib.parse import urlsplit

from bridge import KodiOutput, Music, read_airplay, udp_packets
from control import Controls, Refused
from metadata import MediaResources, parse_lyrics
from receivers import DLNA, AirPlay


class MusicTests(unittest.TestCase):
    def test_late_source_update_cannot_take_back_output(self):
        output = Mock()
        music = Music(output)
        first, second = AirPlay(), DLNA("http://localhost")
        for receiver in (first, second):
            receiver.start()
            receiver.phase = "playing"
            music.update(receiver.snapshot())
        first.phase = "unavailable"
        music.update(first.snapshot())
        first.phase = "playing"
        music.update(first.snapshot())
        first.phase = "ended"
        music.update(first.snapshot())
        self.assertEqual(music.current()["source"], "dlna")
        self.assertEqual(
            [call.args for call in output.open.call_args_list], [("airplay",), ("dlna",)]
        )
        output.close.assert_not_called()

        second.phase = "ended"
        music.update(second.snapshot())
        self.assertIsNone(music.current())
        self.assertEqual(music.payload["state"]["phase"], "ended")
        output.close.assert_called_once()

    def test_receiving_metadata_does_not_start_music(self):
        air = AirPlay()
        air.event(b"ssncpbeg")
        air.event(b"coreminmTrack")
        air.event(b"ssncprgr0/44100/882000")
        air.event(b"ssncprsm")
        self.assertEqual(air.snapshot()["state"]["phase"], "connected")
        air.event(b"ssncsdscALAC/44100/S16_LE/2")
        air.event(b"ssncpffr")
        self.assertEqual(air.snapshot()["state"]["positionMs"], 1000)
        air.event(b"ssncpaus")
        self.assertEqual(air.snapshot()["state"]["phase"], "paused")
        air.event(b"ssncprsm")
        self.assertEqual(air.snapshot()["state"]["track"]["title"], "Track")

    def test_airplay_stopped_stream_keeps_session_and_clock(self):
        air = AirPlay()
        air.event(b"ssncpbeg")
        session = air.session
        air.event(b"corecaps\x01")
        self.assertEqual(air.phase, "connected")
        air.event(b"ssncpffr")
        air.event(b"corecaps\x02")
        self.assertEqual(air.phase, "paused")
        air.event(b"corecaps\x01")
        self.assertEqual(air.phase, "playing")
        self.assertEqual(air.session, session)
        air.set_position(1000)
        air.event(b"ssncpend")
        paused = air.position
        air.event(b"corecaps\x01")
        air.event(b"ssncprgr0/90000/100000")
        self.assertEqual((air.phase, air.position), ("paused", paused))
        air.event(b"ssncpbeg")
        air.event(b"ssncpffr")
        self.assertEqual((air.phase, air.session), ("playing", session))

    def test_airplay_receiver_waits_for_rtsp_disconnect(self):
        music = Mock()
        packets = iter((b"ssncpbeg", b"ssncpffr", b"ssncpend", None, None, None))
        sockets = ["peer open", "peer open", "", ""]
        with (
            patch("bridge.command", side_effect=sockets),
            patch("bridge.time.monotonic", side_effect=[1, 1.1, 2, 3, 4, 5]),
        ):
            read_airplay(packets, music, None, 5002)
        states = [call.args[0]["state"] for call in music.update.call_args_list]
        self.assertEqual(
            [state["phase"] for state in states],
            [
                "connected",
                "playing",
                "paused",
                "ended",
            ],
        )
        self.assertEqual({state["sessionId"] for state in states}, {states[0]["sessionId"]})

    def test_airplay_takeover_drains_the_old_session_before_starting_the_new_one(self):
        music = Mock()
        packets = iter(
            (
                b"ssncconn192.0.2.1",
                b"ssncpffr",
                b"ssncconn192.0.2.2",
                b"ssncpend",
                b"ssncpbeg",
                b"ssncpffr",
            )
        )
        with patch("bridge.command", return_value="peer open"):
            read_airplay(packets, music, None, 5002)
        states = [call.args[0]["state"] for call in music.update.call_args_list]
        self.assertEqual(
            [s["phase"] for s in states],
            [
                "connected",
                "playing",
                "ended",
                "connected",
                "playing",
            ],
        )
        self.assertEqual(states[2]["sessionId"], states[1]["sessionId"])
        self.assertNotEqual(states[2]["sessionId"], states[-1]["sessionId"])

    def test_airplay_sender_lyrics_keep_track_and_position(self):
        air = AirPlay()
        air.event(b"ssncpbeg")
        air.event(b"ssncpffr")

        def metadata(lyric, song, key):
            air.event(b"ssncmdst")
            air.event(b"coreminm" + lyric.encode())
            air.event(b"coreasar" + f"Artist A/Artist B/{song}".encode())
            air.event(b"coreasal" + song.encode())
            air.event(b"coremper" + key.to_bytes(8, "big"))
            air.event(b"ssncmden")

        metadata("First line", "A recorded song", 1)
        air.event(b"ssncsdscALAC/44100/S16_LE/2")
        air.event(b"ssncprgr0/44100/882000")
        track_id = air.track["id"]
        metadata("Second line", "A recorded song", 2)
        state = air.snapshot()["state"]
        self.assertEqual(
            state["track"],
            {
                "id": track_id,
                "title": "A recorded song",
                "artist": "Artist A/Artist B",
                "senderLyric": "Second line",
                "durationMs": 20000,
            },
        )
        self.assertEqual(state["positionMs"], 1000)
        air.event(b"ssncpend")
        metadata("Third line", "A recorded song", 3)
        self.assertEqual(air.track["senderLyric"], "Second line")
        air.event(b"ssncpffr")
        metadata("New line", "Another song", 4)
        self.assertNotEqual(air.track["id"], track_id)
        self.assertIsNone(air.position)

    def test_airplay_live_lyrics_keep_distinct_album_and_stable_assets(self):
        air = AirPlay()
        resources = MediaResources(online=True)
        air.event(b"ssncpbeg")
        air.event(b"ssncpffr")
        air.event(b"ssncsdscALAC/44100/S16_LE/2")

        def line(text, seconds, key, song="Actual song"):
            air.event(f"ssncprgr0/{44100 * seconds}/10672200".encode())
            air.event(b"ssncmdst")
            air.event(b"coreminm" + text.encode())
            air.event(b"coreasar" + f"Band/{song}".encode())
            air.event(b"coreasalActual album")
            air.event(b"coremper" + key.to_bytes(8, "big"))
            air.event(b"ssncmden")

        line("First line", 6, 1)
        pending = resources.bind(air.snapshot())["state"]["track"]
        self.assertNotIn("lyricsRef", pending)
        line("Second line", 7, 2)
        line("Third line", 8, 3)
        cover = b"\x89PNG\r\n\x1a\ncover"
        air.event(b"ssncPICT" + cover)
        before = resources.bind(air.snapshot())["state"]
        line("Fourth line", 9, 4)
        air.event(b"ssncPICT" + cover + b"-different-encoding")
        after = resources.bind(air.snapshot())["state"]

        self.assertEqual(
            (after["track"]["title"], after["track"]["artist"]), ("Actual song", "Band")
        )
        self.assertEqual(after["track"]["album"], "Actual album")
        self.assertEqual(after["track"]["senderLyric"], "Fourth line")
        self.assertEqual(after["positionMs"], 9000)
        for field in ("id", "artworkRef", "lyricsRef"):
            self.assertEqual(before["track"][field], after["track"][field])
        line("Opening of next song", 10, 5, song="Next song")
        self.assertEqual(air.track["title"], "Next song")
        self.assertNotEqual(air.track["id"], after["track"]["id"])
        self.assertNotIn("_artwork", air.track)

    def test_airplay_catalog_confirmation_works_with_sparse_rebased_progress(self):
        music = Mock()
        worker = Mock()
        result = Future()
        result.set_result(True)
        worker.submit.return_value = result
        packets = iter(
            (
                b"ssncpbeg",
                b"ssncpffr",
                b"ssncsdscALAC/44100/S16_LE/2",
                b"ssncprgr1000000/1441000/11672200",
                b"ssncmdst",
                b"coreminmFirst lyric",
                b"coreasarBand/Verified song",
                b"coreasalSeparate album",
                b"ssncmden",
                b"ssncPICT\x89PNG\r\n\x1a\ncover",
                b"ssncprgr5000000/5529200/15672200",
                b"ssncmdst",
                b"coreminmSecond lyric",
                b"coremper00abcdef",
                b"ssncmden",
            )
        )
        with patch("bridge.command", return_value="peer open"):
            read_airplay(packets, music, None, 5002, worker)
        worker.submit.assert_called_once_with(
            music.resources.confirms_airplay_title,
            ("Verified song", "Band", "Separate album", 242000),
        )
        snapshots = [call.args[0]["state"] for call in music.update.call_args_list]
        provisional = next(s for s in snapshots if s.get("track", {}).get("title") == "First lyric")
        final = snapshots[-1]
        self.assertEqual(final["track"]["id"], provisional["track"]["id"])
        self.assertEqual(final["track"]["title"], "Verified song")
        self.assertEqual(final["track"]["senderLyric"], "Second lyric")
        self.assertEqual(final["track"]["_artwork"], b"\x89PNG\r\n\x1a\ncover")
        self.assertEqual(final["positionMs"], 12000)

    def test_airplay_conventional_collaboration_does_not_rewrite_song_titles(self):
        air = AirPlay()
        air.event(b"ssncpbeg")
        air.event(b"ssncpffr")
        air.event(b"ssncsdscALAC/44100/S16_LE/2")
        for index, title in enumerate((b"First song", b"Second song", b"Third song")):
            start = index * 44100 * 200
            air.event(f"ssncprgr{start}/{start + 44100}/{start + 8820000}".encode())
            air.event(b"ssncmdst")
            air.event(b"coreminm" + title)
            air.event(b"coreasarSinger/Guest")
            air.event(b"coreasalCollaborations")
            air.event(b"ssncmden")
            self.assertEqual(air.track["title"], title.decode())
            self.assertEqual(air.track["artist"], "Singer/Guest")
            self.assertNotIn("senderLyric", air.track)

    def test_dlna_stop_with_stale_track_uri_stays_ended(self):
        dlna = DLNA("http://localhost")
        transport = "STOPPED"

        def reply(_endpoint, action):
            if action == "GetTransportInfo":
                return {"CurrentTransportState": transport}
            return {"TrackURI": "http://device/song.wav", "RelTime": "0:00:08"}

        with patch("receivers.sample", side_effect=reply):
            dlna.poll()
            self.assertEqual(dlna.phase, "connected")
            transport = "PLAYING"
            dlna.poll()
            session = dlna.session
            transport = "PAUSED_PLAYBACK"
            dlna.poll()
            self.assertEqual(dlna.phase, "paused")
            self.assertEqual(dlna.position, 8000)
            transport = "STOPPED"
            for _ in range(2):
                dlna.poll()
                self.assertEqual(dlna.phase, "ended")
                self.assertEqual(dlna.session, session)

    def test_dlna_clock_ignores_whole_second_jitter_but_accepts_a_seek(self):
        dlna = DLNA("http://localhost")
        with patch("receivers.time.monotonic", return_value=200.0):
            dlna.set_position(1000)
        with patch("receivers.time.monotonic", return_value=201.6):
            dlna.update_position(2000, "PLAYING", "PLAYING")
            self.assertEqual(dlna.position, 1000)
            dlna.update_position(15000, "PLAYING", "PLAYING")
            self.assertEqual(dlna.position, 15000)
        with patch("receivers.time.monotonic", return_value=202.1):
            dlna.update_position(15000, "PAUSED_PLAYBACK", "PLAYING")
            self.assertEqual(dlna.position_at, 202.1)

    def test_enhanced_lrc_preserves_word_timing_and_offsets(self):
        text = "[offset:-500]\n[00:01.000][00:06.00]等风\n[00:02]<00:02>换<00:02.5>歌"
        parsed = parse_lyrics(text)
        self.assertEqual([line["startMs"] for line in parsed["lines"]], [500, 1500, 5500])
        self.assertEqual(
            parsed["lines"][1]["words"],
            [
                {"startMs": 1500, "text": "换"},
                {"startMs": 2000, "text": "歌"},
            ],
        )

    def test_online_lyrics_reject_wrong_version_and_share_match_with_artwork(self):
        resources = MediaResources(online=True, providers=("qqmusic", "netease"))
        air = AirPlay()
        air.start()
        air.phase = "playing"
        air.track.update(title="Song", artist="Band", album="Studio record", durationMs=200000)

        cover = "https://p1.music.126.net/album.jpg"
        responses = {
            "/soso/fcgi-bin/search_for_qq_cp": {
                "data": {
                    "song": {
                        "list": [
                            {
                                "songmid": "LiveVersion",
                                "songname": "Song",
                                "singer": [{"name": "Band"}],
                                "albumname": "Live at the hall",
                                "interval": 237,
                                "albummid": "LiveAlbum",
                            }
                        ]
                    }
                }
            },
            "/api/search/get/web": {
                "result": {
                    "songs": [
                        {
                            "id": 71,
                            "name": "Song",
                            "artists": [{"name": "Band"}],
                            "album": {"name": "Studio record"},
                            "duration": 200200,
                        }
                    ]
                }
            },
            "/api/song/lyric": {"lrc": {"lyric": "[00:01]First line\n[00:04]Second line"}},
            "/api/song/detail/": {"songs": [{"id": 71, "album": {"picUrl": cover}}]},
        }

        def download(url, _limit, _referer=None):
            if url == cover + "?param=480y480":
                return b"\x89PNG\r\n\x1a\ncover"
            path = urlsplit(url).path
            return json.dumps(responses[path]).encode()

        track = resources.bind(air.snapshot())["state"]["track"]
        with patch.object(resources, "download", side_effect=download) as requests:
            self.assertEqual(
                resources.resolve(resources.bindings[track["artworkRef"]])[0], "image/png"
            )
            _, payload = resources.resolve(resources.bindings[track["lyricsRef"]])
        lyrics = json.loads(payload)
        self.assertEqual(lyrics["match"]["platform"], "netease")
        self.assertEqual(lyrics["match"]["id"], "71")
        self.assertEqual(lyrics["lines"][1]["startMs"], 4000)
        self.assertEqual(requests.call_count, 5)

    def test_dlna_lyrics_and_artwork_are_scoped_to_the_current_track(self):
        resources = MediaResources(media_origins=["http://media.local:52184"])
        music = Music(resources=resources)
        dlna = DLNA("http://localhost")
        dlna.start()
        dlna.phase = "playing"
        dlna.track.update(
            {
                "title": "A",
                "_uri": "http://media.local:52184/track-a",
                "_artwork_url": "/art.png",
                "_lyrics": "[00:01]A",
            }
        )
        music.update(dlna.snapshot())
        old = music.current()["state"]["track"]
        self.assertNotIn("_uri", old)
        self.assertEqual(set(resources.bindings), {old["artworkRef"], old["lyricsRef"]})

        dlna.change_track()
        dlna.track.update(
            {
                "title": "B",
                "_uri": "http://media.local:52184/track-b",
                "_artwork_url": "http://127.0.0.1/private",
            }
        )
        music.update(dlna.snapshot())
        self.assertEqual(resources.bindings, {})
        self.assertNotIn("artworkRef", music.current()["state"]["track"])

    def test_airplay_rejects_late_cover_with_previous_rtp_stamp(self):
        air = AirPlay()
        picture = b"\x89PNG\r\n\x1a\n"
        air.event(b"ssncpbeg")
        for key in (b"1", b"2"):
            air.event(b"ssncmdst" + key)
            air.event(b"coreminmTrack" + key)
            air.event(b"ssncmden" + key)
        air.event(b"ssncpcst1")
        air.event(b"ssncPICT" + picture)
        air.event(b"ssncpcen1")
        self.assertNotIn("_artwork", air.track)
        air.event(b"ssncpcst2")
        air.event(b"ssncPICT" + picture)
        air.event(b"ssncpcen2")
        self.assertEqual(air.track["_artwork"], picture)

    def test_udp_cover_parts_reassemble_into_a_single_picture(self):
        def packet(index, data):
            return b"ssncchnk" + index.to_bytes(4) + (2).to_bytes(4) + b"ssncPICT" + data

        udp = Mock()
        udp.recv.side_effect = [packet(0, b"A"), packet(1, b"B")]
        stream = udp_packets(udp, Mock(is_set=lambda: False))
        self.assertEqual(next(stream), b"ssncPICTAB")

    def test_output_failure_does_not_publish_playing(self):
        output = Mock()
        output.open.side_effect = ValueError("Kodi could not pause")
        music = Music(output)
        source = AirPlay()
        source.start()
        source.phase = "playing"
        music.update(source.snapshot())
        self.assertEqual(music.current()["state"]["phase"], "unavailable")
        output.open.assert_called_once_with("airplay")
        controls = Controls(music, None, Mock())
        with patch("control.airplay_command") as send:
            for session_id in (None, "", source.session):
                with self.assertRaises(Refused):
                    controls.operate({"action": "pause", "sessionId": session_id})
            with self.assertRaises(Refused):
                controls.operate({"action": "play_local", "switch": True})
            send.assert_not_called()

    def test_remote_control_checks_the_session_and_waits_for_the_matching_state(self):
        music = Music()
        source = AirPlay()
        source.start()
        source.phase = "playing"
        music.update(source.snapshot())
        controls = Controls(music, None, None)

        def pause(action):
            self.assertEqual(action, "pause")
            source.pause()
            music.update(source.snapshot())

        with patch("control.airplay_command", side_effect=pause) as send:
            with self.assertRaises(Refused):
                controls.operate({"action": "pause", "sessionId": "stale"})
            result = controls.operate({"action": "pause", "sessionId": source.session})
            self.assertEqual(result["current"]["state"]["phase"], "paused")
            send.assert_called_once_with("pause")

    def test_kodi_is_paused_before_open_and_never_resumed(self):
        output = KodiOutput(9090, "physical", {"airplay": "air"}, "kodi")
        calls = []

        def kodi(method, params=None):
            calls.append((method, params))
            return {
                "Player.GetActivePlayers": [{"type": "video", "playerid": 1}],
                "Player.GetProperties": {"speed": 1},
                "Player.PlayPause": {"speed": 0},
            }[method]

        def command(*args):
            calls.append(args)
            return "active" if args[0] == "systemctl" else "123"

        with patch.object(output, "kodi", side_effect=kodi), patch("bridge.command", command):
            output.open("airplay")
            output.close()

        self.assertEqual(calls[-3], ("Player.PlayPause", {"playerid": 1, "play": False}))
        self.assertEqual(calls[-2][:3], ("pactl", "load-module", "module-loopback"))
        self.assertEqual(calls[-1], ("pactl", "unload-module", "123"))


if __name__ == "__main__":
    unittest.main()
