import { useEffect, useRef, useState } from "react";

// Photos limit downloads per mounted panel. Stickers share a pool across scenes.
export class PreviewDownloadPool {
  private active = 0;
  private readonly waiting = new Set<() => void>();

  enqueue(signal: AbortSignal, load: () => Promise<void>) {
    if (signal.aborted) return;

    const cancel = () => this.waiting.delete(start);
    const start = () => {
      this.waiting.delete(start);
      signal.removeEventListener("abort", cancel);
      this.active++;
      void load().finally(() => {
        this.active--;
        this.waiting.values().next().value?.();
      });
    };

    if (this.active < 6) {
      start();
    } else {
      this.waiting.add(start);
      signal.addEventListener("abort", cancel, { once: true });
    }
  }
}

export function useMediaPreview(
  pool: PreviewDownloadPool,
  load: (signal: AbortSignal) => Promise<string>,
) {
  const containerRef = useRef<HTMLDivElement>(null);
  // Tiles are keyed by asset inside a scope-keyed panel. Undefined is pending, null is failed.
  const [url, setUrl] = useState<string | null>();

  useEffect(() => {
    const controller = new AbortController();
    const { signal } = controller;
    let ownedUrl: string | undefined;
    let observer: IntersectionObserver | undefined;

    const download = async () => {
      try {
        const next = await load(signal);
        if (signal.aborted) {
          URL.revokeObjectURL(next);
          return;
        }
        ownedUrl = next;
        setUrl(next);
      } catch (error) {
        if (!signal.aborted && !isAbortError(error)) setUrl(null);
      }
    };

    const element = containerRef.current;
    if (element && typeof IntersectionObserver !== "undefined") {
      observer = new IntersectionObserver(
        (entries) => {
          if (!observer || !entries.some((entry) => entry.isIntersecting))
            return;
          observer.disconnect();
          observer = undefined;
          pool.enqueue(signal, download);
        },
        { rootMargin: "100px" },
      );
      observer.observe(element);
    } else {
      pool.enqueue(signal, download);
    }

    return () => {
      observer?.disconnect();
      controller.abort();
      if (ownedUrl) URL.revokeObjectURL(ownedUrl);
    };
  }, [pool, load]);

  return { containerRef, url };
}

export function isAbortError(error: unknown): boolean {
  return error instanceof DOMException && error.name === "AbortError";
}

export function isConflictError(error: unknown): boolean {
  return error instanceof Error && /409|conflict/i.test(error.message);
}

export function getErrorMessage(error: unknown, fallback: string): string {
  return error instanceof Error && !(error instanceof TypeError)
    ? error.message
    : fallback;
}
