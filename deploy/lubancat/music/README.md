# RK3588 music receivers

The music bridge is a device adapter for Shairport Sync and an audio-only
DLNA AVTransport renderer. It exposes playback state for the existing Web
display. Both receivers can run independently of the Web display and Kodi.

## Local interface

- `GET /music/v1/now-playing` returns the current v1 playback snapshot or
  JSON `null` when no session owns the music output.
- `GET /music/v1/events` returns server-sent events. It sends the full
  current snapshot on connection and updates during playback. An explicit
  `ended` tells existing clients to return to the conversation.
- Each snapshot includes source, service epoch, revision, observation time,
  and a state. A playing or paused state carries the session and track IDs,
  any available metadata, and an optional position in milliseconds.
  Consumers can project time forward from a playing sample. A paused sample
  freezes the position. Until a source reports a position, the UI can show
  metadata by itself.
- The server binds to loopback. Mount the read endpoints behind the RK Web
  display's authorization boundary when integrating the screen.

AirPlay uses Shairport metadata. Use `--airplay-fifo` with a FIFO owned by
this bridge, or use `--airplay-udp` with a build compiled with
`--with-metadata-multicast`. A FIFO gives each item to one reader. Keep the
device's existing FIFO consumer in place when integrating the production
receiver. A parallel metadata output from the receiver is the preferred
path. The installed 5.6.3 binary emitted FIFO events in the isolated test
and delivered no loopback UDP packets with the same stream. Rebuilding the
matching source with the multicast flag delivered start and end events
through both transports concurrently in the trial. The bridge checks the
AirPlay RTSP listener on `--airplay-port` (default `5002`). When a sender
stops its audio stream while keeping that connection open, the bridge retains
the paused session. It publishes `ended` after confirming the connection closed.
To let a second sender take over the Classic AirPlay receiver, set
`sessioncontrol.allow_session_interruption = "yes"` in Shairport Sync.
Once Shairport grants the new sender the play lock, the bridge ends the
previous session and assigns a fresh session to the incoming sender.

DLNA polls a configured renderer's AVTransport endpoint. The gmrender trial
uses a distinct device name and UUID, a fixed HTTP port, and
`--mime-filter audio`. Kodi's Bili Cast device advertises video types. The
first-stage trial therefore used an independent renderer. A prepared URI
can look idle before the first Play. gmrender may retain the previous
TrackURI after Stop. The bridge uses the previous observed playback state
to distinguish these cases.

## Kodi and output routing

Observer mode is the default. For handoff, point `--kodi-port` to Kodi's
local TCP JSON-RPC port and specify two dedicated stereo receiver sinks
and one output sink. Kodi's configured service unit identifies whether
the video player is running. In Kodi keep the EventServer restricted to
localhost so TCP JSON-RPC also binds only to loopback. The receiver sinks hold audio until the bridge explicitly pauses
an active video player and opens the selected PipeWire/PulseAudio loopback.
On pause, end, or loss of receiver state it closes the music loopback.
Kodi retains its playback position and resumes only when the user
explicitly continues in Kodi.

Configure both renderers to target their designated sinks before enabling
handoff. Check that the existing device routing cannot move a receiver past
its holding sink. The deployed profile already configures the EventServer for local clients
only. The official AirPlay and DLNA receivers use separate holding sinks.
Device tests with the installed Kodi build confirmed pause before music
output and a manual resume from the saved position after music ended.
When a video is paused by the bridge, the optional loopback Kodi EventServer
action requests that Kodi yield the foreground. Bili Cast and full screen
AirPlay mirroring retain their own receiver identities.

## Checks

Run `python3 -m unittest discover -s deploy/lubancat/music -v` from the
repository root. The suite covers pause and stop semantics, stale updates
across sources, and the order of Kodi pause and audio routing.

On RK3588, both a Mac AirPlay sender and a UPnP controller drove the same
event consumer. The real gmrender test handled audio setup, play, pause,
resume, and stop. The isolated Kodi test paused a playing video at a
nonzero position for each music source and resumed from that point on a
separate Kodi command after music ended. These checks used virtual sinks.
The phone test supplied AirPlay track title, position, playback and
disconnect on the test receiver. A distinct pause event still needs to
be confirmed for the phone's client and transport. Physical output,
phone DLNA, the deployed Kodi video cast targets, and microphone echo
cancellation are separate device checks.

## RK Web display

Build the board's Web profile with `VITE_CW2_RK_MUSIC=1` and the normal
local-wake build setting when used by that display. The feature appears
on the loopback conversation page under **角色和模型设置 → 音乐模式**.
It starts disabled and remembers the browser's preference. Turning the
switch on subscribes to the current bridge snapshot and subsequent changes.

The kiosk uses its own GTK 3 profile. Import [the WebKit select-menu stylesheet](../webkit-select.css) from that profile's `gtk-3.0/gtk.css` and restart the kiosk to apply the dark menu to native dropdowns.

On the board's loopback display server, proxy the music path to the local
bridge and allow event streaming to flush immediately. For example, use
this location in the display's existing server block.

```nginx
location ^~ /music/v1/ {
    proxy_pass http://127.0.0.1:18783;
    proxy_buffering off;
    proxy_read_timeout 35s;
}
```

