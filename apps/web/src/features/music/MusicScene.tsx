import { Airplay, Cast, ChevronLeft, Music2 } from "lucide-react";
import {
  useEffect,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
  type ReactNode,
} from "react";
import { z } from "zod";
import { musicPosition, type MusicPlayback } from "./useMusicMode";
import "./music-scene.css";

const lyricsSchema = z.discriminatedUnion("kind", [
  z.object({
    kind: z.literal("timed"),
    lines: z
      .array(
        z.object({
          startMs: z.number().nonnegative(),
          text: z.string(),
          translation: z.string().max(1000).optional(),
          words: z
            .array(
              z.object({
                startMs: z.number().nonnegative(),
                durationMs: z.number().nonnegative().optional(),
                text: z.string(),
              }),
            )
            .max(160)
            .optional(),
        }),
      )
      .max(6000),
  }),
  z.object({ kind: z.literal("plain"), text: z.string().max(40_000) }),
]);
type Lyrics = z.infer<typeof lyricsSchema>;
const translationPreference = "chatwaifu.web.music-translation.v1";

function musicAsset(ref: string | undefined, kind: "lyrics" | "artwork") {
  if (!ref) return undefined;
  if (
    kind === "artwork" &&
    ref.length <= 350_000 &&
    /^data:image\/(jpeg|png|webp);base64,[a-z\d+/=]+$/i.test(ref)
  ) {
    return ref;
  }
  try {
    const url = new URL(ref, window.location.origin);
    if (
      url.origin === window.location.origin &&
      url.pathname.startsWith("/music/v1/")
    ) {
      return url.href;
    }
  } catch {
    return undefined;
  }
  return undefined;
}

function useLyrics(trackKey: string, resource: string | undefined) {
  const [result, setResult] = useState<{
    trackKey: string;
    resource: string;
    lyrics: Lyrics | null;
  }>();
  useEffect(() => {
    if (!resource) return;
    const abort = new AbortController();
    void fetch(resource, { signal: abort.signal })
      .then(async (response) => {
        if (!response.ok) return null;
        const input: unknown = await response.json();
        const parsed = lyricsSchema.safeParse(input);
        if (!parsed.success) return null;
        const content = parsed.data;
        if (content.kind === "timed") {
          content.lines.sort((left, right) => left.startMs - right.startMs);
        }
        return content;
      })
      .catch(() => null)
      .then((lyrics) => {
        if (!abort.signal.aborted) setResult({ trackKey, resource, lyrics });
      });
    return () => abort.abort();
  }, [trackKey, resource]);
  const settled =
    result?.trackKey === trackKey && result.resource === resource
      ? result
      : undefined;
  return { lyrics: settled?.lyrics, waiting: Boolean(resource && !settled) };
}

function timestamp(milliseconds: number): string {
  const seconds = Math.floor(milliseconds / 1000);
  return `${Math.floor(seconds / 60)}:${String(seconds % 60).padStart(2, "0")}`;
}

