import { useEffect, useState } from "react";
import "./local-wake-feedback.css";

export function LocalWakeFeedback() {
  const [listening, setListening] = useState(false);

  useEffect(() => {
    const lifetime = new AbortController();
    let timer: number | undefined;

    async function poll() {
      try {
        const response = await fetch("/_cw2_voice_status", {
          cache: "no-store",
          signal: AbortSignal.any([
            lifetime.signal,
            AbortSignal.timeout(2_000),
          ]),
        });
        const status = response.ok
          ? ((await response.json()) as { state?: unknown } | null)
          : null;
        if (!lifetime.signal.aborted)
          setListening(status?.state === "listening");
      } catch {
        if (!lifetime.signal.aborted) setListening(false);
      } finally {
        if (!lifetime.signal.aborted) timer = window.setTimeout(poll, 200);
      }
    }

    void poll();
    return () => {
      lifetime.abort();
      window.clearTimeout(timer);
    };
  }, []);

  return listening ? (
    <div className="local-wake-ring" aria-hidden="true" />
  ) : null;
}