When playback starts, lyrics slide in from the left and the existing Live2D
canvas and conversation panel move to the right. A pause keeps the layout,
current lyric, and position in place. Ending the cast restores the normal
conversation layout. The Web display consumes music state. Playback and Kodi control remain
on the device bridge. Selecting **返回对话** dismisses the display for
that casting session while the phone retains playback control.

Some AirPlay senders place the current lyric in the title field and append
the actual song name to the artist field. The album can repeat the song
name or contain a separate album name. For a separate album, the bridge
can confirm the real title against an enabled online catalog or detect
repeated title changes during continuous playback before interpreting
the title as a lyric. It exposes the line as `senderLyric`
and keeps the song identity, artwork and playback clock stable. The display
highlights timed lyrics using the receiver's playback position. On the
display, lyrics wrap at a screen-height-based font size and scroll towards
a fixed point in the left column. Seeks across lines and reduced-motion
mode position the lyric immediately. Without
a full resource, it shows the current and up to two previous sender lines
for the same track.
The layout accepts an optional same-origin `lyricsRef` under
`/music/v1/`. Text is either `{"kind":"plain","text":"…"}` or
`{"kind":"timed","lines":[{"startMs":70000,"text":"…"}]}`.
Timed lines can also carry a `translation` and timestamped `words`.
NetEase YRC supplies word start times and durations. The bridge falls back
to LRC when word timings are unavailable and pairs translated lines by
timestamp within the matched recording. **双语歌词** appears for tracks
with aligned translations and remembers the preference on this display.
If a receiver has no synchronized position, available lyrics are shown as
plain text. Artwork can be a bounded image data URL or a same-origin music
asset. The bridge serves those references through the board's music
path. If no lyric resource matches, the Web page still shows the available
song information.

## Lyrics, artwork, and the playback clock

Supply a local lyrics catalog with `--lyrics-catalog /path/to/tracks.json`.
Each entry has `title`, `artist`, optional `album`, `durationMs`, and
`lyrics` (plain text, LRC, or enhanced LRC). The bridge uses lyrics provided
by a sender before consulting the catalog. Automatic matching needs a title,
artist, and known duration. It allows a two-second duration difference and
skips ambiguous local matches. LRC timestamps drive line highlighting and
enhanced LRC word timestamps drive word highlighting. With no trustworthy
playback position, the Web page presents the text without timing.

The bridge supports Shairport picture data and bounded UDP picture chunks.
For DLNA URI resources, use `--dlna-media-origin http://media-host:port`
once per authorized media origin. Artwork and lyric URLs must have the same
origin as the audio URI. Resources are served through track-scoped loopback
URLs, and outdated tracks lose access to their previous URLs.

Enable online catalog lookup with `--lyrics-provider netease` or
`--lyrics-provider qqmusic`. The RK Web deployment uses that order. The bridge
checks song title, artist and duration, prefers the same album, and skips
ambiguous matches. During playback it reuses the successful match for
full lyrics and a cover when the sender supplies none. Sender-provided
cover images and full lyrics take precedence.

`--lrclib` enables the last online fallback for songs without usable
sender or catalog lyrics. It sends song title, artist, album when available,
and duration to LRCLIB. The default is local-only. The bridge checks the
metadata returned from LRCLIB before displaying the match and accepts either
timed LRC or plain text. This integration does not require an API token.


## Voice controls and the local library

A private device controller exposes the current music session to the Runtime.
Its authenticated write interface binds only to the designated private
interface. The Web display continues to use the loopback read interface.
Place owner-authorized audio files in the configured library directory.
The supplied **CW2试听** file is a short playback sample.

Example owner commands include 「播放CW2试听」「暂停音乐」「继续播放」
「下一首」和「现在在放什么歌」. Local playback supports those controls.
DLNA commands and AirPlay D-Bus commands require live confirmation from
the corresponding receiver. AirPlay availability depends on whether the
phone's app exposes remote control. Say 「换成你的歌单」 to explicitly
transfer a casting session to the CW2 library. Requests are bound to the
current playback session so a delayed command cannot act on a new source.

## 电视桌宠自启和热重载

配对的设备可通过 Web 或桌面端的「连接与诊断 → RK3588 电视桌宠」管理。
Runtime 使用已有的私网设备地址和服务器端凭据调用独立的
`/control/v1/display`。该接口只接受查询状态、开启自启、关闭自启、重载页面四种操作。

板端全屏 Web 构建增加 `VITE_CW2_RK_DISPLAY=1`。配对启动器跳转到应用前，
在板端页面的同源启动脚本中设置 `sessionStorage.setItem("chatwaifu.rk-display.kiosk", "1")`。
在只监听回环的 kiosk nginx 中加入：

```nginx
location = /display/v1/client {
    proxy_set_header Host $http_host;
    proxy_pass http://127.0.0.1:18783;
}
```

全屏桌宠使用 `chatwaifu-web-local.service` 用户服务，安装目标为
`graphical-session.target`，服务段设 `Restart=always` 和 `RestartSec=3`。
开关只变更下次图形登录时的启动状态。热重载由当前板端网页执行，下一份页面用
一次性回执确认。设备离线或超时会在控制端提示。构图和音乐模式仍按各自客户端保存。

如果重载已经收到回执，但实际屏幕的进度、人物和设置面板仍停在旧帧，在板上执行
`systemctl --user restart chatwaifu-web-local.service` 可重新打开显示窗口。
用屏幕上的进度变化及设置面板的开闭确认恢复。AirPlay 接收和音乐桥各自独立运行。