export function MusicScene({
  playback,
  open,
  onDismiss,
}: {
  playback: MusicPlayback;
  open: boolean;
  onDismiss: () => void;
}) {
  const { state, source, sessionKey, interruptedAt, senderLyrics } = playback;
  const { track } = state;
  const [tick, setTick] = useState(Date.now);
  const artwork = musicAsset(track.artworkRef, "artwork");
  const [failedArtwork, setFailedArtwork] = useState<string>();
  const cover = artwork && artwork !== failedArtwork ? artwork : undefined;
  const position = musicPosition(
    playback,
    Math.max(tick, playback.observedAtMs),
  );
  const advancing =
    open &&
    state.phase === "playing" &&
    interruptedAt === undefined &&
    state.positionMs !== undefined;
  const { lyrics, waiting } = useLyrics(
    `${sessionKey}/${track.id}`,
    musicAsset(track.lyricsRef, "lyrics"),
  );
  const hasTranslation = useMemo(
    () =>
      lyrics?.kind === "timed" && lyrics.lines.some((line) => line.translation),
    [lyrics],
  );
  const [bilingual, setBilingual] = useState(() => {
    try {
      return localStorage.getItem(translationPreference) === "true";
    } catch {
      return false;
    }
  });
  function toggleTranslation() {
    setBilingual(!bilingual);
    try {
      localStorage.setItem(translationPreference, String(!bilingual));
    } catch {
      /* The current session can still show bilingual lyrics. */
    }
  }

  useEffect(() => {
    if (!advancing) return;
    const timer = window.setInterval(() => setTick(Date.now()), 175);
    return () => window.clearInterval(timer);
  }, [advancing]);

  const Icon =
    source === "airplay" ? Airplay : source === "dlna" ? Cast : Music2;
  const title = track.title?.trim() || "正在播放";
  const credit = [track.artist?.trim(), track.album?.trim()]
    .filter(Boolean)
    .join(" · ");
  const status = interruptedAt
    ? "正在重新连接"
    : state.phase === "paused"
      ? "已暂停"
      : null;

  return (
    <section
      className="music-scene"
      aria-label="音乐模式"
      aria-hidden={!open}
      inert={!open}
      data-open={open}
    >
      <header className="music-scene-header">
        <div className="music-scene-source">
          <Icon aria-hidden="true" />
          <span>
            {source === "airplay"
              ? "AirPlay"
              : source === "dlna"
                ? "DLNA"
                : "CW2 曲库"}
          </span>
          {status ? <span role="status">{status}</span> : null}
        </div>
        <div className="music-scene-actions">
          {hasTranslation && (
            <button
              type="button"
              aria-pressed={bilingual}
              onClick={toggleTranslation}
            >
              双语歌词
            </button>
          )}
          <button type="button" onClick={onDismiss}>
            <ChevronLeft aria-hidden="true" />
            返回对话
          </button>
        </div>
      </header>
      <div className="music-scene-lyrics" aria-label="歌词">
        {lyrics?.kind === "timed" && lyrics.lines.length > 0 ? (
          <TimedLyrics
            key={`${sessionKey}/${track.id}`}
            lines={lyrics.lines}
            position={position}
            moving={advancing}
            bilingual={bilingual}
          />
        ) : lyrics?.kind === "plain" && lyrics.text.trim() ? (
          <p className="music-plain-lyrics">{lyrics.text}</p>
        ) : senderLyrics.length ? (
          <ol className="music-lyric-list music-recent-lyrics">
            {senderLyrics.map((line, index) => {
              const distance = senderLyrics.length - 1 - index;
              return (
                <li
                  key={index + "/" + line}
                  className={distance === 0 ? "music-sender-lyric" : undefined}
                  aria-current={distance === 0 ? "true" : undefined}
                  data-distance={distance}
                  data-past={distance > 0}
                >
                  <FittedLyric text={line} />
                </li>
              );
            })}
          </ol>
        ) : (
          <p className="music-lyrics-status">
            {waiting ? "正在读取歌词" : "暂无歌词"}
          </p>
        )}
      </div>
      <footer className="music-scene-playback">
        <div className="music-scene-cover" aria-hidden="true">
          {cover ? (
            <img src={cover} alt="" onError={() => setFailedArtwork(cover)} />
          ) : (
            <Music2 />
          )}
        </div>
        <div className="music-scene-metadata">
          <strong title={title}>{title}</strong>
          {credit ? <span title={credit}>{credit}</span> : null}
        </div>
        {position !== undefined ? (
          <div className="music-scene-timeline">
            {track.durationMs ? (
              <progress
                aria-label="播放进度"
                max={track.durationMs}
                value={position}
              />
            ) : null}
            <div className="music-scene-time">
              <span>{timestamp(position)}</span>
              {track.durationMs ? (
                <span>{timestamp(track.durationMs)}</span>
              ) : null}
            </div>
          </div>
        ) : null}
      </footer>
    </section>
  );
}

function FittedLyric({
  text,
  children,
}: {
  text: string;
  children?: ReactNode;
}) {
  const lineRef = useRef<HTMLSpanElement>(null);
  const measureRef = useRef<HTMLSpanElement>(null);
  const [fontSize, setFontSize] = useState<number>();

  useLayoutEffect(() => {
    const line = lineRef.current;
    const measure = measureRef.current;
    if (!line || !measure) return;
    const fit = () => {
      const width = line.clientWidth;
      const naturalWidth = measure.offsetWidth;
      const preferredWrapWidth = width * 2.65;
      if (!width || naturalWidth <= preferredWrapWidth) {
        setFontSize(undefined);
        return;
      }
      // Keep a shared font size for ordinary lines. Only unusually long
      // verses need a small reduction on top of balanced wrapping.
      const preferred = Number.parseFloat(getComputedStyle(measure).fontSize);
      setFontSize(
        Math.max(
          preferred * 0.82,
          Math.floor((preferred * preferredWrapWidth) / naturalWidth),
        ),
      );
    };
    fit();
    if (typeof ResizeObserver === "undefined") return;
    const observer = new ResizeObserver(fit);
    observer.observe(line);
    observer.observe(measure);
    return () => observer.disconnect();
  }, [text]);

  return (
    <>
      <span className="music-lyric-probe" aria-hidden="true">
        <span ref={measureRef} className="music-lyric-measure">
          {text}
        </span>
      </span>
      <span ref={lineRef} className="music-lyric-fit" style={{ fontSize }}>
        {children ?? text}
      </span>
    </>
  );
}

const lyricAnchor = 0.35;
const surroundingLines = 5;
const lyricScrollOptions = {
  duration: 470,
  easing: "cubic-bezier(0.18, 0.82, 0.24, 1)",
};

