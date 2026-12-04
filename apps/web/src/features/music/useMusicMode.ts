import { useEffect, useState } from "react";
import { z } from "zod";

const preferenceKey = "chatwaifu.web.music-mode.v1";

const trackSchema = z.object({
  id: z.string().min(1),
  title: z.string().optional(),
  artist: z.string().optional(),
  album: z.string().optional(),
  artworkRef: z.string().optional(),
  lyricsRef: z.string().optional(),
  senderLyric: z.string().max(512).optional(),
  durationMs: z.number().nonnegative().optional(),
});

const activeState = z.object({
  phase: z.enum(["playing", "paused"]),
  sessionId: z.string().min(1),
  track: trackSchema,
  positionMs: z.number().nonnegative().optional(),
});

const snapshot = z.object({
  version: z.literal(1),
  epoch: z.string().min(1),
  revision: z.number().int().nonnegative(),
  observedAtMs: z.number().nonnegative(),
  source: z.enum(["airplay", "dlna", "cw2"]),
  state: z.discriminatedUnion("phase", [
    activeState,
    z.object({ phase: z.literal("idle") }),
    z.object({ phase: z.literal("connected"), sessionId: z.string() }),
    z.object({ phase: z.literal("ended"), sessionId: z.string() }),
    z.object({
      phase: z.literal("unavailable"),
      lastSessionId: z.string().optional(),
    }),
  ]),
});

export type MusicPlayback = Pick<
  z.infer<typeof snapshot>,
  "source" | "observedAtMs"
> & {
  state: z.infer<typeof activeState>;
  sessionKey: string;
  senderLyrics: string[];
  interruptedAt?: number;
  ended?: boolean;
};

function readPreference(): boolean {
  try {
    return localStorage.getItem(preferenceKey) === "true";
  } catch {
    return false;
  }
}

export function musicPosition(
  playback: MusicPlayback,
  now: number,
): number | undefined {
  const { state, observedAtMs, interruptedAt } = playback;
  if (state.positionMs === undefined) return undefined;
  const elapsed =
    state.phase === "playing"
      ? Math.max(0, (interruptedAt ?? now) - observedAtMs)
      : 0;
  return Math.min(
    state.positionMs + elapsed,
    state.track.durationMs ?? Infinity,
  );
}

export function useMusicMode(available: boolean) {
  const [preference, setPreference] = useState(readPreference);
  const enabled = available && preference;
  const [playback, setPlayback] = useState<MusicPlayback | null>(null);
  const [dismissedSession, setDismissedSession] = useState<string>();

  useEffect(() => {
    if (!enabled || typeof EventSource === "undefined") return;
    const events = new EventSource("/music/v1/events");
    const revisions = new Map<string, { epoch: string; revision: number }>();
    let closed = false;
    const interrupt = (sessionKey?: string) => {
      const now = Date.now();
      setPlayback((current) =>
        current &&
        current.interruptedAt === undefined &&
        (!sessionKey || current.sessionKey === sessionKey)
          ? { ...current, interruptedAt: now }
          : current,
      );
    };
    const end = (matches: (current: MusicPlayback) => boolean) => {
      setPlayback((current) =>
        current && !current.ended && matches(current)
          ? { ...current, ended: true }
          : current,
      );
    };
    events.onmessage = (event: MessageEvent<string>) => {
      if (closed) return;
      let input: unknown;
      try {
        input = JSON.parse(event.data);
      } catch {
        return;
      }
      if (input === null) {
        end(() => true);
        return;
      }
      const parsed = snapshot.safeParse(input);
      if (!parsed.success) return;
      const { source, epoch, revision, state, observedAtMs } = parsed.data;
      const prior = revisions.get(source);
      if (prior?.epoch === epoch && revision < prior.revision) return;
      revisions.set(source, { epoch, revision });

      const key = (id: string) => `${source}/${epoch}/${id}`;
      if (state.phase === "playing" || state.phase === "paused") {
        const sessionKey = key(state.sessionId);
        const line = state.track.senderLyric?.trim();
        setPlayback((current) => {
          const history =
            current?.sessionKey === sessionKey &&
            current.state.track.id === state.track.id
              ? current.senderLyrics
              : [];
          return {
            source,
            state,
            observedAtMs,
            sessionKey,
            senderLyrics:
              line && line !== history.at(-1)
                ? [...history.slice(-2), line]
                : history,
          };
        });
      } else if (state.phase === "ended") {
        end((current) => current.sessionKey === key(state.sessionId));
      } else if (state.phase === "idle") {
        end((current) => current.source === source);
      } else if (state.phase === "unavailable" && state.lastSessionId) {
        interrupt(key(state.lastSessionId));
      }
    };
    events.onerror = () => {
      if (!closed) interrupt();
    };
    return () => {
      closed = true;
      events.close();
    };
  }, [enabled]);

  function changeEnabled(value: boolean) {
    setPreference(value);
    if (value) setPlayback(null);
    setDismissedSession(undefined);
    try {
      localStorage.setItem(preferenceKey, String(value));
    } catch {
      // The switch still applies to the current page.
    }
  }

  return {
    enabled,
    changeEnabled,
    scene: playback,
    open: Boolean(
      enabled &&
      playback &&
      !playback.ended &&
      playback.sessionKey !== dismissedSession,
    ),
    dismiss: () => setDismissedSession(playback?.sessionKey),
  };
}
