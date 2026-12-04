import { describe, expect, it } from "vitest";

import { resolveWebSurface } from "./webSurface";

describe("Web product surfaces", () => {
  it("owns the browser application, Avatar Lab and shared channel settings", () => {
    expect(resolveWebSurface("/")).toBe("application");
    expect(resolveWebSurface("/avatar-lab")).toBe("avatar-lab");
    expect(resolveWebSurface("/settings/channels")).toBe("channels-settings");
    expect(resolveWebSurface("/settings/agent")).toBe("agent-settings");
    expect(resolveWebSurface("/work")).toBe("work");
    expect(resolveWebSurface("/home")).toBe("home");
    expect(resolveWebSurface("/knowledge")).toBe("knowledge");
    for (const path of [
      "/settings",
      "/settings/data",
      "/settings/models",
      "/settings/voice",
      "/settings/memory",
      "/settings/knowledge",
      "/settings/extensions",
      "/settings/home-assistant",
      "/settings/personal-assistant",
      "/settings/connection",
    ])
      expect(resolveWebSurface(path)).toBe("settings");
  });

  it.each(["/desktop-pet", "/desktop-settings", "/control-center"])(
    "does not expose the native %s route",
    (pathname) => {
      expect(resolveWebSurface(pathname)).toBe("application");
    },
  );
});
