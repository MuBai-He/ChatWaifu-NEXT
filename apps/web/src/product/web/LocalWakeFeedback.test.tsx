import { act, cleanup, render } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { LocalWakeFeedback } from "./LocalWakeFeedback";

afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

it("keeps the ring visible throughout the active call", async () => {
  vi.useFakeTimers();
  let state = "connecting";
  let available = true;
  const readStatus = vi.fn(() =>
    Promise.resolve({
      ok: available,
      json: () => Promise.resolve({ state }),
    }),
  );
  vi.stubGlobal("fetch", readStatus);
  const view = render(<LocalWakeFeedback />);
  const ring = () => view.container.querySelector(".local-wake-ring");
  const poll = async (duration = 200) =>
    act(async () => {
      await vi.advanceTimersByTimeAsync(duration);
    });

  await poll();
  expect(ring()).not.toBeNull();

  state = "listening";
  await poll();
  const listeningRing = ring();
  expect(listeningRing).not.toBeNull();
  await poll(4_000);
  expect(ring()).toBe(listeningRing);

  for (const active of [
    "transcribing",
    "thinking",
    "listening",
    "transcribing",
    "thinking",
    "speaking_xiaoai",
    "follow_up",
    "speaking",
  ]) {
    state = active;
    await poll();
    expect(ring()).toBe(listeningRing);
  }
  for (const inactive of ["standby", "error", "muted", "offline"]) {
    state = inactive;
    await poll();
    expect(ring()).toBeNull();
  }

  state = "listening";
  await poll();
  expect(ring()).not.toBeNull();
  available = false;
  await poll();
  expect(ring()).toBeNull();

  view.unmount();
  const reads = readStatus.mock.calls.length;
  await poll();
  expect(readStatus).toHaveBeenCalledTimes(reads);
});
