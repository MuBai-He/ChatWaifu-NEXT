import { describe, expect, it, vi } from "vitest";
import type { AvatarProceduralFrame } from "../src/types";

import type { AnimationClock } from "../src/audio-clock";
import { AvatarController } from "../src/controller";
import { AVATAR_LAB_MANIFEST } from "../src/default-manifest";
import { FakeAvatarRenderer } from "../src/fake-avatar-renderer";
import { SyntheticLipSyncSource } from "../src/lip-sync";
import { cue } from "./fixtures";

class ManualAnimationClock implements AnimationClock {
  private time = 0;
  private handle = 0;
  readonly callbacks = new Map<number, FrameRequestCallback>();

  now(): number {
    return this.time;
  }

  requestFrame(callback: FrameRequestCallback): number {
    const handle = ++this.handle;
    this.callbacks.set(handle, callback);
    return handle;
  }

  cancelFrame(handle: number): void {
    this.callbacks.delete(handle);
  }

  step(time: number): void {
    this.time = time;
    const callbacks = [...this.callbacks.values()];
    this.callbacks.clear();
    for (const callback of callbacks) callback(time);
  }
}

describe("AvatarController", () => {
  it.each(["dispose", "unload"] as const)(
    "does not restart a pending load after %s",
    async (stop) => {
      const clock = new ManualAnimationClock();
      const renderer = new FakeAvatarRenderer();
      const controller = new AvatarController(renderer, AVATAR_LAB_MANIFEST, {
        clock,
      });
      const pending = controller.load();
      await controller[stop]();
      await pending;
      expect(clock.callbacks.size).toBe(0);
      clock.step(100);
      expect(controller.snapshot().status).toBe(
        stop === "dispose" ? "disposed" : "idle",
      );
      expect(renderer.diagnostics().resourceCount).toBe(0);
      expect(renderer.getLastState()).toBeNull();
      expect(clock.callbacks.size).toBe(0);
    },
  );

  it("keeps the replacement running when a previous load fails late", async () => {
    const clock = new ManualAnimationClock();
    const renderer = new FakeAvatarRenderer();
    const controller = new AvatarController(renderer, AVATAR_LAB_MANIFEST, {
      clock,
    });
    let fail!: (failure: Error) => void;
    vi.spyOn(renderer, "load").mockReturnValueOnce(
      new Promise((_, reject) => {
        fail = reject;
      }),
    );
    const first = controller.load();
    await controller.unload();
    await controller.load();
    fail(new Error("old load"));
    await expect(first).rejects.toThrow("old load");
    clock.step(100);
    expect(controller.snapshot().status).toBe("ready");
    expect(renderer.getLastState()).not.toBeNull();
    expect(clock.callbacks.size).toBe(1);
    controller.dispose();
  });

  it("routes optional motion through the frame loop and yields on gesture and interruption", async () => {
    const clock = new ManualAnimationClock();
    const renderer = new FakeAvatarRenderer();
    const controller = new AvatarController(renderer, AVATAR_LAB_MANIFEST, {
      clock,
    });
    const source = {
      apply: vi.fn(
        (base: AvatarProceduralFrame, _now: number, suspended: boolean) =>
          suspended ? base : { ...base, headYaw: 0.7 },
      ),
      reset: vi.fn(),
    };
    controller.setProceduralMotionSource(source);
    await controller.load();
    clock.step(100);
    expect(renderer.getLastState()?.procedural.headYaw).toBe(0.7);
    controller.applyCue(cue("motion", "headpat"));
    clock.step(116);
    expect(source.apply.mock.calls.at(-1)?.[2]).toBe(true);
    controller.reset();
    controller.applyCue(
      cue("override", "interrupt", { priority: 100, duration_ms: 500 }),
    );
    clock.step(132);
    expect(source.apply.mock.calls.at(-1)?.[2]).toBe(true);
    clock.step(800);
    expect(source.apply.mock.calls.at(-1)?.[2]).toBe(false);
    controller.setProceduralMotionSource(null);
    clock.step(816);
    expect(renderer.getLastState()?.procedural.headYaw).not.toBe(0.7);
    const count = source.apply.mock.calls.length;
    controller.dispose();
    clock.step(832);
    expect(source.apply).toHaveBeenCalledTimes(count);
    expect(source.reset.mock.calls.length).toBeGreaterThanOrEqual(3);
  });

  it("keeps its render loop outside React and derives semantic state", async () => {
    const clock = new ManualAnimationClock();
    const renderer = new FakeAvatarRenderer();
    const controller = new AvatarController(renderer, AVATAR_LAB_MANIFEST, {
      clock,
    });
    await controller.load();
    controller.applyCue(cue("state", "speaking"));
    controller.applyCue(cue("speech", "speaking"));
    controller.setLipSyncSource(new SyntheticLipSyncSource("sine"));

    clock.step(200);
    clock.step(216);

    expect(renderer.getLastState()?.state).toBe("speaking");
    expect(renderer.getLastState()?.mouthOpen).toBeGreaterThan(0);
    expect(renderer.getLastState()?.procedural.mode).toBe("speaking");
    expect(controller.snapshot().telemetry.renderedFrames).toBe(2);
    controller.dispose();
  });

  it("bounds and flushes cues received before renderer readiness", async () => {
    const clock = new ManualAnimationClock();
    const controller = new AvatarController(
      new FakeAvatarRenderer(),
      AVATAR_LAB_MANIFEST,
      { clock, maxPreReadyCues: 2 },
    );
    controller.applyCue(cue("state", "listening"));
    controller.applyCue(cue("state", "thinking"));
    controller.applyCue(cue("expression", "happy"));

    expect(controller.snapshot().preReadyQueueSize).toBe(2);
    expect(controller.snapshot().warnings.at(-1)?.code).toBe(
      "avatar.pre_ready_queue_full",
    );
    await controller.load();
    expect(controller.snapshot().preReadyQueueSize).toBe(0);
    controller.dispose();
  });

  it("returns semantic interaction events instead of renderer identifiers", async () => {
    const renderer = new FakeAvatarRenderer();
    const controller = new AvatarController(renderer, AVATAR_LAB_MANIFEST, {
      clock: new ManualAnimationClock(),
    });
    await controller.load();
    controller.resize(600, 600);

    let observedInteractions = 0;
    controller.onInteraction(() => {
      observedInteractions += 1;
    });
    const probed = controller.hitTest(300, 180);

    expect(probed[0]?.target).toBe("touched_head");
    expect(observedInteractions).toBe(0);

    const events = controller.handlePointer(300, 180);

    expect(events[0]?.target).toBe("touched_head");
    expect(events[0]?.kind).toBe("touch");
    expect(observedInteractions).toBe(1);
    controller.dispose();
  });
});