function TimedLyrics({
  lines,
  position,
  moving,
  bilingual,
}: {
  lines: Extract<Lyrics, { kind: "timed" }>["lines"];
  position: number | undefined;
  moving: boolean;
  bilingual: boolean;
}) {
  const viewportRef = useRef<HTMLDivElement>(null);
  const listRef = useRef<HTMLOListElement>(null);
  const animation = useRef<Animation | null>(null);
  const placed = useRef<{ index: number; top: number; target: number } | null>(
    null,
  );
  const hasPosition = position !== undefined;
  const current =
    position === undefined
      ? -1
      : lines.findLastIndex((line) => line.startMs <= position);
  const focus = Math.max(0, current);
  const first = Math.max(0, focus - surroundingLines);
  const last = focus + surroundingLines + 1;

  useLayoutEffect(() => {
    const viewport = viewportRef.current;
    const list = listRef.current;
    if (!hasPosition || !viewport || !list) {
      placed.current = null;
      return;
    }

    const row = (index: number) =>
      list.querySelector<HTMLLIElement>(`[data-lyric-index="${index}"]`);
    const place = (smooth: boolean) => {
      const focused = row(focus);
      if (!focused) return;
      const top = focused.offsetTop;
      const target = viewport.clientHeight * lyricAnchor - top;
      const previous = placed.current;
      if (
        previous?.index === focus &&
        previous.top === top &&
        previous.target === target
      )
        return;
      const previousRow = previous && row(previous.index);
      const reducedMotion = window.matchMedia?.(
        "(prefers-reduced-motion: reduce)",
      )?.matches;
      const animate =
        smooth &&
        moving &&
        previousRow &&
        previous &&
        focus === previous.index + 1 &&
        !reducedMotion &&
        typeof list.animate === "function";
      const actualTransform = animate
        ? getComputedStyle(list).transform
        : "none";
      const offset =
        actualTransform !== "none"
          ? new DOMMatrixReadOnly(actualTransform).m42
          : (previous?.target ?? target);

      animation.current?.cancel();
      animation.current = null;
      list.style.transform = `translate3d(0, ${target}px, 0)`;
      placed.current = { index: focus, top, target };
      if (animate) {
        // Preserve the prior line's screen position if the nearby render
        // window dropped a row above it, including during a running move.
        const start = offset + previous.top - previousRow.offsetTop;
        animation.current = list.animate(
          [
            { transform: `translate3d(0, ${start}px, 0)` },
            { transform: `translate3d(0, ${target}px, 0)` },
          ],
          lyricScrollOptions,
        );
      }
    };
    place(true);
    if (typeof ResizeObserver === "undefined") return;
    const observer = new ResizeObserver(() => place(false));
    observer.observe(viewport);
    observer.observe(list);
    return () => observer.disconnect();
  }, [focus, hasPosition, lines, moving]);

  if (position === undefined) {
    return (
      <p className="music-plain-lyrics">
        {lines
          .map((line) =>
            bilingual && line.translation
              ? line.text + "\n" + line.translation
              : line.text,
          )
          .join("\n")}
      </p>
    );
  }

  return (
    <div className="music-timed-viewport" ref={viewportRef}>
      <ol className="music-lyric-list music-timed-lyrics" ref={listRef}>
        {lines.slice(first, last).map((line, index) => {
          const lyricIndex = first + index;
          const distance = Math.abs(lyricIndex - current);
          return (
            <li
              key={lyricIndex}
              data-lyric-index={lyricIndex}
              aria-current={distance === 0 ? "true" : undefined}
              data-distance={Math.min(3, distance)}
              data-past={lyricIndex < current}
            >
              <FittedLyric text={line.text}>
                {line.words?.length
                  ? line.words.map((word, wordIndex) => {
                      const duration =
                        word.durationMs ??
                        (line.words?.[wordIndex + 1]?.startMs ?? word.startMs) -
                          word.startMs;
                      const elapsed = position - word.startMs;
                      const filling =
                        distance === 0 && elapsed >= 0 && elapsed < duration;
                      return (
                        <span
                          key={wordIndex}
                          className="music-lyric-word"
                          data-sung={
                            distance === 0
                              ? word.startMs <= position
                              : undefined
                          }
                          style={
                            filling
                              ? {
                                  backgroundImage: `linear-gradient(to right, currentColor ${(elapsed / duration) * 100}%, var(--music-unsung) 0%)`,
                                }
                              : undefined
                          }
                          data-filling={filling || undefined}
                        >
                          {word.text}
                        </span>
                      );
                    })
                  : line.text}
                {bilingual && line.translation && (
                  <span className="music-lyric-translation" lang="zh">
                    {line.translation}
                  </span>
                )}
              </FittedLyric>
            </li>
          );
        })}
      </ol>
    </div>
  );
}
